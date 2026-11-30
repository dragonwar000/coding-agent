"""Install coding-agent into a project the way the setup harness does: one command, detected vendors, merged wiring, verify.

`python3 -m coding_agent.project_install --project DIR` does, in order:

1. Checks PyYAML for this interpreter, and tries `pip install pyyaml` when it is missing.
2. Detects the host vendors (`.claude/` → Claude Code, `.codex/` or `AGENTS.md` → Codex; default Claude Code),
   or takes `--vendor claude,codex`.
3. Copies this package to `DIR/<python_src>/coding_agent`. An existing copy is replaced only when it still
   carries the harness marker (FR-004), and a backup is kept. With `--link SRC` (live link mode) the package is not
   copied: `DIR/<python_src>/coding_agent` becomes a link to `SRC/coding_agent`, so edits to that checkout (or a merge
   to its branch) reach the project with no reinstall. The link is a symlink, a junction on Windows without the
   symlink privilege, else a copy; the report names which, and a copy gets no live updates. An existing link is
   repointed, never followed. Installing again without `--link` keeps an existing link (it is not silently replaced by
   a copy); `--clean` removes it first and installs a copy.
4. Writes `integration.yaml` only when the project has none. An existing manifest is never overwritten.
5. Merges the harness hooks into the host files (`.claude/settings.json`, `.codex/hooks.json`), keeping the
   user's own hooks and settings, with a `.bak` of each file it changes.
   The install record `.coding-agent/installed.json` also notes where a copied package came from (`source`: the git
   checkout's origin and HEAD, or the repository and ref bootstrap downloaded), for the session-start update reminder
   (`update_check`). A link has no such record.
6. Installs the Agent Skills the manifest pins (`skills:`, see `skills.py`) into `.claude/skills/<name>/` (Claude Code)
   and `.agents/skills/<name>/` (Codex), for the hosts of step 2, each fetched at its pinned commit. The copies are
   recorded in `installed.json` (`skills`). A download that fails is one warning line: the install goes on. `--no-skills`
   or `CODING_AGENT_SKILLS=off` skips the step; `python3 -m coding_agent.cli skills-install` runs it alone.
7. Writes a CI gate at `.github/workflows/coding-agent.yml` when none exists.
8. Verifies the wiring: the gate, and the hook commands from the host file run against sample payloads.

`--uninstall` reverses 2 to 7 and keeps `integration.yaml` (the user's own file). Only skill copies the record lists and
that are unchanged since install are removed. A linked package is removed as a
link: the checkout it points to is never touched (`--keep-core` keeps the link). `--clean` uninstalls, then installs.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import coding_agent
from coding_agent import gate, gen, skills, update_check
from coding_agent import install as safe_install
from coding_agent.manifest import ManifestError, load
from coding_agent.worktree_links import _make_link, is_link, remove_link

PACKAGE = Path(coding_agent.__file__).resolve().parent
TEMPLATE = PACKAGE / "template.yaml"
DEFAULT_PYTHON_SRC = "harness/coding-agent/src"
DEFAULT_VERIFY = "python3 -m pytest -q"
CI_FILE = Path(".github/workflows/coding-agent.yml")
CI_MARK = "# managed by coding-agent"
VENDOR_HOSTS = {"claude": "claude_code", "codex": "codex"}
PAYLOAD_TIMEOUT_S = 60


class InstallError(RuntimeError):
    """The project cannot take the install as requested; nothing after the failing step is changed."""


def default_python() -> str:
    """The interpreter command hooks should call on this machine: `python3` where it exists, else `python`."""
    import shutil

    return "python3" if shutil.which("python3") else "python"


def manifest_text(python_src: str, verify: str, python: str = "python3") -> str:
    """The shipped template with the project's interpreter, source path, and verify command.

    Raises InstallError when the template no longer has the lines these substitutions need.
    """
    text = TEMPLATE.read_text(encoding="utf-8")
    for old, new in (("python: python3\n", f"python: {python}\n"), ("python_src: src\n", f"python_src: {python_src}\n"),
                     ("  commands: []\n", f'  commands:\n    - "{verify}"\n')):
        if text.count(old) != 1:
            raise InstallError(f"template.yaml has no unique line {old.strip()!r}; the installer cannot set it")
        text = text.replace(old, new)
    return text


HOOK_START = "  - id: "


def template_hook_blocks() -> dict[str, str]:
    """Each hook of the shipped template as its YAML text, by id."""
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    in_hooks = False
    for line in TEMPLATE.read_text(encoding="utf-8").splitlines():
        if line.startswith("hooks:"):
            in_hooks = True
            continue
        if not in_hooks:
            continue
        if line.startswith(HOOK_START):
            current = line[len(HOOK_START):].strip()
            blocks[current] = [line]
        elif current is not None and line.startswith("    "):
            blocks[current].append(line)
        else:
            current = None
    return {hook_id: "\n".join(lines) + "\n" for hook_id, lines in blocks.items()}


def missing_hooks(manifest_path: Path) -> list[str]:
    """Template hook ids the project's manifest does not declare, in template order."""
    declared = {hook.id for hook in load(manifest_path.resolve()).hooks}
    return [hook_id for hook_id in template_hook_blocks() if hook_id not in declared]


