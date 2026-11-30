"""Install the Agent Skills that `integration.yaml` pins (`skills:`) into the project, for each host the install uses.

Where each host reads a project's skills:

- Claude Code: `<project>/.claude/skills/<name>/SKILL.md`.
- Codex: `<project>/.agents/skills/<name>/SKILL.md`. Codex scans `.agents/skills` in every directory from the working
  directory up to the repository root (OpenAI, "Build skills", learn.chatgpt.com/docs/build-skills, reached from
  developers.openai.com/codex/skills); the project root is one of them.

A skill is fetched, never vendored: `git fetch --depth 1` of exactly the pinned commit into a bare repository in a
temporary directory, outside the project. The fetched `FETCH_HEAD` must be that commit, or nothing is installed. Files
are read from the commit's tree object (`git ls-tree`, `git cat-file`), so nothing is checked out and no attribute,
filter or hook of the downloaded repository applies; nothing from it is ever run. Only the skill's directory is copied,
plus the licence files the entry names (copied next to `SKILL.md`, so the notice travels with the copy). A symbolic link
in the skill is copied as the file it points to when that file is inside the skill directory; a link that leaves the
skill directory, points at a directory or at nothing, and a submodule, refuse the whole skill.

Ownership follows `install.py`: a copy is the harness's only while `.coding-agent/installed.json` records it (`skills`:
one entry per copy) and its marker digest still matches its files. A directory that is not recorded (the user's own
`.claude/skills/<name>`) is never replaced or removed, nor is a recorded copy edited since install. An intact copy is
replaced without a backup: it is byte for byte the recorded public commit and can be fetched again.

Install is idempotent: a copy already at the pin is left alone and nothing is fetched. A changed pin replaces the copy;
a skill that is disabled, gone from the manifest, or whose host the install no longer uses, has its copy removed. A
fetch that fails (offline, no git, wrong pin) never fails the harness install: it is one warning line with the command
to retry, and any copy already there stays. `CODING_AGENT_SKILLS=off` (or 0, false, no), like `--no-skills`, skips
the step and leaves every copy as it is.
"""

from __future__ import annotations

import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from coding_agent import install as safe_install
from coding_agent.manifest import FULL_SHA, SKILL_NAME, ManifestError, Skill, safe_relative_path

# Project-relative directory each host reads project skills from.
HOST_DIRS = {"claude_code": ".claude/skills", "codex": ".agents/skills"}
OFF_ENV = "CODING_AGENT_SKILLS"
OFF_VALUES = ("off", "0", "false", "no")
FETCH_TIMEOUT_S = 300
GIT_TIMEOUT_S = 60
SHORT = 7
REGULAR_MODES = {"100644": 0o644, "100755": 0o755}
LINK_MODE = "120000"

# (repo, commit, bare git dir, timeout seconds) -> None; fills the git dir with the commit, raises FetchError.
Fetch = Callable[[str, str, Path, float], None]


class FetchError(RuntimeError):
    """The skill could not be downloaded: no git, no network, no access, or the commit is not on the server."""


class Refused(RuntimeError):
    """The download is not what the pin names, or the skill holds something that is not copied (escaping link, submodule)."""


def switched_off(env: Mapping[str, str] | None = None) -> bool:
    """True when `CODING_AGENT_SKILLS` is off, 0, false or no (any case)."""
    return (os.environ if env is None else env).get(OFF_ENV, "").strip().lower() in OFF_VALUES


def target_rel(host: str, name: str) -> str:
    """The project-relative directory `host` reads the skill `name` from, in POSIX form (also on Windows)."""
    return f"{HOST_DIRS[host]}/{name}"


def _git_env() -> dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=20")
    return env


