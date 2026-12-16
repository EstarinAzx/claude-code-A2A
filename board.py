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

sys.dont_write_bytecode = True  # the next import would leave a __pycache__ in the user's skills folder

from peer import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    NAME_PART_RE,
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
    "max_legs": "main limit reached",
    "blocked": "blocked",
    "failed": "failed",
}
QUIET_LIMIT = 12 * 3600  # seconds without a change after which the progress row ends itself
LAST_NOTE_WAIT = 120  # relay marks the run stopped before its last leg leaves its note


def state_paths(root: Path, name: str) -> tuple[Path, Path]:
    return root / "docs" / "relay" / f"{name}.md", root / ".claude" / "relay" / f"{name}.md"


def state_path(root: Path, name: str) -> Path | None:
    """Relay's state file for this run: docs/relay/ or .claude/relay/, whichever was written last."""
    valid = [p for p in state_paths(root, name) if "body" in read_fields(p)]
    # max() keeps the first item on a tie, so docs/relay/ wins when mtimes match.
    return max(valid, key=lambda p: p.stat().st_mtime_ns) if valid else None


class Run:
    def __init__(self, root: Path, name: str) -> None:
        self.root, self.name = root, name
        self.label = run_label(root, name)
        self.state_file = state_path(root, name)
        self.history_file = self.state_file.parent / f"{name}.legs.jsonl" if self.state_file else None


def read_fields(path: Path | None) -> dict[str, str]:
    """A file's frontmatter, read loosely: a model writes these files, comments included."""
    if path is None:
        return {}
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            head = "\n".join(lines[1:i])
            return {key: value.split(" #", 1)[0].strip() for key, value in re.findall(r"^(\w+):(.*)$", head, re.M)}
    return {}


def peer_specs(run: Run, state: dict[str, str]) -> list[Path]:
    """Spec files for this run: the folder named last in state's `peers:`, `<run>` if absent, or none for `null`."""
    raw = state.get("peers")
    if raw is None:
        folder = run.name
    else:
        val = raw.strip("\"'").rstrip("/\\")
        folder = val.replace("\\", "/").rsplit("/", 1)[-1]
        if not val or val.lower() == "null" or not NAME_PART_RE.fullmatch(folder):
            return []
    return sorted((run.root / ".claude" / "peers" / folder).glob("*.md"))


def read_history(run: Run) -> list[dict[str, Any]]:
    """One entry per leg and session, in the order they started."""
    if run.history_file is None:
        return []
    try:
        lines = run.history_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: dict[tuple[int, str], dict[str, Any]] = {}
    for line in lines:
        try:
            item = json.loads(line)
            key = (int(item["leg"]), str(item["session"]))
        except (ValueError, KeyError, TypeError):
            continue
        if "started" in item:  # closed, then picked up again in the same chat
            entries.pop(key, None)
        entries.setdefault(key, {}).update(item)
    return list(entries.values())


def add_history(run: Run, **item: Any) -> None:
    assert run.history_file is not None
    run.history_file.parent.mkdir(parents=True, exist_ok=True)
    with run.history_file.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(item, ensure_ascii=False) + "\n")


def one_line(text: str) -> str:
    """Notes are shown in the user's terminal: no line breaks, control or direction characters, and not long."""
    return " ".join(re.sub("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069]", " ", text).split())[:160].strip()


def duration(entry: dict[str, Any]) -> str:
    if "started" not in entry or "ended" not in entry:
        return "-"
    minutes = int(entry["ended"] - entry["started"]) // 60
    if minutes < 1:
        return "<1m"
    return f"{minutes}m" if minutes < 60 else f"{minutes // 60}h {minutes % 60:02d}m"


def entry_time(entry: dict[str, Any]) -> float:
    when = entry.get("started") if entry.get("started") is not None else entry.get("ended")
    return 0 if when is None else when