def add_hooks(manifest_path: Path, hook_ids: list[str]) -> None:
    """Append template hooks to a manifest whose last top-level key is `hooks:`, keeping a `.bak`. Anything else is refused."""
    text = manifest_path.read_text(encoding="utf-8")
    top_level = [line.split(":")[0] for line in text.splitlines() if line and not line[0].isspace() and not line.startswith("#") and ":" in line]
    if not top_level or top_level[-1] != "hooks":
        raise InstallError("integration.yaml does not end with its hooks list; add the new hooks by hand (see template.yaml)")
    blocks = template_hook_blocks()
    manifest_path.with_name(manifest_path.name + ".bak").write_text(text, encoding="utf-8")
    manifest_path.write_text(text.rstrip("\n") + "\n" + "".join(blocks[hook_id] for hook_id in hook_ids), encoding="utf-8")
    try:
        load(manifest_path.resolve())
    except ManifestError as error:
        manifest_path.write_text(text, encoding="utf-8")
        raise InstallError(f"adding hooks made integration.yaml invalid, so it was restored: {error}") from error


def ensure_pyyaml(report: list[str]) -> None:
    """Make sure this interpreter can import PyYAML, installing it with pip when it cannot."""
    try:
        import yaml  # noqa: F401
        return
    except ImportError:
        pass
    result = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "pyyaml"], capture_output=True, text=True, check=False)
    try:
        import importlib

        importlib.invalidate_caches()
        importlib.import_module("yaml")
    except ImportError as error:
        raise InstallError(f"PyYAML is missing and pip could not install it ({result.stderr.strip()[:200] or error}); run: {sys.executable} -m pip install pyyaml") from error
    report.append("pyyaml: installed for this interpreter (hooks use `python3` on PATH; check it has pyyaml)")


def detect_hosts(project: Path, vendors: str | None) -> list[str]:
    """Host names for the project: the explicit `--vendor` list, else what the project already uses, else Claude Code."""
    if vendors:
        names = [name.strip() for name in vendors.split(",") if name.strip()]
        unknown = [name for name in names if name not in VENDOR_HOSTS]
        if unknown:
            raise InstallError(f"unknown vendor(s) {', '.join(unknown)}; use claude, codex")
        return list(dict.fromkeys(VENDOR_HOSTS[name] for name in names))
    found: list[str] = []
    if (project / ".claude").is_dir():
        found.append("claude_code")
    if (project / ".codex").is_dir() or (project / "AGENTS.md").exists():
        found.append("codex")
    return found or ["claude_code"]


INSTALLED = Path(".coding-agent") / "installed.json"


