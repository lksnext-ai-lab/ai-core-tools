"""Counters of one maintenance run (no data)."""

from __future__ import annotations

from dataclasses import dataclass, field, fields


@dataclass
class MaintenanceReport:
    """Counters of one run. ``failed_phases`` names the phases that raised; ``truncated_phases`` the ones that used
    their whole batch budget (backlog left for the next run)."""

    cancelled_kill_switch: int = 0
    reenqueued: int = 0
    reenqueue_failed: int = 0
    workflow_lost: int = 0
    workflow_overdue_cancelled: int = 0
    workflow_cancel_failed: int = 0
    stuck_failed: int = 0
    events_deleted: int = 0
    rate_limited_deleted: int = 0
    dbos_workflows_deleted: int = 0
    duration_ms: float = 0.0
    failed_phases: list[str] = field(default_factory=list)
    truncated_phases: list[str] = field(default_factory=list)

    def truncate(self, phase: str) -> None:
        """Record ``phase`` as truncated (once: a phase that drains several times is named a single time)."""
        if phase not in self.truncated_phases:
            self.truncated_phases.append(phase)

    def as_fields(self) -> dict[str, object]:
        """Flat ``key -> value`` view for the structured log (lists joined, ``-`` when empty)."""
        out: dict[str, object] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            out[f.name] = (",".join(value) or "-") if isinstance(value, list) else value
        return out

    @property
    def needs_attention(self) -> bool:
        """Stuck, lost, overdue, enqueue/cancel failures, failed or truncated phases: logged at WARNING."""
        return bool(
            self.stuck_failed
            or self.workflow_lost
            or self.workflow_overdue_cancelled
            or self.reenqueue_failed
            or self.workflow_cancel_failed
            or self.failed_phases
            or self.truncated_phases
        )
