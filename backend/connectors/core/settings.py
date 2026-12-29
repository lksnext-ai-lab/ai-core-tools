"""Provider-neutral bases for typed settings (public config + credentials) of destinations and input channels."""

import hashlib
import hmac
import json
import secrets
from abc import abstractmethod
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict

from connectors.core.messages import JsonDict

_FINGERPRINT_KEY = secrets.token_bytes(32)  # per process: fingerprints are not comparable across restarts


class DestinationSettingsBase(BaseModel):
    """Parsed, validated settings of one destination; concrete shapes live in each provider."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    @abstractmethod
    def public_config_json(self) -> JsonDict:
        """Return the public configuration exactly as it is stored."""
        raise NotImplementedError

    @abstractmethod
    def credentials_json(self) -> dict[str, str]:
        """Return the credentials exactly as they are stored (secret values included)."""
        raise NotImplementedError


class InboundSettingsBase(BaseModel):
    """Parsed, validated settings of one input channel; concrete shapes live in each provider.

    Every subclass declares ``provider_key: Literal["<key>"]``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    provider_key: str

    @abstractmethod
    def public_config_json(self) -> JsonDict:
        """Return the public configuration exactly as it is stored."""
        raise NotImplementedError

    @abstractmethod
    def credentials_json(self) -> dict[str, str]:
        """Return the credentials exactly as they are stored (secret values included)."""
        raise NotImplementedError

    def fingerprint(self) -> str:
        """Keyed digest of provider key, public config and credentials.

        An in-memory cache key only (HMAC with a random per-process key, so it is useless to an attacker who sees
        it): never persist or log it.
        """
        canonical = json.dumps(
            {"p": self.provider_key, "c": self.public_config_json(), "s": self.credentials_json()},
            sort_keys=True, separators=(",", ":"),
        )
        return hmac.new(_FINGERPRINT_KEY, canonical.encode(), hashlib.sha256).hexdigest()


def read_credentials(value: Mapping[str, str] | None) -> dict[str, str]:
    """Credentials of a stored destination or input channel as a dict: ``None`` and ``{}`` both mean "no credentials"."""
    return dict(value or {})


def normalize_credentials(value: Mapping[str, str] | None) -> dict[str, str] | None:
    """Value to persist for credentials: ``None`` when empty, otherwise a plain dict copy."""
    return dict(value) if value else None