def read_installed(project: Path) -> dict[str, Any]:
    """The install record, or {} when there is none or it cannot be read."""
    try:
        data = json.loads((project / INSTALLED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def shipped_skills() -> list[str]:
    """Names of the skills the shipped template declares."""
    import yaml

    raw = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8")) or {}
    return [str(item.get("name")) for item in raw.get("skills") or [] if isinstance(item, dict)]


def install_skills(project: Path, manifest: Any, hosts: list[str], previous: dict[str, Any], python_src: str, *,
                   enabled: bool = True, honour_env: bool = True) -> tuple[list[str], list[dict[str, Any]]]:
    """Step 6: the skills of `manifest` for `hosts`. Returns report lines and the `skills` record to keep.

    Switched off (`enabled` false, or `CODING_AGENT_SKILLS=off` unless `honour_env` is false), nothing is fetched or
    removed and the old record stays.
    """
    old = skills.records_of(previous)
    if not enabled or (honour_env and skills.switched_off()):
        how = "--no-skills" if not enabled else f"{skills.OFF_ENV}=off"
        return [f"skills: skipped ({how}); skill copies already installed are left as they are"], old
    lines: list[str] = []
    missing = skills.missing_from(manifest.skills, shipped_skills())
    if missing:
        lines.append(f"skills: this version ships skills your manifest lacks: {', '.join(missing)}. "
                     "Copy their entries from the skills: block of template.yaml into integration.yaml (before hooks:) to install them")
    retry = skills.retry_command(project, python_src, manifest.python)
    found, records = skills.install(project, manifest.skills, hosts, old, retry=retry)
    return lines + found, records


def skills_only(project: Path) -> list[str]:
    """Step 6 alone, for `coding_agent.cli skills-install`: the hosts and package location come from the install record.

    Runs even with `CODING_AGENT_SKILLS=off`: asking for it is the opt-in. Raises InstallError when nothing is installed.
    """
    installed = read_installed(project)
    hosts = installed.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        raise InstallError(f"coding-agent is not installed in {project} (no {INSTALLED.as_posix()}); run install.sh or bootstrap first")
    hosts = [host for host in hosts if host in gen.HOSTS]
    try:
        manifest = load((project / "integration.yaml").resolve())
    except ManifestError as error:
        raise InstallError(f"integration.yaml is invalid: {error}") from error
    python_src = str(installed.get("python_src") or manifest.python_src)
    lines, records = install_skills(project, manifest, hosts, installed, python_src, honour_env=False)
    if records:
        installed["skills"] = records
    else:
        installed.pop("skills", None)
    (project / INSTALLED).write_text(json.dumps(installed, indent=2) + "\n", encoding="utf-8")
    return lines or ["skills: integration.yaml declares no skills"]


def ci_text(python_src: str) -> str:
    return f"""{CI_MARK}; `coding-agent` uninstall removes this file only while this line is here.
name: coding-agent gate
on: [push, pull_request]
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: python -m pip install pyyaml
      - run: PYTHONPATH={python_src} python -m coding_agent.gate --manifest integration.yaml
"""


def _hook_command(document: dict[str, Any] | None, hook_id: str) -> str | None:
    """The command the host file runs for `hook_id`, from the harness entries only."""
    for entries in gen.harness_only(document).values():
        for entry in entries:
            for hook in entry.get("hooks") or []:
                command = str((hook or {}).get("command") or "")
                if f"coding_agent.hooks {hook_id}" in command:
                    return command
    return None


def _is_wsl_launcher(path: str) -> bool:
    """`bash.exe` in System32 or WindowsApps is the WSL launcher, not a shell: it runs the command inside a Linux distro."""
    from pathlib import PureWindowsPath

    parts = {part.lower() for part in PureWindowsPath(path).parts}
    return "system32" in parts or "windowsapps" in parts


def _git_bash_candidates() -> list[Path]:
    """Where Git for Windows keeps `bin/bash.exe`, in the order Claude Code looks: the env override, then the `git` on PATH."""
    import os
    import shutil

    candidates: list[Path] = []
    override = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if override:
        candidates.append(Path(override))
    roots: list[Path] = []
    try:
        # `git --exec-path` = <Git>/mingw64/libexec/git-core (hoặc clangarm64/...), nên gốc Git là parents[2].
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, timeout=10, check=False).stdout.strip()
        if exec_path:
            roots.append(Path(exec_path).parents[2])
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    git = shutil.which("git")
    if git:
        # <Git>/cmd/git.exe hoặc <Git>/bin/git.exe
        roots.append(Path(git).resolve().parent.parent)
    for env_name in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if os.environ.get(env_name):
            roots.append(Path(os.environ[env_name]) / "Git")
    if os.environ.get("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Git")
    candidates += [root / "bin" / "bash.exe" for root in roots]
    return candidates


def posix_shell() -> str | None:
    """A POSIX shell to run a generated hook command with, the one the host would use, else None.

    POSIX: `sh`, else `bash`. Windows: Git Bash, as Claude Code picks it (CLAUDE_CODE_GIT_BASH_PATH, else from Git),
    then a `bash`/`sh` on PATH that is not the WSL launcher. System32 `bash.exe` is never used: it runs the command
    in a WSL distro (often one with no /bin/bash at all), which is not where Claude Code runs hooks.
    """
    import shutil

    if sys.platform != "win32":
        return shutil.which("sh") or shutil.which("bash")
    for candidate in _git_bash_candidates():
        if candidate.is_file() and not _is_wsl_launcher(str(candidate)):
            return str(candidate)
    for name in ("bash", "sh"):
        found = shutil.which(name)
        if found and not _is_wsl_launcher(found):
            return found
    return None


def _run_hook(command: str, project: Path, payload: dict[str, Any], role: str | None = None) -> subprocess.CompletedProcess:
    import os

    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project), "PYTHONDONTWRITEBYTECODE": "1"}
    if role is not None:
        env["CODING_AGENT_ROLE"] = role
    return subprocess.run([str(posix_shell()), "-c", command], input=json.dumps(payload), capture_output=True, text=True, cwd=project, env=env, timeout=PAYLOAD_TIMEOUT_S, check=False)


