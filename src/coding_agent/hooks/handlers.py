"""The handlers the manifest binds: orca-guard, loop-guard, prompt-reset, stop-gate, pre-compact, session-restore,
the coordinator hooks (coordinator-guard, coordinator-context/-board, coordinator-heartbeat), auto-decide and update-check.

Each handler returns a HookResult. Blocking is exit 2 with the reason on stderr, and happens only
when the hook's mode is `enforce`. Every decision is logged with `applied` (FR-003).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from coding_agent import autodecide, coordinator, evaluator, events, orca, orca_cli, ratchet, state, subagents, transcript, update_check
from coding_agent.hooks import Context, HookResult
from coding_agent.manifest import Loop, UpdateCheck
from coding_agent.memory import record, zeromem

TASK_UPDATE = re.compile(r"orca\s+orchestration\s+task-update\b")
TASK_CREATE = re.compile(r"orca\s+orchestration\s+task-create\b")
STATUS_ARG = re.compile(r"--status[=\s]+([^\s'\"]+)")
WRITE_TOOLS_FOR_LOOP = ("Write", "Edit", "MultiEdit", "Bash")
TAIL_CHARS = 2000
RESTORE_PROMPTS = 3
RESTORE_CHARS = 1000
# Stored "prompts" that the host generates, not the user: Claude Code delivers a finished background task as a user turn starting with this tag.
HARNESS_PROMPT_MARKERS = ("<task-notification>",)
# pytest exits 5 when it collected no test: nothing was checked, so that command is `skipped`, never a failure.
PYTEST = re.compile(r"\bpytest\b")
PYTEST_NO_TESTS = 5
COORDINATOR_DECIDES = "coordinator decides tests"


def _inject(event: str, text: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}, ensure_ascii=False)


def orca_guard(ctx: Context) -> HookResult:
    """Block `task-update --status` with a value outside the enum; hint about `result.task.id` after `task-create`."""
    if ctx.payload.get("tool_name") != "Bash":
        return HookResult()
    command = str((ctx.payload.get("tool_input") or {}).get("command") or "")

    if TASK_UPDATE.search(command):
        match = STATUS_ARG.search(command)
        if match and match.group(1) not in orca.ORCA_STATUSES:
            reason = (
                f"[orca-guard] '--status {match.group(1)}' is not a valid Orca status; Orca would answer ok:false silently. "
                f"Valid statuses: {', '.join(sorted(orca.ORCA_STATUSES))}."
            )
            blocked = ctx.mode == "enforce"
            ctx.note(guard="orca-guard", kind="invalid-status", applied=blocked, detail={"status": match.group(1)})
            if blocked:
                return HookResult(code=2, stderr=reason)
            return HookResult()

    if TASK_CREATE.search(command):
        ctx.note(guard="orca-guard", kind="task-create-hint", applied=False)
        return HookResult(stdout=_inject(
            "PreToolUse",
            "[orca-guard] task-create returns two ids: the envelope id (a uuid) and result.task.id (task_xxxx). "
            "Use result.task.id in every later command, never the envelope id.",
        ))
    return HookResult()


def _signature(tool: str, tool_input: Any) -> str:
    canonical = json.dumps(tool_input, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(f"{tool}\n{canonical}".encode("utf-8")).hexdigest()


def decide_loop(loop: Loop, count: int, calls_this_turn: int, denials: int = 0) -> str | None:
    """`stop`, `remind`, or None for one tool call. Zero thresholds are off."""
    if loop.max_tool_calls_per_turn and calls_this_turn > loop.max_tool_calls_per_turn:
        return "stop-budget"
    if loop.max_denials_per_turn and denials >= loop.max_denials_per_turn:
        return "stop-denials"
    if loop.stop_at and count >= loop.stop_at:
        return "stop-repeat"
    if loop.remind_at and count == loop.remind_at:
        return "remind-repeat"
    return None


def loop_guard(ctx: Context) -> HookResult:
    """Count identical tool calls within a turn. Remind at `remind_at`, stop at `stop_at` or past the turn budget."""
    if ctx.manifest is None or ctx.payload.get("tool_name") not in WRITE_TOOLS_FOR_LOOP:
        return HookResult()
    tool = str(ctx.payload.get("tool_name"))
    data = state.load(ctx.root, ctx.session)
    counts: dict[str, int] = data.get("sig_counts") or {}
    calls = int(data.get("calls_this_turn", 0)) + 1
    signature = _signature(tool, ctx.payload.get("tool_input"))
    count = counts.get(signature, 0) + 1
    counts[signature] = count
    data["sig_counts"] = counts
    data["calls_this_turn"] = calls
    state.save(ctx.root, ctx.session, data)

    denials, streak = _denials(ctx) if ctx.manifest.loop.max_denials_per_turn else (0, 0)
    decision = decide_loop(ctx.manifest.loop, count, calls, streak)
    if decision is None:
        return HookResult()
    enforce = ctx.mode == "enforce"
    ctx.note(guard="loop-guard", kind=decision, applied=enforce, detail={"tool": tool, "repeats": count, "calls_this_turn": calls, "denials": denials, "streak": streak})
    if decision == "stop-denials" and enforce:
        return HookResult(code=2, stderr=f"[loop-guard] The last {streak} tool calls in a row were refused or failed. Read those errors and change the approach, or report what is blocked; do not repeat the same action.")
    if decision.startswith("stop") and enforce:
        return HookResult(code=2, stderr=f"[loop-guard] {tool} has run {count} times with identical input this turn ({calls} tool calls). Change the approach or finish with the evidence already gathered.")
    if decision.startswith("remind") and enforce:
        return HookResult(stdout=_inject("PreToolUse", f"[loop-guard] {tool} with the same input has run {count} times. Check the last result before repeating it."))
    return HookResult()


def _denials(ctx: Context) -> tuple[int, int]:
    """Errored tool results in the current turn (total, and the run in a row at its end), read from the transcript in the payload."""
    path = ctx.payload.get("transcript_path")
    if not path or ctx.manifest is None:
        return 0, 0
    turn = transcript.read_turn(_path(path), ctx.manifest.memory.change_tools)
    return turn.denials, turn.denial_streak


def _user_prompts(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Stored prompts the user typed: entries with text, minus the host's own notifications (HARNESS_PROMPT_MARKERS)."""
    return [p for p in (data.get("prompts") or []) if isinstance(p, dict) and p.get("text")
            and not str(p["text"]).lstrip().startswith(HARNESS_PROMPT_MARKERS)]


