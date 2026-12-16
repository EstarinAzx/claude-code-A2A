#!/usr/bin/env python3
"""Show a relay run as one tree, and keep its rows in `claude agents` short.

  board.py <run> --root <root>                         print the run
  board.py <run> --root <root> --leg <k>               leg k starts: note it, bring up the run's progress row
  board.py <run> --root <root> --leg <k> --done "..."  leg k has settled: note what it did, clear older legs
  board.py <run> --root <root> --watch                 what the progress row runs

A leg's row leaves the list; its conversation stays, and the tree has the command that reopens it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any

from peer import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    PeerError,
    list_agents,
    normalize_root,
    remove_peer_row,
    row_id,
    run_claude,
    run_label,
    same_path,
    validate_name_part,
)

# A row's `state` when nothing runs in it and it asks for nothing. Shell rows carry no pid or status to judge by.
SETTLED = frozenset({"done", "stopped", "failed"})
ENDINGS = {
    "goal_complete": "goal reached",
    "user_stopped": "stopped by you",
    "max_legs": "leg limit reached",
    "blocked": "blocked",
    "failed": "failed",
}
QUIET_LIMIT = 12 * 3600  # seconds without a change after which the progress row ends itself
LAST_NOTE_WAIT = 120  # relay marks the run stopped before its last leg leaves its note


class Run:
    def __init__(self, root: Path, name: str) -> None:
        self.root, self.name = root, name
        self.label = run_label(root, name)
        self.state_file = root / ".claude" / "relay" / f"{name}.md"
        self.history_file = root / ".claude" / "relay" / f"{name}.legs.jsonl"
        self.specs = root / ".claude" / "peers" / name


def read_fields(path: Path) -> dict[str, str]:
    """A file's frontmatter, read loosely: a model writes these files, comments included."""
    try:
        head = path.read_text(encoding="utf-8-sig", errors="replace").split("\n---", 1)[0]
    except OSError:
        return {}
    return {key: value.split(" #", 1)[0].strip() for key, value in re.findall(r"^(\w+):(.*)$", head, re.M)}


def read_history(run: Run) -> list[dict[str, Any]]:
    """One entry per leg and session, in the order they started. For display only: nothing is decided from it."""
    try:
        lines = run.history_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    entries: dict[tuple[int, str], dict[str, Any]] = {}
    for line in lines:
        try:
            item = json.loads(line)
            key = (int(item["leg"]), str(item["session"]))
        except (ValueError, KeyError, TypeError):
            continue
        entries.setdefault(key, {}).update(item)
    return list(entries.values())


def add_history(run: Run, **item: Any) -> None:
    run.history_file.parent.mkdir(parents=True, exist_ok=True)
    with run.history_file.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(item, ensure_ascii=False) + "\n")