def verify_wiring(project: Path, manifest_path: Path, hosts: list[str]) -> list[str]:
    """Run the gate, then run the orca-guard and prompt-reset commands from the Claude Code host file."""
    report: list[str] = []
    manifest = load(manifest_path.resolve())
    problems = gen.drift(manifest, hosts)
    if problems:
        raise InstallError("; ".join(problems))
    report.append(f"verify: gate passed for {', '.join(hosts)}")
    if "claude_code" not in hosts:
        return report
    shell = posix_shell()
    if shell is None:
        report.append("verify: hook commands not run: no sh or bash on PATH (WSL bash.exe is not used). On Windows, install Git for Windows "
                      "or set CLAUDE_CODE_GIT_BASH_PATH to its bin\\bash.exe; Claude Code needs Git Bash to run these hooks")
        return report
    document = gen._read(project / gen.CLAUDE_FILE)
    guard_command = _hook_command(document, "orca-guard")
    reset_command = _hook_command(document, "prompt-reset")
    if guard_command is None or reset_command is None:
        raise InstallError(".claude/settings.json has no coding-agent command for orca-guard or prompt-reset")
    blocked = _run_hook(guard_command, project, {"session_id": "install-check", "cwd": str(project), "tool_name": "Bash", "tool_input": {"command": "orca orchestration task-update --id install-check --status not-a-status"}})
    expected = 2 if manifest.hook("orca-guard").mode == "enforce" else 0
    if blocked.returncode != expected:
        raise InstallError(f"orca-guard answered exit {blocked.returncode}, expected {expected}: {blocked.stderr.strip()[:200]}")
    report.append(f"verify: orca-guard ({manifest.hook('orca-guard').mode}) answered exit {expected} to an invalid status")
    reset = _run_hook(reset_command, project, {"session_id": "install-check", "cwd": str(project), "prompt": "install check"})
    if reset.returncode != 0:
        raise InstallError(f"prompt-reset answered exit {reset.returncode}: {reset.stderr.strip()[:200]}")
    report.append("verify: prompt-reset answered exit 0")

    if manifest.hook("coordinator-guard") is None:
        report.append("verify: coordinator-guard is not in this manifest; skipped")
        return report
    coordinator_command = _hook_command(document, "coordinator-guard")
    if coordinator_command is None:
        raise InstallError(".claude/settings.json has no coding-agent command for coordinator-guard")
    write = _run_hook(coordinator_command, project, {"session_id": "install-check", "cwd": str(project), "tool_name": "Write", "tool_input": {"file_path": "install-check.txt"}}, role="coordinator")
    expected_write = 2 if manifest.hook("coordinator-guard").mode == "enforce" else 0
    if write.returncode != expected_write:
        raise InstallError(f"coordinator-guard answered exit {write.returncode} to a direct write, expected {expected_write}")
    report.append(f"verify: coordinator-guard ({manifest.hook('coordinator-guard').mode}) answered exit {expected_write} to a direct write")
    worker = _run_hook(coordinator_command, project, {"session_id": "install-check", "cwd": str(project), "tool_name": "Write", "tool_input": {"file_path": "install-check.txt"}}, role="worker")
    if worker.returncode != 0:
        raise InstallError(f"coordinator-guard blocked a worker session (exit {worker.returncode})")
    report.append("verify: coordinator-guard leaves worker sessions alone")
    return report