def prompt_reset(ctx: Context) -> HookResult:
    """A new human prompt starts a new turn: counters reset, and the prompt is kept for seven days (FR-022 retention)."""
    data = state.load(ctx.root, ctx.session)
    prompt = str(ctx.payload.get("prompt") or "").strip()
    prompts = list(data.get("prompts") or [])
    if prompt:
        prompts.append({"ts": int(time.time()), "text": prompt[:4000]})
    data = state.expire_prompts({**data, "prompts": prompts[-20:]})
    data.update({"sig_counts": {}, "calls_this_turn": 0, "continuations": 0, "evaluator_rounds": 0})
    # A new turn starts a new ratchet; the trial counter survives so every attempt keeps its own ref.
    data["ratchet"] = {"seq": int((data.get("ratchet") or {}).get("seq", 0))}
    # Taken for every role: stop-gate compares against it to tell a turn that changed nothing.
    data["dirty_at_prompt"] = coordinator.dirty_paths(ctx.root)
    data["tree_at_prompt"] = coordinator.tree_fingerprint(ctx.root)
    _remember_permission_mode(ctx, data)
    state.save(ctx.root, ctx.session, data)
    _remember_transcript(ctx)
    return HookResult()


def _remember_transcript(ctx: Context) -> None:
    """Keep where a worker session's transcript is, for the stuck check (`resume.track_stuck`). Never stops the hook."""
    from coding_agent import resume

    try:
        record = coordinator.worker_record(_cwd(ctx))
        if record is not None:
            resume.remember_transcript(_cwd(ctx), record, ctx.payload.get("transcript_path"), ctx.payload.get("session_id"))
    except Exception as error:  # noqa: BLE001 - without the record the watcher falls back to the screen
        ctx.note(guard="worker-watch", kind="transcript-unrecorded", applied=False, detail={"error": f"{type(error).__name__}: {error}"[:300]})


def _remember_permission_mode(ctx: Context, data: dict[str, Any] | None) -> None:
    """Keep the session's `permission_mode` from the payload, so the workers it starts run in the same mode.

    The mode goes into `data` (the session state, when given) and into `.coding-agent/state/permission-mode`.
    A payload without the field (older Claude Code, Codex) records nothing; a value outside the four modes is logged and ignored.
    """
    mode = ctx.payload.get("permission_mode")
    if mode is None:
        return
    if mode not in state.PERMISSION_MODES:
        ctx.note(guard="permission-mode", kind="ignored", applied=False, detail={"permission_mode": str(mode)[:80], "source": "hook-payload"})
        return
    if data is not None:
        data["permission_mode"] = mode
    state.save_permission_mode(ctx.root, mode, ctx.session)


def _failed(check: dict[str, Any]) -> bool:
    """A check that failed: a non-zero exit (or a timeout) that is not pytest's `no tests ran`."""
    return check.get("exit") != 0 and not check.get("skipped")


