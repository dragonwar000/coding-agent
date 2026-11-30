"""`python -m coding_agent.cli`: the agent-facing commands for memory and reports.

- `recall <query> [-k N] [--exclude-session ID]`: search the project's Zero-Mem store.
- `stats`: how many turns and sessions the store holds.
- `report`: per guard, how many decisions were logged and how many the guard applied (FR-012).
- `forget <session-id>`: delete one session's records; the session id is required, never guessed.
- `brief --plan PLAN.md --task N`: the Global constraints and one task's Files and Interfaces (SC-005).
- `orca-create --t-id T-x --title ... --spec ...`: create an Orca task that carries the repo as `project` (FR-006).
- `orca-status --task-id ID --status S [--basis B] [--artifact PATH ...]`: apply a status under the completion rule (FR-007).
- `claim --task-id ID [--project NAME]`: refuse a task owned by another repository and log the refusal (FR-008).
- `orca-check --tasks FILE [--strict]`: report `CLAIMED-DONE BUT ABSENT`; `--strict` exits 1 when any is found (SC-002).
- `status`: this repository's Orca tasks by state, read from the live Orca CLI (FR-014, SC-001).
- `delegate --title ... --spec ... --model sonnet|opus [--agent claude|codex] [--verify CMD ...] [--t-id T-x] [--repo PATH] [--base-branch REF] [--permission-mode M]`: create a task and start an Orca worker on it
  in its own worktree (coordinator). `--repo` names the git repository the worktree is created in; a root outside git requires it.
  `--model` starts the worker on that model (`claude --model M`, `codex -m M`; another agent ignores it, logged as
  `guard: model`, `kind: not-applied`). A claude worker must have one, `sonnet` or `opus` (a full model id is taken
  too): without it the command is refused, unless `CODING_AGENT_WORKER_MODEL` names the model for every claude worker.
  A codex worker without it starts on its default. The output names the model. `--verify` (repeatable) are the
  commands the worker session's stop-gate runs; a task without any is `skipped` and never blocked.
- `board`: the task board the coordinator sees on each prompt.
- `worker-start --task-id ID --model sonnet|opus [--agent A] [--verify CMD ...] [--repo PATH] [--base-branch REF] [--permission-mode M]`: start a worker on an existing task, recorded as a worker worktree.
  A Claude worker runs in the coordinator session's permission mode (`default`, `acceptEdits`, `plan`, `bypassPermissions`):
  `--permission-mode`, else `CODING_AGENT_WORKER_PERMISSION_MODE`, else the mode the hooks last recorded in
  `.coding-agent/state/permission-mode` (under `--root`, else `$CLAUDE_PROJECT_DIR`, the working directory, or a parent
  of `--root`). Without one, or for another agent, the worker starts as the agent's default.
  The mode a worker started in is logged in `.coding-agent/events.jsonl` (`guard: permission-mode`, `kind: worker-started`).
- `worker-adopt --worktree PATH`: record a worktree started outside coding-agent as a worker's, so its session is not treated as the coordinator,
  and link the coordinator's untracked install (`harness/`, `integration.yaml`, `.claude/settings.json`, ...) into it (`worktree_links`).
- `worker-kick --task-id ID`: record the task's worktree as a worker's, link the install into it as `worker-adopt` does, and send the kick-off to
  its terminal, for a worker that never received its task.
- `worker-resume [--task-id ID ...] [--dry-run] [--watch [--interval SECONDS]]`: find the Run's workers that stopped at an
  empty prompt under a transient API error (lost network, overloaded API, rate limit) and send each one line to go on,
  once the API host answers on TCP 443 (`CODING_AGENT_API_HOST`, default `api.anthropic.com`). `--dry-run` only prints;
  `--watch` repeats every `--interval` seconds (default 60) and prints a line when a worker's state changes. Exits 0
  when there is nothing to do. The board runs the same step each turn; `CODING_AGENT_AUTO_RESUME=off` turns that off.
  The same scan reminds a silent worker (task `dispatched`, screen idle and unchanged for `CODING_AGENT_SILENT_MINUTES`,
  default 10, and no `worker_done` in the inbox) through `orca orchestration send` and its terminal, twice at most;
  `--dry-run` lists stalled and silent workers alike.
- `worker-sweep [--dry-run]`: one pass of `release.sweep`: end the agent sessions of finished workers whose report was
  acknowledged and that have been idle for the grace period, keeping their worktrees. `--dry-run` prints each decision
  and ends nothing. `CODING_AGENT_AUTO_RELEASE=off` turns it off.
- `worker-watch [--task-id ID ...] [--interval SECONDS]`: the death watcher (`watcher.py`). Every `--interval` seconds
  (default 60) it runs the `worker-resume` scan (Orca CLI reads, no model, the same resumes and reminders) and reports a
  worker that is dead or stuck for good to the coordinator with ONE `escalation` (`worker dead: <task title>`, task and
  dispatch ids, the reason, the last screen lines), once per dispatch (`kind: death` in `.coding-agent/resumes.jsonl`).
  Dead or stuck: its terminal or agent process is gone, its screen shows an API error a retry does not fix, a transient
  error stays after the last resume, or it stays silent after the last reminder with no open question in Orca (a worker
  waiting on its `ask` is neither reminded nor reported); seen on two scans in a row. A report Orca refuses for good
  (such as `worker_identity_changed`) is sent once more without its ids, then recorded once and never sent again; a
  transient failure is tried again after 5 minutes, doubling up to 30. A scan that
  fails is printed and the loop goes on; 5 failed scans in a row send one `worker-watch failing` escalation. A worker whose spinner runs with no transcript
  write or screen change for `CODING_AGENT_STUCK_MINUTES` (default 20, `off` disables) gets one `worker stuck: <task
  title>` escalation per episode; it is never interrupted or marked dead. Each report can also run the manifest's
  optional `notify` command (off by default, argv only, event in `CODING_AGENT_NOTIFY_*`). Exits when
  no unsettled, unreported dispatch is left. Liveness comes from the terminal, never from heartbeats, which workers no
  longer send. `delegate`, `plan-next` and the board start it in the background when none runs for the Run (output in
  `.coding-agent/worker-watch.log`); `CODING_AGENT_WORKER_WATCH=off` turns that off.
- `worker-settle --task-id ID --basis B [--artifact PATH ...]`: abandon the task's active dispatch and mark it completed, once the coordinator
  has checked the result; for a worker whose `worker_done` Orca rejected.
- `worktree-list`: worker worktrees whose task settled and that still hold work, and what removing each would lose.
- `worktree-clean (--task-id ID ... | --all) [--discard --yes]`: remove them. Without `--discard` only merged, clean
  worktrees go and nothing needs confirming; `--discard` also removes unmerged or uncommitted work, so it needs `--yes`
  after the user confirmed.
- After `plan-next`, `plan-status`, `inbox`, `delegate` and `worktree-list`, merged, clean worktrees of settled workers
  are removed without asking (`cleanup.auto_clean`), one `auto-clean: removed <name> (<task>)` line each; so are the
  clean worktrees of workers whose `worker-start` failed. Each worker's task is read in the Run it was dispatched in.
  `CODING_AGENT_AUTO_CLEAN=off` turns that off. An auto-clean error, a Run whose task list cannot be read (its
  worktrees are skipped, the other Runs' are still cleaned) and a worker terminal that cannot be closed are each an
  `auto-clean: warning:` line and do not change the exit code.
- `inbox [--ack [--task-id ID ...]]`: worker reports the coordinator has not handled; `--ack` acknowledges them and prints
  each one (task, repository, subject). With `--task-id` (repeatable) only those tasks' reports are acknowledged.
  Without `--ack` it first prints the worker questions nobody answered, each with its `orca orchestration reply` command.
  Without `--run`, the inbox follows the Run Orca has bound to this terminal (`orca_cli.sync_bound_run`); the shared
  `.coding-agent/orca-run` is not rewritten.
- The board, `inbox`, auto-clean and `roots-list` read the coordinator's directory and every repository it delegated
  into with `--root` (`orca_cli.all_roots`): a directory in the coordinator's tree (at most `orca_cli.SCAN_DEPTH` levels,
  not inside a child repository) that holds `.coding-agent/links.jsonl` is found on each read; a repository outside the
  tree is kept in the coordinator's `.coding-agent/roots.json`, which `delegate` and `plan-next` with such a `--root`
  write (the coordinator's directory is `$CLAUDE_PROJECT_DIR`, else the working directory).
- A task of the Run that no known link ledger owns (delegated before `roots.json` existed) makes the board, `inbox` and
  auto-clean look its repository up from Orca's worker records and register it (`roots.discover`).
- `roots-list`: the repositories `all_roots` reads, each with where it comes from (`own`, `tree`, `roots.json`).
- `roots-add PATH...`: register repositories outside the tree by hand. Both act on `--root`, else the coordinator's directory.
- `run-init --objective TEXT`: create an Orca Run from this terminal and store it in `.coding-agent/orca-run`.
- `plan-apply FILE`, `plan-next FILE [--max N] [--permission-mode M]`, `plan-status FILE`: a task graph with dependencies (see `plan.py`);
  a node's `model:` and `verify:` go to its worker as `--model` and `--verify` do. A node whose worker is claude must
  have `model:` (same rule as `--model`), else the plan is refused; `plan-next` prints each started worker's model.
- `auto-decide [on|off|status] [--timeout N] [--fable|--no-fable] [--fable-timeout N]`: turn auto-decide on or off and set how
  long a question to the user waits (10 to 3600 s) before Fable or the suggested option decides it. Stored in
  `.coding-agent/state/auto-decide.json`, which wins over `auto_decide:` in integration.yaml.
- `wiki-sync [--check|--mark-synced|--flags-for PAGES] [--root DIR] [--wiki-dir DIR] [--json]`: the code→wiki anchor
  (`wiki/sync.py`). `--check` exits 0 when no code changed since the anchor, 3 on drift, 2 without a valid anchor.
- `wikieval [--root DIR] [--evals-dir DIR] [--outputs FILE] [--check|--write-baseline|--self-test]`: the wiki goldens
  eval suite (`wiki/evaluate.py`); the baseline defaults to `<root>/harness/metrics/eval-baseline.json`.
  Both take their own options after the command name and touch neither Orca nor the memory store.
- `skills-install`: fetch the skills `integration.yaml` pins (`skills:`) and copy them into the hosts' skill directories,
  as step 6 of the installer does (`skills.py`), for the hosts in `.coding-agent/installed.json`. A copy at the pin is
  left alone; a failed download is a warning and exits 1. It runs even when `CODING_AGENT_SKILLS=off` is set.
- `coordinator.dispatch` defaults to `subagent`; the coordinator's manifest decides, else the one of `--root`. In that
  mode `delegate`, `worker-start`, `plan-apply` and `orca-create` are refused (exit 2) and touch nothing in Orca.
  `plan-next` prints the ready nodes with their specs for the Agent tool, and `plan-next` and `plan-status` read node
  states from the subagent ledger (`subagents.py`): a subagent whose description starts with `<node id>:` works on that
  node. A node whose Orca task was applied before the switch keeps its Orca state. The commands for workers already
  dispatched (`inbox`, `worker-resume`, `worker-watch`, `worker-settle`, `worktree-list`, `worktree-clean`) still work.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import sys
from pathlib import Path

import os
import uuid

from coding_agent import autodecide, cleanup, coordinator, events, orca, orca_cli, release, resume, roots, subagents, watcher
from coding_agent import plan as plan_graph
from coding_agent.brief import BriefError, brief
from coding_agent.hooks import utf8_output
from coding_agent.manifest import ManifestError, auto_decide_from, load
from coding_agent.memory import zeromem
from coding_agent.wiki import evaluate as wiki_eval
from coding_agent.wiki import sync as wiki_sync


def _root(path: str | None) -> Path:
    return Path(path).resolve() if path else Path.cwd().resolve()


def _store(root: Path):
    embedder = "hash"
    manifest_path = root / "integration.yaml"
    if manifest_path.exists():
        try:
            embedder = load(manifest_path).memory.embedder
        except ManifestError as error:
            raise SystemExit(f"cli: {error}") from error
    store = zeromem.store_for(root, embedder=embedder)
    zeromem.ensure_models(store)
    return store


def _status(root: Path, run: str | None) -> int:
    """Group this repository's Orca tasks by state. Tasks are attributed to a repository by the link ledger, not by Orca."""
    project = orca.project_name(root)
    owners = orca_cli.links(root)
    try:
        tasks = orca_cli.list_tasks(run)
    except orca_cli.OrcaError as error:
        print(f"status: {error}", file=sys.stderr)
        return 1
    mine = [{**task, "project": owners[str(task.get("id"))]} for task in tasks if owners.get(str(task.get("id"))) == project]
    groups = orca.reconcile(mine, project=project)
    view = {
        name: [{"id": t.get("id"), "title": t.get("task_title") or t.get("title"), "status": t.get("status"), "basis": orca.basis_of(t)} for t in items]
        for name, items in groups.items()
    }
    print(json.dumps({"project": project, "counts": {name: len(items) for name, items in view.items()}, "tasks": view}, indent=2, ensure_ascii=False))
    return 0


