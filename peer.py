#!/usr/bin/env python3
"""Manage persistent named Claude Code background peers (native A2A kit)."""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_WAITING = 3
EXIT_MISSING = 4
EXIT_UNTRUSTED = 5

# Multi-error precedence: 5 (untrusted) > 2 (usage/spec) > 1 (error) > 3 (waiting) > 0 (ok).
EXIT_SEVERITY = {
    EXIT_UNTRUSTED: 4,
    EXIT_USAGE: 3,
    EXIT_ERROR: 2,
    EXIT_WAITING: 1,
    EXIT_OK: 0,
}


def worst_exit_code(codes: list[int]) -> int:
    if not codes:
        return EXIT_OK
    return max(codes, key=lambda c: EXIT_SEVERITY.get(c, 0))

NAME_PART_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# Roles carry no "-": ensure adds "-2" to a name that another folder's session already has.
ROLE_RE = re.compile(r"^[a-z0-9]{1,63}$")
UNSAFE_CHARS = frozenset('"%!^&|<>\r\n')

ALLOWED_BINARIES = frozenset({"claude", "claude-wisp"})
ALLOWED_AGENTS = frozenset({"a2a-peer", "none"})
ALLOWED_EXTRA_ARGS = frozenset({"--exact-context"})
LIVE_ROW_STATUSES = frozenset({"idle", "busy", "waiting"})

TOOL_RESTRICTION_LOST_PHRASE = "tool restrictions no longer apply"
EXPECTED_PERMISSION_MODE = "bypassPermissions"
EXPECTED_WISP_PROVIDER = "customEndpoint"


class PeerError(Exception):
    """Structured error carrying a CLI exit code."""

    def __init__(self, message: str, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


@dataclasses.dataclass
class PeerSpec:
    run: str
    role: str
    name: str
    path: Path
    model: str
    effort: str | None
    binary: str
    extra_args: list[str]
    agent: str
    session_id: str | None


def validate_safe_text(value: str, label: str) -> None:
    for ch in value:
        if ch in UNSAFE_CHARS:
            raise PeerError(
                f"Unsafe character {ch!r} in {label}: {value!r}",
                EXIT_USAGE,
            )


def validate_name_part(part: str, label: str) -> None:
    pattern = ROLE_RE if label == "role" else NAME_PART_RE
    if not pattern.fullmatch(part):
        raise PeerError(
            f"Invalid {label} {part!r}: must match {pattern.pattern}",
            EXIT_USAGE,
        )


def run_label(root: Path, run: str) -> str:
    """`<project>/<run>`, the start of every session name in a run.

    `claude agents` shows 40 characters of a name and cuts the end, so a long run name shortens the project's part.
    """
    folder = root.name if len(root.name) > 2 else f"{root.parent.name}-{root.name}"  # "2" alone says nothing
    room = max(4, min(16, 30 - len(run)))
    project = re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-")[:room].rstrip("-")
    return f"{project or 'project'}/{run}"


def split_peer_name(name: str) -> tuple[str, str]:
    """`<run>/<role>`, or the full name `ensure` printed, as (run, role)."""
    parts = name.split("/")
    if len(parts) not in (2, 3):
        raise PeerError(f"Invalid peer name {name!r}: expected <run>/<role>", EXIT_USAGE)
    run, role = parts[-2], re.sub(r"-\d+$", "", parts[-1])
    validate_name_part(run, "run")
    validate_name_part(role, "role")
    return run, role


def normalize_root(root_arg: str) -> Path:
    if not root_arg or not root_arg.strip():
        raise PeerError("--root must be a non-empty path", EXIT_USAGE)
    validate_safe_text(root_arg, "--root")
    resolved = Path(os.path.realpath(os.path.abspath(root_arg)))
    validate_safe_text(str(resolved), "--root")
    if not resolved.is_dir():
        raise PeerError(f"--root {resolved} is not a directory", EXIT_USAGE)
    return resolved


def same_path(a: str | Path | None, b: str | Path | None) -> bool:
    if not a or not b:
        return False
    norm_a = os.path.normcase(os.path.realpath(os.path.abspath(str(a))))
    norm_b = os.path.normcase(os.path.realpath(os.path.abspath(str(b))))
    return norm_a == norm_b


def claude_home_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override)
    return Path.home() / ".claude"


def cwd_to_slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def has_a2a_peer_agent(root: Path) -> bool:
    project_agent = root / ".claude" / "agents" / "a2a-peer.md"
    user_agent = claude_home_dir() / "agents" / "a2a-peer.md"
    return project_agent.is_file() or user_agent.is_file()