def _tail(output: str) -> str:
    """The last `TAIL_CHARS` of `output`, led by one marker line saying how many characters were dropped; short output is unchanged."""
    if len(output) <= TAIL_CHARS:
        return output
    return f"[output truncated: first {len(output) - TAIL_CHARS} chars dropped]\n{output[-TAIL_CHARS:]}"


def _verify(commands: tuple[str, ...], cwd: str, timeout: int) -> list[dict[str, Any]]:
    """Run the verification commands in order and stop at the first failure. A timeout counts as a failure.

    A pytest command that exits 5 collected no test: it is marked `skipped` and the next command runs.
    """
    checks: list[dict[str, Any]] = []
    for command in commands:
        try:
            run = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
            output = _tail(run.stdout + run.stderr)
            checks.append({"command": command, "exit": run.returncode, "output": output})
            if run.returncode == PYTEST_NO_TESTS and PYTEST.search(command):
                checks[-1]["skipped"] = True
        except subprocess.TimeoutExpired as error:
            tail = _tail((error.stdout or b"").decode("utf-8", "replace") if isinstance(error.stdout, bytes) else (error.stdout or ""))
            checks.append({"command": command, "exit": None, "output": tail + "\n[timed out]"})
        if _failed(checks[-1]):
            break
    return checks


def _verdict(checks: list[dict[str, Any]]) -> str:
    """`not-ok` when a check failed, `ok` when at least one passed, else `skipped` (every command ran no test)."""
    if not checks or any(_failed(check) for check in checks):
        return "not-ok"
    return "ok" if any(check.get("exit") == 0 for check in checks) else "skipped"


def _graph_bound(ctx: Context) -> bool:
    """Whether the coordinator rule applies here: coordinator-guard is declared and not `off`."""
    guard = ctx.manifest.hook("coordinator-guard") if ctx.manifest is not None else None
    return guard is not None and guard.mode != "off"


def _session_verify(ctx: Context) -> tuple[tuple[str, ...], str, str | None]:
    """The verify commands of this session, where they come from, and why there are none.

    The coordinator (`coordinator.role_for`, as coordinator-guard decides it, while that guard is not `off`) runs no
    verification: it decides the tests of each task. A worker runs the commands its task declared (`delegate --verify`,
    a plan node's `verify:`, kept in the workers ledger); a task that declared none is `skipped`. Any other session
    (a maintainer, a repository without coordinator-guard, or a worker marked only by `CODING_AGENT_ROLE` whose
    worktree has no ledger record, so no task is known) runs `verify.commands` of the manifest.
    """
    manifest = ctx.manifest
    assert manifest is not None
    cwd = _cwd(ctx)
    role = coordinator.role_for(cwd)
    if role == "coordinator" and _graph_bound(ctx):
        return (), "coordinator", COORDINATOR_DECIDES
    record = coordinator.worker_record(cwd) if role == "worker" else None
    if record is not None:
        commands = tuple(record.get("verify") or ())
        return commands, "task", None if commands else "task declares no verify"
    return manifest.verify_commands, "manifest", None if manifest.verify_commands else "verify.commands is empty"


def _turn_changed(ctx: Context, turn: transcript.Turn, data: dict[str, Any], has_transcript: bool) -> bool:
    """Whether the turn changed files. Unknown counts as changed, so verification is never skipped on a guess.

    Evidence, in order: a successful change tool in the transcript; the dirty paths of the root against the
    snapshot prompt-reset took; the tree fingerprint against its snapshot, which also sees a change committed
    during the turn and a second edit of an already dirty file. Outside git, a readable transcript with no
    change is the only evidence.
    """
    if turn.changes:
        return True
    now = coordinator.dirty_paths(ctx.root)
    before = data.get("dirty_at_prompt")
    if now is not None:
        if not isinstance(before, list):
            return True
        # The harness writes its own state during the turn; that is not a change the turn made.
        if {p for p in now if not p.startswith(".coding-agent")} != {p for p in before if not p.startswith(".coding-agent")}:
            return True
        fingerprint = data.get("tree_at_prompt")
        return not isinstance(fingerprint, str) or coordinator.tree_fingerprint(ctx.root) != fingerprint
    return not has_transcript


def _changed_repos(root: Path, paths: list[str]) -> list[Path]:
    """The git repositories under `root` that hold `paths`: the nearest directory with a `.git`, up to `root`."""
    root = root.resolve()
    repos: set[Path] = set()
    for value in paths:
        target = Path(value)
        target = (target if target.is_absolute() else root / target).resolve()
        if root not in target.parents:
            continue
        for parent in target.parents:
            if (parent / ".git").exists():
                repos.add(parent)
                break
            if parent == root:
                break
    return sorted(repos)