def _target_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--repo", help="git repository the worker's worktree is created in, relative to the root or absolute (required when the root is not a git repository)")
    command.add_argument("--base-branch", help="ref the worktree starts from (default: the target repository's HEAD)")


def _task_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--model", help="the worker's model: sonnet (easy or ordinary work) or opus (hard or high-risk work), or a full model id "
                              "(claude --model, codex -m). Required for a claude worker unless CODING_AGENT_WORKER_MODEL is set; "
                              "another agent defaults to its own")
    command.add_argument("--verify", action="append", default=[], metavar="CMD",
                         help="a command the worker's stop-gate runs before its turn may end (repeatable; none: verification is skipped)")


def _permission_option(command: argparse.ArgumentParser) -> None:
    command.add_argument("--permission-mode", help="worker permission mode: default, acceptEdits, plan, bypassPermissions (default: CODING_AGENT_WORKER_PERMISSION_MODE, else the mode the hooks recorded for the coordinator's session)")


AUTO_CLEAN_AFTER = frozenset({"plan-next", "plan-status", "inbox", "delegate"})
ROOT_REGISTERED = frozenset({"delegate", "plan-next"})
# Commands that act in an Orca Run. Without `--run` they use the Run Orca has bound to this terminal ahead of the
# shared `.coding-agent/orca-run` (`orca_cli.sync_bound_run`); `board` resolves it in `coordinator.read_board`.
TERMINAL_RUN = frozenset({"orca-create", "orca-status", "claim", "status", "worker-start", "worker-adopt", "worker-kick",
                          "worker-resume", "worker-watch", "worker-sweep", "worker-settle", "worktree-list", "worktree-clean", "inbox", "delegate", "plan-apply",
                          "plan-next", "plan-status"})