def _ignore_state(project: Path, report: list[str]) -> None:
    """Keep the harness state out of git when the project uses a .gitignore."""
    gitignore = project / ".gitignore"
    if not gitignore.exists():
        return
    lines = gitignore.read_text(encoding="utf-8").splitlines()
    if ".coding-agent/" not in lines:
        gitignore.write_text("\n".join(lines + [".coding-agent/"]) + "\n", encoding="utf-8")
        report.append("gitignore: added .coding-agent/")


def link_source(src_dir: Path | str) -> Path:
    """The absolute `coding_agent` package directory inside `src_dir`. Raises InstallError when it is not a package."""
    src = Path(os.path.abspath(Path(src_dir).expanduser()))
    package = src / "coding_agent"
    if not (package / "__init__.py").is_file():
        raise InstallError(f"--link {src}: no coding_agent/__init__.py there; pass the directory that contains coding_agent/ (e.g. <checkout>/src)")
    return package


def place_package(target: Path, rel: str, backups: Path, link: Path | None) -> list[str]:
    """Step 3: put the package at `target`, as a copy of this package or, with `link`, as a link to it. Returns report lines.

    A copy replaces only an owned copy (backup kept). An existing link is repointed with `link`, and kept as it is
    without it; it is removed as a link, never followed.
    """
    if is_link(target):
        if link is None:
            pointed = os.path.realpath(target)
            note = "" if target.exists() else " (its target is missing: pass --link SRC to repoint it)"
            return [f"package: kept link {rel} -> {pointed}{note}; install without --link keeps a link, --clean replaces it with a copy"]
        remove_link(target)
        kind = _make_link(link, target)
        return [_link_line(rel, link, kind, "repointed")]
    if link is None:
        kept = safe_install.safe_replace(target, PACKAGE, backup_root=backups)
        return [f"package: {rel}" + (f" (previous copy kept at {kept})" if kept else "")]
    if target.exists() and target.resolve() == link.resolve():
        raise InstallError(f"--link points at {rel} itself; link from a different checkout")
    safe_install._require_owned(target)
    kept = safe_install.backup(target, backups) if target.exists() else None
    if kept is not None:
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    kind = _make_link(link, target)
    if kind == "copy":
        safe_install.mark_owned(target)
    return [_link_line(rel, link, kind, "linked") + (f" (previous copy kept at {kept})" if kept else "")]


def _link_line(rel: str, link: Path, kind: str, verb: str) -> str:
    if kind == "copy":
        return (f"package: {rel} could not be linked and was COPIED from {link} instead; live updates do NOT apply, "
                "reinstall to pick up changes (on Windows, enable Developer Mode for symlinks)")
    return f"package: {verb} {rel} -> {link} ({kind}); edits to that checkout reach this project with no reinstall"


