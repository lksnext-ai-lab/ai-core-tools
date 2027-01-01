"""The silos of an agent in export files: one list for old and new files, and how each one is attached on import."""

import logging
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Optional, Tuple

from pydantic import ValidationError as SchemaError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from models.agent import Agent
from repositories.silo_repository import SiloRepository
from schemas.export_schemas import (
    AgentExportFileSchema,
    ExportAgentSchema,
    ExportEmbeddingServiceSchema,
    ExportMetadataSchema,
    ExportOutputParserSchema,
    ExportSiloSchema,
    SiloExportFileSchema,
)
from schemas.import_schemas import ConflictMode, ImportSummarySchema
from services.silo_import_service import SiloImportService
from utils.error_handlers import AppError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentSiloEntry:
    """One silo of an agent in an export file."""

    name: str
    can_get_files: Optional[bool] = None  # None: the file does not say
    silo: Optional[ExportSiloSchema] = None  # Bundled definition
    embedding_service: Optional[ExportEmbeddingServiceSchema] = None
    output_parser: Optional[ExportOutputParserSchema] = None
    can_save_files: bool = False  # What the file says; an import never applies it


def is_ocr_export(agent: ExportAgentSchema) -> bool:
    """Whether the exported agent is imported as an OCR agent."""
    return bool(agent.vision_system_prompt or agent.text_system_prompt)


def agent_silo_names(agent: ExportAgentSchema) -> List[str]:
    """Names of the silos of an exported agent, in order (older files carry only ``silo_name``)."""
    if agent.silo_names:
        return list(agent.silo_names)
    return [agent.silo_name] if agent.silo_name else []


def silo_entries(export_data: AgentExportFileSchema) -> List[AgentSiloEntry]:
    """The silos of an agent export file in order, whichever version wrote it.

    The position of an entry is the index of the ``silo_selection`` import parameter.
    """
    agent = export_data.agent
    settings = agent.silo_can_get_files

    def can_get_files(index: int) -> Optional[bool]:
        return settings[index] if index < len(settings) else None

    def can_save_files(index: int) -> bool:
        return index < len(agent.silo_can_save_files) and agent.silo_can_save_files[index]

    if export_data.silos:
        return [
            AgentSiloEntry(
                item.name, can_get_files(index), item.silo, item.embedding_service, item.output_parser,
                can_save_files(index),
            )
            for index, item in enumerate(export_data.silos)
        ]

    names = agent_silo_names(agent) or ([export_data.silo.name] if export_data.silo else [])
    entries = [
        AgentSiloEntry(name, can_get_files(index), can_save_files=can_save_files(index))
        for index, name in enumerate(names)
    ]
    if entries and export_data.silo:
        entries[0] = replace(
            entries[0],
            silo=export_data.silo,
            embedding_service=export_data.silo_embedding_service,
            output_parser=export_data.silo_output_parser,
        )
    return entries


def silo_list_warnings(export_data: AgentExportFileSchema) -> List[str]:
    """Inconsistencies between the silo lists of a file (only a hand-edited file has them)."""
    agent = export_data.agent
    if is_ocr_export(agent):
        return []
    warnings = []
    bundled_names = [item.name for item in export_data.silos]
    if bundled_names and bundled_names != agent.silo_names:
        warnings.append("The 'silos' and 'silo_names' lists of the file do not match; 'silos' is used.")
    count = len(export_data.silos or agent_silo_names(agent))
    settings = len(agent.silo_can_get_files)
    if "silo_can_get_files" in agent.model_fields_set and settings != count:
        warnings.append(
            f"The file has {count} silos but {settings} 'get files' settings: check the setting of each silo."
        )
    return warnings


def silos_not_found_warning(labels: List[str], verb: str = "was") -> str:
    """One warning for all the silos of an agent that the App does not have."""
    noun, pronoun = ("Silo", "it") if len(labels) == 1 else ("Silos", "them")
    return f"{noun} {', '.join(labels)} not found. The agent {verb} imported without {pronoun}."