def _auto_clean(root: Path, run: str | None) -> None:
    """Remove merged, clean worktrees of settled workers and say so. Never fails the command it follows."""
    warnings: list[str] = []
    try:
        results = cleanup.auto_clean(root, run, warnings=warnings)
    except (orca_cli.OrcaError, OSError) as error:
        print(f"auto-clean: warning: {str(error)[:200]}", file=sys.stderr)
        return
    finally:
        for warning in warnings:
            print(f"auto-clean: warning: {warning}", file=sys.stderr)
    for item, outcome in results:
        if outcome == "removed":
            print(f"auto-clean: removed {Path(item.worktree).name} ({item.task_id})")
        else:
            print(f"auto-clean: warning: {Path(item.worktree).name} ({item.task_id}) {outcome}", file=sys.stderr)


def _inbox(args: argparse.Namespace, root: Path) -> int:
    if args.task_id and not args.ack:
        print("inbox: --task-id only goes with --ack", file=sys.stderr)
        return 2
    try:
        reports = _read_inbox(args, root)
    except orca_cli.OrcaError as error:
        bound = orca_cli.fenced_run(error) if args.run is None else None
        if not bound or bound == orca_cli.run_id(None):
            raise
        note = orca_cli.adopt_run(root, bound)
        if note:
            print(f"inbox: {note}", file=sys.stderr)
        reports = _read_inbox(args, root)
    roots.discover(root, [str(report.get("task_id") or "") for report in reports], args.run)
    known = orca_cli.all_roots(root)
    owners, plans, home = coordinator.repo_owners(known), coordinator.plan_ids(known), orca.project_name(root)
    if not args.ack:
        try:
            asking = coordinator.question_lines(orca_cli.worker_activity(args.run), owners, home, orca_cli.run_id(args.run))
        except orca_cli.OrcaError as error:
            asking = [f"inbox: worker questions unreadable: {str(error)[:160]}"]
        lines = coordinator.report_lines(reports, plans, owners, home)
        print("\n".join(asking + (lines[:-1] if lines else ["inbox: no worker reports"])))
        return 0
    for report in reports:
        name = coordinator.report_name(report, plans, owners, home, always_repo=True)
        print(f"  - {name}: {report.get('outcome') or report.get('type')} — {report.get('subject', '')}")
    scope = f" of {', '.join(args.task_id)}" if args.task_id else ""
    print(f"inbox: acknowledged {len(reports)} report(s){scope}" if reports else f"inbox: no worker reports{scope} to acknowledge")
    return 0


