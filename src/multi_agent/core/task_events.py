"""Validated host lifecycle inputs and normalized runtime events for a task."""

from dataclasses import dataclass, field
from typing import ClassVar

from .dispatch import DispatchDecision
from .events import AdapterEvent, CancelRequested, Error, JSONValue, freeze_json
from .handoff_routing import TemplateSelection
from .task_execution import (
    TaskDispatchPolicy,
    TaskExecutionContext,
    TaskExecutionPolicy,
)
from .task_rework import TaskReworkSource
from .workspaces import WorkspaceDelivery, WorkspaceRecord


@dataclass(frozen=True, slots=True)
class TaskAttemptStarted:
    kind: ClassVar[str] = "task_attempt_started"
    decision: DispatchDecision
    worktree: str
    prompt_template_version: str
    started_at: str
    environment: JSONValue = None
    managed: bool = False
    template_selection: TemplateSelection | None = field(
        default=None, metadata={"omit_none": True}
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "environment", freeze_json(self.environment))


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskReworkStarted(TaskAttemptStarted):
    kind: ClassVar[str] = "task_rework_started"
    source: TaskReworkSource


@dataclass(frozen=True, slots=True)
class TaskReconciled:
    kind: ClassVar[str] = "task_reconciled"
    worktree_digest: str | None
    process_stopped: bool
    detail: str
    log_path: str | None = None
    log_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class TaskExecutionPrepared:
    kind: ClassVar[str] = "task_execution_prepared"
    workspace: WorkspaceRecord
    initial_workspace_digest: str
    prompt: str
    output_schema: JSONValue
    policy: TaskExecutionPolicy
    dispatch_policy: TaskDispatchPolicy
    context: TaskExecutionContext

    def __post_init__(self) -> None:
        object.__setattr__(self, "output_schema", freeze_json(self.output_schema))


@dataclass(frozen=True, slots=True)
class TaskEnvironmentObserved:
    kind: ClassVar[str] = "task_environment_observed"
    environment: JSONValue

    def __post_init__(self) -> None:
        object.__setattr__(self, "environment", freeze_json(self.environment))


@dataclass(frozen=True, slots=True)
class TaskEvidenceRejected:
    kind: ClassVar[str] = "task_evidence_rejected"
    detail: str


@dataclass(frozen=True, slots=True)
class TaskCandidateFrozen:
    kind: ClassVar[str] = "task_candidate_frozen"
    delivery: WorkspaceDelivery
    execution_log_path: str
    execution_log_sha256: str


@dataclass(frozen=True, slots=True)
class TaskScopeBlocked:
    kind: ClassVar[str] = "task_scope_blocked"
    reason: str
    required_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TaskDiagnostic:
    """A boundary-classified diagnostic, explicitly NOT a runtime terminal.

    The caller must distinguish incomplete-cleanup diagnostics from actual
    terminal Error events, as the existing review runner already does.
    """

    kind: ClassVar[str] = "task_diagnostic"
    diagnostic: Error


type TaskEvent = (
    TaskAttemptStarted
    | TaskReworkStarted
    | TaskExecutionPrepared
    | TaskEnvironmentObserved
    | TaskEvidenceRejected
    | TaskCandidateFrozen
    | TaskReconciled
    | TaskScopeBlocked
    | TaskDiagnostic
    | CancelRequested
    | AdapterEvent
)


@dataclass(frozen=True, slots=True)
class TaskEnvelope:
    attempt: int
    event: TaskEvent
    occurred_at: str | None = None