def one_line(text: str) -> str:
    """Notes are shown in the user's terminal: no line breaks, control or direction characters, and not long."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f​-‏ -‮⁦-⁩]", " ", text).split())[:160].strip()


def duration(entry: dict[str, Any]) -> str:
    if "started" not in entry or "ended" not in entry:
        return "-"
    minutes = int(entry["ended"] - entry["started"]) // 60
    if minutes < 1:
        return "<1m"
    return f"{minutes}m" if minutes < 60 else f"{minutes // 60}h {minutes % 60:02d}m"


def describe(run: Run, legs_shown: int | None = None) -> tuple[list[str], str]:
    """The run as a tree, and the one line that sums it up. Reads relay's files and never lists sessions."""
    state, history = read_fields(run.state_file), read_history(run)
    stopped = state.get("stop") == "true"
    number = int(state["leg"]) if state.get("leg", "").isdigit() else max((e["leg"] for e in history), default=0)
    current = None
    if not stopped:
        current = next((e for e in reversed(history) if e["leg"] == number and "did" not in e), None)
    past = sorted((e for e in history if e is not current), key=lambda e: (e["leg"], e.get("started", 0)), reverse=True)
    done = [e for e in past if "did" in e]

    items: list[tuple[str, str]] = []
    if number and not stopped:
        when = time.strftime("running since %H:%M", time.localtime(current["started"])) if current else "starting"
        items.append((f"leg{number}", when))
    for spec in sorted(run.specs.glob("*.md")):
        fields = read_fields(spec)
        tools = "read-only" if fields.get("agent") == "a2a-peer" else "full tools"
        items.append((spec.stem, f"{fields.get('model', '?')}, {tools}"))

    tree = [f"{'├─' if past or i < len(items) - 1 else '└─'} {who:<9} {what}" for i, (who, what) in enumerate(items)]
    if past:
        tree.append(f"└─ {'legs' if stopped else 'handed off'}")
        shown = past if legs_shown is None else past[: max(1, legs_shown)]
        for i, entry in enumerate(shown):
            last = i == len(shown) - 1 and len(shown) == len(past)
            tree.append(f"   {'└─' if last else '├─'} leg{entry['leg']:<5} {duration(entry):>8}   {entry.get('did', 'no note')}")
            tree.append(f"   {' ' if last else '│'}             claude --resume {entry['session']}")
        if len(shown) < len(past):
            tree.append(f"   └─ {len(past) - len(shown)} earlier, in {run.history_file.name}")

    last_note = f" · last: {done[0]['did']}" if done else ""
    if stopped:
        count = f"{len(done)} leg{'' if len(done) == 1 else 's'} done"
        return tree, f"{ENDINGS.get(state.get('stop_reason', ''), 'stopped')} · {count}{last_note}"
    if not number:
        return tree, f"{len(items)} peer{'' if len(items) == 1 else 's'}"
    return tree, f"leg {number} · " + (f"{len(done)} done{last_note}" if done else "nothing handed off yet")


def own_session(run: Run, leg: int) -> str:
    """This session's id. SKILL.md's one-liner for nested hosts unsets it, and then the leg's own row has it."""
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if session:
        return session
    rows = [r for r, n in leg_rows(run, list_agents(run.root)) if n == leg and r.get("state") not in SETTLED]
    if len(rows) != 1:
        raise PeerError("CLAUDE_CODE_SESSION_ID is not set, and no single live row is this leg's", EXIT_ERROR)
    return str(rows[0].get("sessionId"))


def in_project(row: dict[str, Any], root: Path) -> bool:
    """In the root, or in a worktree Claude Code moved a background session into."""
    cwd = row.get("cwd")
    if row.get("kind", "background") != "background" or not cwd:
        return False
    return same_path(cwd, root) or any(same_path(parent, root / ".claude" / "worktrees") for parent in Path(cwd).parents)


def leg_rows(run: Run, rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], int]]:
    """This run's legs in this project. The label in front is for people; a renamed folder must not hide a leg."""
    wanted = re.compile(rf"[^/]+/{re.escape(run.name)}/leg(\d+)")
    found = ((row, wanted.fullmatch(str(row.get("name")))) for row in rows if in_project(row, run.root))
    return [(row, int(match[1])) for row, match in found if match]


def start_progress_row(run: Run, rows: list[dict[str, Any]]) -> None:
    wanted = re.compile(rf"[^/]+/{re.escape(run.name)}")
    mine = [row for row in rows if in_project(row, run.root) and wanted.fullmatch(str(row.get("name")))]
    if any(row.get("state") not in SETTLED for row in mine):
        return
    for row in mine:
        remove_peer_row(run.root, row_id(row))
    command = shlex.join([sys.executable, os.path.abspath(__file__), run.name, "--root", str(run.root), "--watch"])
    proc = run_claude("claude", ["--bg", "--name", run.label, "--exec", command], run.root)
    if proc.returncode != 0:
        raise PeerError("progress row not started: " + one_line(proc.stderr or proc.stdout), EXIT_ERROR)


def leg_starts(run: Run, leg: int) -> None:
    history, session = read_history(run), own_session(run, leg)
    if leg == 1 and any("did" in entry for entry in history):  # a new run on a used name
        run.history_file.unlink()
        history = []
    if not any((e["leg"], e["session"]) == (leg, session) for e in history):
        add_history(run, leg=leg, session=session, started=time.time())
    start_progress_row(run, list_agents(run.root))