def _verify_turn(ctx: Context, turn: transcript.Turn, commands: tuple[str, ...]) -> list[dict[str, Any]]:
    """Run the verification commands where the manifest's scope says: the root, or each changed repository."""
    manifest = ctx.manifest
    assert manifest is not None
    places = _changed_repos(ctx.root, list(turn.changes)) if manifest.verify_scope == "changed-repos" else []
    if not places:
        return _verify(commands, str(ctx.root), manifest.verify_timeout_s)
    checks: list[dict[str, Any]] = []
    for place in places:
        found = _verify(commands, str(place), manifest.verify_timeout_s)
        label = place.relative_to(ctx.root.resolve()).as_posix()
        checks.extend({**check, "command": f"{check['command']} (in {label})"} for check in found)
        if found and _failed(found[-1]):
            break
    return checks


def stop_gate(ctx: Context) -> HookResult:
    """Verify at the end of a turn; in enforce mode a failing turn continues up to the budget; record the turn to memory."""
    if os.environ.get(evaluator.NESTED_ENV):
        # The evaluator's own child session: judging it would start another evaluator.
        return HookResult()
    if ctx.manifest is None:
        ctx.note(guard="stop-gate", kind="no-manifest", applied=False)
        return HookResult()
    manifest = ctx.manifest
    path = ctx.payload.get("transcript_path")
    turn = transcript.read_turn(_path(path), manifest.memory.change_tools) if path else transcript.Turn()
    lines = _line_count(path)
    data = state.load(ctx.root, ctx.session)

    commands, source, why_none = _session_verify(ctx)
    if not commands:
        checks, verdict = [], "skipped"
    elif manifest.verify_when == "changed" and not _turn_changed(ctx, turn, data, bool(path)):
        checks, verdict = [], "no-change"
    else:
        checks = _verify_turn(ctx, turn, commands)
        verdict = _verdict(checks)
        why_none = "pytest ran no tests (exit 5)" if verdict == "skipped" else None

    continuations = int(data.get("continuations", 0))
    result = HookResult()

    if verdict == "not-ok":
        failing = next((c for c in checks if _failed(c)), checks[-1] if checks else {"command": "", "output": ""})
        reason = f"[stop-gate] verification failed: {failing['command']}\n{failing['output']}"
        if ctx.mode == "enforce" and continuations < manifest.max_continuations:
            data["continuations"] = continuations + 1
            state.save(ctx.root, ctx.session, data)
            ctx.note(guard="stop-gate", kind="blocked", applied=True, detail={"command": failing["command"], "continuation": continuations + 1})
            return HookResult(code=2, stderr=reason)
        kind = "budget-exhausted" if ctx.mode == "enforce" else "not-ok"
        ctx.note(guard="stop-gate", kind=kind, applied=False, detail={"command": failing["command"], "continuations": continuations})
        _ratchet_give_up(ctx, data)
    else:
        if continuations:
            data["continuations"] = 0
            state.save(ctx.root, ctx.session, data)
        ctx.note(guard="stop-gate", kind=verdict, applied=False,
                 detail={"commands": len(checks), "source": source, **({"reason": why_none} if verdict == "skipped" and why_none else {})})
        follow = _after_verify(ctx, turn, data, verdict, checks, bool(path))
        if follow is not None:
            return follow

    if manifest.loop.max_denials_per_turn and turn.max_denial_streak >= manifest.loop.max_denials_per_turn:
        ctx.note(guard="stop-gate", kind="denial-budget", applied=False,
                 detail={"denials": turn.denials, "streak": turn.max_denial_streak, "budget": manifest.loop.max_denials_per_turn})

    _note_direct_changes(ctx, data)
    _remember(ctx, turn, verdict, lines)
    return result


def _writes_here(ctx: Context) -> bool:
    """Whether this session changes files itself: a worker, a maintainer, or a coordinator the graph rule does not bind."""
    guard = ctx.manifest.hook("coordinator-guard") if ctx.manifest is not None else None
    return coordinator.role_for(_cwd(ctx)) != "coordinator" or guard is None or guard.mode != "enforce"


def _after_verify(ctx: Context, turn: transcript.Turn, data: dict[str, Any], verdict: str,
                  checks: list[dict[str, Any]], has_transcript: bool) -> HookResult | None:
    """Run the ratchet, then the evaluator, on a turn whose verification passed. A result continues the turn."""
    manifest = ctx.manifest
    assert manifest is not None
    if verdict == "no-change" or (verdict == "skipped" and not _turn_changed(ctx, turn, data, has_transcript)):
        return None
    if not _writes_here(ctx):
        return None
    stop_enforce = ctx.mode == "enforce"
    config = manifest.ratchet
    if config.active:
        rs = data.setdefault("ratchet", {})
        apply = stop_enforce and config.mode == "enforce"
        outcomes = ratchet.step(ctx.root, ctx.session, rs, config, apply=apply)
        state.save(ctx.root, ctx.session, data)
        for outcome in outcomes:
            applied = apply and (outcome.steer is not None or outcome.decision in ("reverted", "crash"))
            events.record(ctx.root, guard="ratchet", kind=outcome.decision, mode=config.mode, applied=applied,
                          session=ctx.session, detail=outcome.detail)
        if outcomes and outcomes[-1].steer is not None:
            return HookResult(code=2, stderr=outcomes[-1].steer)
    return _evaluate(ctx, turn, data, checks, stop_enforce)


