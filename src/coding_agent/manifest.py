"""Load and validate `integration.yaml`, the single source of every hook binding.

Misconfiguration fails at load, not at the first hook call: an unknown host, a duplicate
hook id, an absolute `python_src`, or a guard without an `assumption` raises ManifestError.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import re

HOSTS = ("claude_code", "codex")
# The interpreter the generated hook commands call. A bare command name only: it is written into a shell command.
PYTHON_NAME = re.compile(r"[A-Za-z0-9._-]+")
MODES = ("off", "shadow", "enforce")
# A hook with no `mode` in the manifest runs as `shadow` (FR-010): it records decisions and blocks nothing.
DEFAULT_MODE = "shadow"
INGEST = ("conversation", "episodes", "both")
EMBEDDERS = ("hash", "default")
VERIFY_WHEN = ("changed", "always")
VERIFY_SCOPES = ("root", "changed-repos")
# auto-decide (FR-001): how long a question to the user waits, and how long Fable may take to decide it.
AUTO_DECIDE_TIMEOUT_S = (10, 3600)
FABLE_TIMEOUT_S = (10, 600)
RATCHET_DIRECTIONS = ("max", "min")
GROUNDING = ("off", "shadow", "enforce")
NOTIFY_MODES = ("off", "on")
NOTIFY_TIMEOUT_S = (1, 120)
# Who does the coordinator's work: `orca` workers in their own worktrees, or in-process `subagent`s (`subagents.py`).
DISPATCH_MODES = ("orca", "subagent")
DEFAULT_DISPATCH = "subagent"
# update-check: hours between two reads of upstream, and seconds one `git ls-remote` may take at session start.
UPDATE_INTERVAL_H = (1, 720)
UPDATE_TIMEOUT_S = (1, 30)
# A branch name is put after `refs/heads/` in a git argument: no spaces, no leading dash, no `..`.
BRANCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
# skills: a skill's name is the directory it is installed as (`.claude/skills/<name>`): one safe path segment.
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# A pin is a full commit sha, never a branch or a tag, which can move.
FULL_SHA = re.compile(r"[0-9a-f]{40}")
# One segment of a path inside the skill's repository: no backslash, no drive colon, no leading dash (`.` and `..` are refused apart).
PATH_SEGMENT = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9._-]*")
# Where a skill is fetched from: https, ssh (scp-like or ssh://) or file:// (a local mirror, and the tests' source).
# A URL with user info (`https://user:token@...`) is refused, so no credential lands in the manifest or the install record.
SKILL_REPO = re.compile(r"(?:https://[A-Za-z0-9.-]+(?::[0-9]+)?/[^\s@]+|ssh://git@[A-Za-z0-9.-]+(?::[0-9]+)?/[^\s@]+"
                        r"|git@[A-Za-z0-9.-]+:[^\s@]+|file:///[^\s]+)")
SKILL_KEYS = ("name", "repo", "commit", "path", "host", "enabled", "licenses")


class ManifestError(ValueError):
    """The manifest is malformed; the message names the field to fix."""


@dataclass(frozen=True)
class Hook:
    id: str
    host: tuple[str, ...]
    event: str
    matcher: str | None
    mode: str | None
    assumption: str
    # Seconds the host lets this hook run; None leaves the host's default.
    timeout_s: int | None = None

    @property
    def env_name(self) -> str:
        return "CODING_AGENT_MODE_" + self.id.upper().replace("-", "_")


@dataclass(frozen=True)
class Memory:
    ingest: str
    embedder: str
    change_tools: tuple[str, ...]
    transient_markers: tuple[str, ...]
    max_episode_request_chars: int
    max_episode_outcome_chars: int
    max_episode_chars: int


@dataclass(frozen=True)
class Loop:
    remind_at: int
    stop_at: int
    max_tool_calls_per_turn: int
    max_denials_per_turn: int


@dataclass(frozen=True)
class AutoDecide:
    enabled: bool = False
    timeout_s: int = 60
    fable: bool = True
    fable_timeout_s: int = 90


@dataclass(frozen=True)
class Ratchet:
    """Keep-or-revert loop over verified attempts (Karpathy ratchet). An empty `metric` leaves it inactive in every mode."""
    mode: str = "off"
    assumption: str = ""
    metric: str = ""
    direction: str = "max"
    min_delta: float = 0.0
    no_improve_stop: int = 3
    max_trials_per_turn: int = 20
    metric_timeout_s: int = 600

    @property
    def active(self) -> bool:
        return self.mode != "off" and self.metric.strip() != ""


@dataclass(frozen=True)
class Evaluator:
    """One fresh `claude -p` child that judges a verified turn against a rubric, optionally grounding each met criterion."""
    mode: str = "off"
    assumption: str = ""
    rubric: tuple[str, ...] = ()
    model: str = "haiku"
    timeout_s: int = 180
    grounding: str = "off"


@dataclass(frozen=True)
class Notify:
    """The command the worker watcher runs to tell a person about a death, a stuck worker or its own failure (`notify.py`)."""
    mode: str = "off"
    command: tuple[str, ...] = ()
    timeout_s: int = 10


@dataclass(frozen=True)
class CoordinatorSettings:
    """`coordinator:` of the manifest. Read at run time, never baked into a generated hook command."""
    dispatch: str = DEFAULT_DISPATCH


@dataclass(frozen=True)
class UpdateCheck:
    """`update_check:` of the manifest: how the `update-check` hook reads upstream (`update_check.py`). The hook's mode switches it off."""
    interval_h: int = 24
    timeout_s: int = 5
    branch: str = "main"