def leg_settles(run: Run, leg: int, did: str) -> None:
    add_history(run, leg=leg, session=own_session(run, leg), ended=time.time(), did=one_line(did) or "no note")
    known = {(e["leg"], e["session"]) for e in read_history(run)}
    for row, number in leg_rows(run, list_agents(run.root)):
        # `state` is a model's judgement and can call a finished, idle leg "working"; "blocked" is asking the user.
        resting = row.get("state") in SETTLED or (row.get("state"), row.get("status")) == ("working", "idle")
        if number >= leg or not resting:
            continue
        session = str(row.get("sessionId"))
        if (number, session) not in known:
            add_history(run, leg=number, session=session, started=row.get("startedAt", 0) / 1000)
        proc = remove_peer_row(run.root, row_id(row))
        if proc.returncode != 0:
            print(f"{row.get('name')} stays listed: {one_line(proc.stderr or proc.stdout)}", file=sys.stderr)


def print_run(run: Run) -> None:
    tree, summary = describe(run)
    print("\n".join([f"{run.label}   {run.root}", "", *tree, "", summary]))


def styled(number: int, line: str) -> str:
    """The title bold, the hint and the reopening commands dim."""
    code = 1 if number == 0 else 2 if number == 1 or "claude --resume " in line else 0
    return f"\x1b[{code}m{line}\x1b[0m\n"


def watch(run: Run) -> None:
    """The progress row. `claude agents` shows its newest line, and takes a line without a newline for a question."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    tick = float(os.environ.get("A2A_BOARD_TICK", "2"))
    drawn: Any = None
    content: Any = None
    changed_at, stopped_at, missing = time.monotonic(), None, 0
    while True:
        missing = 0 if run.state_file.is_file() else missing + 1
        width, height = shutil.get_terminal_size((100, 30))
        tree, summary = describe(run, legs_shown=(height - 12 - len(list(run.specs.glob("*.md")))) // 2)
        if (tree, summary) != content and not missing:
            content, changed_at = (tree, summary), time.monotonic()
        tree, summary = content or (tree, summary)
        page = [f"{run.label}   {run.root}", "Ctrl+Z goes back to the list", "", *tree]
        frame = (page, summary, width, height)
        if frame != drawn:
            drawn = frame
            sys.stdout.write("\x1b[2J\x1b[H" + "".join(styled(i, line[: width - 1]) for i, line in enumerate(page)) + "\n")
        else:
            sys.stdout.write("\x1b[A\r\x1b[2K")  # same line again, in place: the row stays "Working"
        sys.stdout.write(summary[: width - 1] + "\n")
        sys.stdout.flush()

        if read_fields(run.state_file).get("stop") == "true":
            stopped_at = stopped_at or time.monotonic()
            history = read_history(run)
            if (history and "did" in history[-1]) or time.monotonic() - stopped_at > LAST_NOTE_WAIT:
                return
        else:
            stopped_at = None
        if missing >= 5 or time.monotonic() - changed_at > QUIET_LIMIT:
            return
        time.sleep(tick)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="board.py", description="Show a relay run and keep its rows tidy.")
    parser.add_argument("run", help="Run name: the relay slug, and the folder name under .claude/peers/")
    parser.add_argument("--root", required=True, help="Project root directory")
    parser.add_argument("--leg", type=int, help="This session's leg number")
    parser.add_argument("--done", metavar="NOTE", help="With --leg: the leg has settled; what it did, in one line")
    parser.add_argument("--watch", action="store_true", help="Keep showing the run; what the progress row runs")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    try:
        validate_name_part(args.run, "run")
        run = Run(normalize_root(args.root), args.run)
        if args.done is not None and args.leg is None:
            raise PeerError("--done needs --leg", EXIT_USAGE)
        if not (run.state_file.is_file() or run.specs.is_dir()):
            raise PeerError(f"no run {args.run!r} under {run.root}", EXIT_USAGE)
        if args.watch:
            watch(run)
            return EXIT_OK
        if args.leg is not None and args.done is None:
            leg_starts(run, args.leg)
        elif args.leg is not None:
            leg_settles(run, args.leg, args.done)
        print_run(run)
        return EXIT_OK
    except PeerError as exc:
        print(one_line(exc.message), file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        print(one_line(f"OS error: {exc}"), file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
