"""Immutable task and project-rule inputs; validation belongs to the CLI boundary."""

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any


@dataclass(frozen=True, slots=True)
class InterfaceContract:
    name: str
    definition: str


@dataclass(frozen=True, slots=True)
class OpenQuestion:
    question: str
    blocks_dispatch: bool
    resolution: str | None = None


@dataclass(frozen=True, slots=True)
class ProposedTest:
    name: str
    executable: str
    args: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class TaskCard:
    schema_version: int
    id: str
    goal: str
    baseline_commit: str
    write_scope: tuple[str, ...]
    depends_on: tuple[str, ...]
    interface_contracts: tuple[InterfaceContract, ...]
    deliverables: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    test_refs: tuple[str, ...]
    open_questions: tuple[OpenQuestion, ...]
    proposed_tests: tuple[ProposedTest, ...] = ()
    write_scope_root: str | None = field(default=None, metadata={"omit_none": True})

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-native independent containers, including explicit empty arrays."""
        result: dict[str, Any] = json.loads(json.dumps(asdict(self)))
        if self.write_scope_root is None:
            del result["write_scope_root"]
        for question in result["open_questions"]:
            if question["resolution"] is None:
                del question["resolution"]
        return result

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "TaskCard":
        """Decode trusted stored or boundary-validated data."""
        return cls(
            schema_version=value["schema_version"],
            id=value["id"],
            goal=value["goal"],
            baseline_commit=value["baseline_commit"],
            write_scope=tuple(value["write_scope"]),
            write_scope_root=value.get("write_scope_root"),
            depends_on=tuple(value["depends_on"]),
            interface_contracts=tuple(
                InterfaceContract(**item) for item in value["interface_contracts"]
            ),
            deliverables=tuple(value["deliverables"]),
            acceptance_criteria=tuple(value["acceptance_criteria"]),
            test_refs=tuple(value["test_refs"]),
            open_questions=tuple(
                OpenQuestion(**item) for item in value["open_questions"]
            ),
            proposed_tests=tuple(
                ProposedTest(
                    item["name"],
                    item["executable"],
                    tuple(item["args"]),
                    item["reason"],
                )
                for item in value.get("proposed_tests", [])
            ),
        )

    @property
    def task_hash(self) -> str:
        encoded = json.dumps(
            self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


CONTINUED_AMEND_VERSION = "planning-draft-continued-amend-v1"


def apply_reviewed_amendment(requirements: str, entries: Any) -> TaskCard:
    """Derive the only permitted amended card from frozen review and native proposal."""
    record = json.loads(requirements.partition("\n")[2])["leaf_revision"]
    original = TaskCard.from_dict(record["rejected_card"])
    if (
        not isinstance(entries, list)
        or len(entries) != 1
        or not isinstance(entries[0], dict)
    ):
        raise ValueError("an archived member requires exactly one bounded amendment")
    proposal = entries[0]
    if (
        set(proposal) != {"card_id", "clarification", "acceptance_check"}
        or proposal["card_id"] != original.id
    ):
        raise ValueError(
            "amendment must address the reviewed card and only its clarification"
        )
    for key, limit in (("clarification", 5000), ("acceptance_check", 1800)):
        if (
            not isinstance(proposal[key], str)
            or not 0 < len(proposal[key].strip()) <= limit
        ):
            raise ValueError("empty or oversized archived member amendment")
    amended = replace(
        original,
        interface_contracts=(
            *original.interface_contracts,
            InterfaceContract(REPAIR_AMENDMENT, proposal["clarification"].strip()),
        ),
        acceptance_criteria=(
            *original.acceptance_criteria,
            proposal["acceptance_check"].strip(),
        ),
    )
    if not reviewed_amendment(original, amended):
        raise ValueError("amendment must add an independent, testable acceptance check")
    return amended


REPAIR_AMENDMENT = "Independent-review repair clarification"


def reviewed_amendment(original: TaskCard, amended: TaskCard) -> bool:
    """Permit one source-bound additive interface clarification and acceptance check."""
    contracts = amended.interface_contracts
    criteria = amended.acceptance_criteria
    return (
        len(contracts) == len(original.interface_contracts) + 1
        and contracts[:-1] == original.interface_contracts
        and contracts[-1].name == REPAIR_AMENDMENT
        and bool(contracts[-1].definition.strip())
        and len(criteria) == len(original.acceptance_criteria) + 1
        and criteria[:-1] == original.acceptance_criteria
        and criteria[-1] not in original.acceptance_criteria
        and bool(criteria[-1].strip())
        and replace(
            amended,
            interface_contracts=original.interface_contracts,
            acceptance_criteria=original.acceptance_criteria,
        )
        == original
    )


@dataclass(frozen=True, slots=True)
class NamedCommand:
    name: str
    executable: str
    args: tuple[str, ...]

    @property
    def argv(self) -> tuple[str, ...]:
        return (self.executable, *self.args)


@dataclass(frozen=True, slots=True)
class ImplementationConfig:
    provider: str
    default_model: str
    default_effort: str
    allowed_models: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImplementationRule:
    paths: tuple[str, ...]
    config: ImplementationConfig


@dataclass(frozen=True, slots=True)
class TaskTypeRestriction:
    name: str
    provider: str
    allowed_models: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProjectRules:
    version: int
    commands: tuple[NamedCommand, ...]
    protected_paths: tuple[str, ...]
    implementation: tuple[ImplementationRule, ...]
    default_implementation: ImplementationConfig | None
    task_types: tuple[TaskTypeRestriction, ...] = ()


@dataclass(frozen=True, slots=True)
class FrozenProjectRules:
    repository: str
    baseline_commit: str
    blob_oid: str
    raw_text: str
    rules: ProjectRules

    @property
    def rules_hash(self) -> str:
        """Hash the exact baseline UTF-8 bytes, including comments and whitespace."""
        return hashlib.sha256(self.raw_text.encode("utf-8")).hexdigest()
