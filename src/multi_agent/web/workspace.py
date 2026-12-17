"""Project the chosen Git workspace and the exact workbench model contract."""

import argparse
import os
import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from multi_agent.cli.project_stage import add_stage_parser
from multi_agent.cli.snapshot import _git, _resolve_commit
from multi_agent.cli.task_inputs import (
    RULES_PATH,
    MissingProjectRules,
    freeze_project_rules,
)
from multi_agent.core.dispatch import resolve_dispatch
from multi_agent.core.model_policy import EFFORT, MODEL, PROVIDER, legacy_profile
from multi_agent.core.planning import task_defaults
from multi_agent.core.project_roles import stage_roles
from multi_agent.core.tasks import FrozenProjectRules, ImplementationConfig, TaskCard
from multi_agent.store.database import ArchivedDatabase

_MODELS = (("Astra", PROVIDER, MODEL, (EFFORT,)),)
_ROLES = (
    ("advisor", "需求顾问"),
    ("planner", "项目规划"),
    ("stage_lead", "阶段负责人"),
    ("stage_splitter", "阶段拆卡"),
    ("top_level_splitter", "阶段拆卡"),
    ("leaf_executor", "子卡实施"),
    ("middle_executor", "子卡实施"),
    ("implementation", "实施"),
    ("review", "独立审核"),
)

_MODEL_PATTERNS = {
    "codex": re.compile(
        r"gpt-(?P<version>[0-9]+(?:\.[0-9]+)*)-(?P<family>astra|sol|terra)"
    ),
    "claude": re.compile(
        r"claude-(?P<family>fable|opus|sonnet)-(?P<version>[0-9]+(?:-[0-9]+)*)"
    ),
}