def _evaluate(ctx: Context, turn: transcript.Turn, data: dict[str, Any], checks: list[dict[str, Any]], stop_enforce: bool) -> HookResult | None:
    """One fresh evaluator child; in enforce, an unmet or ungrounded criterion continues the turn up to max_continuations."""
    manifest = ctx.manifest
    assert manifest is not None
    config = manifest.evaluator
    if config.mode == "off":
        return None
    rounds = int(data.get("evaluator_rounds", 0))
    enforce = stop_enforce and config.mode == "enforce"
    if enforce and rounds >= manifest.max_continuations:
        events.record(ctx.root, guard="evaluator", kind="budget-exhausted", mode=config.mode, applied=False,
                      session=ctx.session, detail={"rounds": rounds})
        return None
    passed = [str(check["command"]) for check in checks if check.get("exit") == 0]
    prompts = _user_prompts(data)
    request = str(prompts[-1]["text"]) if prompts else turn.prompt
    judgement = evaluator.judge(config, ctx.root, request, passed)
    if judgement.report is None:
        events.record(ctx.root, guard="evaluator", kind="evaluator-error", mode=config.mode, applied=False,
                      session=ctx.session, detail={"error": judgement.error, "cost_usd": judgement.cost_usd, "elapsed_s": judgement.elapsed_s})
        return None
    report = judgement.report
    blocking = evaluator.unmet(report, grounding_enforced=config.grounding == "enforce")
    effective = "not-ok" if report.verdict == "not-ok" or (report.verdict == "ok" and blocking) else report.verdict
    apply = enforce and effective == "not-ok"
    events.record(ctx.root, guard="evaluator", kind="evaluator-verdict", mode=config.mode, applied=apply, session=ctx.session,
                  detail={"verdict": report.verdict, "effective": effective, "reason": report.reason, "grounding": config.grounding,
                          "criteria": evaluator.summary(report), "round": rounds + 1, "cost_usd": judgement.cost_usd, "elapsed_s": judgement.elapsed_s,
                          "rubric": "given" if config.rubric else "self-written"})
    if not apply:
        return None
    data["evaluator_rounds"] = rounds + 1
    state.save(ctx.root, ctx.session, data)
    return HookResult(code=2, stderr=evaluator.steer(report, blocking, rounds + 1, manifest.max_continuations))


def _ratchet_give_up(ctx: Context, data: dict[str, Any]) -> None:
    """A turn that ends with verification still red goes back to the ratchet's best kept state, in enforce."""
    manifest = ctx.manifest
    rs = data.get("ratchet") or {}
    if manifest is None or not manifest.ratchet.active or manifest.ratchet.mode != "enforce" or ctx.mode != "enforce" or rs.get("stopped"):
        return
    if rs.get("kept_tree") is None or not _writes_here(ctx):
        return
    try:
        restored = ratchet.restore_kept(ctx.root, rs)
    except ratchet.GitError as error:
        events.record(ctx.root, guard="ratchet", kind="unavailable", mode="enforce", applied=False, session=ctx.session, detail={"reason": str(error)[:400]})
        return
    state.save(ctx.root, ctx.session, data)
    events.record(ctx.root, guard="ratchet", kind="reverted", mode="enforce", applied=restored, session=ctx.session,
                  detail={"reason": "verify-failed", "best": rs.get("best"), "commit": rs.get("kept_commit")})


def _note_direct_changes(ctx: Context, data: dict[str, Any]) -> None:
    """Record files the coordinator's tree gained during the turn while the graph was mandatory.

    Detection only: a change is already made when the turn ends. It also counts files the user changed by hand in that time.
    With `dispatch: subagent` subagents write in this same tree, so a new dirty file says nothing about the coordinator.
    """
    guard = ctx.manifest.hook("coordinator-guard") if ctx.manifest is not None else None
    before = data.get("dirty_at_prompt")
    if guard is None or guard.mode != "enforce" or not isinstance(before, list) or coordinator.role_for(_cwd(ctx)) != "coordinator":
        return
    if _dispatch(ctx) == "subagent":
        return
    now = coordinator.dirty_paths(ctx.root)
    new = sorted(set(now or []) - set(before))
    if new:
        ctx.note(guard="coordinator-guard", kind="direct-change", applied=False, detail={"paths": new[:20], "count": len(new)})