def parse_frontmatter(text: str, spec_path: Path) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise PeerError(
            f"Spec {spec_path} is missing opening '---' frontmatter delimiter",
            EXIT_USAGE,
        )
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise PeerError(
            f"Spec {spec_path} is missing closing '---' frontmatter delimiter",
            EXIT_USAGE,
        )

    fields: dict[str, str] = {}
    for line_no, raw in enumerate(lines[1:end_idx], start=2):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in raw:
            raise PeerError(
                f"Invalid frontmatter line {line_no} in {spec_path}: {raw!r}",
                EXIT_USAGE,
            )
        key, value = raw.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            raise PeerError(
                f"Empty frontmatter key on line {line_no} in {spec_path}",
                EXIT_USAGE,
            )
        fields[key] = value
    return fields


def parse_spec(root: Path, run: str, spec_path: Path) -> PeerSpec:
    validate_name_part(run, "run")
    role = spec_path.stem
    validate_name_part(role, "role")
    resolved_spec = Path(os.path.realpath(os.path.abspath(str(spec_path))))
    validate_safe_text(str(resolved_spec), "spec path")

    text = resolved_spec.read_text(encoding="utf-8-sig")
    fields = parse_frontmatter(text, resolved_spec)

    model = fields.get("model", "").strip()
    if not model:
        raise PeerError(f"Spec {resolved_spec} is missing required field 'model'", EXIT_USAGE)
    validate_safe_text(model, "model")

    effort_raw = fields.get("effort", "").strip()
    effort: str | None = None
    if effort_raw and effort_raw.lower() != "none":
        validate_safe_text(effort_raw, "effort")
        effort = effort_raw

    binary = fields.get("binary", "").strip()
    if binary not in ALLOWED_BINARIES:
        raise PeerError(
            f"Spec {resolved_spec} has invalid binary {binary!r}: expected one of {sorted(ALLOWED_BINARIES)}",
            EXIT_USAGE,
        )

    agent = fields.get("agent", "").strip()
    if agent not in ALLOWED_AGENTS:
        raise PeerError(
            f"Spec {resolved_spec} has invalid agent {agent!r}: expected one of {sorted(ALLOWED_AGENTS)}",
            EXIT_USAGE,
        )

    extra_raw = fields.get("extra_args", "").strip()
    extra_args: list[str] = []
    if extra_raw:
        for token in extra_raw.split():
            if token not in ALLOWED_EXTRA_ARGS:
                raise PeerError(
                    f"Spec {resolved_spec} has disallowed extra_args token {token!r}: only {sorted(ALLOWED_EXTRA_ARGS)} allowed",
                    EXIT_USAGE,
                )
            if token not in extra_args:
                extra_args.append(token)

    session_raw = fields.get("session_id", "").strip()
    session_id: str | None = None
    if session_raw:
        validate_safe_text(session_raw, "session_id")
        session_id = session_raw

    return PeerSpec(
        run=run,
        role=role,
        name=f"{run_label(root, run)}/{role}",
        path=resolved_spec,
        model=model,
        effort=effort,
        binary=binary,
        extra_args=extra_args,
        agent=agent,
        session_id=session_id,
    )