def describe(run: Run, legs_shown: int | None = None, state: dict[str, str] | None = None) -> tuple[list[str], str]:
    """The run as a tree, and the one line that sums it up. Reads relay's files and never lists sessions."""
    state, history = (read_fields(run.state_file) if state is None else state), read_history(run)
    stopped = state.get("stop") == "true"
    number = int(state["leg"]) if state.get("leg", "").isdigit() else max((e["leg"] for e in history), default=0)
    ordered = [e for _, e in sorted(enumerate(history), key=lambda p: (p[1]["leg"], entry_time(p[1]), p[0]), reverse=True)]
    current = None if stopped else next((e for e in ordered if e["leg"] == number and "did" not in e), None)
    past = [e for e in ordered if e is not current]
    done = [e for e in past if "did" in e]

    items: list[tuple[str, str]] = []
    if number and not stopped:
        when = time.strftime("started %Y-%m-%d %H:%M", time.localtime(current["started"])) if current else "starting"
        items.append((f"main{number}", when))
    for spec in peer_specs(run, state):
        fields = read_fields(spec)
        tools = "read-only" if fields.get("agent") == "a2a-peer" else "full tools"
        items.append((spec.stem, f"{fields.get('model', '?')}, {tools}"))

    tree = [f"{'├─' if past or i < len(items) - 1 else '└─'} {who:<9} {what}" for i, (who, what) in enumerate(items)]
    if past:
        tree.append(f"└─ {'mains' if stopped else 'handed off'}")
        shown = past if legs_shown is None else past[: max(1, legs_shown)]
        for i, entry in enumerate(shown):
            last = i == len(shown) - 1 and len(shown) == len(past)
            tree.append(f"   {'└─' if last else '├─'} main{entry['leg']:<4} {duration(entry):>8}   {entry.get('did', 'no note')}")
            tree.append(f"   {' ' if last else '│'}             claude --resume {entry['session']}")
        if len(shown) < len(past):
            tree.append(f"   └─ {len(past) - len(shown)} earlier, in {run.history_file.name}")

    last_note = f" · last: {done[0]['did']}" if done else ""
    if stopped:
        count = f"{len(done)} main{'' if len(done) == 1 else 's'} done"
        return tree, f"{ENDINGS.get(state.get('stop_reason', ''), 'stopped')} · {count}{last_note}"
    if not number:
        return tree, f"{len(items)} peer{'' if len(items) == 1 else 's'}"
    return tree, f"main {number} · " + (f"{len(done)} done{last_note}" if done else "nothing handed off yet")


def own_session() -> str:
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session:
        raise PeerError("CLAUDE_CODE_SESSION_ID is not set", EXIT_ERROR)
    return session


def in_project(row: dict[str, Any], run: Run) -> bool:
    """In the root, or in a worktree under it that has no state file of its own for this run."""
    cwd = row.get("cwd")
    if row.get("kind", "background") != "background" or not cwd:
        return False
    resolved = Path(os.path.realpath(os.path.abspath(str(cwd))))
    if same_path(resolved, run.root):
        return True
    worktrees = run.root / ".claude" / "worktrees"
    for folder in (resolved, *resolved.parents):
        # Any file of that name counts: a state file that is being rewritten looks broken for a moment.
        if any(path.exists() for path in state_paths(folder, run.name)):
            return False
        if same_path(folder.parent, worktrees):
            return True
    return False


def leg_rows(run: Run, rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], int]]:
    """Match current main<n> rows and older leg<n> rows in this project."""
    wanted = re.compile(rf"[^/]+/{re.escape(run.name)}/(?:main|leg)([0-9]+)")
    found = ((row, wanted.fullmatch(str(row.get("name")))) for row in rows if in_project(row, run))
    return [(row, int(m[1])) for row, m in found if m]


def start_progress_row(run: Run, rows: list[dict[str, Any]]) -> None:
    mine = [
        row for row in rows
        if row.get("kind", "background") == "background"
        and row.get("name") == run.label
        and same_path(row.get("cwd"), run.root)
    ]
    if any(row.get("state") not in SETTLED for row in mine):
        return
    for row in mine:
        remove_peer_row(run.root, row_id(row))
    command = shlex.join([sys.executable, os.path.abspath(__file__), run.name, "--root", str(run.root), "--watch"])
    proc = run_claude("claude", ["--bg", "--name", run.label, "--exec", command], run.root)
    if proc.returncode != 0:
        raise PeerError("progress row not started: " + one_line(proc.stderr or proc.stdout), EXIT_ERROR)