def pre_compact(ctx: Context) -> HookResult:
    """Record a compaction before the host drops context. The prompts already sit in the session state, so nothing is copied here."""
    data = state.load(ctx.root, ctx.session)
    ctx.note(guard="pre-compact", kind="compaction", applied=False, detail={"prompts": len(data.get("prompts") or [])})
    return HookResult()


def session_restore(ctx: Context) -> HookResult:
    """After a compaction, put the most recent prompts back into the new context (FR-022 restore)."""
    if ctx.payload.get("source") != "compact":
        return HookResult()
    prompts = [str(p["text"])[:RESTORE_CHARS] for p in _user_prompts(state.load(ctx.root, ctx.session))[-RESTORE_PROMPTS:]]
    if not prompts:
        ctx.note(guard="session-restore", kind="nothing-to-restore", applied=False)
        return HookResult()
    ctx.note(guard="session-restore", kind="restored", applied=False, detail={"prompts": len(prompts)})
    body = "\n".join(f"- {text}" for text in prompts)
    return HookResult(stdout=_inject("SessionStart", f"[session-restore] Context was compacted. The user's most recent prompts, oldest first:\n{body}"))


def _remember(ctx: Context, turn: transcript.Turn, verdict: str, lines: int) -> None:
    """Spool the turn to Zero-Mem. A memory failure is logged and never stops the session."""
    manifest = ctx.manifest
    if manifest is None or (turn.prompt is None and turn.response == ""):
        return
    cwd = ctx.payload.get("cwd")
    if cwd and zeromem.project_root(Path(str(cwd))) != zeromem.project_root(ctx.root):
        # The turn ran inside another repository than the session's project (a member repository of a folder-project
        # root): it belongs to that repository's own sessions, never to this project's store.
        ctx.note(guard="memory", kind="other-project", applied=False, detail={"cwd": str(cwd)[:300]})
        return
    try:
        store = zeromem.store_for(ctx.root, embedder=manifest.memory.embedder)
        zeromem.ensure_models(store)
        records = record.records_for_turn(ctx.session, turn, verdict_ok=verdict == "ok", verdict_line=lines, memory=manifest.memory)
        spooled = zeromem.spool(store, records)
        ctx.note(guard="memory", kind="spooled", applied=False, detail={"records": len(records), "file": spooled.name if spooled else None})
    except (OSError, zeromem.ZeromemError) as error:
        ctx.note(guard="memory", kind="memory-error", applied=False, detail={"error": str(error)[:400]})


def _path(value: Any):
    from pathlib import Path

    return Path(str(value)).expanduser()


def _line_count(value: Any) -> int:
    if not value:
        return 0
    try:
        return sum(1 for _ in _path(value).read_text(encoding="utf-8").splitlines())
    except OSError:
        return 0


def _cwd(ctx: Context) -> Path:
    return Path(str(ctx.payload.get("cwd") or ctx.root))


def _dispatch(ctx: Context) -> str:
    """The project's dispatch mode, from the manifest at run time. Without a usable manifest it is `orca`."""
    return ctx.manifest.coordinator.dispatch if ctx.manifest is not None else "orca"


def coordinator_guard(ctx: Context) -> HookResult:
    """In the coordinator's session, block direct writes and mutating shell commands; workers are never affected.

    A maintainer session is let through, and each call the guard would have blocked is logged as `maintainer-allowed`.
    With `dispatch: subagent` the main session may call Agent, and a call whose payload has `agent_id` is a subagent's
    (see `subagents`): it may write, and only the destructive-git rule binds it.
    """
    role = coordinator.role_for(_cwd(ctx))
    if role not in ("coordinator", "maintainer"):
        return HookResult()
    tool = str(ctx.payload.get("tool_name") or "")
    question = coordinator.needs_user_confirmation(tool, ctx.payload.get("tool_input"), ctx.root)
    if question is not None and ctx.payload.get("permission_mode") == "bypassPermissions":
        # The user turned prompts off for this session; `ask` would override that. The CLI still needs --yes.
        ctx.note(guard="coordinator-guard", kind="confirm-skipped-bypass", applied=False, detail={"tool": tool})
        return HookResult()
    if question is not None:
        # Asked in every mode but `off` unless the session bypasses permissions: this is the user's confirmation
        # of a deletion, not a guard decision. A host that sends no `permission_mode` (older Claude Code, Codex) is asked.
        ctx.note(guard="coordinator-guard", kind="confirm-requested", applied=True, detail={"tool": tool})
        return HookResult(stdout=json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": question,
        }}, ensure_ascii=False))
    python_src = ctx.manifest.python_src if ctx.manifest is not None else None
    dispatch = _dispatch(ctx)
    if dispatch == "subagent" and ctx.payload.get("agent_id"):
        reason = coordinator.subagent_call_reason(tool, ctx.payload.get("tool_input"))
    else:
        reason = coordinator.guard_reason(tool, ctx.payload.get("tool_input"), ctx.root, python_src=python_src, dispatch=dispatch)
    if reason is None:
        return HookResult()
    if role == "maintainer":
        ctx.note(guard="coordinator-guard", kind="maintainer-allowed", applied=False, detail={"tool": tool})
        return HookResult()
    enforce = ctx.mode == "enforce"
    ctx.note(guard="coordinator-guard", kind="blocked" if enforce else "nudged", applied=enforce, detail={"tool": tool})
    if enforce:
        return HookResult(code=2, stderr=reason)
    return HookResult(stdout=_inject("PreToolUse", reason + " (shadow: chỉ nhắc, lệnh vẫn chạy.)"))


