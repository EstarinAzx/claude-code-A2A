#!/usr/bin/env python3
"""Stub claude / claude-wisp CLI for unit tests. Never invokes real Claude."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any


def cwd_to_slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def load_state(state_file: Path) -> dict[str, Any]:
    return json.loads(state_file.read_text(encoding="utf-8"))


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")


def write_transcript(cwd: str, session_id: str, lines: list[str]) -> None:
    claude_dir = Path(os.environ["CLAUDE_CONFIG_DIR"])
    project_dir = claude_dir / "projects" / cwd_to_slug(cwd)
    project_dir.mkdir(parents=True, exist_ok=True)
    transcript = project_dir / f"{session_id}.jsonl"
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")


def append_transcript(cwd: str, session_id: str, lines: list[str]) -> None:
    claude_dir = Path(os.environ["CLAUDE_CONFIG_DIR"])
    project_dir = claude_dir / "projects" / cwd_to_slug(cwd)
    project_dir.mkdir(parents=True, exist_ok=True)
    transcript = project_dir / f"{session_id}.jsonl"
    with transcript.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line + "\n")


def record_call(state_dir: Path, argv: list[str]) -> None:
    calls_file = state_dir / "calls.jsonl"
    entry = {
        "argv": argv,
        "cwd": os.getcwd(),
        "logical_binary": os.environ.get("A2A_LOGICAL_BINARY", ""),
        "stub_role": os.environ.get("A2A_STUB_ROLE", "claude"),
    }
    with calls_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    state_dir = Path(os.environ["A2A_STUB_STATE_DIR"])
    state_file = state_dir / "state.json"
    argv = sys.argv[1:]
    record_call(state_dir, argv)
    state = load_state(state_file)

    if argv[:1] == ["agents"]:
        sleep_s = float(state.get("agents_sleep", 0) or 0)
        if sleep_s > 0:
            time.sleep(sleep_s)
        queue = state.get("agents_queue")
        if queue:
            rows = queue.pop(0)
            save_state(state_file, state)
            print(json.dumps(rows))
        else:
            print(json.dumps(state.get("rows", [])))
        return 0

    if argv[:1] == ["--bg"] and "--exec" in argv:
        if state.get("exec_fail"):
            print(state["exec_fail"], file=sys.stderr)
            return 1
        # A shell row as 2.1.348 lists it: a state, and neither pid nor status.
        number = len(state.setdefault("rows", [])) + 1
        state["rows"].append({
            "id": f"exec{number:04d}", "sessionId": f"exec{number:04d}-sid", "name": argv[argv.index("--name") + 1],
            "kind": "background", "cwd": os.getcwd(), "startedAt": 1797341418456, "state": "working",
        })
        save_state(state_file, state)
        print(f"backgrounded \u00b7 exec{number:04d} \u00b7 {argv[argv.index('--name') + 1]}")
        return 0

    if argv[:1] == ["--bg"]:
        spawns = state.get("spawn_plan", [])
        if not spawns:
            print("stub error: no spawn_plan entry remaining", file=sys.stderr)
            return 1
        plan = spawns.pop(0)
        if plan.get("untrusted"):
            print(
                f"Workspace not trusted. Run claude in {os.getcwd()} once and accept the trust prompt, then retry.",
                file=sys.stderr,
            )
            save_state(state_file, state)
            return int(plan.get("returncode", 1))
        if plan.get("returncode", 0) != 0:
            print(plan.get("stderr", "spawn failed"), file=sys.stderr)
            save_state(state_file, state)
            return int(plan["returncode"])

        # Extract --name from argv
        peer_name = ""
        if "--name" in argv:
            idx = argv.index("--name")
            if idx + 1 < len(argv):
                peer_name = argv[idx + 1]

        new_id = plan["id"]
        new_session_id = plan["sessionId"]
        new_row = {
            "id": new_id,
            "sessionId": new_session_id,
            "name": plan.get("name") or peer_name,
            "kind": "background",
            "cwd": plan.get("cwd") or os.getcwd(),
            "startedAt": 1797341418456,
            "pid": plan.get("pid", 41000),
            "status": plan.get("status", "idle"),
        }
        if "waitingFor" in plan:
            new_row["waitingFor"] = plan["waitingFor"]
        state.setdefault("rows", []).append(new_row)

        if "transcript_lines" in plan:
            write_transcript(new_row["cwd"], new_session_id, plan["transcript_lines"])

        save_state(state_file, state)
        print(plan.get("stdout", f"backgrounded \u00b7 {new_id} \u00b7 {new_row['name']}"))
        return 0

    if argv[:1] == ["respawn"] and len(argv) >= 2:
        target_id = argv[1]
        plan = state.get("respawn_plan", {}).get(target_id, {})
        if plan.get("returncode", 0) != 0:
            print(plan.get("stderr", "respawn failed"), file=sys.stderr)
            return int(plan["returncode"])

        for row in state.get("rows", []):
            if target_id in (row.get("id"), row.get("sessionId")):
                row.pop("state", None)
                row["pid"] = plan.get("pid", 42000)
                row["status"] = plan.get("status", "idle")
                if "waitingFor" in plan:
                    row["waitingFor"] = plan["waitingFor"]
                if "transcript_lines" in plan:
                    write_transcript(row["cwd"], row["sessionId"], plan["transcript_lines"])
                elif "append_transcript_lines" in plan:
                    append_transcript(row["cwd"], row["sessionId"], plan["append_transcript_lines"])
                break
        if "agents_queue" in plan:
            state["agents_queue"] = list(plan["agents_queue"])
        save_state(state_file, state)
        return 0

    if argv[:1] == ["stop"] and len(argv) >= 2:
        target_id = argv[1]
        if target_id in state.get("stop_fail_ids", []):
            print(f"Cannot stop {target_id}: stub stop failure", file=sys.stderr)
            return 1
        for row in state.get("rows", []):
            if target_id in (row.get("id"), row.get("sessionId")):
                row.pop("pid", None)
                row.pop("status", None)
                row["state"] = "stopped"
                break
        save_state(state_file, state)
        return 0

    if argv[:1] == ["rm"] and len(argv) >= 2:
        target_id = argv[1]
        if target_id in state.get("rm_fail_ids", []):
            print(
                f"Cannot remove {target_id}: worktree has unpushed commits",
                file=sys.stderr,
            )
            return 1
        state["rows"] = [
            row
            for row in state.get("rows", [])
            if target_id not in (row.get("id"), row.get("sessionId"))
        ]
        save_state(state_file, state)
        return 0

    print(f"stub error: unexpected argv {argv!r}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
