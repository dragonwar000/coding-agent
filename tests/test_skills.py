"""Pinned skills (`skills:` in integration.yaml, `skills.py`): validation, install per host, idempotence, pin change,
ownership, offline installs, opt-out, uninstall, and refusals. The source is a local git repository, never the network."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from coding_agent import cli, install, project_install, skills
from coding_agent.manifest import FULL_SHA, ManifestError, load

ROOT = Path(__file__).resolve().parents[1]
SKILLS_BLOCK = re.compile(r"^skills:\n(?:  .*\n)+", re.M)
CLAUDE = Path(".claude") / "skills" / "demo"
CODEX = Path(".agents") / "skills" / "demo"


@pytest.fixture(autouse=True)
def skills_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODING_AGENT_SKILLS", raising=False)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def skill_source(tmp_path: Path, extra=None) -> tuple[Path, str]:
    """A repository holding `skills/demo` (SKILL.md, assets, an executable script), a LICENSE and files outside the skill."""
    repo = tmp_path / "upstream"
    (repo / "skills" / "demo" / "assets").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: demo skill\n---\nbody v1\n", encoding="utf-8")
    (repo / "skills" / "demo" / "assets" / "icons.html").write_text("<svg></svg>\n", encoding="utf-8")
    script = repo / "skills" / "demo" / "scripts" / "run.py"
    script.parent.mkdir()
    script.write_text("raise SystemExit('never run by the installer')\n", encoding="utf-8")
    script.chmod(0o755)
    (repo / "LICENSE").write_text("MIT License\nCopyright (c) demo\n", encoding="utf-8")
    (repo / "THIRD_PARTY_LICENSES.md").write_text("# Third-party licenses\n", encoding="utf-8")
    (repo / "other").mkdir()
    (repo / "other" / "outside.txt").write_text("not part of the skill\n", encoding="utf-8")
    (repo / "README.md").write_text("upstream readme\n", encoding="utf-8")
    if extra:
        extra(repo)
    return repo, commit_all(repo, "v1")


def entry(source: Path, pin: str, **fields) -> str:
    values = {"name": "demo", "repo": source.resolve().as_uri(), "commit": pin, "path": "skills/demo",
              "host": "[claude_code, codex]", "enabled": "true", "licenses": "[LICENSE, THIRD_PARTY_LICENSES.md]", **fields}
    lines = [f"  - name: {values.pop('name')}"] + [f"    {key}: {value}" for key, value in values.items() if value is not None]
    return "skills:\n" + "\n".join(lines) + "\n"


def write_manifest(project: Path, block: str) -> Path:
    text = (ROOT / "integration.yaml").read_text(encoding="utf-8").replace("python_src: src\n", "python_src: harness/coding-agent/src\n")
    path = project / "integration.yaml"
    path.write_text(SKILLS_BLOCK.sub(lambda _m: block, text, count=1), encoding="utf-8")
    return path


def new_project(tmp_path: Path, name: str = "project") -> Path:
    project = tmp_path / name
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    return project


def run_install(project: Path, vendors: str = "claude,codex", **options) -> list[str]:
    return project_install.install(project, vendors=vendors, run_verify=False, ci=False, **options)


def recorded(project: Path) -> list[dict]:
    return json.loads((project / ".coding-agent" / "installed.json").read_text(encoding="utf-8")).get("skills", [])


def no_fetch(*_args):
    raise AssertionError("nothing should be fetched")


# --- manifest ------------------------------------------------------------------------------------------------------

def test_the_shipped_manifest_pins_diagram_design_to_a_full_sha():
    manifest = load(ROOT / "integration.yaml")
    (skill,) = manifest.skills
    assert skill.name == "diagram-design" and skill.enabled
    assert skill.repo == "https://github.com/cathrynlavery/diagram-design.git"
    assert skill.commit == "795eec47fd376e5dda0b9e056a49520060cd2f13" and FULL_SHA.fullmatch(skill.commit)
    assert skill.path == "skills/diagram-design" and skill.host == ("claude_code", "codex")
    assert skill.licenses == ("LICENSE", "THIRD_PARTY_LICENSES.md")


def test_a_manifest_without_skills_has_none(tmp_path: Path):
    path = tmp_path / "integration.yaml"
    path.write_text(SKILLS_BLOCK.sub("", (ROOT / "integration.yaml").read_text(encoding="utf-8")), encoding="utf-8")
    assert load(path).skills == ()


def test_a_good_entry_loads_with_defaults(tmp_path: Path):
    path = write_manifest(tmp_path, entry(tmp_path, "a" * 40, host=None, enabled=None, licenses=None, path=".claude/skills/demo"))
    (skill,) = load(path).skills
    assert skill.host == ("claude_code", "codex") and skill.enabled and skill.licenses == () and skill.path == ".claude/skills/demo"


SHA = "a" * 40


@pytest.mark.parametrize("fields, message", [
    ({"commit": "main"}, "full 40-character"),
    ({"commit": "v2.6.181"}, "full 40-character"),
    ({"commit": "795eec4"}, "full 40-character"),
    ({"commit": "A" * 40}, "full 40-character"),
    ({"path": "../escape"}, "relative path"),
    ({"path": "/etc/skills"}, "relative path"),
    ({"path": "skills/../.."}, "relative path"),
    ({"path": "skills\\\\demo"}, "relative path"),
    ({"path": "skills/.git/demo"}, "relative path"),
    ({"path": "-c/demo"}, "relative path"),
    ({"name": "../demo"}, "directory name"),
    ({"name": ".demo"}, "directory name"),
    ({"name": "a/b"}, "directory name"),
    ({"repo": "https://user:token@github.com/o/r.git"}, "git URL"),
    ({"repo": "-uhttps://github.com/o/r"}, "git URL"),
    ({"repo": "/plain/path"}, "git URL"),
    ({"enabled": "\"yes\""}, "true or false"),
    ({"host": "[cursor]"}, "must name only"),
    ({"licenses": "LICENSE"}, "list of paths"),
    ({"licenses": "[../LICENSE]"}, "relative path"),
    ({"licenses": "[LICENSE, docs/LICENSE]"}, "same file name"),
    ({"pinned": "true"}, "unknown keys"),
])
def test_bad_entries_are_refused(tmp_path: Path, fields, message):
    path = write_manifest(tmp_path, entry(tmp_path, SHA, **fields))
    with pytest.raises(ManifestError, match=message):
        load(path)


def test_duplicate_skill_names_are_refused(tmp_path: Path):
    block = entry(tmp_path, SHA) + entry(tmp_path, SHA).removeprefix("skills:\n")
    with pytest.raises(ManifestError, match="duplicate skill name"):
        load(write_manifest(tmp_path, block))


# --- install -------------------------------------------------------------------------------------------------------

def test_install_puts_only_the_skill_and_its_licences_in_each_host_directory(tmp_path: Path):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    report = run_install(project)
    for copy in (project / CLAUDE, project / CODEX):
        assert (copy / "SKILL.md").read_text(encoding="utf-8").endswith("body v1\n")
        assert (copy / "assets" / "icons.html").is_file()
        assert (copy / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")
        assert (copy / "THIRD_PARTY_LICENSES.md").is_file()
        assert not (copy / "README.md").exists() and not (copy / "other").exists()
        assert install.is_owned_intact(copy)
        if sys.platform != "win32":
            assert os.access(copy / "scripts" / "run.py", os.X_OK)
    assert sorted((item["host"], item["path"], item["commit"]) for item in recorded(project)) == [
        ("claude_code", ".claude/skills/demo", sha), ("codex", ".agents/skills/demo", sha)]
    assert any(line.startswith(f"skills: demo {sha[:7]} installed in .claude/skills/demo, .agents/skills/demo") for line in report)


def test_only_the_hosts_of_the_install_and_of_the_entry_get_a_copy(tmp_path: Path):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project, vendors="claude")
    assert (project / CLAUDE / "SKILL.md").is_file() and not (project / ".agents").exists()

    other = new_project(tmp_path, "other")
    write_manifest(other, entry(source, sha, host="[codex]"))
    run_install(other)
    assert (other / CODEX / "SKILL.md").is_file() and not (other / ".claude" / "skills").exists()


def test_a_second_install_at_the_same_pin_fetches_nothing_and_changes_nothing(tmp_path: Path, monkeypatch):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project)
    marker = (project / CLAUDE / install.MARKER).read_text(encoding="utf-8")
    monkeypatch.setattr(skills, "git_fetch", no_fetch)
    report = run_install(project)
    assert f"skills: demo {sha[:7]} already in .claude/skills/demo" in report
    assert f"skills: demo {sha[:7]} already in .agents/skills/demo" in report
    assert (project / CLAUDE / install.MARKER).read_text(encoding="utf-8") == marker
    assert len(recorded(project)) == 2


def test_a_missing_copy_is_restored_from_the_other_host_without_a_download(tmp_path: Path, monkeypatch):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project, vendors="claude")
    monkeypatch.setattr(skills, "git_fetch", no_fetch)
    report = run_install(project)  # now with codex too
    assert (project / CODEX / "SKILL.md").read_bytes() == (project / CLAUDE / "SKILL.md").read_bytes()
    assert install.is_owned_intact(project / CODEX)
    assert any("installed in .agents/skills/demo" in line for line in report)


def test_a_new_pin_replaces_the_copies(tmp_path: Path):
    source, first = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, first))
    run_install(project)
    (source / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\n---\nbody v2\n", encoding="utf-8")
    (source / "skills" / "demo" / "assets" / "icons.html").unlink()
    second = commit_all(source, "v2")
    write_manifest(project, entry(source, second))
    report = run_install(project)
    for copy in (project / CLAUDE, project / CODEX):
        assert (copy / "SKILL.md").read_text(encoding="utf-8").endswith("body v2\n")
        assert not (copy / "assets" / "icons.html").exists()
        assert install.is_owned_intact(copy)
    assert {item["commit"] for item in recorded(project)} == {second}
    assert any(f"demo {second[:7]} installed in" in line for line in report)


def test_a_directory_the_harness_does_not_own_is_kept(tmp_path: Path):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    mine = project / CLAUDE / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own demo skill\n", encoding="utf-8")
    report = run_install(project)
    assert mine.read_text(encoding="utf-8") == "my own demo skill\n" and not (project / CLAUDE / install.MARKER).exists()
    assert any(line.startswith("skills: kept .claude/skills/demo: not installed by coding-agent") and "skills-install" in line for line in report)
    assert [item["host"] for item in recorded(project)] == ["codex"]
    project_install.uninstall(project)
    assert mine.read_text(encoding="utf-8") == "my own demo skill\n"


def test_a_copy_edited_after_install_is_neither_replaced_nor_removed(tmp_path: Path):
    source, first = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, first))
    run_install(project)
    style = project / CLAUDE / "assets" / "icons.html"
    style.write_text("<svg>my brand</svg>\n", encoding="utf-8")
    (source / "skills" / "demo" / "SKILL.md").write_text("v2\n", encoding="utf-8")
    write_manifest(project, entry(source, commit_all(source, "v2")))
    report = run_install(project)
    assert style.read_text(encoding="utf-8") == "<svg>my brand</svg>\n"
    assert any(line.startswith("skills: kept .claude/skills/demo: changed since coding-agent installed it") for line in report)
    assert (project / CODEX / "SKILL.md").read_text(encoding="utf-8") == "v2\n"
    report = project_install.uninstall(project)
    assert style.is_file() and not (project / CODEX).exists()
    assert any(line.startswith("skills: kept .claude/skills/demo") for line in report)


def test_a_failed_download_warns_once_and_the_harness_install_goes_on(tmp_path: Path):
    project = new_project(tmp_path)
    write_manifest(project, entry(tmp_path / "no-such-repo", SHA))
    report = run_install(project)
    warnings = [line for line in report if line.startswith("skills: warning:")]
    assert len(warnings) == 1
    assert "could not fetch demo at aaaaaaa" in warnings[0] and "coding-agent itself is installed" in warnings[0]
    assert "-m coding_agent.cli --root" in warnings[0] and warnings[0].endswith("skills-install")
    assert (project / "harness" / "coding-agent" / "src" / "coding_agent" / "gate.py").is_file()
    assert (project / ".claude" / "settings.json").is_file() and recorded(project) == []
    assert not (project / ".claude" / "skills").exists()


def test_a_failed_download_keeps_the_copy_of_the_old_pin(tmp_path: Path, monkeypatch):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project)
    write_manifest(project, entry(source, "b" * 40))
    report = run_install(project)
    assert any(line.startswith("skills: warning: could not fetch demo at bbbbbbb") for line in report)
    assert (project / CLAUDE / "SKILL.md").is_file() and {item["commit"] for item in recorded(project)} == {sha}


def test_no_git_on_path_is_a_warning(tmp_path: Path, monkeypatch):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    real_which = skills.shutil.which
    monkeypatch.setattr(skills.shutil, "which", lambda name: None if name == "git" else real_which(name))
    report = run_install(project)
    assert any("git is not on PATH" in line and line.startswith("skills: warning:") for line in report)


def test_opting_out_installs_and_removes_nothing(tmp_path: Path, monkeypatch, capsys):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    monkeypatch.setattr(skills, "git_fetch", no_fetch)
    assert "skills: skipped (--no-skills); skill copies already installed are left as they are" in run_install(project, with_skills=False)
    monkeypatch.setenv("CODING_AGENT_SKILLS", "off")
    assert "skills: skipped (CODING_AGENT_SKILLS=off); skill copies already installed are left as they are" in run_install(project)
    monkeypatch.delenv("CODING_AGENT_SKILLS")
    assert project_install.main(["--project", str(project), "--vendor", "claude", "--no-verify", "--no-ci", "--no-skills"]) == 0
    assert "skills: skipped (--no-skills)" in capsys.readouterr().out
    assert not (project / ".claude" / "skills").exists() and not (project / ".agents").exists()


def test_opting_out_keeps_the_record_of_copies_already_installed(tmp_path: Path):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project)
    run_install(project, with_skills=False)
    assert len(recorded(project)) == 2
    project_install.uninstall(project)
    assert not (project / CLAUDE).exists() and not (project / CODEX).exists()


def test_disabling_a_skill_removes_its_copies(tmp_path: Path):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project)
    write_manifest(project, entry(source, sha, enabled="false"))
    report = run_install(project)
    assert "skills: removed .claude/skills/demo (disabled in integration.yaml)" in report
    assert not (project / ".claude" / "skills").exists() and not (project / ".agents").exists()
    assert recorded(project) == []


def test_uninstall_removes_only_the_recorded_copies(tmp_path: Path):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project)
    theirs = project / ".claude" / "skills" / "mine" / "SKILL.md"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("mine\n", encoding="utf-8")
    report = project_install.uninstall(project)
    assert "skills: removed .claude/skills/demo (uninstall)" in report and "skills: removed .agents/skills/demo (uninstall)" in report
    assert not (project / CLAUDE).exists() and not (project / ".agents").exists()
    assert theirs.read_text(encoding="utf-8") == "mine\n"


def test_a_symbolic_link_out_of_the_skill_refuses_the_skill(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("git symlinks need symlink privileges on Windows")
    source, sha = skill_source(tmp_path, lambda repo: (repo / "skills" / "demo" / "secret").symlink_to("../../other/outside.txt"))
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    report = run_install(project)
    assert any(line.startswith("skills: warning: refused demo") and "outside the skill directory" in line for line in report)
    assert not (project / ".claude" / "skills").exists() and recorded(project) == []


def test_a_symbolic_link_inside_the_skill_is_copied_as_its_file(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("git symlinks need symlink privileges on Windows")
    source, sha = skill_source(tmp_path, lambda repo: (repo / "skills" / "demo" / "alias.md").symlink_to("SKILL.md"))
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project, vendors="claude")
    alias = project / CLAUDE / "alias.md"
    assert not alias.is_symlink() and alias.read_bytes() == (project / CLAUDE / "SKILL.md").read_bytes()


def test_a_download_that_is_not_the_pinned_commit_is_refused(tmp_path: Path, monkeypatch):
    source, first = skill_source(tmp_path)
    (source / "skills" / "demo" / "SKILL.md").write_text("tampered\n", encoding="utf-8")
    commit_all(source, "v2")
    real_fetch = skills.git_fetch

    def wrong_commit(repo, commit, git_dir, timeout):
        real_fetch(repo, "HEAD", git_dir, timeout)  # the server hands over another commit than the one asked for

    monkeypatch.setattr(skills, "git_fetch", wrong_commit)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, first))
    report = run_install(project)
    assert any(line.startswith(f"skills: warning: refused demo at {first[:7]}") and "is not the pinned" in line for line in report)
    assert not (project / ".claude" / "skills").exists()


def test_a_path_without_skill_md_or_a_missing_licence_is_refused(tmp_path: Path):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha, path="other"))
    assert any("has no SKILL.md" in line for line in run_install(project))
    write_manifest(project, entry(source, sha, licenses="[COPYING]"))
    assert any("licence file COPYING is not a regular file" in line for line in run_install(project))
    assert not (project / ".claude" / "skills").exists()


def test_an_older_manifest_is_told_about_the_shipped_skills(tmp_path: Path):
    project = new_project(tmp_path)
    write_manifest(project, "")
    report = run_install(project)
    assert any(line.startswith("skills: this version ships skills your manifest lacks: diagram-design") for line in report)


# --- skills-install ------------------------------------------------------------------------------------------------

def test_skills_install_runs_the_step_alone(tmp_path: Path, capsys, monkeypatch):
    source, sha = skill_source(tmp_path)
    project = new_project(tmp_path)
    write_manifest(project, entry(source, sha))
    run_install(project, with_skills=False)
    monkeypatch.setenv("CODING_AGENT_SKILLS", "off")  # asking for the command is the opt-in
    assert cli.main(["--root", str(project), "skills-install"]) == 0
    assert "installed in .claude/skills/demo, .agents/skills/demo" in capsys.readouterr().out
    assert len(recorded(project)) == 2
    assert cli.main(["--root", str(project), "skills-install"]) == 0
    assert "already in" in capsys.readouterr().out


def test_skills_install_exits_one_on_a_failed_download_and_two_without_an_install(tmp_path: Path, capsys):
    project = new_project(tmp_path)
    write_manifest(project, entry(tmp_path / "missing", SHA))
    assert cli.main(["--root", str(project), "skills-install"]) == 2
    assert "not installed" in capsys.readouterr().err
    run_install(project, with_skills=False)
    assert cli.main(["--root", str(project), "skills-install"]) == 1
    assert "skills: warning: could not fetch" in capsys.readouterr().out


def test_the_retry_command_fits_the_platform(tmp_path: Path):
    posix = skills.retry_command(Path("/work/my app"), "harness/coding-agent/src", "python3", platform="darwin")
    assert posix == "PYTHONPATH='/work/my app/harness/coding-agent/src' python3 -m coding_agent.cli --root '/work/my app' skills-install"
    windows = skills.retry_command(Path("C:/work/app"), "harness/coding-agent/src", "python", platform="win32")
    root = str(Path("C:/work/app"))
    assert windows == f'$env:PYTHONPATH = "{root}\\harness\\coding-agent\\src"; python -m coding_agent.cli --root "{root}" skills-install'


def test_a_record_naming_a_path_outside_the_skill_directories_is_ignored(tmp_path: Path):
    project = new_project(tmp_path)
    victim = project / "src" / "keep.py"
    victim.parent.mkdir()
    victim.write_text("x = 1\n", encoding="utf-8")
    forged = {"skills": [{"name": "../../src", "host": "claude_code", "path": ".claude/skills/../../src", "commit": SHA, "repo": "x"}]}
    assert skills.records_of(forged) == []
    (project / ".coding-agent").mkdir()
    (project / ".coding-agent" / "installed.json").write_text(json.dumps({"hosts": ["claude_code"], **forged}), encoding="utf-8")
    project_install.uninstall(project)
    assert victim.read_text(encoding="utf-8") == "x = 1\n"
