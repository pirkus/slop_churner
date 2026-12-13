from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .workflow import DEFAULT_THINKING, normalize_thinking

ISOLATION_MODES: tuple[str, ...] = ("none", "firecracker")


@dataclass
class Config:
    repo: Path
    base_branch: str | None = None  # None = auto-detect current branch
    run_branch: str | None = None   # staging branch; tasks merge here (default "slop-churner/run")
    agent_cmd: str = os.environ.get("SLOP_CHURNER_AGENT", "pi")
    model: str | None = None
    thinking: str = DEFAULT_THINKING  # how hard the agent thinks; see workflow.THINKING_LEVELS
    provider_url: str | None = None
    provider_api_key: str | None = field(default=None, repr=False)
    max_iterations: int = 3          # implement/test/PR attempts per task
    max_tasks: int = 8               # cap on planned tasks
    budget: int | None = None        # global cap on agent calls (None = unlimited)
    test_cmd: str | None = None      # override; default comes from tasks.json / autodetect
    pr_check_cmd: str | None = None  # optional hook run before merge (e.g. CI checks)
    pr_enabled: bool = True         # open a PR/MR on the forge after acceptance
    self_review: bool = True         # enable the per-task self-review agent stage
    agent_timeout: int = 1800        # seconds per agent call
    test_timeout: int = 900          # seconds per test run
    auto_stash: bool = True           # auto-stash dirty tree instead of hard-failing
    isolation: str = "none"           # "none" | "firecracker" — how agent/test commands are sandboxed

    def __post_init__(self) -> None:
        self.repo = Path(self.repo).resolve()
        if not (self.repo / ".git").exists():
            from .errors import SlopChurnerError
            raise SlopChurnerError(f"{self.repo} is not a git repository")
        self.thinking = normalize_thinking(self.thinking)
        self.isolation = (self.isolation or "").strip().lower() or "none"
        if self.isolation not in ISOLATION_MODES:
            from .errors import SlopChurnerError
            raise SlopChurnerError(
                f"isolation must be one of: {', '.join(ISOLATION_MODES)} (got {self.isolation})"
            )
        if not self.base_branch:
            import subprocess
            r = subprocess.run(
                ["git", "-C", str(self.repo), "symbolic-ref", "--short", "HEAD"],
                capture_output=True, text=True,
            )
            self.base_branch = r.stdout.strip() or "main"

    @property
    def slop_churner_dir(self) -> Path:
        return self.repo / ".slop-churner"

    @property
    def log_dir(self) -> Path:
        return self.slop_churner_dir / "logs"

    @property
    def worktrees_dir(self) -> Path:
        return self.repo.parent / f"{self.repo.name}-slop-churner"

    @property
    def state_path(self) -> Path:
        return self.slop_churner_dir / "state.json"

    @property
    def tasks_path(self) -> Path:
        return self.slop_churner_dir / "tasks.json"

    @property
    def prompt_path(self) -> Path:
        return self.slop_churner_dir / "PROMPT.md"