def leg_starts(run: Run, leg: int) -> None:
    session, history = own_session(), read_history(run)
    if leg == 1 and any(entry["leg"] > 1 or entry.get("over") for entry in history):  # a new run on a used name
        assert run.history_file is not None
        run.history_file.unlink()
        history = []
    if not any((e["leg"], e["session"]) == (leg, session) and "did" not in e for e in history):
        add_history(run, leg=leg, session=session, started=time.time())
    start_progress_row(run, list_agents(run.root))


def leg_settles(run: Run, leg: int, did: str) -> None:
    session, state = own_session(), read_fields(run.state_file)
    entry: dict[str, Any] = {
        "leg": leg, "session": session, "ended": time.time(), "did": one_line(did) or "no note",
    }
    if state.get("stop") == "true" and state.get("stop_reason") == "goal_complete":
        entry["over"] = True
    add_history(run, **entry)
    known = {(e["leg"], e["session"]) for e in read_history(run)}
    for row, number in leg_rows(run, list_agents(run.root)):
        # `state` is a model's judgement and can call a finished, idle leg "working"; "blocked" is asking the user.
        resting = row.get("state") in SETTLED or (row.get("state"), row.get("status")) == ("working", "idle")
        if number >= leg or not resting or (number, row.get("sessionId")) not in known:
            continue
        proc = remove_peer_row(run.root, row_id(row))
        if proc.returncode != 0:
            print(f"{row.get('name')} stays listed: {one_line(proc.stderr or proc.stdout)}", file=sys.stderr)


def print_run(run: Run, full: bool = True) -> None:
    tree, summary = describe(run)
    print("\n".join([f"{run.label}   {run.root}", "", *tree, "", summary]) if full else summary)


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
    state_sig: Any = None
    state: dict[str, str] = {}
    restored = False
    sys.stdout.write("\x1b[?7l")
    try:
        while True:
            try:
                st = run.state_file.stat() if run.state_file else None
                sig = (st.st_mtime_ns, st.st_size, st.st_ino) if st else None
            except OSError:
                sig = None
            if sig != state_sig:
                state = read_fields(run.state_file) if sig else {}
                state_sig = sig if "body" in state else None
            missing = 0 if "body" in state else missing + 1
            stopped = state.get("stop") == "true"
            latest = max(enumerate(read_history(run)), key=lambda p: (p[1]["leg"], entry_time(p[1]), p[0]), default=None)
            noted = latest is not None and "did" in latest[1]
            width, height = shutil.get_terminal_size((100, 30))
            tree, summary = describe(run, legs_shown=(height - 12 - len(peer_specs(run, state))) // 2, state=state)
            if (tree, summary) != content and not missing:
                content, changed_at = (tree, summary), time.monotonic()
            tree, summary = content or (tree, summary)
            if stopped:
                stopped_at = stopped_at or time.monotonic()
                done = noted or time.monotonic() - stopped_at > LAST_NOTE_WAIT
            else:
                stopped_at = None
                done = False
            done = done or missing >= 5 or time.monotonic() - changed_at > QUIET_LIMIT
            page = [f"{run.label}   {run.root}", "Ctrl+Z goes back to the list", "", *tree]
            frame = (page, summary, width, height)
            if frame != drawn:
                drawn = frame
                head = "\x1b[2J\x1b[H" + "".join(styled(i, line[: width - 1]) for i, line in enumerate(page)) + "\n"
            else:
                head = "\x1b[A\r\x1b[2K"  # same line again, in place: the row stays "Working"
            tail = "\x1b[?7h\n" if done else "\n"
            sys.stdout.write(head + summary[: width - 1] + tail)
            sys.stdout.flush()
            if done:
                restored = True
                return
            time.sleep(tick)
    finally:
        if not restored:
            sys.stdout.write("\x1b[?7h")
            sys.stdout.flush()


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
        if args.leg is not None and run.state_file is None:
            raise PeerError(f"no relay state file for {args.run!r} under {run.root}", EXIT_USAGE)
        if run.state_file is None and not (run.root / ".claude" / "peers" / run.name).is_dir():
            raise PeerError(f"no run {args.run!r} under {run.root}", EXIT_USAGE)
        if args.watch:
            watch(run)
            return EXIT_OK
        if args.leg is not None and args.done is None:
            leg_starts(run, args.leg)
            print_run(run, full=False)
        elif args.leg is not None:
            leg_settles(run, args.leg, args.done)
            print_run(run, full=read_fields(run.state_file).get("stop") == "true")
        else:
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