def private_directory(path: Path, *, parents: bool = False) -> None:
    """Create a private directory or require that the existing path is private."""
    path.mkdir(mode=0o700, parents=parents, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError(
            "workspace data paths must be private directories owned by the current user"
        )


@dataclass(frozen=True, slots=True)
class Workspace:
    repository: Path
    data_dir: Path
    archive: ArchivedDatabase | None = None
    git_common_dir: Path | None = None

    @classmethod
    def open(
        cls, repository: Path, data_dir: Path, *, read_only_database: Path | None = None
    ) -> "Workspace":
        repo = repository.expanduser().resolve(strict=True)
        git_dir = Path(
            _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            .decode("utf-8")
            .removesuffix("\n")
        ).resolve(strict=True)
        if _git(repo, "rev-parse", "--is-bare-repository").strip() == b"false":
            repo = Path(
                _git(repo, "rev-parse", "--show-toplevel")
                .decode("utf-8")
                .removesuffix("\n")
            ).resolve(strict=True)
        directory = data_dir.expanduser().resolve()
        worktrees = [
            Path(entry[9:].decode("utf-8")).resolve()
            for entry in _git(repo, "worktree", "list", "--porcelain", "-z").split(
                b"\0"
            )
            if entry.startswith(b"worktree ")
        ]
        if any(directory.is_relative_to(path) for path in (repo, git_dir, *worktrees)):
            raise ValueError(
                "data directory must be outside the repository and all worktrees"
            )
        archive = (
            ArchivedDatabase.open(read_only_database)
            if read_only_database is not None
            else None
        )
        if archive is not None and (
            directory.is_relative_to(archive.path.parent)
            or archive.path.is_relative_to(directory)
        ):
            raise ValueError("archive viewing requires a separate data directory")
        private_directory(directory, parents=True)
        return cls(repo, directory, archive, git_dir)

    @property
    def database(self) -> Path:
        return (
            self.archive.path
            if self.archive is not None
            else self.data_dir / "reviews.sqlite3"
        )

    def branch_head(self) -> tuple[str | None, str | None]:
        branch = (
            _git(self.repository, "branch", "--show-current")
            .decode("utf-8")
            .removesuffix("\n")
        )
        try:
            head = _resolve_commit(self.repository, "HEAD")
        except ValueError:
            if not branch:
                raise
            branch_ref = f"refs/heads/{branch}"
            refs = _git(
                self.repository, "for-each-ref", "--format=%(refname)", branch_ref
            )
            if branch_ref.encode("utf-8") in refs.splitlines():
                raise
            head = None
        return branch or None, head

    def view(
        self, environments: dict[str, Any], checks: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        branch, head = self.branch_head()
        if legacy_profile():
            from .legacy_presets import MODELS as models
            from .legacy_presets import role_options
        else:
            models, role_options = _MODELS, _role_options
        # Keep the raw observations available for history, but suppress stale
        # options, including presets synthesized by the legacy profile.
        roles = role_options(environments)
        unavailable = {
            provider
            for provider, check in (checks or {}).items()
            if check is not None
            and (
                check.get("state") not in (None, "finished")
                or check.get("error") is not None
                or check.get("logged_in") is False
            )
        }
        for role in roles:
            role["candidates"] = [
                option
                for option in role["candidates"]
                if option["provider"] not in unavailable
            ]
        return {
            "repository": str(self.repository),
            "target_branch": branch,
            "head": head,
            "branches": _branches(self.repository),
            "defaults": _stage_defaults(),
            "read_only": self.archive is not None,
            "presets": {
                "source": "workbench_model_presets",
                "models": [
                    {
                        "family": family,
                        "provider": provider,
                        "model": model,
                        "efforts": efforts,
                    }
                    for family, provider, model, efforts in models
                ],
                "roles": roles,
                "rules": _rules(self.repository, head),
            },
            "environments": environments,
        }


def _branches(repository: Path) -> list[dict[str, str]]:
    prefix = "refs/heads/"
    refs = _git(
        repository,
        "for-each-ref",
        "--sort=refname",
        "--format=%(refname)%00%(objectname)",
        prefix,
    )
    return [
        {
            "name": name.decode("utf-8").removeprefix(prefix),
            "head": head.decode("ascii"),
        }
        for name, head in (line.split(b"\0") for line in refs.splitlines())
    ]


def _stage_defaults() -> dict[str, Any]:
    parser = argparse.ArgumentParser()
    add_stage_parser(parser.add_subparsers(required=True))
    args = parser.parse_args(["stage", "start", "plan", "stage"])
    direct, reviewer = stage_roles(args.mode)
    draft, review = task_defaults()
    delegation = {}
    for topology in ("three-tier", "two-tier") if legacy_profile() else ("two-tier",):
        splitter, card_review = stage_roles("delegate", topology=topology)
        delegation[topology] = {
            "splitter": asdict(splitter),
            "card_review": asdict(card_review),
        }
    return {
        "source": "cli_default",
        "stage_mode": args.mode,
        "task_plan": {
            "draft": asdict(draft),
            "plan_review": asdict(review),
        },
        "sol": {"model": direct.model, "effort": direct.effort},
        "card_review": asdict(reviewer),
        "delegation": delegation,
    }


def flagship_available(observed: dict[str, Any]) -> bool:
    """Offer the exact model and effort only if the logged-in catalog lists both."""
    return (
        observed.get("logged_in") is True
        and MODEL in (observed.get("models") or ())
        and EFFORT in ((observed.get("model_efforts") or {}).get(MODEL) or ())
    )


def _role_options(environments: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = []
    if flagship_available(environments.get(PROVIDER) or {}):
        candidates.append(
            {
                "family": "Astra",
                "provider": PROVIDER,
                "model": MODEL,
                "efforts": [EFFORT],
                "source": "runtime_catalog",
                "effort_source": "runtime_catalog",
            }
        )
    return [
        {"id": role, "label": label, "families": ["Astra"], "candidates": candidates}
        for role, label in _ROLES
    ]


def _provider(provider: str) -> str:
    # Rules use the implementation provider spelling, whereas the catalog and
    # HTTP environment action use RuntimeAdapter's provider names.
    return {"codex": "codex", "claude-code": "claude"}[provider]


def _config(config: ImplementationConfig) -> dict[str, Any]:
    return {
        "provider": _provider(config.provider),
        "implementation_provider": config.provider,
        "allowed_models": config.allowed_models,
        "default_model": config.default_model,
        "default_effort": config.default_effort,
    }


def _scope(paths: tuple[str, ...], frozen: FrozenProjectRules) -> dict[str, Any]:
    # Run the actual dispatch-policy intersection for this preview. This
    # transient card is never persisted or submitted for implementation.
    card = TaskCard(
        1,
        "T-0000",
        "Preview implementation scope",
        frozen.baseline_commit,
        paths,
        (),
        (),
        (),
        (),
        (),
        (),
    )
    try:
        decision = resolve_dispatch(card, frozen)
    except ValueError as error:
        return {
            "paths": paths,
            "provider": None,
            "allowed_models": [],
            "matched_paths": None,
            "error": str(error),
        }
    return {
        "paths": paths,
        "provider": _provider(decision.choice.provider),
        "allowed_models": decision.allowed_models,
        "matched_paths": tuple(
            path
            for index in decision.matched_rule_indices
            for path in frozen.rules.implementation[index].paths
        ),
        "error": None,
    }


def _rules(repository: Path, head: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "unavailable",
        "source": RULES_PATH,
        "baseline_commit": head,
        "rules_hash": None,
        "protected_paths": [],
        "implementation": [],
        "default_implementation": None,
        "task_types": [],
        "applies_to": [
            "implementation",
            *(["fallback"] if legacy_profile() else []),
            "leaf_executor",
            "middle_executor",
        ],
        "error": None,
    }
    if head is None:
        return result
    # Missing configuration is normal on repositories that haven't registered
    # commands yet. A present but invalid Git blob has a visible error instead.
    try:
        frozen = freeze_project_rules(repository, head)
    except MissingProjectRules:
        return result
    except (TypeError, ValueError):
        return {
            **result,
            "status": "error",
            "error": "The committed implementation rules could not be validated.",
        }
    return {
        **result,
        "status": "available",
        "rules_hash": frozen.rules_hash,
        "protected_paths": frozen.rules.protected_paths,
        "implementation": [
            {
                "paths": rule.paths,
                **_config(rule.config),
                "effective": _scope(rule.paths, frozen),
            }
            for rule in frozen.rules.implementation
        ],
        "default_implementation": (
            _config(frozen.rules.default_implementation)
            if frozen.rules.default_implementation is not None
            else None
        ),
        "task_types": [
            {
                "name": item.name,
                "provider": _provider(item.provider),
                "implementation_provider": item.provider,
                "allowed_models": item.allowed_models,
            }
            for item in frozen.rules.task_types
        ],
    }