def coordinator_context(ctx: Context) -> HookResult:
    """Inject the coordinator contract at session start and the task board on every prompt. Workers get nothing."""
    if coordinator.role_for(_cwd(ctx)) != "coordinator" or ctx.manifest is None:
        return HookResult()
    event = str(ctx.payload.get("hook_event_name") or "SessionStart")
    if event == "SessionStart":
        data = state.load(ctx.root, ctx.session)
        _remember_permission_mode(ctx, data)
        state.save(ctx.root, ctx.session, data)
        if _dispatch(ctx) == "subagent":
            closed = subagents.sweep(ctx.root, ctx.session, ctx.payload.get("source"))
            if closed:
                ctx.note(guard="subagent-ledger", kind="swept", applied=False,
                         detail={"closed": [{"id": entry.id, "outcome": entry.outcome} for entry in closed[:20]]})
    else:
        # prompt-reset owns the session state on UserPromptSubmit; both hooks may run at once, so only the mode file is written here.
        _remember_permission_mode(ctx, None)
    board, error = coordinator.read_board(ctx.root, session=ctx.session)
    text = coordinator.board_context(board, error)
    if event == "UserPromptSubmit":
        user_text = coordinator.split_orca_pointer(str(ctx.payload.get("prompt") or ""))
        if user_text is not None:
            ctx.note(guard="coordinator-context", kind="prompt-collision", applied=False, detail={"user_chars": len(user_text)})
            text = coordinator.collision_context(user_text) + "\n" + text
    if event == "SessionStart":
        auto = autodecide.effective(ctx.root, ctx.manifest.auto_decide).enabled
        text = coordinator.contract(ctx.manifest.python_src, auto_decide=auto, dispatch=_dispatch(ctx)) + "\n" + text
    ctx.note(guard="coordinator-context", kind="injected", applied=False, detail={"event": event, "board_lines": len(board), "error": error})
    return HookResult(stdout=_inject(event, text))


def coordinator_heartbeat(ctx: Context) -> HookResult:
    """Keep a mailbox wake-up that holds only heartbeats from costing the coordinator a turn.

    Orca types "You have N orchestration message(s). Run `orca orchestration check --run <run>`." into the coordinator's
    terminal whenever its mailbox gets mail, heartbeats included, and each one started a full turn that only read
    "alive". When the prompt is only that line and every unread message of the Run is a `heartbeat` (from a worker
    started before workers were told to stop sending them, `orca_cli.NO_HEARTBEAT`), they are acknowledged and the
    prompt is blocked (`decision: block`), so no model turn runs. Anything else unread (worker_done, question,
    escalation, ...), the user's own text in the prompt, a worker session, or any Orca failure lets the prompt through
    unchanged (fail open). In `shadow` nothing is acknowledged or blocked; the decision is only recorded.
    """
    prompt = str(ctx.payload.get("prompt") or "")
    if not coordinator.orca_pointer_only(prompt) or coordinator.role_for(_cwd(ctx)) != "coordinator":
        return HookResult()
    run = coordinator.pointer_run(prompt)
    if run is None:
        orca_cli.use_stored_run(ctx.root)
    enforce = ctx.mode == "enforce"
    try:
        count = orca_cli.ack_heartbeats(ctx.root, run, apply=enforce)
    except orca_cli.OrcaError as error:
        ctx.note(guard="coordinator-heartbeat", kind="orca-error", applied=False, detail={"run": run, "error": str(error)[:300]})
        return HookResult()
    if count is None:
        ctx.note(guard="coordinator-heartbeat", kind="passed", applied=False, detail={"run": run})
        return HookResult()
    if not enforce:
        ctx.note(guard="coordinator-heartbeat", kind="would-block", applied=False, detail={"run": run, "heartbeats": count})
        return HookResult()
    ctx.note(guard="coordinator-heartbeat", kind="blocked", applied=True, detail={"run": run, "heartbeats": count})
    return HookResult(stdout=json.dumps({"decision": "block", "reason": f"heartbeat only, acked ({count})"}))