def _roots(args: argparse.Namespace) -> int:
    coordinator_dir = _root(args.root) if args.root else orca_cli.coordinator_root()
    if args.command == "roots-add":
        results = roots.add(coordinator_dir, args.paths)
        for path, outcome in results:
            print(f"{outcome}: {path}")
        if any(outcome == "tree" for _path, outcome in results):
            print("roots-add: `tree` paths are in the coordinator's tree; they are read once they hold .coding-agent/links.jsonl")
        return 1 if any(outcome == "missing" for _path, outcome in results) else 0
    listed = roots.listing(coordinator_dir)
    print(f"roots of {listed[0][0]} (tree up to {orca_cli.SCAN_DEPTH} levels, and {coordinator_dir / orca_cli.ROOTS_FILE}):")
    for path, source in listed:
        print(f"  {path} [{source}] ({len(orca_cli.links(path))} task link(s))")
    return 0


def _read_inbox(args: argparse.Namespace, root: Path) -> list[dict]:
    if args.ack and args.task_id:
        return orca_cli.ack_task_reports(root, set(args.task_id), args.run)
    if args.ack:
        return orca_cli.drop_acked(root, orca_cli.ack_reports(args.run))
    return orca_cli.drop_acked(root, orca_cli.unread_reports(args.run))


WIKI_COMMANDS = {"wiki-sync": wiki_sync.main, "wikieval": wiki_eval.main}
# With `dispatch: subagent` these would create Orca tasks or worktrees, and these two read the graph from the ledger.
SUBAGENT_REFUSED = frozenset({"delegate", "worker-start", "plan-apply", "orca-create"})
SUBAGENT_GRAPH = frozenset({"plan-next", "plan-status"})


def _subagent_dispatch(args: argparse.Namespace, root: Path) -> int | None:
    """The exit code when `dispatch: subagent` answers this command without Orca, else None."""
    if args.command not in SUBAGENT_REFUSED | SUBAGENT_GRAPH:
        return None
    if subagents.command_mode(root, orca_cli.coordinator_root()) != "subagent":
        return None
    if args.command in SUBAGENT_REFUSED:
        print(subagents.REFUSAL.format(command=args.command), file=sys.stderr)
        return 2
    try:
        nodes = plan_graph.load(args.file, default_agent=getattr(args, "agent", None))
    except (plan_graph.PlanError, OSError) as error:
        print(f"cli: {error}", file=sys.stderr)
        return 1
    print("\n".join(subagents.plan_lines(root, nodes, ready_specs=args.command == "plan-next", run=args.run)))
    return 0