def install(project: Path, *, python_src: str = DEFAULT_PYTHON_SRC, verify: str | None = None, vendors: str | None = None, run_verify: bool = True, ci: bool = True, add_new_hooks: bool = False, python: str | None = None, link: Path | str | None = None, with_skills: bool = True) -> list[str]:
    """Install into `project` and return one report line per step. Raises InstallError or NotOwned.

    `link` is a directory that contains `coding_agent/`: the package is then linked to it instead of copied.
    `with_skills` false skips step 6 (the pinned skills), as `--no-skills` does.
    """
    if not project.is_dir():
        raise InstallError(f"{project} is not a directory")
    if python_src.startswith("/") or ".." in Path(python_src).parts:
        raise InstallError("python_src must be a relative path inside the project")
    link_package = link_source(link) if link is not None else None
    report: list[str] = []
    ensure_pyyaml(report)
    hosts = detect_hosts(project, vendors)
    report.append(f"vendors: {', '.join(hosts)}")

    backups = project / ".coding-agent" / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    package_path = project / python_src / "coding_agent"
    report.extend(place_package(package_path, f"{python_src}/coding_agent", backups, link_package))

    manifest_path = project / "integration.yaml"
    if manifest_path.exists():
        report.append("manifest: kept existing integration.yaml")
    else:
        interpreter = python or default_python()
        manifest_path.write_text(manifest_text(python_src, verify or f"{interpreter} -m pytest -q", interpreter), encoding="utf-8")
        report.append("manifest: wrote integration.yaml (verified: false; hooks in shadow except orca-guard and stop-gate)")
    try:
        manifest = load(manifest_path.resolve())
        new_hooks = missing_hooks(manifest_path)
    except ManifestError as error:
        raise InstallError(f"integration.yaml is invalid: {error}") from error
    if new_hooks and add_new_hooks:
        add_hooks(manifest_path, new_hooks)
        manifest = load(manifest_path.resolve())
        report.append(f"manifest: added hooks {', '.join(new_hooks)} (previous file kept as integration.yaml.bak)")
    elif new_hooks:
        report.append(f"manifest: this version has hooks your manifest lacks: {', '.join(new_hooks)}. Run again with --add-new-hooks to add them")

    for path in gen.write(manifest, apply=True, hosts=hosts):
        report.append(f"hooks: merged {path.relative_to(project)} (previous file kept as .bak)")
    record = project / INSTALLED
    previous = read_installed(project)
    record.parent.mkdir(parents=True, exist_ok=True)
    installed: dict[str, Any] = {"hosts": hosts, "python_src": python_src}
    if is_link(package_path):
        installed["link"] = os.path.realpath(package_path)
    else:
        source = update_check.record_source(link_package or PACKAGE)
        if source is not None:
            installed["source"] = source
        report.append(update_check.source_line(source))
    skill_lines, skill_records = install_skills(project, manifest, hosts, previous, python_src, enabled=with_skills)
    report.extend(skill_lines)
    if skill_records:
        installed["skills"] = skill_records
    record.write_text(json.dumps(installed, indent=2) + "\n", encoding="utf-8")
    _ignore_state(project, report)

    if ci:
        ci_path = project / CI_FILE
        if ci_path.exists() and CI_MARK not in ci_path.read_text(encoding="utf-8"):
            report.append(f"ci: kept existing {CI_FILE} (not managed by coding-agent)")
        else:
            ci_path.parent.mkdir(parents=True, exist_ok=True)
            ci_path.write_text(ci_text(python_src), encoding="utf-8")
            report.append(f"ci: wrote {CI_FILE}")

    if run_verify:
        report.extend(verify_wiring(project, manifest_path, hosts))
    return report


def _remove_empty_parents(path: Path, project: Path) -> None:
    """Remove the directories above `path` that are now empty, stopping at the project root."""
    for parent in path.parents:
        if parent == project or not parent.is_relative_to(project) or not parent.is_dir() or any(parent.iterdir()):
            break
        parent.rmdir()


BAK_FILES = (".claude/settings.json.bak", ".codex/hooks.json.bak", "integration.yaml.bak")