def fixed_filters_import_warning(agent_name: str, keeps_own_filters: bool) -> str:
    """Warning for an imported agent that had fixed filters where it was exported."""
    consequence = (
        "the agent keeps the fixed filters it already had"
        if keeps_own_filters
        else "the imported agent has no access filter: set them again before using it"
    )
    return f"Agent '{agent_name}' had fixed filters where it was exported. They are not in the file, so {consequence}."


def attach_silos(agent: Agent, silos: Dict[int, Optional[bool]], warnings: List[str]) -> None:
    """Attach exactly ``silos`` (silo id -> "get files" setting), in that order.

    A "get files" setting the file does not carry (None) keeps the stored one of a silo that stays attached, and is
    on for a newly attached one. A file that turns on a setting that was off is obeyed, and reported.

    "Save files" is write access: an import leaves it off on every silo, and reports where this turns it off.
    """
    stored = {association.silo_id: association.can_get_files for association in agent.silo_associations}
    agent.set_silo_ids(list(silos))
    for association in agent.silo_associations:
        wanted = silos[association.silo_id]
        previous = stored.get(association.silo_id)
        if wanted is None:
            wanted = previous is not False
        elif wanted and previous is False:
            warnings.append(f"'Get files' was turned on for silo '{association.silo.name}', as the file says.")
        association.can_get_files = wanted
        if association.can_save_files:
            warnings.append(
                f"'Save files' was turned off for silo '{association.silo.name}' of agent '{agent.name}': an import "
                f"always turns it off."
            )
        association.can_save_files = False


def keep_fixed_filters_applicable(
    session: Session,
    agent: Agent,
    silos: Dict[int, Optional[bool]],
    warnings: List[str],
    created: Dict[int, str],
) -> Dict[int, Optional[bool]]:
    """``silos`` if the fixed filters stored on ``agent`` can be applied to all of them, else none.

    An override import keeps the stored filters, and they may be what restricts access. The caller holds the
    lock on the agent row. ``created`` (id -> name) are the silos this import made, which then stay unattached.
    """
    from services.agent_service import AgentConfigError, AgentService

    try:
        AgentService.validate_fixed_filters(session, agent, {}, list(silos))
        return silos
    except AgentConfigError as exc:
        reason = str(exc)  # Names the silo and the field, never a value
    except (TypeError, ValueError):  # A malformed stored filter: its error text would show the value
        reason = "rag_fixed_filters: the stored fixed filters are not valid"
    warnings.append(
        f"The silos of the file were not attached, because the fixed filters of the agent cannot be applied "
        f"to them ({reason}). The agent now has no silo."
    )
    if created:
        names = ", ".join(f"'{name}'" for name in created.values())
        warnings.append(f"Silos created by this import stay in the app, not attached to the agent: {names}.")
    return {}


def safe_reason(exc: BaseException) -> str:
    """Why an import step failed, without database or schema errors (they carry statements and values)."""
    if isinstance(exc, AppError):
        return exc.message
    if not isinstance(exc, ValueError):
        return "unexpected error"
    cause: Optional[BaseException] = exc
    while cause is not None:
        if isinstance(cause, (SQLAlchemyError, SchemaError)):
            return "unexpected error"
        cause = cause.__cause__ or cause.__context__
    return str(exc)


def _merge_settings(first: Optional[bool], second: Optional[bool]) -> Optional[bool]:
    """Setting of two entries that resolve to one silo: an explicit off wins, then an explicit on."""
    if first is False or second is False:
        return False
    return first or second