@dataclass(frozen=True)
class Skill:
    """One entry of `skills:`: an Agent Skill the installer fetches at a pinned commit and copies into each host's skills directory (`skills.py`)."""
    name: str
    repo: str
    commit: str
    # The skill's directory inside `repo` (holds SKILL.md), a relative POSIX path.
    path: str
    host: tuple[str, ...] = HOSTS
    enabled: bool = True
    # Files of `repo` (relative paths, usually at its root) copied into the installed skill next to SKILL.md, so the
    # licence notice travels with the copy.
    licenses: tuple[str, ...] = ()


@dataclass(frozen=True)
class Manifest:
    path: Path
    verified: bool
    python: str
    python_src: str
    verify_commands: tuple[str, ...]
    verify_timeout_s: int
    max_continuations: int
    memory: Memory
    loop: Loop
    # `changed`: verify only a turn that changed files. `always`: every turn.
    verify_when: str = "changed"
    # `root`: run the commands in the repository root. `changed-repos`: in each git repository the turn changed.
    verify_scope: str = "root"
    hooks: tuple[Hook, ...] = field(default_factory=tuple)
    auto_decide: AutoDecide = field(default_factory=AutoDecide)
    ratchet: Ratchet = field(default_factory=Ratchet)
    evaluator: Evaluator = field(default_factory=Evaluator)
    notify: Notify = field(default_factory=Notify)
    coordinator: CoordinatorSettings = field(default_factory=CoordinatorSettings)
    update_check: UpdateCheck = field(default_factory=UpdateCheck)
    skills: tuple[Skill, ...] = field(default_factory=tuple)

    @property
    def root(self) -> Path:
        """The repository root: the directory that holds the manifest."""
        return self.path.parent

    def hook(self, hook_id: str) -> Hook | None:
        return next((h for h in self.hooks if h.id == hook_id), None)


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise ManifestError(f"{field_name} must be a non-blank string")
    return value