def main(argv: list[str] | None = None) -> int:
    utf8_output()
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in WIKI_COMMANDS:
        # The wiki tools parse their own options (their --root is the project the wiki belongs to).
        return WIKI_COMMANDS[argv[0]](argv[1:])
    parser = argparse.ArgumentParser(prog="coding_agent.cli")
    parser.add_argument("--root", help="project root (default: current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    recall = sub.add_parser("recall", help="search the project's memory")
    recall.add_argument("query")
    recall.add_argument("-k", type=int, default=5)
    recall.add_argument("--exclude-session")

    sub.add_parser("stats", help="turns and sessions in the project's memory")
    sub.add_parser("report", help="guard decisions from the event log")
    forget = sub.add_parser("forget", help="delete one session from the project's memory")
    forget.add_argument("session_id")

    plan = sub.add_parser("brief", help="the brief for one PLAN task")
    plan.add_argument("--plan", required=True, type=Path)
    plan.add_argument("--task", required=True, type=int)

    create = sub.add_parser("orca-create", help="create an Orca task for this repository")
    create.add_argument("--t-id", required=True)
    create.add_argument("--title", required=True)
    create.add_argument("--spec", required=True)
    create.add_argument("--run", help="Orca Run id (default: CODING_AGENT_ORCA_RUN or the CLI's bound Run)")

    status = sub.add_parser("orca-status", help="set an Orca task's status under the completion rule")
    status.add_argument("--task-id", required=True)
    status.add_argument("--status", required=True)
    status.add_argument("--basis")
    status.add_argument("--artifact", action="append", default=[])
    status.add_argument("--run")

    claim = sub.add_parser("claim", help="claim an Orca task for this repository")
    claim.add_argument("--task-id", required=True)
    claim.add_argument("--project")

    listing = sub.add_parser("status", help="this repository's Orca tasks by state")
    listing.add_argument("--run")
    sub.add_parser("board", help="the task board the coordinator sees")
    start = sub.add_parser("worker-start", help="start a worker on an existing task")
    start.add_argument("--task-id", required=True)
    start.add_argument("--agent")
    start.add_argument("--run")
    _target_options(start)
    _permission_option(start)
    _task_options(start)
    adopt = sub.add_parser("worker-adopt", help="record an existing worktree as a worker's")
    adopt.add_argument("--worktree", required=True, type=Path)
    adopt.add_argument("--task-id", default="adopted")
    kick = sub.add_parser("worker-kick", help="send the task's worker its kick-off and record its worktree")
    kick.add_argument("--task-id", required=True)
    kick.add_argument("--run")
    resumed = sub.add_parser("worker-resume", help="resume workers that stopped on a transient API error, remind silent ones")
    resumed.add_argument("--task-id", action="append", default=[], help="only this task's worker (repeatable; default: every running worker of the Run)")
    resumed.add_argument("--dry-run", action="store_true", help="print what would be resumed or reminded and send nothing")
    resumed.add_argument("--watch", action="store_true", help="keep scanning and resume when the network is back")
    resumed.add_argument("--interval", type=float, default=resume.WATCH_INTERVAL_S, help="seconds between scans with --watch (default 60)")
    resumed.add_argument("--run")
    watching = sub.add_parser("worker-watch", help="report dead or stuck workers to the coordinator, once each, with no model")
    watching.add_argument("--task-id", action="append", default=[], help="only this task's worker (repeatable; default: every unsettled worker of the Run)")
    watching.add_argument("--interval", type=float, default=watcher.WATCH_INTERVAL_S, help="seconds between scans (default 60)")
    watching.add_argument("--run")
    swept = sub.add_parser("worker-sweep", help="end the sessions of finished, acknowledged, idle workers; worktrees stay")
    swept.add_argument("--dry-run", action="store_true", help="print each decision and end nothing")
    swept.add_argument("--run")
    settle = sub.add_parser("worker-settle", help="abandon the task's dispatch and complete the task after checking its result")
    settle.add_argument("--task-id", required=True)
    settle.add_argument("--basis", required=True, choices=sorted(orca.PROOF_BASES))
    settle.add_argument("--artifact", action="append", default=[])
    settle.add_argument("--run")
    wt_list = sub.add_parser("worktree-list", help="worker worktrees waiting for removal")
    wt_list.add_argument("--run")
    wt_clean = sub.add_parser("worktree-clean", help="remove settled workers' worktrees (only merged, clean ones unless --discard)")
    wt_clean.add_argument("--task-id", action="append", default=[])
    wt_clean.add_argument("--all", action="store_true", help="every settled worker worktree")
    wt_clean.add_argument("--yes", action="store_true", help="the user confirmed --discard")
    wt_clean.add_argument("--discard", action="store_true", help="also remove worktrees with uncommitted files or unmerged commits; that work is lost (needs --yes)")
    wt_clean.add_argument("--run")
    inbox = sub.add_parser("inbox", help="unhandled worker reports")
    inbox.add_argument("--ack", action="store_true", help="acknowledge the reports after printing them")
    inbox.add_argument("--task-id", action="append", default=[], help="with --ack: acknowledge only this task's reports (repeatable)")
    inbox.add_argument("--run")
    sub.add_parser("roots-list", help="the repositories the coordinator reads besides its own")
    roots_add = sub.add_parser("roots-add", help="register repositories outside the tree the coordinator delegated into")
    roots_add.add_argument("paths", nargs="+", type=Path)
    run_init = sub.add_parser("run-init", help="create an Orca Run from this terminal and store it")
    run_init.add_argument("--objective", required=True)
    for name, text in (("plan-apply", "create the Orca tasks of a plan graph"), ("plan-next", "start workers for the ready nodes"), ("plan-status", "show the graph and each node's state")):
        graph = sub.add_parser(name, help=text)
        graph.add_argument("file", type=Path)
        graph.add_argument("--run")
        if name == "plan-next":
            graph.add_argument("--max", type=int, default=2, help="workers to start at most (default 2)")
            graph.add_argument("--agent", help="default agent for nodes that name none")
            _permission_option(graph)

    delegate = sub.add_parser("delegate", help="create a task and start an Orca worker on it")
    delegate.add_argument("--title", required=True)
    delegate.add_argument("--spec", required=True)
    delegate.add_argument("--t-id", help="durable task id (default: a new one)")
    delegate.add_argument("--agent", help="Orca agent id (default: CODING_AGENT_WORKER_AGENT or claude)")
    delegate.add_argument("--run", help="Orca Run id (default: CODING_AGENT_ORCA_RUN or the bound Run)")
    _target_options(delegate)
    _permission_option(delegate)
    _task_options(delegate)

    check = sub.add_parser("orca-check", help="find tasks that claim completion while an artifact is missing")
    check.add_argument("--tasks", required=True, type=Path)
    check.add_argument("--strict", action="store_true")
    decide = sub.add_parser("auto-decide", help="turn auto-decide on or off, or change how long a question waits")
    decide.add_argument("action", nargs="?", choices=("on", "off", "status"), default="status")
    decide.add_argument("--timeout", type=int, help="seconds a question waits for the user (10 to 3600)")
    decide.add_argument("--fable", action=argparse.BooleanOptionalAction, default=None, help="let Fable decide when the wait runs out")
    decide.add_argument("--fable-timeout", type=int, help="seconds Fable may take (10 to 600)")
    sub.add_parser("skills-install", help="fetch the pinned skills of integration.yaml into .claude/skills and .agents/skills")
    for name, text in (("wiki-sync", "the code→wiki anchor: --check, --mark-synced, --flags-for"),
                       ("wikieval", "the wiki goldens eval suite: --check, --write-baseline, --self-test")):
        sub.add_parser(name, help=f"{text} (see `{name} --help`)", add_help=False)

    args = parser.parse_args(argv)
    root = _root(args.root)
    if args.command == "skills-install":
        return _skills_install(root)
    answered = _subagent_dispatch(args, root)
    if answered is not None:
        return answered
    orca_cli.use_stored_run(root)
    if args.command in TERMINAL_RUN and getattr(args, "run", None) is None:
        note = orca_cli.sync_bound_run(root)
        if note:
            print(f"{args.command}: {note}", file=sys.stderr)
    if args.command in ROOT_REGISTERED and orca_cli.register_root(orca_cli.coordinator_root(), root):
        print(f"roots: {root} ghi vào {orca_cli.coordinator_root() / orca_cli.ROOTS_FILE}", file=sys.stderr)
    code = _command(args, root)
    if args.command in AUTO_CLEAN_AFTER:
        _auto_clean(root, args.run)
    return code


def _skills_install(root: Path) -> int:
    from coding_agent import project_install

    try:
        lines = project_install.skills_only(root)
    except (project_install.InstallError, OSError) as error:
        print(f"skills-install: {error}", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 1 if any(line.startswith("skills: warning:") for line in lines) else 0


def _auto_decide(args: argparse.Namespace, root: Path) -> int:
    current = autodecide.effective(root, autodecide.manifest_settings(root))
    changes: dict[str, object] = {}
    if args.action in ("on", "off"):
        changes["enabled"] = args.action == "on"
    if args.timeout is not None:
        changes["timeout_s"] = args.timeout
    if args.fable is not None:
        changes["fable"] = args.fable
    if args.fable_timeout is not None:
        changes["fable_timeout_s"] = args.fable_timeout
    if changes:
        try:
            current = auto_decide_from({**asdict(current), **changes}, "auto-decide")
        except ManifestError as error:
            print(f"auto-decide: {error}", file=sys.stderr)
            return 1
        autodecide.save(root, current)
    print(json.dumps(asdict(current), ensure_ascii=False))
    return 0


def _start_watch(root: Path, run: str | None) -> None:
    """Keep the death watcher running for the Run once a worker was started; say so on stderr when it was started."""
    if watcher.ensure_running(root, run) == "started":
        print(f"worker-watch: started in the background (log: {root / watcher.LOG_FILE})", file=sys.stderr)


def _command(args: argparse.Namespace, root: Path) -> int:
    try:
        if args.command == "auto-decide":
            return _auto_decide(args, root)
        if args.command == "report":
            print(json.dumps(events.summarize(root), indent=2, ensure_ascii=False))
            return 0
        if args.command == "status":
            return _status(root, args.run)
        if args.command == "worker-start":
            agent = args.agent or os.environ.get("CODING_AGENT_WORKER_AGENT", "claude")
            dispatch = orca_cli.worker_start(root, task_id=args.task_id, agent=agent, run=args.run, repo=args.repo, base=args.base_branch,
                                             permission_mode=args.permission_mode, model=args.model, verify=tuple(args.verify))
            print(json.dumps({"task_id": args.task_id, "dispatch": dispatch, "model": orca_cli.shown_model(agent, args.model)}))
            return 0
        if args.command == "worker-adopt":
            if not args.worktree.is_dir():
                print(f"worker-adopt: {args.worktree} is not a directory", file=sys.stderr)
                return 1
            orca_cli.record_worker(root, worktree=str(args.worktree), task_id=args.task_id, dispatch="adopted")
            print(f"worker-adopt: recorded {args.worktree.resolve()}")
            prepared = orca_cli.link_worker_install(root, args.worktree.resolve(), orca_cli._repo_path(args.worktree.resolve()), task_id=args.task_id)
            linked = [item["path"] for item in prepared["links"] if item["action"] in ("symlink", "junction", "copy")]
            if linked:
                print(f"worker-adopt: linked {', '.join(linked)} from {prepared['source']} (a running agent reads them at its next start)")
            return 0
        if args.command == "worker-kick":
            outcome = orca_cli.kick_by_hand(root, task_id=args.task_id, run=args.run)
            print(json.dumps(outcome, ensure_ascii=False))
            return 0 if outcome["kicked"] else 1
        if args.command == "worker-resume":
            if args.watch:
                try:
                    resume.watch(root, args.run, task_ids=args.task_id, dry_run=args.dry_run, interval_s=max(args.interval, 1.0))
                except KeyboardInterrupt:
                    pass
                return 0
            print("\n".join(resume.main_lines(resume.scan(root, args.run, task_ids=args.task_id, dry_run=args.dry_run))))
            return 0
        if args.command == "worker-watch":
            try:
                return watcher.watch(root, args.run, task_ids=args.task_id or None, interval_s=max(args.interval, 1.0),
                                     housekeep_s=watcher.HOUSEKEEP_INTERVAL_S)
            except KeyboardInterrupt:
                return 0
        if args.command == "worker-sweep":
            outcome = release.sweep(root, args.run, session="cli", dry_run=args.dry_run)
            for label, items in (("release", outcome.released), ("wait", outcome.waiting), ("keep", outcome.kept)):
                for item in items:
                    print(f"{label}: {Path(item.worktree).name} ({item.task_id}): {item.reason}")
            if not (outcome.released or outcome.waiting or outcome.kept):
                print("worker-sweep: no finished worker with an open session")
            return 0
        if args.command == "worker-settle":
            outcome = orca_cli.settle(root, task_id=args.task_id, basis=args.basis, artifacts=tuple(args.artifact), run=args.run)
            print(json.dumps(outcome, ensure_ascii=False))
            return 0 if outcome["sent"] else 1
        if args.command in ("worktree-list", "worktree-clean"):
            if args.command == "worktree-list":
                _auto_clean(root, args.run)
                lines = cleanup.board_lines(cleanup.candidates(root, args.run))  # warnings were printed by the auto-clean above
                print("\n".join(lines[:-1]) if lines else "worktree-list: no settled worker worktree left")
                return 0
            if args.discard and not args.yes:
                print("worktree-clean: refused. --discard loses unmerged work: ask the user to confirm, then pass --yes.", file=sys.stderr)
                return 2
            warnings: list[str] = []
            found = cleanup.candidates(root, args.run, warnings=warnings)
            if not args.all and not args.task_id:
                print("worktree-clean: name the worktrees with --task-id, or pass --all.", file=sys.stderr)
                return 2
            chosen = found if args.all else [item for item in found if item.task_id in args.task_id]
            unknown = [] if args.all else [task for task in args.task_id if task not in {item.task_id for item in found}]
            for task in unknown:
                print(f"worktree-clean: {task} has no settled worker worktree", file=sys.stderr)
            results = cleanup.clean(root, chosen, discard=args.discard, warnings=warnings)
            for item, outcome in results:
                print(f"{outcome}: {Path(item.worktree).name} ({item.task_id})")
            for warning in warnings:
                print(f"worktree-clean: warning: {warning}", file=sys.stderr)
            # `--all` keeps unsafe worktrees by design; a named one that was kept, or any Orca failure, is an error.
            missed = [outcome for _item, outcome in results if outcome.startswith("failed") or (outcome.startswith("kept") and not args.all)]
            return 1 if unknown or missed else 0
        if args.command == "inbox":
            return _inbox(args, root)
        if args.command in ("roots-list", "roots-add"):
            return _roots(args)
        if args.command == "run-init":
            print(json.dumps({"run": orca_cli.run_init(root, args.objective)}))
            return 0
        if args.command in ("plan-apply", "plan-next", "plan-status"):
            nodes = plan_graph.load(args.file, default_agent=getattr(args, "agent", None))
            if args.command == "plan-apply":
                for node_id, task_id, created in plan_graph.apply(root, nodes, run=args.run):
                    print(f"{'created' if created else 'exists '} {node_id} -> {task_id}")
            elif args.command == "plan-next":
                agent = args.agent or os.environ.get("CODING_AGENT_WORKER_AGENT", "claude")
                started = plan_graph.dispatch_ready(root, nodes, default_agent=agent, run=args.run, limit=args.max,
                                                    permission_mode=args.permission_mode)
                for node_id, task_id, dispatch, model in started:
                    print(f"started {node_id} -> {task_id} ({dispatch}) [{model}]")
                if not started:
                    print("plan-next: no node is ready (dependencies open, or every node already has a worker)")
                else:
                    _start_watch(orca_cli.coordinator_root(), args.run)
            print("\n".join(plan_graph.status_lines(nodes, plan_graph.states(root, nodes, run=args.run))))
            return 0
        if args.command == "board":
            lines, error = coordinator.read_board(root)
            if error is not None:
                print(f"board: {error}", file=sys.stderr)
                return 1
            print("\n".join(lines))
            return 0
        if args.command == "delegate":
            agent = args.agent or os.environ.get("CODING_AGENT_WORKER_AGENT", "claude")
            task_id, dispatch = orca_cli.delegate(
                root,
                title=args.title,
                spec=args.spec,
                t_id=args.t_id or f"T-{uuid.uuid4().hex[:8]}",
                agent=agent,
                run=args.run,
                repo=args.repo,
                base=args.base_branch,
                permission_mode=args.permission_mode,
                model=args.model,
                verify=tuple(args.verify),
            )
            print(json.dumps({"task_id": task_id, "dispatch": dispatch, "model": orca_cli.shown_model(agent, args.model)}, ensure_ascii=False))
            _start_watch(orca_cli.coordinator_root(), args.run)
            return 0
        if args.command == "brief":
            print(brief(args.plan.read_text(encoding="utf-8"), args.task), end="")
            return 0
        if args.command == "orca-create":
            task_id = orca_cli.create_task(root, project=orca.project_name(root), t_id=args.t_id, spec=args.spec, title=args.title, run=args.run)
            print(json.dumps({"t_id": args.t_id, "task_id": task_id, "project": orca.project_name(root)}, ensure_ascii=False))
            return 0
        if args.command == "orca-status":
            outcome = orca_cli.set_status(root, task_id=args.task_id, requested=args.status, basis=args.basis, artifacts=tuple(args.artifact), run=args.run)
            print(json.dumps({"decision": outcome.decision, "sent": outcome.sent, "reason": outcome.reason}, ensure_ascii=False))
            return 0
        if args.command == "claim":
            try:
                orca_cli.claim(root, task_id=args.task_id, current_project=args.project or orca.project_name(root))
            except orca.ClaimRefused as error:
                print(f"claim: refused: {error}", file=sys.stderr)
                return 1
            print("claim: allowed")
            return 0
        if args.command == "orca-check":
            tasks = orca_cli.tasks_of(json.loads(args.tasks.read_text(encoding="utf-8")))
            findings = [f for task in tasks for f in orca.check_artifacts(task, root)]
            for finding in findings:
                print(f"{finding.code}: {finding.task} ({finding.detail})")
            print(f"orca-check: {len(findings)} finding(s) in {len(tasks)} task(s)")
            return 1 if findings and args.strict else 0
        store = _store(root)
        if args.command == "recall":
            print(json.dumps(zeromem.recall(store, args.query, top_k=args.k, exclude_session=args.exclude_session), indent=2, ensure_ascii=False))
        elif args.command == "stats":
            print(json.dumps(zeromem.stats(store), indent=2, ensure_ascii=False))
        elif args.command == "forget":
            print(json.dumps(zeromem.forget_session(store, args.session_id), indent=2, ensure_ascii=False))
    except zeromem.ZeromemError as error:
        print(f"cli: {error}", file=sys.stderr)
        return 1
    except (BriefError, orca_cli.OrcaError, plan_graph.PlanError, OSError, json.JSONDecodeError) as error:
        print(f"cli: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