class AgentSiloImporter:
    """Finds or creates, in the target App, the silos of an agent export file."""

    def __init__(self, session: Session, silo_import: SiloImportService):
        self.session = session
        self.silo_import = silo_import

    def resolve(
        self,
        entries: List[AgentSiloEntry],
        metadata: ExportMetadataSchema,
        app_id: int,
        agent_name: str,
        warnings: List[str],
        selections: Dict[int, int],
        first_silo_id: Optional[int] = None,
        import_bundled: bool = True,
        silo_id_map: Optional[Dict[str, int]] = None,
        created: Optional[Dict[int, str]] = None,
    ) -> Dict[int, Optional[bool]]:
        """Silo id -> "get files" setting of every entry that can be attached, in the order of the file.

        Each entry is resolved as: the silo in ``selections``, else its bundled definition, else (first entry
        only) ``first_silo_id``, else the one of the same name in the App. Entries that cannot be resolved are
        reported and the others are still returned.

        Args:
            entries: The silos of the file (``silo_entries``).
            metadata: Metadata of the file, needed to import a bundled silo.
            app_id: Target App. Only its own, non-temporary silos are ever returned.
            agent_name: Final name of the agent, used to rename a bundled silo on a name conflict.
            warnings: Receives what was not attached or ignored.
            selections: Position in the file -> silo id chosen by the user.
            first_silo_id: The older ``selected_silo_id`` parameter; a bundled silo goes before it.
            import_bundled: Whether bundled definitions are imported.
            silo_id_map: Name -> new id of a full App import, which may have renamed silos; replaces the
                lookup by name.
            created: Receives id -> name of the silos created from bundled definitions.

        Returns:
            Ordered mapping of silo id to its "get files" setting (None: not in the file).
        """
        if not entries and (0 in selections or first_silo_id):
            entries = [AgentSiloEntry(name="")]  # A silo chosen for a file that names none
        warnings.extend(
            f"There is no silo at position {index} in the file; that selection was ignored."
            for index in sorted(selections)
            if index >= len(entries)
        )
        by_name = silo_id_map
        if by_name is None:
            names = [entry.name for entry in entries if entry.name]
            by_name = SiloRepository.get_visible_ids_by_names(names, app_id, self.session) if names else {}

        # One warning per silo of the file, whether or not it can be attached.
        warnings.extend(
            f"'Save files' is off for silo '{name}' of agent '{agent_name}': the file had it on, and an import always "
            f"turns it off. Turn it on in the agent form if the agent needs it."
            for name in (entry.name or f"at position {i}" for i, entry in enumerate(entries) if entry.can_save_files)
        )

        found = []  # (entry, label, silo id or None, chosen by the user)
        shared: Dict[str, list] = {"embedding_service": [], "output_parser": []}
        for index, entry in enumerate(entries):
            label = f"'{entry.name}'" if entry.name else f"at position {index}"
            bundled = entry.silo is not None and import_bundled
            first = first_silo_id if index == 0 else None
            if first and (selections.get(0, first) != first or (bundled and 0 not in selections)):
                reason = "silo_selection chooses it" if 0 in selections else "the file bundles that silo"
                warnings.append(f"selected_silo_id was ignored for the first silo: {reason}.")

            if index in selections:
                found.append((entry, label, selections[index], True))
            elif bundled:
                silo_id = self._import_bundled(entry, metadata, app_id, agent_name, shared, warnings, created)
                if silo_id is not None:  # Else already reported
                    found.append((entry, label, silo_id, False))
            elif first:
                found.append((entry, label, first, True))
            else:
                found.append((entry, label, by_name.get(entry.name), False))

        # Single gate for every path above: a silo of this App that is not a temporary one.
        ids = {silo_id for _, _, silo_id, _ in found if silo_id is not None}
        visible = SiloRepository.filter_visible_ids_of_app(ids, app_id, self.session) if ids else set()
        silos: Dict[int, Optional[bool]] = {}
        not_found = []
        for entry, label, silo_id, chosen in found:
            if silo_id not in visible:
                if chosen:
                    warnings.append(f"Selected silo {silo_id} not found. The agent was imported without it.")
                else:
                    not_found.append(label)
                continue
            if silo_id in silos:
                warnings.append(f"Silo {label} is the same as an earlier one of the file; it is attached once.")
            silos[silo_id] = _merge_settings(silos.get(silo_id), entry.can_get_files)
        if not_found:
            warnings.append(silos_not_found_warning(not_found))
        return silos

    def _import_bundled(
        self,
        entry: AgentSiloEntry,
        metadata: ExportMetadataSchema,
        app_id: int,
        agent_name: str,
        shared: Dict[str, list],
        warnings: List[str],
        created: Optional[Dict[int, str]],
    ) -> Optional[int]:
        """Create the bundled silo. ``shared`` lets silos with the same dependency create it only once."""
        try:
            definition, id_maps = self._import_dependencies(entry, metadata, app_id, shared, warnings)
            summary = self.silo_import.import_silo(
                SiloExportFileSchema(
                    metadata=metadata,
                    silo=definition,
                    embedding_service=entry.embedding_service,
                    output_parser=entry.output_parser if definition.metadata_definition_name else None,
                ),
                app_id,
                conflict_mode=ConflictMode.RENAME,
                new_name=f"{definition.name} {agent_name}",
                embedding_service_id_map=id_maps.get("embedding_service"),
                output_parser_id_map=id_maps.get("output_parser"),
            )
        except Exception as exc:  # noqa: BLE001 - one silo that cannot be created must not lose the others
            self.session.rollback()
            logger.warning("Failed to import a bundled silo: %s", type(exc).__name__)
            warnings.append(f"Failed to import bundled silo '{entry.name}': {safe_reason(exc)}")
            return None

        warnings.extend(summary.warnings)
        if created is not None:
            created[summary.component_id] = summary.component_name
        return summary.component_id

    def _import_dependencies(
        self,
        entry: AgentSiloEntry,
        metadata: ExportMetadataSchema,
        app_id: int,
        shared: Dict[str, list],
        warnings: List[str],
    ) -> Tuple[ExportSiloSchema, Dict[str, Dict[str, int]]]:
        """Create the bundled embedding service and metadata definition before the silo.

        Each one is committed on its own, so it is recorded in ``shared`` at once: a silo that then fails must not
        make the next one create it again.

        Returns:
            The silo definition to import and, per kind, the name -> id map that points it at the dependency.
        """
        definition = entry.silo
        wrapper = SiloExportFileSchema(
            metadata=metadata,
            silo=definition,
            embedding_service=entry.embedding_service,
            output_parser=entry.output_parser,
        )
        id_maps = {}
        if entry.embedding_service is not None and definition.embedding_service_name:
            new_id = self._create_once(
                shared["embedding_service"],
                entry.embedding_service,
                lambda: self.silo_import.embedding_service_import.import_embedding_service(
                    wrapper, app_id, ConflictMode.RENAME
                ),
            )
            id_maps["embedding_service"] = {definition.embedding_service_name: new_id}
        if entry.output_parser is not None and definition.metadata_definition_name:
            try:
                new_id = self._create_once(
                    shared["output_parser"],
                    entry.output_parser,
                    lambda: self.silo_import.output_parser_import.import_output_parser(
                        wrapper, app_id, ConflictMode.RENAME
                    ),
                )
                id_maps["output_parser"] = {definition.metadata_definition_name: new_id}
            except Exception as exc:  # noqa: BLE001 - the silo is still created, without metadata definition
                self.session.rollback()
                logger.warning("Failed to import a metadata definition: %s", type(exc).__name__)
                warnings.append(f"Silo '{entry.name}' was imported without its metadata definition.")
                definition = definition.model_copy(update={"metadata_definition_name": None})
        return definition, id_maps

    @staticmethod
    def _create_once(done: list, bundled: object, create: Callable[[], ImportSummarySchema]) -> int:
        """Id of the component made from ``bundled``, creating it only the first time."""
        for previous, new_id in done:
            if previous == bundled:
                return new_id
        new_id = create().component_id
        done.append((bundled, new_id))
        return new_id