def _require_int(value: Any, field_name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ManifestError(f"{field_name} must be an integer >= {minimum}")
    return value


def _str_list(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise ManifestError(f"{field_name} must be a list of non-blank strings")
    return tuple(value)


def _require_range(value: Any, field_name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ManifestError(f"{field_name} must be an integer from {low} to {high}")
    return value


def auto_decide_from(raw: Any, where: str = "auto_decide") -> AutoDecide:
    """The auto-decide settings in `raw`; a missing block is the defaults, a wrong value raises ManifestError."""
    if raw is None:
        return AutoDecide()
    if not isinstance(raw, dict):
        raise ManifestError(f"{where} must be a mapping")
    enabled = raw.get("enabled", False)
    fable = raw.get("fable", True)
    for name, value in (("enabled", enabled), ("fable", fable)):
        if not isinstance(value, bool):
            raise ManifestError(f"{where}.{name} must be true or false")
    return AutoDecide(
        enabled=enabled,
        timeout_s=_require_range(raw.get("timeout_s", 60), f"{where}.timeout_s", *AUTO_DECIDE_TIMEOUT_S),
        fable=fable,
        fable_timeout_s=_require_range(raw.get("fable_timeout_s", 90), f"{where}.fable_timeout_s", *FABLE_TIMEOUT_S),
    )


def _block_mode(raw: dict[str, Any], where: str) -> tuple[str, str]:
    """The `mode` and `assumption` of a manifest block, validated like a hook's."""
    mode = raw.get("mode", DEFAULT_MODE)
    if mode is False:
        raise ManifestError(f"{where}.mode is false: quote 'off' in YAML, since an unquoted off parses as false")
    if mode not in MODES:
        raise ManifestError(f"{where}.mode must be one of {', '.join(MODES)}")
    assumption = raw.get("assumption", "")
    if mode != "off" and not (isinstance(assumption, str) and assumption.strip()):
        raise ManifestError(f"{where} runs in mode {mode!r} and needs a non-blank assumption")
    return mode, str(assumption)


def ratchet_from(raw: Any) -> Ratchet:
    """The ratchet settings; a missing block is `off`, a wrong value raises ManifestError."""
    if raw is None:
        return Ratchet()
    if not isinstance(raw, dict):
        raise ManifestError("ratchet must be a mapping")
    mode, assumption = _block_mode(raw, "ratchet")
    metric = raw.get("metric", "")
    if not isinstance(metric, str):
        raise ManifestError("ratchet.metric must be a shell command string; empty leaves the ratchet inactive")
    direction = raw.get("direction", "max")
    if direction not in RATCHET_DIRECTIONS:
        raise ManifestError(f"ratchet.direction must be one of {', '.join(RATCHET_DIRECTIONS)}")
    min_delta = raw.get("min_delta", 0.0)
    if isinstance(min_delta, bool) or not isinstance(min_delta, (int, float)) or min_delta < 0:
        raise ManifestError("ratchet.min_delta must be a number >= 0")
    return Ratchet(
        mode=mode,
        assumption=assumption,
        metric=metric,
        direction=direction,
        min_delta=float(min_delta),
        no_improve_stop=_require_int(raw.get("no_improve_stop", 3), "ratchet.no_improve_stop", 1),
        max_trials_per_turn=_require_int(raw.get("max_trials_per_turn", 20), "ratchet.max_trials_per_turn", 1),
        metric_timeout_s=_require_int(raw.get("metric_timeout_s", 600), "ratchet.metric_timeout_s", 1),
    )


def evaluator_from(raw: Any) -> Evaluator:
    """The evaluator settings; a missing block is `off`, a wrong value raises ManifestError."""
    if raw is None:
        return Evaluator()
    if not isinstance(raw, dict):
        raise ManifestError("evaluator must be a mapping")
    mode, assumption = _block_mode(raw, "evaluator")
    model = raw.get("model", "haiku")
    if not isinstance(model, str) or not PYTHON_NAME.fullmatch(model):
        raise ManifestError("evaluator.model must be a model name such as haiku or sonnet: letters, digits, dots, dashes, underscores")
    grounding = raw.get("grounding", "off")
    if grounding is False:
        raise ManifestError("evaluator.grounding is false: quote 'off' in YAML")
    if grounding not in GROUNDING:
        raise ManifestError(f"evaluator.grounding must be one of {', '.join(GROUNDING)}")
    if grounding == "enforce" and mode != "enforce":
        raise ManifestError("evaluator.grounding enforce needs evaluator.mode enforce")
    return Evaluator(
        mode=mode,
        assumption=assumption,
        rubric=_str_list(raw.get("rubric", []), "evaluator.rubric"),
        model=model,
        timeout_s=_require_int(raw.get("timeout_s", 180), "evaluator.timeout_s", 1),
        grounding=grounding,
    )


def notify_from(raw: Any) -> Notify:
    """The notify settings; a missing block is `off`, a wrong value raises ManifestError."""
    if raw is None:
        return Notify()
    if not isinstance(raw, dict):
        raise ManifestError("notify must be a mapping")
    mode = raw.get("mode", "off")
    if isinstance(mode, bool):
        raise ManifestError("notify.mode is a YAML boolean: quote 'off' or 'on', since unquoted they parse as false and true")
    if mode not in NOTIFY_MODES:
        raise ManifestError(f"notify.mode must be one of {', '.join(NOTIFY_MODES)}")
    command = _str_list(raw.get("command", []), "notify.command")
    if mode == "on" and not command:
        raise ManifestError("notify.mode is 'on' and needs a command: an argv list, run without a shell")
    return Notify(mode=mode, command=command,
                  timeout_s=_require_range(raw.get("timeout_s", 10), "notify.timeout_s", *NOTIFY_TIMEOUT_S))


def coordinator_from(raw: Any) -> CoordinatorSettings:
    """The coordinator settings; a missing block or key is `DEFAULT_DISPATCH`, a wrong value or an unknown key raises ManifestError."""
    if raw is None:
        return CoordinatorSettings()
    if not isinstance(raw, dict):
        raise ManifestError("coordinator must be a mapping")
    unknown = sorted(str(key) for key in raw if key != "dispatch")
    if unknown:
        raise ManifestError(f"coordinator has unknown keys: {', '.join(unknown)}")
    dispatch = raw.get("dispatch", DEFAULT_DISPATCH)
    if dispatch not in DISPATCH_MODES:
        raise ManifestError(f"coordinator.dispatch must be one of {', '.join(DISPATCH_MODES)}")
    return CoordinatorSettings(dispatch=dispatch)


def update_check_from(raw: Any) -> UpdateCheck:
    """The update-check settings; a missing block or key is the default, a wrong value or an unknown key raises ManifestError."""
    if raw is None:
        return UpdateCheck()
    if not isinstance(raw, dict):
        raise ManifestError("update_check must be a mapping")
    unknown = sorted(str(key) for key in raw if key not in ("interval_h", "timeout_s", "branch"))
    if unknown:
        raise ManifestError(f"update_check has unknown keys: {', '.join(unknown)} (switch the check off with the update-check hook's mode)")
    branch = raw.get("branch", "main")
    if not isinstance(branch, str) or not BRANCH_NAME.fullmatch(branch) or ".." in branch:
        raise ManifestError("update_check.branch must be a branch name such as main")
    return UpdateCheck(
        interval_h=_require_range(raw.get("interval_h", 24), "update_check.interval_h", *UPDATE_INTERVAL_H),
        timeout_s=_require_range(raw.get("timeout_s", 5), "update_check.timeout_s", *UPDATE_TIMEOUT_S),
        branch=branch,
    )


def safe_relative_path(value: Any, where: str) -> str:
    """`value` as a relative POSIX path of safe segments: no absolute path, no `..` or `.`, no backslash, no `.git`."""
    if not isinstance(value, str) or not value:
        raise ManifestError(f"{where} must be a relative path such as skills/my-skill")
    parts = value.split("/")
    if any(not PATH_SEGMENT.fullmatch(part) or part in (".", "..") or part.lower() == ".git" for part in parts):
        raise ManifestError(f"{where} must be a relative path inside the repository: segments of letters, digits, dots, "
                            "dashes and underscores, no `..`, no leading `/`, no backslash")
    return value


def _skill(item: Any, seen: set[str]) -> Skill:
    if not isinstance(item, dict):
        raise ManifestError("each skills entry must be a mapping")
    name = item.get("name")
    if not isinstance(name, str) or not SKILL_NAME.fullmatch(name):
        raise ManifestError("skills[].name must be a directory name: letters, digits, dots, dashes, underscores, at most 64, not starting with a dot")
    if name in seen:
        raise ManifestError(f"duplicate skill name {name!r}")
    seen.add(name)
    where = f"skills[{name}]"
    unknown = sorted(str(key) for key in item if key not in SKILL_KEYS)
    if unknown:
        raise ManifestError(f"{where} has unknown keys: {', '.join(unknown)}")
    repo = item.get("repo")
    if not isinstance(repo, str) or not SKILL_REPO.fullmatch(repo):
        raise ManifestError(f"{where}.repo must be a git URL: https://host/owner/repo, git@host:owner/repo, ssh://git@host/..., "
                            "or file:///path; no user name or token in it")
    commit = item.get("commit")
    if not isinstance(commit, str) or not FULL_SHA.fullmatch(commit):
        raise ManifestError(f"{where}.commit must be a full 40-character lowercase commit sha: a branch or a tag can move")
    path = safe_relative_path(item.get("path"), f"{where}.path")
    host = _str_list(item.get("host", list(HOSTS)), f"{where}.host")
    if not host or any(h not in HOSTS for h in host):
        raise ManifestError(f"{where}.host must name only {', '.join(HOSTS)}")
    enabled = item.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ManifestError(f"{where}.enabled must be true or false")
    licenses = item.get("licenses", [])
    if not isinstance(licenses, list):
        raise ManifestError(f"{where}.licenses must be a list of paths in the repository, such as [LICENSE]")
    licenses = tuple(safe_relative_path(entry, f"{where}.licenses[]") for entry in licenses)
    names = [entry.rsplit("/", 1)[-1] for entry in licenses]
    if len(set(names)) != len(names):
        raise ManifestError(f"{where}.licenses names two files with the same file name; each is copied as its file name")
    return Skill(name=name, repo=repo, commit=commit, path=path, host=tuple(dict.fromkeys(host)), enabled=enabled, licenses=licenses)


def skills_from(raw: Any) -> tuple[Skill, ...]:
    """The `skills:` list; a missing block is no skills, a wrong entry raises ManifestError."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ManifestError("skills must be a list")
    seen: set[str] = set()
    return tuple(_skill(item, seen) for item in raw)


def _hook(item: Any, seen: set[str]) -> Hook:
    if not isinstance(item, dict):
        raise ManifestError("each hooks entry must be a mapping")
    hook_id = _require_str(item.get("id"), "hooks[].id")
    if hook_id in seen:
        raise ManifestError(f"duplicate hook id {hook_id!r}")
    seen.add(hook_id)
    host = _str_list(item.get("host"), f"hooks[{hook_id}].host")
    if not host or any(h not in HOSTS for h in host):
        raise ManifestError(f"hooks[{hook_id}].host must name only {', '.join(HOSTS)}")
    event = _require_str(item.get("event"), f"hooks[{hook_id}].event")
    matcher = item.get("matcher")
    if matcher is not None:
        matcher = _require_str(matcher, f"hooks[{hook_id}].matcher")
    mode = item.get("mode", DEFAULT_MODE)
    if mode is False:
        raise ManifestError(f"hooks[{hook_id}].mode is false: quote 'off' in YAML, since an unquoted off parses as false")
    if mode not in MODES:
        raise ManifestError(f"hooks[{hook_id}].mode must be one of {', '.join(MODES)}")
    assumption = item.get("assumption", "")
    if mode != "off" and not (isinstance(assumption, str) and assumption.strip()):
        raise ManifestError(f"hooks[{hook_id}] runs in mode {mode!r} and needs a non-blank assumption")
    timeout_s = item.get("timeout_s")
    if timeout_s is not None:
        timeout_s = _require_int(timeout_s, f"hooks[{hook_id}].timeout_s", 1)
    return Hook(id=hook_id, host=host, event=event, matcher=matcher, mode=mode, assumption=str(assumption), timeout_s=timeout_s)


def resolve_python_src(root: Path, python_src: str) -> str:
    """`python_src`, or its other dot layout (`harness/x` <-> `.harness/x`) when only that folder exists under `root`."""
    # Installer overstack don harness/ vao .harness/ (va nguoc lai) ma khong sua integration.yaml,
    # nen python_src tro vao thu muc da mat: lenh delegate va lenh hook sinh ra deu ModuleNotFoundError.
    # Chi doi khi ban goc khong ton tai ma ban doi-dau-cham ton tai; con lai giu nguyen gia tri goc.
    parts = Path(python_src).parts
    if not parts or (root / python_src).is_dir():
        return python_src
    first = parts[0]
    other = Path(first[1:] if first.startswith(".") else "." + first, *parts[1:]).as_posix()
    return other if (root / other).is_dir() else python_src


def load(path: Path) -> Manifest:
    """Parse and validate one manifest file. PyYAML is imported here so a hook can import this module without it."""
    import yaml

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ManifestError(f"cannot read {path}: {error}") from error
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        raise ManifestError("schema must be 1")
    verified = raw.get("verified")
    if not isinstance(verified, bool):
        raise ManifestError("verified must be true or false; false marks the values as unconfirmed defaults")

    python = raw.get("python", "python3")
    if not isinstance(python, str) or not PYTHON_NAME.fullmatch(python):
        raise ManifestError("python must be an interpreter command such as python3, python, or py: letters, digits, dots, dashes, underscores")
    python_src = _require_str(raw.get("python_src"), "python_src")
    if python_src.startswith("/") or ".." in Path(python_src).parts:
        raise ManifestError("python_src must be a relative path inside the repository")
    python_src = resolve_python_src(path.parent, python_src)

    verify = raw.get("verify") or {}
    verify_commands = _str_list(verify.get("commands", []), "verify.commands")
    verify_timeout = _require_int(verify.get("timeout_s", 300), "verify.timeout_s", 1)
    max_continuations = _require_int(verify.get("max_continuations", 3), "verify.max_continuations", 0)
    verify_when = verify.get("when", "changed")
    if verify_when not in VERIFY_WHEN:
        raise ManifestError(f"verify.when must be one of {', '.join(VERIFY_WHEN)}")
    verify_scope = verify.get("scope", "root")
    if verify_scope not in VERIFY_SCOPES:
        raise ManifestError(f"verify.scope must be one of {', '.join(VERIFY_SCOPES)}")

    mem = raw.get("memory") or {}
    ingest = mem.get("ingest", "both")
    if ingest not in INGEST:
        raise ManifestError(f"memory.ingest must be one of {', '.join(INGEST)}")
    embedder = mem.get("embedder", "hash")
    if embedder not in EMBEDDERS:
        raise ManifestError(f"memory.embedder must be one of {', '.join(EMBEDDERS)}")
    change_tools = _str_list(mem.get("change_tools", ["Write", "Edit", "MultiEdit"]), "memory.change_tools")
    if not change_tools:
        raise ManifestError("memory.change_tools must name at least one tool")
    markers = _str_list(mem.get("transient_markers", []), "memory.transient_markers")
    memory = Memory(
        ingest=ingest,
        embedder=embedder,
        change_tools=change_tools,
        transient_markers=markers,
        max_episode_request_chars=_require_int(mem.get("max_episode_request_chars", 1000), "memory.max_episode_request_chars", 1),
        max_episode_outcome_chars=_require_int(mem.get("max_episode_outcome_chars", 2000), "memory.max_episode_outcome_chars", 1),
        max_episode_chars=_require_int(mem.get("max_episode_chars", 6000), "memory.max_episode_chars", 1),
    )

    from coding_agent.memory.episodes import fixed_chars

    if memory.max_episode_chars < fixed_chars():
        raise ManifestError(f"memory.max_episode_chars must be at least {fixed_chars()} so an episode keeps its identifiers and verdict")

    loop_raw = raw.get("loop") or {}
    loop = Loop(
        remind_at=_require_int(loop_raw.get("remind_at", 3), "loop.remind_at", 0),
        stop_at=_require_int(loop_raw.get("stop_at", 6), "loop.stop_at", 0),
        max_tool_calls_per_turn=_require_int(loop_raw.get("max_tool_calls_per_turn", 400), "loop.max_tool_calls_per_turn", 0),
        max_denials_per_turn=_require_int(loop_raw.get("max_denials_per_turn", 5), "loop.max_denials_per_turn", 0),
    )
    if loop.remind_at and loop.stop_at and loop.remind_at >= loop.stop_at:
        raise ManifestError("loop.remind_at must be less than loop.stop_at")

    seen: set[str] = set()
    hooks_raw = raw.get("hooks") or []
    if not isinstance(hooks_raw, list):
        raise ManifestError("hooks must be a list")
    hooks = tuple(_hook(item, seen) for item in hooks_raw)

    return Manifest(
        path=path,
        verified=verified,
        python=python,
        python_src=python_src,
        verify_commands=verify_commands,
        verify_timeout_s=verify_timeout,
        max_continuations=max_continuations,
        memory=memory,
        loop=loop,
        verify_when=verify_when,
        verify_scope=verify_scope,
        hooks=hooks,
        auto_decide=auto_decide_from(raw.get("auto_decide")),
        ratchet=ratchet_from(raw.get("ratchet")),
        evaluator=evaluator_from(raw.get("evaluator")),
        notify=notify_from(raw.get("notify")),
        coordinator=coordinator_from(raw.get("coordinator")),
        update_check=update_check_from(raw.get("update_check")),
        skills=skills_from(raw.get("skills")),
    )