def uninstall(project: Path, *, keep_core: bool = False, purge: bool = False, remove_manifest: bool = False) -> list[str]:
    """Reverse the install: harness hooks, the CI gate, the install record, and the package copy.

    The manifest stays unless `remove_manifest` is set. `purge` also deletes the `.bak` files the installer made and
    the `.coding-agent/` directory (events, session state, package backups). The Zero-Mem store outside the project is never touched.
    """
    if not project.is_dir():
        raise InstallError(f"{project} is not a directory")
    report: list[str] = []
    for host in gen.HOSTS:
        target = gen._target(project, host)
        if not target.exists():
            continue
        document = gen._read(target)
        if not gen.harness_only(document):
            continue
        target.with_name(target.name + ".bak").write_bytes(target.read_bytes())
        cleaned = gen.merged(document, {"hooks": {}})
        if cleaned.get("hooks") == {}:
            cleaned.pop("hooks")
        target.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report.append(f"hooks: removed harness entries from {target.relative_to(project)} (kept as .bak)")
    ci_path = project / CI_FILE
    if ci_path.exists() and CI_MARK in ci_path.read_text(encoding="utf-8"):
        ci_path.unlink()
        report.append(f"ci: removed {CI_FILE}")
        _remove_empty_parents(ci_path, project)
    record = project / INSTALLED
    python_src = DEFAULT_PYTHON_SRC
    if record.exists():
        previous = read_installed(project)
        python_src = previous.get("python_src", DEFAULT_PYTHON_SRC)
        report.extend(skills.remove(project, skills.records_of(previous)))
        record.unlink()
    package = project / python_src / "coding_agent"
    if is_link(package):
        if keep_core:
            report.append(f"package: kept link {python_src}/coding_agent (--keep-core)")
        else:
            pointed = os.path.realpath(package)
            remove_link(package)
            report.append(f"package: removed link {python_src}/coding_agent (its target {pointed} is left as it was)")
            _remove_empty_parents(package, project)
    elif not keep_core and package.exists():
        backups = project / ".coding-agent" / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        try:
            kept = safe_install.safe_remove(package, backup_root=backups)
        except safe_install.NotOwned as error:
            raise InstallError(str(error)) from error
        report.append(f"package: removed {python_src}/coding_agent (backup at {kept})")
        _remove_empty_parents(package, project)
    if purge:
        import shutil

        for name in BAK_FILES:
            if (project / name).exists():
                (project / name).unlink()
                report.append(f"purge: removed {name}")
        if (project / ".coding-agent").is_dir():
            shutil.rmtree(project / ".coding-agent")
            report.append("purge: removed .coding-agent/ (events, session state, package backups)")
        for host in gen.HOSTS:
            target = gen._target(project, host)
            if target.exists() and target.read_text(encoding="utf-8").strip() == "{}":
                target.unlink()
                report.append(f"purge: removed empty {target.relative_to(project)}")
                _remove_empty_parents(target, project)
    manifest_path = project / "integration.yaml"
    if manifest_path.exists() and remove_manifest:
        manifest_path.unlink()
        report.append("manifest: removed integration.yaml")
    elif manifest_path.exists():
        report.append("manifest: kept integration.yaml (your own file; --remove-manifest deletes it)")
    if not report:
        report.append("nothing to remove: coding-agent is not installed here")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coding_agent.project_install", description="Install coding-agent into a project.")
    parser.add_argument("--project", type=Path, default=Path("."), help="project root (default: current directory)")
    parser.add_argument("--vendor", help="claude, codex, or claude,codex (default: detected from the project)")
    parser.add_argument("--python-src", default=DEFAULT_PYTHON_SRC, help="package location inside the project (default: harness/coding-agent/src)")
    parser.add_argument("--verify", help="verify command written to a new manifest (default: <python> -m pytest -q)")
    parser.add_argument("--python", help="interpreter command the hooks call, written to a new manifest (default: python3 where it exists, else python)")
    parser.add_argument("--no-verify", action="store_true", help="skip the wiring check after install")
    parser.add_argument("--no-ci", action="store_true", help="do not write the CI gate")
    parser.add_argument("--no-skills", action="store_true", help=f"do not fetch or change the skills of integration.yaml (also {skills.OFF_ENV}=off)")
    parser.add_argument("--link", type=Path, metavar="SRC", help="live link mode: link the package to SRC/coding_agent (SRC = a checkout's src/) instead of copying it")
    parser.add_argument("--clean", action="store_true", help="uninstall first, then install (also replaces an existing link with a copy unless --link is given)")
    parser.add_argument("--add-new-hooks", action="store_true", help="append hooks this version ships that an existing manifest lacks")
    parser.add_argument("--uninstall", action="store_true", help="remove the harness wiring and the package copy (a link is removed as a link)")
    parser.add_argument("--keep-core", action="store_true", help="with --uninstall: keep the package copy or link")
    parser.add_argument("--purge", action="store_true", help="with --uninstall: also delete the .bak files and .coding-agent/")
    parser.add_argument("--remove-manifest", action="store_true", help="with --uninstall: also delete integration.yaml")
    args = parser.parse_args(argv)
    if args.uninstall and args.link is not None:
        parser.error("--link is an install option; --uninstall removes a link without it")
    project = args.project.resolve()
    try:
        if args.uninstall:
            lines = uninstall(project, keep_core=args.keep_core, purge=args.purge, remove_manifest=args.remove_manifest)
        else:
            lines = []
            if args.clean:
                lines.extend(uninstall(project))
            lines.extend(install(project, python_src=args.python_src, verify=args.verify, vendors=args.vendor, run_verify=not args.no_verify, ci=not args.no_ci, add_new_hooks=args.add_new_hooks, python=args.python, link=args.link, with_skills=not args.no_skills))
    except (InstallError, safe_install.NotOwned, gen.GenError, OSError) as error:
        print(f"project-install: {error}", file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    if not args.uninstall:
        print("next: start a session in the project; `python3 -m coding_agent.cli status --run <run_id>` reads Orca tasks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