def subagent_ledger(ctx: Context) -> HookResult:
    """Record a subagent's assignment, start, result and its session's end. Never blocks.

    The ledger is written only with `dispatch: subagent`. In both modes, a coordinator's SessionEnd starts the background
    watcher when a finished Orca worker may still need cleanup or release (`watcher.after_session`).
    """
    if ctx.payload.get("hook_event_name") == "SessionEnd" and coordinator.role_for(_cwd(ctx)) == "coordinator":
        from coding_agent import watcher

        try:
            watcher.after_session(ctx.root, session=ctx.session)
        except Exception as error:  # noqa: BLE001 - a session that ends must not fail over its cleanup
            ctx.note(guard="worker-watch", kind="start-failed", applied=False, detail={"error": f"{type(error).__name__}: {error}"[:300]})
    if _dispatch(ctx) != "subagent":
        return HookResult()
    subagents.record_event(ctx.root, ctx.payload)
    return HookResult()


def _turn_context(ctx: Context) -> str:
    """The user's latest prompt and the agent's latest text in this turn, for Fable to decide with."""
    path = ctx.payload.get("transcript_path")
    if not path or ctx.manifest is None:
        return ""
    turn = transcript.read_turn(_path(path), ctx.manifest.memory.change_tools)
    parts = [f"Prompt gần nhất của người dùng: {turn.prompt}" if turn.prompt else "",
             f"Trả lời gần nhất của agent: {turn.response}" if turn.response else ""]
    return "\n".join(part for part in parts if part)[-autodecide.CONTEXT_CHARS:]


def auto_decide(ctx: Context) -> HookResult:
    """With auto-decide on, an AskUserQuestion waits in a countdown window; when nobody answers, the agent decides.

    The user switched this on, so it acts in `shadow` too: the mode only turns the hook off. A window that cannot
    open leaves the question to the host, never a choice the user did not see.
    """
    if ctx.payload.get("tool_name") != "AskUserQuestion" or os.environ.get(autodecide.NESTED_ENV):
        return HookResult()
    settings = autodecide.effective(ctx.root, ctx.manifest.auto_decide if ctx.manifest is not None else None)
    if not settings.enabled:
        return HookResult()
    tool_input = ctx.payload.get("tool_input") if isinstance(ctx.payload.get("tool_input"), dict) else {}
    decision = autodecide.decide(tool_input, settings, _turn_context(ctx))
    if decision.answers is None:
        ctx.note(guard="auto-decide", kind="auto-decide-fallback", applied=False, detail=decision.detail)
        return HookResult()
    kind = "answered-by-user" if decision.by == "user" else "auto-decided"
    ctx.note(guard="auto-decide", kind=kind, applied=True, detail=decision.detail)
    return HookResult(stdout=autodecide.hook_output(tool_input, decision.answers, decision.note))


def update_check_hook(ctx: Context) -> HookResult:
    """At session start, remind the user once per interval that upstream coding-agent moved past the installed commit.

    Never blocks and never installs: the output is one line for the user (`systemMessage`) and the same line as
    context for the agent. Worker sessions get nothing; every failure leaves the session as it was. Only a read of
    upstream and a reminder are logged, so a session served from the cache adds no event.
    """
    if ctx.payload.get("source") not in (None, "startup", "resume") or coordinator.role_for(_cwd(ctx)) == "worker":
        return HookResult()
    settings = ctx.manifest.update_check if ctx.manifest is not None else UpdateCheck()
    result = update_check.check(ctx.root, settings)
    if result.message or result.detail.get("fetched"):
        ctx.note(guard="update-check", kind=result.kind, applied=False, detail=result.detail)
    if result.message is None:
        return HookResult()
    event = str(ctx.payload.get("hook_event_name") or "SessionStart")
    return HookResult(stdout=json.dumps({"systemMessage": result.message,
                                         "hookSpecificOutput": {"hookEventName": event, "additionalContext": result.message}}, ensure_ascii=False))


REGISTRY: dict[str, Callable[[Context], HookResult]] = {
    "orca-guard": orca_guard,
    "loop-guard": loop_guard,
    "prompt-reset": prompt_reset,
    "stop-gate": stop_gate,
    "pre-compact": pre_compact,
    "session-restore": session_restore,
    "coordinator-guard": coordinator_guard,
    "coordinator-context": coordinator_context,
    "coordinator-board": coordinator_context,
    "coordinator-heartbeat": coordinator_heartbeat,
    "auto-decide": auto_decide,
    "subagent-assign": subagent_ledger,
    "subagent-started": subagent_ledger,
    "subagent-stopped": subagent_ledger,
    "subagent-result": subagent_ledger,
    "subagent-failed": subagent_ledger,
    "subagent-session-end": subagent_ledger,
    "update-check": update_check_hook,
}