def write_spec_session_id(spec_path: Path, session_id: str) -> None:
    validate_safe_text(session_id, "session_id")
    with spec_path.open("r", encoding="utf-8-sig", newline="") as fh:
        raw_text = fh.read()
    newline = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise PeerError(f"Spec {spec_path} has invalid frontmatter", EXIT_USAGE)
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise PeerError(f"Spec {spec_path} has unclosed frontmatter", EXIT_USAGE)

    replaced = False
    for idx in range(1, end_idx):
        stripped = lines[idx].strip()
        if stripped.startswith("session_id:"):
            lines[idx] = f"session_id: {session_id}"
            replaced = True
            break
    if not replaced:
        lines.insert(end_idx, f"session_id: {session_id}")

    trailing_newline = raw_text.endswith(("\n", "\r"))
    updated = newline.join(lines) + (newline if trailing_newline else "")

    fd, tmp_name = tempfile.mkstemp(
        dir=str(spec_path.parent),
        prefix=f".{spec_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(updated)
        for attempt in range(6):
            try:
                os.replace(tmp_path, spec_path)
                break
            except PermissionError as exc:
                if attempt == 5:
                    raise PeerError(
                        f"Could not update spec {spec_path}: {exc}",
                        EXIT_ERROR,
                    ) from exc
                time.sleep(0.1)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_binary(logical_name: str) -> str:
    if logical_name == "claude-wisp":
        override = os.environ.get("A2A_CLAUDE_WISP_BIN") or os.environ.get("A2A_CLAUDE_BIN")
        candidate = override or "claude-wisp"
    else:
        override = os.environ.get("A2A_CLAUDE_BIN")
        candidate = override or "claude"

    prev = os.environ.get("NoDefaultCurrentDirectoryInExePath")
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    try:
        resolved = shutil.which(candidate)
    finally:
        if prev is None:
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
        else:
            os.environ["NoDefaultCurrentDirectoryInExePath"] = prev
    if resolved:
        return resolved
    if override and os.path.isfile(candidate):
        return os.path.abspath(candidate)
    raise PeerError(f"Could not resolve binary {candidate!r} for {logical_name!r}", EXIT_ERROR)


def claude_timeout_seconds() -> float:
    raw = os.environ.get("A2A_CLAUDE_TIMEOUT", "120")
    try:
        val = float(raw)
    except ValueError:
        return 120.0
    if math.isfinite(val) and val > 0:
        return val
    return 120.0


def run_claude(
    logical_name: str,
    args: list[str],
    root: Path,
) -> subprocess.CompletedProcess[str]:
    binary = resolve_binary(logical_name)
    cmd = [sys.executable, binary, *args] if binary.lower().endswith(".py") else [binary, *args]
    env = dict(os.environ)
    env["A2A_LOGICAL_BINARY"] = logical_name
    timeout = claude_timeout_seconds()
    try:
        return subprocess.run(
            cmd,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        first_arg = args[0] if args else ""
        raise PeerError(
            f"claude {first_arg} timed out after {timeout:g} s",
            EXIT_ERROR,
        ) from exc


def list_agents(root: Path) -> list[dict[str, Any]]:
    proc = run_claude("claude", ["agents", "--json", "--all"], root)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PeerError(f"claude agents --json --all failed: {detail}", EXIT_ERROR)
    try:
        data = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise PeerError(f"Invalid JSON from claude agents --json --all: {exc}", EXIT_ERROR) from exc
    if not isinstance(data, list):
        raise PeerError("Expected JSON array from claude agents --json --all", EXIT_ERROR)
    return [row for row in data if isinstance(row, dict)]


def row_id(row: dict[str, Any]) -> str:
    value = row.get("id") or row.get("sessionId") or ""
    return str(value)


def row_has_pid(row: dict[str, Any]) -> bool:
    pid = row.get("pid")
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def row_matches_session_id(row: dict[str, Any], session_id: str) -> bool:
    candidates = {str(v) for v in (row.get("id"), row.get("sessionId")) if v}
    return session_id in candidates


def background_rows(rows: list[dict[str, Any]], root: Path) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("kind", "background") == "background" and same_path(r.get("cwd"), root)]


def matching_peer_rows(rows: list[dict[str, Any]], name: str, root: Path) -> list[dict[str, Any]]:
    """This folder's rows for a peer, whatever number `free_name` gave it."""
    wanted = re.compile(re.escape(name) + r"(-\d+)?")
    return [r for r in background_rows(rows, root) if wanted.fullmatch(str(r.get("name")))]


def free_name(name: str, rows: list[dict[str, Any]], root: Path) -> str:
    """A name is also the address for messages, and a stopped session comes back under its own."""
    taken = {row.get("name") for row in rows if not same_path(row.get("cwd"), root)}
    free, number = name, 2
    while free in taken:
        free, number = f"{name}-{number}", number + 1
    return free


def find_transcript(root: Path, row: dict[str, Any]) -> Path | None:
    session_id = row.get("sessionId") or row.get("id")
    if not session_id:
        return None
    projects_dir = claude_home_dir() / "projects"
    if not projects_dir.is_dir():
        return None

    candidate_cwds: list[str] = []
    for candidate in (row.get("cwd"), str(root)):
        if candidate and str(candidate) not in candidate_cwds:
            candidate_cwds.append(str(candidate))

    filename = f"{session_id}.jsonl"
    for cwd in candidate_cwds:
        direct = projects_dir / cwd_to_slug(cwd) / filename
        if direct.is_file():
            return direct

    lowered_slugs = {cwd_to_slug(cwd).lower() for cwd in candidate_cwds}
    for entry in projects_dir.iterdir():
        if entry.is_dir() and entry.name.lower() in lowered_slugs:
            candidate_file = entry / filename
            if candidate_file.is_file():
                return candidate_file
    return None


@dataclasses.dataclass
class TranscriptInfo:
    last_permission_mode: str | None
    last_api_route_provider: str | None
    tool_restrictions_lost: bool


def inspect_transcript(transcript_path: Path, start_offset: int = 0) -> TranscriptInfo:
    data = transcript_path.read_bytes()
    if start_offset > len(data):  # replaced rather than appended: judge the whole file
        start_offset = 0
    raw = data[start_offset:].decode("utf-8", errors="replace")
    tool_restrictions_lost = False
    last_permission_mode: str | None = None
    last_api_route_provider: str | None = None

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("type")
        if entry_type == "permission-mode":
            mode = entry.get("permissionMode")
            if isinstance(mode, str) and mode:
                last_permission_mode = mode
        elif entry_type == "api-request-route":
            provider = entry.get("provider")
            if isinstance(provider, str) and provider:
                last_api_route_provider = provider
        elif entry_type == "system" and TOOL_RESTRICTION_LOST_PHRASE in str(entry.get("content", "")).lower():
            # Only the harness's own entry counts; a peer that reads or is sent the phrase keeps its memory.
            # shortcut: matches the assumed warning shape (type "system"); no real warning has been captured
            # yet, so narrow this to its exact shape once one is.
            tool_restrictions_lost = True

    return TranscriptInfo(
        last_permission_mode=last_permission_mode,
        last_api_route_provider=last_api_route_provider,
        tool_restrictions_lost=tool_restrictions_lost,
    )


def poll_interval_seconds() -> float:
    raw = os.environ.get("A2A_POLL_INTERVAL")
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return 0.1


def wait_for_transcript_info(
    root: Path,
    row: dict[str, Any],
    deadline: float,
    require_permission_mode: bool = True,
    since: tuple[Path, int] | None = None,
    require_route: bool = False,
) -> TranscriptInfo:
    interval = poll_interval_seconds()
    last_info: TranscriptInfo | None = None
    while True:
        transcript = find_transcript(root, row)
        if transcript is not None:
            # `since` = (transcript, size) taken before a respawn: only entries written after it count,
            # except the permission mode: a respawn keeps the session's launch flags and writes no new entry.
            offset = since[1] if since is not None and transcript == since[0] else 0
            info = inspect_transcript(transcript, offset)
            if offset and info.last_permission_mode is None:
                info.last_permission_mode = inspect_transcript(transcript).last_permission_mode
            last_info = info
            if (not require_permission_mode or info.last_permission_mode is not None) and (
                not require_route or info.last_api_route_provider is not None
            ):
                return info
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    if last_info is not None and not require_permission_mode:
        return last_info
    needed = "permission-mode and api-request-route entries" if require_route else "permission-mode entry"
    raise PeerError(
        f"Timed out waiting for {needed} in transcript for {row.get('name') or row_id(row)}",
        EXIT_ERROR,
    )


def parse_spawned_id(output: str) -> str | None:
    match = re.search(
        r"backgrounded\s*(?:[\u00b7|:\-]\s*)?([0-9a-fA-F][0-9a-fA-F0-9-]*)",
        output,
    )
    return match.group(1) if match else None


def build_spawn_argv(spec: PeerSpec) -> list[str]:
    prompt = f"You are {spec.name}. Read and follow {spec.path}."
    validate_safe_text(prompt, "spawn prompt")
    argv = ["--bg"]
    for extra in spec.extra_args:
        argv.append(extra)
    argv.extend(
        [
            "--dangerously-skip-permissions",
            "--name",
            spec.name,
            "--model",
            spec.model,
        ]
    )
    if spec.effort:
        argv.extend(["--effort", spec.effort])
    if spec.agent == "a2a-peer":
        argv.extend(["--agent", "a2a-peer"])
    argv.append(prompt)
    return argv


def stop_peer_row(root: Path, target_id: str) -> None:
    proc = run_claude("claude", ["stop", target_id], root)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PeerError(f"claude stop {target_id} failed: {detail}", EXIT_ERROR)


def remove_peer_row(root: Path, target_id: str) -> subprocess.CompletedProcess[str]:
    return run_claude("claude", ["rm", target_id], root)


def wait_for_live_row(
    root: Path,
    name: str,
    deadline: float,
    *,
    expected_id: str | None = None,
    excluded_ids: set[str] | None = None,
) -> dict[str, Any]:
    interval = poll_interval_seconds()
    excluded = excluded_ids or set()
    while True:
        rows = matching_peer_rows(list_agents(root), name, root)
        for row in rows:
            if not row_has_pid(row) or row.get("status") not in LIVE_ROW_STATUSES:
                continue
            if expected_id is not None:
                if row_matches_session_id(row, expected_id):
                    return row
            else:
                row_ids = {str(v) for v in (row.get("id"), row.get("sessionId")) if v}
                if row_ids and not (row_ids & excluded):
                    return row
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    raise PeerError(
        f"Timed out waiting for peer {name} to obtain a pid and status in (idle, busy, waiting)",
        EXIT_ERROR,
    )


def confirm_permission_mode(name: str, mode: str | None) -> str:
    if mode != EXPECTED_PERMISSION_MODE:
        raise PeerError(
            f"Peer {name} has permission mode {mode!r}, expected {EXPECTED_PERMISSION_MODE!r}",
            EXIT_USAGE,
        )
    return mode


def spawn_fresh_peer(
    spec: PeerSpec,
    root: Path,
    excluded_ids: set[str],
    wait_seconds: float,
    action_label: str = "spawned",
) -> dict[str, Any]:
    proc = run_claude(spec.binary, build_spawn_argv(spec), root)
    combined = f"{proc.stdout}\n{proc.stderr}"
    if "workspace not trusted" in combined.lower():
        raise PeerError(
            f"Workspace not trusted. Run 'claude' in {root} once and accept the trust prompt, then retry.",
            EXIT_UNTRUSTED,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PeerError(f"Failed to spawn {spec.name}: {detail}", EXIT_ERROR)

    spawned_id = parse_spawned_id(combined)
    if spawned_id:
        # Pin before waiting: a start slower than --wait must not leave a live, unpinned peer.
        write_spec_session_id(spec.path, spawned_id)
        spec.session_id = spawned_id
    deadline = time.monotonic() + wait_seconds
    live_row = wait_for_live_row(
        root,
        spec.name,
        deadline,
        expected_id=spawned_id,
        excluded_ids=excluded_ids,
    )

    pinned_id = str(live_row.get("sessionId") or live_row.get("id"))
    write_spec_session_id(spec.path, pinned_id)
    spec.session_id = pinned_id

    status = live_row.get("status")
    if status == "waiting":
        waiting_for = live_row.get("waitingFor") or "unknown"
        raise PeerError(f"needs a human: {waiting_for}", EXIT_WAITING)
    if status not in ("idle", "busy"):
        raise PeerError(
            f"Unexpected status {status!r} for live peer {spec.name}",
            EXIT_ERROR,
        )

    info = wait_for_transcript_info(
        root,
        live_row,
        deadline,
        require_permission_mode=True,
        require_route=spec.binary == "claude-wisp",
    )
    if spec.binary == "claude-wisp" and info.last_api_route_provider != EXPECTED_WISP_PROVIDER:
        stop_peer_row(root, row_id(live_row))
        raise PeerError(
            f"not routed through the Bridge (provider {info.last_api_route_provider})",
            EXIT_ERROR,
        )
    mode = confirm_permission_mode(spec.name, info.last_permission_mode)
    return {
        "name": spec.name,
        "id": row_id(live_row),
        "pid": live_row["pid"],
        "action": action_label,
        "mode": mode,
    }


def collect_ids(rows: list[dict[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for row in rows:
        for key in ("id", "sessionId"):
            val = row.get(key)
            if val:
                ids.add(str(val))
    return ids


def peer_rows(
    spec: PeerSpec, rows: list[dict[str, Any]], root: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(the pinned session's rows, this peer's other rows). A pinned peer keeps the name it was started with."""
    targets = [r for r in background_rows(rows, root) if spec.session_id and row_matches_session_id(r, spec.session_id)]
    others = [r for r in matching_peer_rows(rows, spec.name, root) if r not in targets]
    if targets:
        spec.name = str(targets[0].get("name") or spec.name)
    return targets, others


def ensure_spec(
    spec: PeerSpec,
    root: Path,
    rows: list[dict[str, Any]],
    wait_seconds: float,
) -> list[dict[str, Any]]:
    if spec.session_id:
        for row in rows:
            if row_matches_session_id(row, spec.session_id) and not same_path(row.get("cwd"), root):
                raise PeerError(
                    f"Peer {spec.name} session {spec.session_id} is in another cwd: {row.get('cwd')}",
                    EXIT_USAGE,
                )
    target_rows, other_rows = peer_rows(spec, rows, root)
    matched = target_rows + other_rows
    live_others = [r for r in other_rows if row_has_pid(r)]
    live_targets = [r for r in target_rows if row_has_pid(r)]
    if live_others or len(live_targets) > 1:
        raise PeerError(
            f"Ambiguous live duplicate for peer {spec.name} in {root}",
            EXIT_USAGE,
        )
    if not target_rows:
        spec.name = free_name(spec.name, rows, root)

    emitted: list[dict[str, Any]] = [
        {
            "name": other.get("name"),
            "id": row_id(other),
            "pid": None,
            "action": "leftover",
            "mode": None,
        }
        for other in other_rows
    ]

    if not target_rows:
        record = spawn_fresh_peer(
            spec,
            root,
            collect_ids(matched),
            wait_seconds,
            action_label="spawned",
        )
        emitted.append(record)
        return emitted

    target = target_rows[0]
    target_id = row_id(target)

    if row_has_pid(target):
        status = target.get("status")
        if status == "waiting":
            waiting_for = target.get("waitingFor") or "unknown"
            raise PeerError(f"needs a human: {waiting_for}", EXIT_WAITING)
        if status not in ("idle", "busy"):
            raise PeerError(
                f"Unexpected status {status!r} for live peer {spec.name}",
                EXIT_ERROR,
            )

        deadline = time.monotonic() + wait_seconds
        info = wait_for_transcript_info(
            root,
            target,
            deadline,
            require_permission_mode=True,
            require_route=spec.binary == "claude-wisp",
        )
        if spec.agent == "a2a-peer" and info.tool_restrictions_lost:
            stop_peer_row(root, target_id)
            rm_proc = remove_peer_row(root, target_id)
            if rm_proc.returncode != 0:
                detail = (rm_proc.stderr or rm_proc.stdout).strip()
                raise PeerError(f"claude rm {target_id} failed: {detail}", EXIT_ERROR)
            record = spawn_fresh_peer(
                spec,
                root,
                collect_ids(matched),
                wait_seconds,
                action_label="replaced",
            )
            emitted.append(record)
            return emitted

        if spec.binary == "claude-wisp" and info.last_api_route_provider != EXPECTED_WISP_PROVIDER:
            stop_peer_row(root, target_id)
            record = spawn_fresh_peer(
                spec,
                root,
                collect_ids(matched),
                wait_seconds,
                action_label="replaced",
            )
            emitted.append(record)
            return emitted

        mode = confirm_permission_mode(spec.name, info.last_permission_mode)
        emitted.append(
            {
                "name": spec.name,
                "id": target_id,
                "pid": target["pid"],
                "action": "reused",
                "mode": mode,
            }
        )
        return emitted

    # Target exists without a pid (done, stopped, blocked, failed, etc.) -> respawn.
    # The safety checks below judge only what the respawned session writes, not the old session's entries.
    before = find_transcript(root, target)
    since = (before, before.stat().st_size) if before is not None else None
    respawn_proc = run_claude("claude", ["respawn", target_id], root)
    if respawn_proc.returncode != 0:
        detail = (respawn_proc.stderr or respawn_proc.stdout).strip()
        raise PeerError(f"claude respawn {target_id} failed: {detail}", EXIT_ERROR)

    deadline = time.monotonic() + wait_seconds
    respawned_row = wait_for_live_row(
        root,
        spec.name,
        deadline,
        expected_id=spec.session_id,
    )
    respawned_id = row_id(respawned_row)
    status = respawned_row.get("status")
    if status == "waiting":
        waiting_for = respawned_row.get("waitingFor") or "unknown"
        raise PeerError(f"needs a human: {waiting_for}", EXIT_WAITING)
    if status not in ("idle", "busy"):
        raise PeerError(
            f"Unexpected status {status!r} for respawned peer {spec.name}",
            EXIT_ERROR,
        )

    info = wait_for_transcript_info(
        root,
        respawned_row,
        deadline,
        require_permission_mode=True,
        since=since,
        require_route=spec.binary == "claude-wisp",
    )

    if spec.agent == "a2a-peer" and info.tool_restrictions_lost:
        stop_peer_row(root, respawned_id)
        rm_proc = remove_peer_row(root, respawned_id)
        if rm_proc.returncode != 0:
            detail = (rm_proc.stderr or rm_proc.stdout).strip()
            raise PeerError(f"claude rm {respawned_id} failed: {detail}", EXIT_ERROR)
        record = spawn_fresh_peer(
            spec,
            root,
            collect_ids(matched),
            wait_seconds,
            action_label="replaced",
        )
        emitted.append(record)
        return emitted

    if spec.binary == "claude-wisp" and info.last_api_route_provider != EXPECTED_WISP_PROVIDER:
        stop_peer_row(root, respawned_id)
        record = spawn_fresh_peer(
            spec,
            root,
            collect_ids(matched),
            wait_seconds,
            action_label="replaced",
        )
        emitted.append(record)
        return emitted

    mode = confirm_permission_mode(spec.name, info.last_permission_mode)
    emitted.append(
        {
            "name": spec.name,
            "id": respawned_id,
            "pid": respawned_row["pid"],
            "action": "respawned",
            "mode": mode,
        }
    )
    return emitted


def load_run_specs(run: str, root: Path) -> tuple[list[PeerSpec], list[tuple[str, str, int]]]:
    validate_name_part(run, "run")
    run_dir = root / ".claude" / "peers" / run
    if not run_dir.is_dir():
        raise PeerError(f"Peer spec directory not found: {run_dir}", EXIT_USAGE)
    spec_paths = sorted(p for p in run_dir.glob("*.md") if p.is_file())
    if not spec_paths:
        raise PeerError(f"No peer spec files found in {run_dir}", EXIT_USAGE)
    specs: list[PeerSpec] = []
    errors: list[tuple[str, str, int]] = []
    for p in spec_paths:
        try:
            spec = parse_spec(root, run, p)
            if spec.agent == "a2a-peer" and not has_a2a_peer_agent(root):
                raise PeerError(
                    f"Refusing to start or respawn {spec.name}: a2a-peer.md not found in "
                    f"{root / '.claude' / 'agents'} or {claude_home_dir() / 'agents'}",
                    EXIT_USAGE,
                )
        except PeerError as exc:
            errors.append((p.name, exc.message, exc.exit_code))
            continue
        except UnicodeDecodeError as exc:
            errors.append((p.name, f"Spec {p} is not valid UTF-8: {exc}", EXIT_USAGE))
            continue
        except OSError as exc:
            errors.append((p.name, f"Could not read spec {p}: {exc}", EXIT_ERROR))
            continue
        specs.append(spec)
    return specs, errors


def cmd_ensure(args: argparse.Namespace) -> int:
    root = normalize_root(args.root)
    if not math.isfinite(args.wait) or args.wait < 0:
        raise PeerError("--wait must be a finite non-negative number", EXIT_USAGE)
    specs, spec_errors = load_run_specs(args.run, root)
    exit_codes: list[int] = []
    for label, message, code in spec_errors:
        print(f"{label}: {message}", file=sys.stderr)
        exit_codes.append(code)
    if not specs:
        return worst_exit_code(exit_codes)

    try:
        rows = list_agents(root)
    except PeerError as exc:
        print(exc.message, file=sys.stderr)
        exit_codes.append(exc.exit_code)
        return worst_exit_code(exit_codes)

    for idx, spec in enumerate(specs):
        try:
            records = ensure_spec(spec, root, rows, float(args.wait))
        except PeerError as exc:
            print(f"{spec.name}: {exc.message}", file=sys.stderr)
            exit_codes.append(exc.exit_code)
            continue
        except UnicodeDecodeError as exc:
            print(f"{spec.name}: Invalid UTF-8: {exc}", file=sys.stderr)
            exit_codes.append(EXIT_USAGE)
            continue
        except OSError as exc:
            print(f"{spec.name}: OS error: {exc}", file=sys.stderr)
            exit_codes.append(EXIT_ERROR)
            continue
        for rec in records:
            print(json.dumps(rec))
        # Refresh agent list if more specs follow and we mutated state.
        if idx + 1 < len(specs) and any(r["action"] in ("spawned", "respawned", "replaced") for r in records):
            try:
                rows = list_agents(root)
            except PeerError as exc:
                print(exc.message, file=sys.stderr)
                exit_codes.append(exc.exit_code)
                return worst_exit_code(exit_codes)
    return worst_exit_code(exit_codes)


def cmd_status(args: argparse.Namespace) -> int:
    root = normalize_root(args.root)
    run, role = split_peer_name(args.name)
    spec_path = root / ".claude" / "peers" / run / f"{role}.md"
    spec = parse_spec(root, run, spec_path) if spec_path.is_file() else None
    rows = list_agents(root)

    if spec is not None:
        # Without a session_id, any live row is an ambiguous duplicate and dead rows are leftovers.
        target_rows, other_rows = peer_rows(spec, rows, root)
        name = spec.name
    else:
        name = f"{run_label(root, run)}/{role}"
        target_rows, other_rows = matching_peer_rows(rows, name, root), []
        if target_rows:
            name = str(target_rows[0].get("name"))

    live_others = [r for r in other_rows if row_has_pid(r)]
    live_targets = [r for r in target_rows if row_has_pid(r)]
    if live_others or len(live_targets) > 1:
        raise PeerError(
            f"Ambiguous live duplicate for peer {name} in {root}",
            EXIT_USAGE,
        )

    if not live_targets:
        dead_row = target_rows[0] if target_rows else None
        state = (dead_row.get("state") or "dead") if dead_row else "missing"
        print(
            json.dumps(
                {
                    "name": name,
                    "id": row_id(dead_row) if dead_row else None,
                    "pid": None,
                    "status": state,
                    "mode": None,
                }
            )
        )
        return EXIT_MISSING

    target = live_targets[0]
    status = target.get("status")
    if status == "waiting":
        waiting_for = target.get("waitingFor") or "unknown"
        print(
            json.dumps(
                {
                    "name": name,
                    "id": row_id(target),
                    "pid": target["pid"],
                    "status": "waiting",
                    "waitingFor": waiting_for,
                    "mode": None,
                }
            )
        )
        print(f"needs a human: {waiting_for}", file=sys.stderr)
        return EXIT_WAITING

    if status not in ("idle", "busy"):
        raise PeerError(
            f"Unexpected status {status!r} for live peer {name}",
            EXIT_ERROR,
        )

    transcript = find_transcript(root, target)
    mode: str | None = None
    if transcript is not None:
        info = inspect_transcript(transcript)
        mode = info.last_permission_mode
        if spec is not None and spec.agent == "a2a-peer" and info.tool_restrictions_lost:
            print(
                json.dumps(
                    {
                        "name": name,
                        "id": row_id(target),
                        "pid": target["pid"],
                        "status": status,
                        "mode": mode,
                    }
                )
            )
            print(
                f"Peer {name} lost tool restrictions and must be replaced",
                file=sys.stderr,
            )
            return EXIT_MISSING
        if mode is not None and mode != EXPECTED_PERMISSION_MODE:
            raise PeerError(
                f"Peer {name} has permission mode {mode!r}, expected {EXPECTED_PERMISSION_MODE!r}",
                EXIT_USAGE,
            )

    print(
        json.dumps(
            {
                "name": name,
                "id": row_id(target),
                "pid": target["pid"],
                "status": status,
                "mode": mode,
            }
        )
    )
    return EXIT_OK


def remove_run_dir(run_dir: Path) -> None:
    shutil.rmtree(run_dir)
    try:
        run_dir.parent.rmdir()
    except OSError:
        pass  # Not empty: other runs keep their folders in .claude/peers.


def pinned_sessions(spec_path: Path) -> list[str]:
    """Read loosely: a spec that no longer parses must still let its peer be stopped."""
    try:
        head = spec_path.read_bytes().decode("utf-8", errors="replace").split("\n---", 1)[0]
    except OSError:
        return []
    return re.findall(r"^session_id:[ \t]*(\S+)", head, re.M)


def cmd_stop(args: argparse.Namespace) -> int:
    root = normalize_root(args.root)
    validate_name_part(args.run, "run")
    run_dir = root / ".claude" / "peers" / args.run
    if not run_dir.is_dir():
        # Idempotent: callers stop again after --remove. Say so, so a mistyped run isn't mistaken for a stop.
        print(f"no peers folder for run {args.run!r} under {root}; nothing to stop", file=sys.stderr)
        return EXIT_OK

    spec_paths = sorted(p for p in run_dir.glob("*.md") if p.is_file())
    names: list[str] = []
    pinned: set[str] = set()
    exit_codes: list[int] = []
    for p in spec_paths:
        try:
            validate_name_part(p.stem, "role")
        except PeerError as exc:
            print(f"{p.name}: {exc.message}", file=sys.stderr)
            exit_codes.append(exc.exit_code)
            continue
        names.append(f"{run_label(root, args.run)}/{p.stem}")
        pinned.update(pinned_sessions(p))

    if not names:
        if args.remove and not exit_codes:
            remove_run_dir(run_dir)
        return worst_exit_code(exit_codes)

    try:
        rows = list_agents(root)
    except PeerError as exc:
        print(exc.message, file=sys.stderr)
        exit_codes.append(exc.exit_code)
        return worst_exit_code(exit_codes)

    by_name = [row for name in names for row in matching_peer_rows(rows, name, root)]
    for row in background_rows(rows, root):
        if row not in by_name and not any(row_matches_session_id(row, pin) for pin in pinned):
            continue
        name = row.get("name")
        tid = row_id(row)
        was_live = row_has_pid(row)
        if was_live:
            try:
                stop_peer_row(root, tid)
            except PeerError as exc:
                print(f"{name}: {exc.message}", file=sys.stderr)
                exit_codes.append(exc.exit_code)
                continue

        if args.remove:
            try:
                rm_proc = remove_peer_row(root, tid)
            except PeerError as exc:
                print(f"{name}: {exc.message}", file=sys.stderr)
                exit_codes.append(exc.exit_code)
                continue
            if rm_proc.returncode != 0:
                detail = (rm_proc.stderr or rm_proc.stdout).strip()
                print(
                    f"Warning: claude rm {tid} refused/failed: {detail}; "
                    f"row {tid} stays; once its worktree branch is pushed or deleted, run `claude rm {tid}`",
                    file=sys.stderr,
                )
                action = "rm_failed"
            else:
                action = "removed"
        else:
            action = "stopped" if was_live else "already_stopped"

        print(
            json.dumps(
                {
                    "name": name,
                    "id": tid,
                    "pid": row.get("pid") if was_live else None,
                    "action": action,
                    "mode": None,
                }
            )
        )

    if args.remove and not exit_codes:
        remove_run_dir(run_dir)

    return worst_exit_code(exit_codes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peer.py",
        description="Manage persistent named Claude Code background peers.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ensure = sub.add_parser("ensure", help="Ensure all peers for a run are live.")
    p_ensure.add_argument("run", help="Run slug (folder name under .claude/peers/)")
    p_ensure.add_argument("--root", required=True, help="Project root directory")
    p_ensure.add_argument(
        "--wait",
        type=float,
        default=60.0,
        help="Seconds to wait for pid and transcript confirmation (default: 60)",
    )
    p_ensure.set_defaults(func=cmd_ensure)

    p_status = sub.add_parser("status", help="Inspect a single peer without modifying it.")
    p_status.add_argument("name", help="<run>/<role>, or the full name ensure printed")
    p_status.add_argument("--root", required=True, help="Project root directory")
    p_status.set_defaults(func=cmd_status)

    p_stop = sub.add_parser("stop", help="Stop (and optionally remove) peers for a run.")
    p_stop.add_argument("run", help="Run slug (folder name under .claude/peers/)")
    p_stop.add_argument("--root", required=True, help="Project root directory")
    p_stop.add_argument(
        "--remove",
        action="store_true",
        help="Also run claude rm on each peer and delete the run's spec folder",
    )
    p_stop.set_defaults(func=cmd_stop)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return int(args.func(args))
    except PeerError as exc:
        print(exc.message, file=sys.stderr)
        return exc.exit_code
    except UnicodeDecodeError as exc:
        print(f"Invalid UTF-8: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        print(f"OS error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
