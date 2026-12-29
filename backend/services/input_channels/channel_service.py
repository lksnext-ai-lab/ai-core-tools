"""``InputChannelService``: admin operations on the input channels of one App (AD-13).

FastAPI-free and provider-neutral (what a provider needs comes from its contract, see ``config_change.py``). It owns
the transactions: one commit per operation, rollback on any failure, bounded lock waits, DB errors mapped to fixed
API errors (``db_error_mapping.py``), no transaction held across a network wait, and a locked re-read plus snapshot
compare before a write that followed a wait. Async methods run every synchronous DB section in a worker thread
(``_offload``); only provider calls and loop-bound checkpoint deletion run on the event loop. This module and
``output_channels/destinations.py`` are the only writers of ``InputChannel.credentials`` (R4). Logs carry action and
outcome only. HTTP error codes: ``api_errors.py`` (runtime-persisted codes: ``error_codes.py``).
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any, TypeVar

import anyio.to_thread
from connectors.core.contracts import InboundProvider
from connectors.core.inbound_types import ConnectionTestStatus, InboundScope
from connectors.core.settings import (
    InboundSettingsBase,
    normalize_credentials,
    read_credentials,
)
from connectors.registry import find_input_provider
from models.input_channel import InputChannel
from repositories.input_channel_repository import InputChannelRepository as Repo
from schemas.input_channel_schemas import (
    AgentOptionRead,
    ConnectionTestResponse,
    InputChannelCreate,
    InputChannelList,
    InputChannelRead,
    InputChannelUpdate,
)
from services.conversation_service import ConversationService
from services.input_channels import api_errors as codes
from services.input_channels import workflow_port
from services.input_channels.agent_options import list_agent_options
from services.input_channels.api_errors import InputChannelError
from services.input_channels.config_change import (
    UpdatePlan,
    clean_credentials,
    new_channel,
    parse_settings,
    plan_config_change,
    snapshot,
)
from services.input_channels.connection_test import (
    plan_stored_test,
    run_connection_test,
)
from services.input_channels.db_error_mapping import raise_db_error, raise_integrity
from services.input_channels.dto import to_read
from services.input_channels.event_registry import cancel_queued_for_channel
from services.input_channels.purge import ChannelPurgeBusyError, purge_channel
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from utils.input_channels_config import InputChannelsConfig
from utils.logger import get_logger

logger = get_logger(__name__)

BeforeNetwork = Callable[[], None]
T = TypeVar("T")


def _log(action: str, outcome: str) -> None:
    logger.info("input_channels.admin action=%s outcome=%s", action, outcome)


class InputChannelService:
    """Raises ``InputChannelError`` only (plus ``RateLimitExceededError`` from ``before_network``)."""

    def __init__(self, db: Session, cfg: InputChannelsConfig) -> None:
        self.db = db
        self.cfg = cfg

    # ------------------------------------------------------------------ reads

    def list(self, app_id: int) -> InputChannelList:
        rows = Repo.list_for_app(self.db, app_id)
        names = Repo.agent_names(self.db, {row.agent_id for row in rows})
        return InputChannelList(
            enabled=self.cfg.enabled,
            processing_available=workflow_port.is_available(),
            items=[self._read(row, names.get(row.agent_id)) for row in rows],
        )

    def get(self, app_id: int, channel_id: int) -> InputChannelRead:
        row = self._row(app_id, channel_id)
        return self._read(
            row, Repo.agent_names(self.db, {row.agent_id}).get(row.agent_id)
        )

    def agent_options(self, app_id: int) -> list[AgentOptionRead]:
        """Agents a channel of the App may be bound to (the single eligibility rule of the repository)."""
        return list_agent_options(self.db, app_id)

    # ----------------------------------------------------------------- create

    async def create(
        self,
        app_id: int,
        data: InputChannelCreate,
        created_by: int | None,
        before_network: BeforeNetwork | None = None,
    ) -> InputChannelRead:
        """Create a channel; it is saved only if the provider's connection test succeeds.

        The cap per App is checked cheaply first (no network for a hopeless request) and again, authoritatively,
        in the write transaction under a lock on the App row: concurrent creations in one App are serialised
        until commit, so the count cannot be raced past the limit.
        """
        provider, settings = await self._offload(self._create_prepare, app_id, data)
        if before_network is not None:
            before_network()
        await self._probe(provider, settings, None, "create")
        return await self._offload(
            self._create_write, app_id, data, provider, settings, created_by
        )

    def _create_prepare(
        self, app_id: int, data: InputChannelCreate
    ) -> tuple[InboundProvider, InboundSettingsBase]:
        self._require_enabled()
        provider = self._provider(data.provider_key)
        self._require_agent(app_id, data.agent_id)
        settings = parse_settings(
            data.provider_key,
            data.public_config,
            clean_credentials(read_credentials(data.credentials)),
        )
        if Repo.name_exists(self.db, app_id, data.name):
            raise InputChannelError(codes.NAME_CONFLICT)
        if Repo.count_for_app(self.db, app_id) >= self.cfg.max_channels_per_app:
            raise InputChannelError(codes.LIMIT_REACHED)
        return provider, settings

    def _create_write(
        self,
        app_id: int,
        data: InputChannelCreate,
        provider: InboundProvider,
        settings: InboundSettingsBase,
        created_by: int | None,
    ) -> InputChannelRead:
        channel = new_channel(app_id, data, provider, settings, created_by)
        channel.credentials = normalize_credentials(settings.credentials_json())
        try:
            count = Repo.lock_app_and_count(self.db, app_id)
            if count is None:
                raise InputChannelError(codes.NOT_FOUND)
            if count >= self.cfg.max_channels_per_app:
                raise InputChannelError(codes.LIMIT_REACHED)
            Repo.create(self.db, channel)
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise_integrity(exc)
        except InputChannelError:
            self.db.rollback()
            raise
        except DBAPIError as exc:
            self.db.rollback()
            raise_db_error(exc)
        _log("create", "ok")
        return self._read(
            channel, Repo.agent_names(self.db, {data.agent_id}).get(data.agent_id)
        )

    # ----------------------------------------------------------------- update

    async def update(
        self,
        app_id: int,
        channel_id: int,
        data: InputChannelUpdate,
        before_network: BeforeNetwork | None = None,
    ) -> InputChannelRead:
        """Partial update (only ``model_fields_set``); a changed account/tenant or new credentials are tested first."""
        plan = await self._offload(self._update_prepare, app_id, channel_id, data)
        if plan.needs_test:
            # The kill switch also guards the provider call this change triggers (not only enabling).
            assert plan.provider is not None and plan.settings is not None
            self._require_enabled()
            if before_network is not None:
                before_network()
            await self._probe(
                plan.provider, plan.settings, InboundScope(app_id, channel_id), "update"
            )
        return await self._offload(self._update_write, app_id, channel_id, data, plan)

    def _update_prepare(
        self, app_id: int, channel_id: int, data: InputChannelUpdate
    ) -> UpdatePlan:
        channel = self._row(app_id, channel_id)
        fields = data.model_fields_set
        provider = find_input_provider(channel.provider_key)
        touches_config = bool(fields & {"public_config", "credentials"})
        if provider is None and (touches_config or data.enabled):
            raise InputChannelError(codes.UNKNOWN_PROVIDER)
        if (
            data.enabled and not channel.enabled
        ):  # kill switch: enabling is refused; disabling/no-ops still work
            self._require_enabled()
        if "agent_id" in fields and data.agent_id != channel.agent_id:
            self._require_agent(app_id, data.agent_id)  # type: ignore[arg-type]
        if (
            "name" in fields
            and data.name != channel.name
            and Repo.name_exists(self.db, app_id, data.name, exclude_id=channel.id)  # type: ignore[arg-type]
        ):
            raise InputChannelError(codes.NAME_CONFLICT)
        settings, needs_test = None, False
        if touches_config and provider is not None:
            plan = plan_config_change(
                channel,
                provider,
                public_config=data.public_config if "public_config" in fields else None,
                replacing_credentials="credentials" in fields,
                credentials=read_credentials(data.credentials),
            )
            settings, needs_test = plan.settings, plan.needs_test
        return UpdatePlan(
            provider,
            settings,
            needs_test,
            snapshot(channel),
            touches_config or "agent_id" in fields,
        )

    def _update_write(
        self, app_id: int, channel_id: int, data: InputChannelUpdate, plan: UpdatePlan
    ) -> InputChannelRead:
        fields = data.model_fields_set
        try:
            # Bound every lock wait of this transaction (also the disable/rename-only paths, which take no lock
            # in the re-read): a contended row fails fast as a retryable 409.
            Repo.set_local_lock_timeout(self.db)
            # Re-read under a bounded row lock (after a network wait or not): the read-modify-write is atomic and
            # a concurrent change since the plan was made is refused instead of overwritten.
            channel = self._row(app_id, channel_id, for_update=plan.lock)
            if plan.lock and snapshot(channel) != plan.snapshot:
                raise InputChannelError(codes.CHANGED)
            if "name" in fields:
                channel.name = data.name  # type: ignore[assignment]
            if "agent_id" in fields:
                channel.agent_id = data.agent_id  # type: ignore[assignment]
            if "enabled" in fields:
                channel.enabled = data.enabled  # type: ignore[assignment]
            if "reply_language" in fields:
                channel.reply_language = data.reply_language  # type: ignore[assignment]
            if plan.settings is not None and plan.provider is not None:
                channel.public_config = plan.settings.public_config_json()
                channel.provider_identity = plan.provider.provider_identity(
                    plan.settings
                )
                if "credentials" in fields:
                    channel.credentials = normalize_credentials(
                        plan.settings.credentials_json()
                    )
            Repo.save(self.db, channel)
            if "enabled" in fields and not channel.enabled:  # FR-12: queued events end cancelled, text cleared
                cancel_queued_for_channel(self.db, channel.id)  # after the channel UPDATE: lock order channel -> events
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise_integrity(exc)
        except InputChannelError:
            self.db.rollback()
            raise
        except DBAPIError as exc:
            self.db.rollback()
            raise_db_error(exc)
        _log("update", "ok")
        return self._read(
            channel, Repo.agent_names(self.db, {channel.agent_id}).get(channel.agent_id)
        )

    # ----------------------------------------------------------- delete, test

    async def delete(self, app_id: int, channel_id: int) -> None:
        """Purge the channel with its conversations, files and checkpoints (works with the kill switch off).

        The database, file, media and sandbox work runs in a worker thread; the checkpoint deletion is loop-bound
        (the shared checkpointer pool belongs to the main loop), so it is scheduled from the event loop here.
        """
        threads = await self._offload(self._purge, app_id, channel_id)
        ConversationService.delete_thread_histories_in_background(threads)
        _log("delete", "ok")

    def _purge(self, app_id: int, channel_id: int) -> list[tuple[int, str]]:
        channel = self._row(app_id, channel_id)
        try:
            return purge_channel(self.db, channel)
        except ChannelPurgeBusyError:
            _log("delete", "busy")
            raise InputChannelError(codes.BUSY) from None
        except DBAPIError as exc:
            raise_db_error(exc)

    async def test(
        self, app_id: int, channel_id: int, before_network: BeforeNetwork | None = None
    ) -> ConnectionTestResponse:
        """Run the provider's connection test with the stored settings; only a fixed status is returned."""
        provider, settings, scope = await self._offload(
            self._test_prepare, app_id, channel_id
        )
        if before_network is not None:
            before_network()
        await self._offload(self._release_transaction)
        status = await run_connection_test(provider, settings, scope)
        _log("test", status.value.lower())
        return ConnectionTestResponse(status=status.value.lower())

    def _test_prepare(
        self, app_id: int, channel_id: int
    ) -> tuple[InboundProvider, InboundSettingsBase, InboundScope]:
        self._require_enabled()
        provider, settings = plan_stored_test(self._row(app_id, channel_id))
        return provider, settings, InboundScope(app_id=app_id, channel_id=channel_id)

    # ---------------------------------------------------------------- helpers

    @staticmethod
    async def _offload(fn: Callable[..., T], *args: Any) -> T:
        """Run a synchronous database section in a worker thread (never block the event loop)."""
        return await anyio.to_thread.run_sync(partial(fn, *args))

    def _require_enabled(self) -> None:
        if not self.cfg.enabled:
            raise InputChannelError(codes.DISABLED)

    def _row(
        self, app_id: int, channel_id: int, *, for_update: bool = False
    ) -> InputChannel:
        row = Repo.get_for_app(self.db, app_id, channel_id, for_update=for_update)
        if row is None:
            raise InputChannelError(codes.NOT_FOUND)
        return row

    @staticmethod
    def _provider(provider_key: str) -> InboundProvider:
        provider = find_input_provider(provider_key)
        if provider is None:
            raise InputChannelError(codes.UNKNOWN_PROVIDER)
        return provider

    def _require_agent(self, app_id: int, agent_id: int) -> None:
        if Repo.get_eligible_agent(self.db, app_id, agent_id) is None:
            raise InputChannelError(codes.INVALID_AGENT)

    async def _probe(
        self,
        provider: InboundProvider,
        settings: InboundSettingsBase,
        scope: InboundScope | None,
        action: str,
    ) -> None:
        await self._offload(self._release_transaction)
        status = await run_connection_test(provider, settings, scope)
        if status is not ConnectionTestStatus.OK:
            _log(action, f"test_{status.value.lower()}")
            raise InputChannelError(codes.CONNECTION_TEST_FAILED)

    def _release_transaction(self) -> None:
        """End the read-only transaction before a network wait (``rollback``: pending work would be a bug)."""
        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError(
                "pending ORM changes must not be held across a network wait"
            )
        self.db.rollback()

    def _read(self, channel: InputChannel, agent_name: str | None) -> InputChannelRead:
        return to_read(
            channel, find_input_provider(channel.provider_key), self.cfg, agent_name
        )