def _git(git_dir: Path, args: list[str], *, timeout: float = GIT_TIMEOUT_S, data: bytes | None = None) -> bytes:
    """`git --git-dir=<git_dir> <args>` stdout as bytes. Raises FetchError when git is missing, fails or times out."""
    if shutil.which("git") is None:
        raise FetchError("git is not on PATH")
    try:
        result = subprocess.run(["git", f"--git-dir={git_dir}", *args], input=data, capture_output=True, timeout=timeout,
                                env=_git_env(), stdin=None if data is not None else subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired as error:
        raise FetchError(f"git {args[0]} took more than {int(timeout)} s") from error
    except OSError as error:
        raise FetchError(f"git could not run: {error}") from error
    if result.returncode != 0:
        tail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise FetchError(f"git {args[0]} failed: {tail[-1] if tail else 'exit ' + str(result.returncode)}")
    return result.stdout


def git_fetch(repo: str, commit: str, git_dir: Path, timeout: float) -> None:
    """Fetch exactly `commit` of `repo`, depth 1 and no tags, into a new bare repository at `git_dir`."""
    if shutil.which("git") is None:
        raise FetchError("git is not on PATH")
    try:
        subprocess.run(["git", "init", "-q", "--bare", str(git_dir)], capture_output=True, timeout=GIT_TIMEOUT_S,
                       env=_git_env(), stdin=subprocess.DEVNULL, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise FetchError(f"git init failed: {error}") from error
    _git(git_dir, ["-c", "transfer.fsckObjects=true", "fetch", "--quiet", "--depth=1", "--no-tags", "--", repo, commit], timeout=timeout)


def verify_commit(git_dir: Path, commit: str) -> None:
    """Refuse unless what was fetched (`FETCH_HEAD`) is the pinned commit."""
    got = _git(git_dir, ["rev-parse", "--verify", "--quiet", "FETCH_HEAD^{commit}"]).decode("ascii", "replace").strip().lower()
    if got != commit:
        raise Refused(f"fetched commit {got[:SHORT] or '(none)'} is not the pinned {commit[:SHORT]}")


@dataclass(frozen=True)
class _Entry:
    mode: str
    kind: str
    sha: str
    rel: str  # relative to the listed directory


def _tree(git_dir: Path, commit: str, path: str) -> list[_Entry]:
    """Every entry under `path` in `commit`, recursively, with paths relative to `path`."""
    out = _git(git_dir, ["ls-tree", "-r", "-z", "--full-tree", commit, "--", f"{path}/"])
    entries: list[_Entry] = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        mode, kind, sha = meta.decode("ascii").split()
        full = name.decode("utf-8", "surrogateescape")
        if not full.startswith(path + "/"):
            raise Refused(f"git listed {full!r} outside {path}")
        entries.append(_Entry(mode, kind, sha, full[len(path) + 1:]))
    return entries


def _blobs(git_dir: Path, shas: list[str]) -> dict[str, bytes]:
    """The content of each blob, read in one `git cat-file --batch`."""
    unique = list(dict.fromkeys(shas))
    if not unique:
        return {}
    out = _git(git_dir, ["cat-file", "--batch"], data=("\n".join(unique) + "\n").encode("ascii"), timeout=FETCH_TIMEOUT_S)
    blobs: dict[str, bytes] = {}
    offset = 0
    for sha in unique:
        end = out.index(b"\n", offset)
        header = out[offset:end].decode("ascii").split()
        if len(header) != 3 or header[0] != sha or header[1] != "blob":
            raise Refused(f"object {sha[:SHORT]} is not a blob")
        size = int(header[2])
        blobs[sha] = out[end + 1:end + 1 + size]
        offset = end + 1 + size + 1
    return blobs


def _check_rel(rel: str, skill: Skill) -> None:
    try:
        safe_relative_path(rel, f"a file of {skill.name}")
    except ManifestError as error:
        raise Refused(f"{skill.name} holds an unsafe file name {rel!r}") from error


def materialize(git_dir: Path, commit: str, skill: Skill, staging: Path) -> int:
    """Write the skill's directory at `commit`, and its licence files, into `staging`. Returns the number of files."""
    kind = _git(git_dir, ["cat-file", "-t", f"{commit}:{skill.path}"]).decode("ascii", "replace").strip()
    if kind != "tree":
        raise Refused(f"{skill.path} is not a directory at {commit[:SHORT]}")
    entries = _tree(git_dir, commit, skill.path)
    for entry in entries:
        _check_rel(entry.rel, skill)
        if entry.kind == "commit":
            raise Refused(f"{skill.name}/{entry.rel} is a submodule; a skill with submodules is not installed")
        if entry.mode not in REGULAR_MODES and entry.mode != LINK_MODE:
            raise Refused(f"{skill.name}/{entry.rel} has git mode {entry.mode}, which is not copied")
    contents = _blobs(git_dir, [entry.sha for entry in entries])
    files = {entry.rel: entry for entry in entries if entry.mode in REGULAR_MODES}
    if "SKILL.md" not in files:
        raise Refused(f"{skill.path} has no SKILL.md at {commit[:SHORT]}")
    for entry in entries:
        source = entry
        if entry.mode == LINK_MODE:
            pointed = contents[entry.sha].decode("utf-8", "surrogateescape")
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(entry.rel), pointed))
            if pointed.startswith("/") or "\\" in pointed or resolved == ".." or resolved.startswith("../"):
                raise Refused(f"{skill.name}/{entry.rel} is a symbolic link to {pointed!r}, outside the skill directory")
            if resolved not in files:
                raise Refused(f"{skill.name}/{entry.rel} is a symbolic link to {pointed!r}, which is not a file of the skill")
            source = files[resolved]
        destination = staging.joinpath(*entry.rel.split("/"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(contents[source.sha])
        os.chmod(destination, REGULAR_MODES[source.mode])
    for licence in skill.licenses:
        listed = _git(git_dir, ["ls-tree", "-z", "--full-tree", commit, "--", licence]).split(b"\0")[0]
        meta, _, _name = listed.partition(b"\t")
        parts = meta.decode("ascii").split()
        if len(parts) != 3 or parts[0] not in REGULAR_MODES:
            raise Refused(f"licence file {licence} is not a regular file at {commit[:SHORT]}")
        destination = staging / licence.rsplit("/", 1)[-1]
        if destination.exists():
            continue  # the skill ships a file of that name itself: its own copy stays
        destination.write_bytes(_blobs(git_dir, [parts[2]])[parts[2]])
        os.chmod(destination, 0o644)
    return sum(1 for path in staging.rglob("*") if path.is_file())


def _copy_tree(source: Path, staging: Path) -> None:
    """An intact installed copy as a staging tree: its files without the marker and bytecode caches."""
    shutil.copytree(source, staging, ignore=shutil.ignore_patterns(safe_install.MARKER, "__pycache__", "*.pyc"), dirs_exist_ok=True)


def _place(staging: Path, target: Path) -> None:
    """Put `staging` at `target` with the harness marker. `target`, when it exists, is an intact owned copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fresh = target.parent / f".{target.name}.coding-agent-new"
    if fresh.exists():
        shutil.rmtree(fresh)
    shutil.copytree(staging, fresh)
    safe_install.mark_owned(fresh)
    if target.exists():
        shutil.rmtree(target)
    fresh.rename(target)


def _owned(project: Path, record: dict[str, Any] | None) -> bool:
    """True when `record` names a copy that is still there, still a real directory, and unchanged since install."""
    if not record:
        return False
    target = project / str(record.get("path", ""))
    return target.is_dir() and not target.is_symlink() and safe_install.is_owned_intact(target)


def records_of(installed: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The skill copies an install record lists; anything malformed is dropped (a dropped copy is then not owned)."""
    raw = (installed or {}).get("skills")
    if not isinstance(raw, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in raw:
        # The name becomes a path that uninstall removes: only a safe directory name is taken from the record.
        if not isinstance(item, dict) or item.get("host") not in HOST_DIRS or not SKILL_NAME.fullmatch(str(item.get("name") or "")):
            continue
        if item.get("path") != target_rel(item["host"], item["name"]) or not FULL_SHA.fullmatch(str(item.get("commit") or "")):
            continue
        kept.append(item)
    return kept


def _record(skill: Skill, host: str) -> dict[str, Any]:
    return {"name": skill.name, "host": host, "path": target_rel(host, skill.name), "repo": skill.repo,
            "commit": skill.commit, "source_path": skill.path}


def _at_pin(record: dict[str, Any] | None, skill: Skill) -> bool:
    return bool(record) and (record["repo"], record["commit"], record.get("source_path")) == (skill.repo, skill.commit, skill.path)


def _remove_copy(project: Path, record: dict[str, Any], why: str, lines: list[str]) -> bool:
    """Remove a recorded copy when it is intact. Returns False (and says so) when it was kept."""
    target = project / record["path"]
    if not os.path.lexists(target):
        return True
    if not _owned(project, record):
        lines.append(f"skills: kept {record['path']}: changed since coding-agent installed it; remove it by hand if you do not need it")
        return False
    shutil.rmtree(target)
    lines.append(f"skills: removed {record['path']} ({why})")
    for parent in target.parents:
        if parent == project or not parent.is_dir() or any(parent.iterdir()):
            break
        parent.rmdir()
    return True


def install(project: Path, skills: tuple[Skill, ...], hosts: list[str], previous: list[dict[str, Any]], *,
            retry: str, fetch: Fetch | None = None, timeout: float = FETCH_TIMEOUT_S) -> tuple[list[str], list[dict[str, Any]]]:
    """Bring the project's skill copies in line with `skills` for `hosts`. Returns report lines and the new record.

    Never raises for a download or a refused skill: those are warning lines, and the copies already there stay.
    """
    fetch = fetch or git_fetch
    lines: list[str] = []
    records: list[dict[str, Any]] = []
    known = {(item["name"], item["host"]): item for item in previous}
    wanted = {skill.name: [host for host in hosts if host in skill.host and host in HOST_DIRS] if skill.enabled else [] for skill in skills}

    for (name, host), record in known.items():
        if host in wanted.get(name, []):
            continue
        declared = next((skill for skill in skills if skill.name == name), None)
        if declared is None:
            why = "not in integration.yaml"
        elif not declared.enabled:
            why = "disabled in integration.yaml"
        else:
            why = f"not installed for {host} any more"
        if not _remove_copy(project, record, why, lines):
            records.append(record)

    for skill in skills:
        if not wanted[skill.name]:
            if not skill.enabled:
                lines.append(f"skills: {skill.name} is disabled in integration.yaml")
            continue
        todo: list[str] = []
        ready: Path | None = None
        for host in wanted[skill.name]:
            rel = target_rel(host, skill.name)
            record = known.get((skill.name, host))
            owned = _owned(project, record)
            if owned and _at_pin(record, skill):
                records.append(record)
                ready = ready or project / rel
                lines.append(f"skills: {skill.name} {skill.commit[:SHORT]} already in {rel}")
                continue
            if os.path.lexists(project / rel) and not owned:
                if record is not None:
                    records.append(record)
                    lines.append(f"skills: kept {rel}: changed since coding-agent installed it, so {skill.name} "
                                 f"{skill.commit[:SHORT]} was not put there. Move it aside, then run: {retry}")
                else:
                    lines.append(f"skills: kept {rel}: not installed by coding-agent (no install record), so {skill.name} "
                                 f"{skill.commit[:SHORT]} was not put there. Move it aside to get the pinned copy, then run: {retry}")
                continue
            todo.append(host)
        if not todo:
            continue
        try:
            with tempfile.TemporaryDirectory(prefix="coding-agent-skill-", ignore_cleanup_errors=True) as tmp:
                staging = Path(tmp) / "skill"
                if ready is not None:
                    _copy_tree(ready, staging)
                    count = sum(1 for path in staging.rglob("*") if path.is_file())
                else:
                    git_dir = Path(tmp) / "repo.git"
                    fetch(skill.repo, skill.commit, git_dir, timeout)
                    verify_commit(git_dir, skill.commit)
                    staging.mkdir()
                    count = materialize(git_dir, skill.commit, skill, staging)
                for host in todo:
                    _place(staging, project / target_rel(host, skill.name))
                    records.append(_record(skill, host))
            places = ", ".join(target_rel(host, skill.name) for host in todo)
            lines.append(f"skills: {skill.name} {skill.commit[:SHORT]} installed in {places} ({count} files from {skill.repo})")
        except (FetchError, Refused, OSError, ValueError) as error:
            kind = "refused" if isinstance(error, Refused) else "could not fetch"
            lines.append(f"skills: warning: {kind} {skill.name} at {skill.commit[:SHORT]} from {skill.repo}: {error}. "
                         f"coding-agent itself is installed; retry with: {retry}")
            # A copy from an earlier pin that is still there stays recorded, so uninstall and the next install know it.
            records.extend(known[(skill.name, host)] for host in todo
                           if (skill.name, host) in known and os.path.lexists(project / known[(skill.name, host)]["path"]))
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        unique.setdefault((record["name"], record["host"]), record)
    return lines, list(unique.values())


def remove(project: Path, previous: list[dict[str, Any]]) -> list[str]:
    """Remove every recorded copy that is still intact; a changed copy, and anything not recorded, stays."""
    lines: list[str] = []
    for record in previous:
        _remove_copy(project, record, "uninstall", lines)
    return lines


def retry_command(project: Path, python_src: str, python: str, platform: str = sys.platform) -> str:
    """The command that installs the skills alone, run from anywhere: the CLI of the installed package."""
    if platform == "win32":
        src = python_src.replace("/", "\\")
        return f'$env:PYTHONPATH = "{project}\\{src}"; {python} -m coding_agent.cli --root "{project}" skills-install'
    return f"PYTHONPATH={shlex.quote(str(project / python_src))} {python} -m coding_agent.cli --root {shlex.quote(str(project))} skills-install"


def missing_from(manifest_skills: tuple[Skill, ...], shipped: list[str]) -> list[str]:
    """Names of the skills the shipped template has that a project's manifest does not declare."""
    declared = {skill.name for skill in manifest_skills}
    return [name for name in shipped if name not in declared]
