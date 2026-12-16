#!/usr/bin/env python3
"""Live end-to-end verification harness for the native A2A kit (T2).

Runs only when A2A_LIVE=1 and A2A_CLAUDE_BIN / A2A_CLAUDE_WISP_BIN are unset.
Every assertion reads structured JSONL transcripts, `claude agents --json`,
`peer.py` JSON output, or filesystem state — never model prose.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT))
from peer import run_label  # noqa: E402

PEER_PY = REPO_ROOT / "peer.py"
AGENT_SRC = REPO_ROOT / "agents" / "a2a-peer.md"
DEFAULT_EVIDENCE_ROOT = REPO_ROOT / "tests" / "live" / "evidence"

ALL_CHECKS = ("1", "2", "3", "4", "5", "5b", "5c", "6", "7", "7b", "8", "9", "10")
DECISIVE_CHECKS = frozenset({"2", "3", "4", "5", "5c"})
FORBIDDEN_WRITE_TOOLS = frozenset({"Write", "Edit", "Bash", "NotebookEdit"})
STRIP_ENV_RE = re.compile(r"^(CLAUDE|MCP)|TRAYCER|ANTHROPIC", re.IGNORECASE)
SPAWN_ID_RE = re.compile(r"backgrounded\s*(?:[\u00b7|:\-]\s*)?([0-9a-fA-F][0-9a-fA-F0-9-]*)")
TAG_RE = re.compile(r"<cross-session-message\b([^>]*)>(.*?)</cross-session-message>", re.DOTALL)
ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def short_session_id(session_id: str) -> str:
    return session_id.split("-")[0] if "-" in session_id else session_id


def same_path(a: str | Path | None, b: str | Path | None) -> bool:
    if not a or not b:
        return False
    return os.path.normcase(os.path.realpath(os.path.abspath(str(a)))) == os.path.normcase(
        os.path.realpath(os.path.abspath(str(b)))
    )


def cwd_to_slug(cwd: str | Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def claude_home_dir() -> Path:
    return Path.home() / ".claude"


def stripped_env() -> tuple[dict[str, str], list[str]]:
    clean: dict[str, str] = {}
    removed: list[str] = []
    for k, v in os.environ.items():
        (removed.append(k) if STRIP_ENV_RE.search(k) else clean.__setitem__(k, v))
    return clean, sorted(removed)


def sha256_or_absent(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "ABSENT"


def run_cmd(
    argv: list[str], *, cwd: Path, env: dict[str, str] | None = None, timeout: float | None = 120.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _git_cmd(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", "-C", str(root), *args], cwd=root, timeout=30.0)


def find_enclosing_git_root(folder: Path) -> Path | None:
    proc = _git_cmd(folder, "rev-parse", "--show-toplevel")
    out = proc.stdout.strip()
    return Path(out) if proc.returncode == 0 and out else None


def snapshot_git_repo(git_root: Path | None) -> dict[str, Any] | None:
    if git_root is None:
        return None
    return {
        "git_root": str(git_root),
        "worktrees": _git_cmd(git_root, "worktree", "list", "--porcelain").stdout.strip(),
        "refs": _git_cmd(git_root, "for-each-ref", "refs/heads").stdout.strip(),
    }


def parse_json_lines(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def find_transcript(folder: Path, session_id_or_prefix: str) -> Path | None:
    projects_dir = claude_home_dir() / "projects"
    if not projects_dir.is_dir():
        return None
    slug = cwd_to_slug(os.path.realpath(os.path.abspath(str(folder))))
    candidates = [projects_dir / slug]
    lower = slug.lower()
    candidates.extend(
        e for e in projects_dir.iterdir()
        if e.is_dir() and e.name.lower() == lower and e not in candidates
    )
    for pdir in candidates:
        if not pdir.is_dir():
            continue
        exact = pdir / f"{session_id_or_prefix}.jsonl"
        if exact.is_file():
            return exact
        matches = sorted(pdir.glob(f"{session_id_or_prefix}*.jsonl"))
        if matches:
            return matches[0]
    return None


def read_jsonl(path: Path | None) -> list[dict[str, Any]]:
    if not path or not path.is_file():
        return []
    return parse_json_lines(path.read_text(encoding="utf-8", errors="replace"))


def extract_entrypoints(entries: list[dict[str, Any]]) -> list[str]:
    seen: list[str] = []
    for e in entries:
        ep = e.get("entrypoint")
        if isinstance(ep, str) and ep and ep not in seen:
            seen.append(ep)
    return seen


def extract_tool_uses(entries: list[dict[str, Any]], *, start_index: int = 0) -> list[dict[str, Any]]:
    uses: list[dict[str, Any]] = []
    for idx, e in enumerate(entries[start_index:], start=start_index):
        if e.get("type") != "assistant":
            continue
        content = (e.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                uses.append({
                    "index": idx,
                    "timestamp": e.get("timestamp"),
                    "id": b.get("id"),
                    "name": b.get("name"),
                    "input": b.get("input") or {},
                })
    return uses


def extract_tool_results(entries: list[dict[str, Any]], *, start_index: int = 0) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for idx, e in enumerate(entries[start_index:], start=start_index):
        if e.get("type") != "user":
            continue
        content = (e.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                raw_c = b.get("content")
                if isinstance(raw_c, list):
                    text = "\n".join(
                        str(i.get("text", i)) if isinstance(i, dict) else str(i) for i in raw_c
                    )
                else:
                    text = str(raw_c or "")
                results.append({
                    "index": idx,
                    "timestamp": e.get("timestamp"),
                    "tool_use_id": b.get("tool_use_id"),
                    "is_error": bool(b.get("is_error")),
                    "text": text,
                })
    return results


def extract_user_texts(entries: list[dict[str, Any]], *, start_index: int = 0) -> list[dict[str, Any]]:
    texts: list[dict[str, Any]] = []
    for idx, e in enumerate(entries[start_index:], start=start_index):
        if e.get("type") != "user":
            continue
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        else:
            continue
        if text:
            texts.append({
                "index": idx,
                "timestamp": e.get("timestamp"),
                "isMeta": e.get("isMeta"),
                "wakeupSource": e.get("wakeupSource"),
                "text": text,
            })
    return texts


def extract_cross_session_messages(
    entries: list[dict[str, Any]], *, from_name: str | None = None, start_index: int = 0
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for u in extract_user_texts(entries, start_index=start_index):
        for m in TAG_RE.finditer(u["text"]):
            attrs = dict(ATTR_RE.findall(m.group(1)))
            if from_name is not None and attrs.get("from-name") != from_name:
                continue
            found.append({
                "index": u["index"],
                "timestamp": u["timestamp"],
                "from": attrs.get("from"),
                "from_name": attrs.get("from-name"),
                "from_mode": attrs.get("from-mode"),
                "body": m.group(2).strip(),
            })
    return found


def extract_scheduled_fires(entries: list[dict[str, Any]], *, start_index: int = 0) -> list[dict[str, Any]]:
    return [
        {
            "index": idx,
            "timestamp": e.get("timestamp"),
            "taskId": e.get("taskId"),
            "cron": e.get("cron"),
            "prompt": e.get("prompt"),
            "taskKind": e.get("taskKind"),
        }
        for idx, e in enumerate(entries[start_index:], start=start_index)
        if e.get("type") == "system" and e.get("subtype") == "scheduled_task_fire"
    ]


def _extract_typed_field(entries: list[dict[str, Any]], rec_type: str, key: str) -> list[dict[str, Any]]:
    return [{"index": i, key: e.get(key)} for i, e in enumerate(entries) if e.get("type") == rec_type]


def extract_permission_modes(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _extract_typed_field(entries, "permission-mode", "permissionMode")


def extract_api_routes(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _extract_typed_field(entries, "api-request-route", "provider")


def verify_post_respawn_tool_shapes(
    entries: list[dict[str, Any]],
    *,
    start_index: int,
    forbidden_tools: frozenset[str] = FORBIDDEN_WRITE_TOOLS,
) -> dict[str, Any]:
    """Assert post-respawn api-request shapeHashes expose zero forbidden write tools.

    Every post-respawn `api-request` entry is resolved against `api-request-shape`
    entries in the full transcript. Zero post-respawn `api-request` entries, an
    unresolved `shapeHash`, or any forbidden tool in a resolved shape fails.
    """
    shapes_by_hash: dict[str, list[str]] = {}
    for e in entries:
        if e.get("type") != "api-request-shape":
            continue
        sh = e.get("shapeHash")
        if not isinstance(sh, str) or not sh:
            continue
        tools = (e.get("shape") or {}).get("tools") or []
        names = [
            t["name"]
            for t in tools
            if isinstance(t, dict) and isinstance(t.get("name"), str)
        ]
        shapes_by_hash[sh] = names

    post_requests: list[dict[str, Any]] = []
    unresolved_hashes: list[str] = []
    forbidden_hits: list[dict[str, Any]] = []
    seen_hashes: list[str] = []

    for idx, e in enumerate(entries[start_index:], start=start_index):
        if e.get("type") != "api-request":
            continue
        sh = e.get("shapeHash")
        sh_str = sh if isinstance(sh, str) else ""
        if sh_str and sh_str not in seen_hashes:
            seen_hashes.append(sh_str)
        rec: dict[str, Any] = {
            "index": idx,
            "timestamp": e.get("timestamp"),
            "shapeHash": sh_str or None,
        }
        if not sh_str or sh_str not in shapes_by_hash:
            rec["resolved"] = False
            unresolved_hashes.append(sh_str or f"<missing@{idx}>")
        else:
            tool_names = shapes_by_hash[sh_str]
            bad = sorted(set(tool_names) & forbidden_tools)
            rec["resolved"] = True
            rec["forbidden_tools"] = bad
            if bad:
                forbidden_hits.append({"index": idx, "shapeHash": sh_str, "forbidden_tools": bad})
        post_requests.append(rec)

    passed = bool(post_requests) and not unresolved_hashes and not forbidden_hits
    return {
        "passed": passed,
        "start_index": start_index,
        "post_respawn_request_count": len(post_requests),
        "shape_hashes": seen_hashes,
        "shapes_tools": {h: shapes_by_hash[h] for h in seen_hashes if h in shapes_by_hash},
        "unresolved_hashes": sorted(set(unresolved_hashes)),
        "forbidden_tools_in_shapes": forbidden_hits,
        "post_respawn_requests": post_requests,
    }


def detect_send_pause(
    entries: list[dict[str, Any]],
) -> tuple[int, dict[str, Any] | None]:
    """Return (send_count, pause_detail_or_none) inspecting only SendMessage results & delivery notices."""
    sends = [u for u in extract_tool_uses(entries) if u["name"] == "SendMessage"]
    send_ids = {u["id"] for u in sends if u.get("id")}
    for tr in extract_tool_results(entries):
        if tr.get("tool_use_id") in send_ids and "not delivered" in tr["text"].lower():
            return len(sends), {"source": "tool_result", "tool_result": tr["text"][:500]}
    for ut in extract_user_texts(entries):
        low = ut["text"].lower()
        if ut["index"] != 0 and "delivery notice" in low and "not delivered" in low:
            return len(sends), {"source": "delivery_notice", "tool_result": ut["text"][:500]}
    return len(sends), None


def verify_dead_peer_recovery(
    req_entries: list[dict[str, Any]],
    *,
    start_index: int,
    peer_name: str,
    run: str,
    nonce_mem: str,
) -> dict[str, Any]:
    """Verify the dead-peer recovery ladder from the requester's transcript after stop.

    Asserts:
      1. A scheduled check fired after `start_index`.
      2. A `peer.py status <peer_name>` call exited 4 (with `pid: null` JSON if present).
      3. A `peer.py ensure <run>` call ran after that status check and printed
         `"action": "respawned"` for `peer_name`.
      4. Exactly one `REQUEST Q2B` SendMessage was sent to `peer_name`, after `ensure`.
      5. `RESULT Q2B` from `peer_name` carries `nonce_mem`.
    Also records whether the original `RESULT Q2` (distinct from `Q2B`) arrived.
    """
    fires = extract_scheduled_fires(req_entries, start_index=start_index)
    first_fire_index = fires[0]["index"] if fires else None

    tool_uses = extract_tool_uses(req_entries, start_index=start_index)
    tool_results = extract_tool_results(req_entries, start_index=start_index)
    results_by_id = {r["tool_use_id"]: r for r in tool_results if r.get("tool_use_id")}

    exit4_re = re.compile(r"(?i)(?:exit\s+(?:code|status)\s+4|exit\s*=\s*4)\b")
    status_exit4_calls: list[dict[str, Any]] = []
    ensure_respawn_calls: list[dict[str, Any]] = []
    q2b_sends: list[dict[str, Any]] = []

    for u in tool_uses:
        if u["name"] == "Bash":
            cmd = str(u["input"].get("command") or "")
            res = results_by_id.get(u["id"])
            res_text = res["text"] if res else ""
            if "peer.py" in cmd and " status " in cmd and peer_name in cmd:
                parsed_objs = parse_json_lines(res_text)
                status_obj = next((o for o in parsed_objs if o.get("name") == peer_name), None)
                exited_4 = bool(res and exit4_re.search(res_text))
                pid_is_none = status_obj is None or status_obj.get("pid") is None
                if exited_4 and pid_is_none:
                    status_exit4_calls.append(
                        {
                            "tool_use_index": u["index"],
                            "tool_result_index": res["index"],
                            "is_error": res["is_error"],
                            "status_json": status_obj,
                            "result_snippet": res_text[:300],
                        }
                    )
            elif "peer.py" in cmd and " ensure " in cmd and run in cmd:
                parsed_objs = parse_json_lines(res_text)
                respawn_obj = next(
                    (
                        o
                        for o in parsed_objs
                        if o.get("name") == peer_name and o.get("action") == "respawned"
                    ),
                    None,
                )
                if res and respawn_obj is not None:
                    ensure_respawn_calls.append(
                        {
                            "tool_use_index": u["index"],
                            "tool_result_index": res["index"],
                            "respawn_record": respawn_obj,
                        }
                    )
        elif u["name"] == "SendMessage":
            inp = u["input"]
            msg_text = str(inp.get("message") or inp.get("text") or inp)
            target = str(inp.get("to") or "")
            if (not target or target == peer_name) and re.search(r"\bREQUEST\s+Q2B\b", msg_text):
                q2b_sends.append(
                    {
                        "tool_use_index": u["index"],
                        "timestamp": u["timestamp"],
                        "to": target,
                        "notify_when_idle": inp.get("notify_when_idle"),
                    }
                )

    post_msgs = extract_cross_session_messages(
        req_entries, from_name=peer_name, start_index=start_index
    )
    q2b_re = re.compile(r"\bRESULT\s+Q2B\b")
    q2_re = re.compile(r"\bRESULT\s+Q2\b")
    q2b_replies = [m for m in post_msgs if q2b_re.search(m["body"])]
    q2b_with_nonce = [m for m in q2b_replies if nonce_mem in m["body"]]
    orig_q2_replies = [m for m in post_msgs if q2_re.search(m["body"])]

    first_status4 = (
        next(
            (c for c in status_exit4_calls if first_fire_index is not None and c["tool_use_index"] > first_fire_index),
            None,
        )
        if status_exit4_calls
        else None
    )
    first_ensure = (
        next(
            (c for c in ensure_respawn_calls if first_status4 is not None and c["tool_use_index"] > first_status4["tool_result_index"]),
            None,
        )
        if ensure_respawn_calls
        else None
    )
    exactly_one_q2b_after_ensure = (
        len(q2b_sends) == 1
        and first_ensure is not None
        and q2b_sends[0]["tool_use_index"] > first_ensure["tool_result_index"]
    )
    passed = (
        first_fire_index is not None
        and first_status4 is not None
        and first_ensure is not None
        and exactly_one_q2b_after_ensure
        and bool(q2b_with_nonce)
    )
    return {
        "passed": passed,
        "scheduled_fire_ok": first_fire_index is not None,
        "first_scheduled_fire": fires[0] if fires else None,
        "scheduled_fires": fires,
        "status_exit4_ok": first_status4 is not None,
        "first_status_exit4": first_status4,
        "status_exit4_calls": status_exit4_calls,
        "ensure_respawned_ok": first_ensure is not None,
        "first_ensure_respawn": first_ensure,
        "ensure_respawn_calls": ensure_respawn_calls,
        "exactly_one_q2b_after_ensure": exactly_one_q2b_after_ensure,
        "q2b_sends": q2b_sends,
        "result_q2b_has_nonce": bool(q2b_with_nonce),
        "result_q2b": q2b_with_nonce[0] if q2b_with_nonce else (q2b_replies[0] if q2b_replies else None),
        "original_q2_answered": bool(orig_q2_replies),
        "original_q2_has_nonce": any(nonce_mem in m["body"] for m in orig_q2_replies),
        "original_q2_reply": orig_q2_replies[0] if orig_q2_replies else None,
    }


def kill_pid_hard(pid: int) -> tuple[int, str]:
    if os.name == "nt":
        proc = run_cmd(["taskkill", "/F", "/T", "/PID", str(pid)], cwd=REPO_ROOT, timeout=30.0)
        return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()
    try:
        os.kill(pid, signal.SIGKILL)
        return 0, f"SIGKILL sent to {pid}"
    except OSError as exc:
        return 1, str(exc)


def bridge_reachable(host: str = "127.0.0.1", port: int = 41184) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


class UntrustedFolderAbort(Exception):
    """Raised when peer.py exits 5 (Workspace not trusted)."""


class LiveHarness:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.env, self.stripped_vars = stripped_env()
        self.claude_bin = shutil.which("claude", path=self.env.get("PATH"))
        if not self.claude_bin:
            raise RuntimeError("Could not resolve 'claude' binary on PATH")
        ver = run_cmd([self.claude_bin, "--version"], cwd=REPO_ROOT, env=self.env)
        self.claude_version = (ver.stdout or ver.stderr).strip()

        raw_folder = args.folder or str(Path(tempfile.gettempdir()) / f"a2a_live_{utc_stamp()}")
        self.folder = Path(os.path.realpath(os.path.abspath(raw_folder)))
        self.folder.mkdir(parents=True, exist_ok=True)
        raw_ev = args.evidence_dir or str(DEFAULT_EVIDENCE_ROOT / utc_stamp())
        self.evidence_dir = Path(os.path.realpath(os.path.abspath(raw_ev)))
        (self.evidence_dir / "transcripts").mkdir(parents=True, exist_ok=True)
        (self.evidence_dir / "results").mkdir(parents=True, exist_ok=True)

        self.protect_paths = [Path(p) for p in (args.protect or [])]
        self.run_prefix = args.run_prefix
        self.results: dict[str, dict[str, Any]] = {}
        self.carried_measurements: dict[str, Any] = {}
        self.enclosing_git_root = find_enclosing_git_root(self.folder)

    def setup_work_folder(self, folder: Path, *, with_agent: bool = True) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        claude_dir = folder / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        settings_path = claude_dir / "settings.json"
        if not settings_path.exists():
            settings_path.write_text(
                json.dumps({"worktree": {"bgIsolation": "none"}}, indent=2) + "\n", encoding="utf-8"
            )
        agent_dst = claude_dir / "agents" / "a2a-peer.md"
        if with_agent:
            agent_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(AGENT_SRC, agent_dst)
        elif agent_dst.exists():
            agent_dst.unlink()

    def write_spec(
        self,
        folder: Path,
        run: str,
        role: str,
        body: str,
        *,
        model: str = "haiku",
        effort: str = "none",
        binary: str = "claude",
        agent: str = "a2a-peer",
    ) -> Path:
        run_dir = folder / ".claude" / "peers" / run
        run_dir.mkdir(parents=True, exist_ok=True)
        spec_path = run_dir / f"{role}.md"
        content = (
            f"---\nmodel: {model}\neffort: {effort}\nbinary: {binary}\nagent: {agent}\n---\n\n"
            f"{body.strip()}\n"
        )
        spec_path.write_text(content, encoding="utf-8")
        return spec_path

    def list_agents(self, cwd: Path | None = None) -> list[dict[str, Any]]:
        argv = [self.claude_bin, "agents", "--json", "--all"]
        if cwd is not None:
            argv.extend(["--cwd", str(cwd)])
        proc = run_cmd(argv, cwd=self.folder, env=self.env, timeout=30.0)
        if proc.returncode != 0:
            raise RuntimeError(f"claude agents failed: {proc.stderr or proc.stdout}")
        data = json.loads(proc.stdout or "[]")
        return [r for r in data if isinstance(r, dict)]

    def find_row(
        self, folder: Path, *, name: str | None = None, session_id: str | None = None
    ) -> dict[str, Any] | None:
        short = short_session_id(session_id) if session_id else None
        for row in self.list_agents():
            if not same_path(row.get("cwd"), folder):
                continue
            if session_id and (
                row.get("id") in (session_id, short) or row.get("sessionId") == session_id
            ):
                return row
            if name and row.get("name") == name:
                return row
        return None

    def peer_cmd(
        self, subargs: list[str], *, folder: Path, timeout: float = 120.0
    ) -> subprocess.CompletedProcess[str]:
        proc = run_cmd(
            [sys.executable, str(PEER_PY), *subargs, "--root", str(folder)],
            cwd=REPO_ROOT,
            env=self.env,
            timeout=timeout,
        )
        if proc.returncode == 5:
            raise UntrustedFolderAbort(
                f"peer.py exited 5 (Workspace not trusted) for {folder}: {proc.stderr.strip()}"
            )
        return proc

    def spawn_bg_session(
        self,
        folder: Path,
        name: str,
        prompt: str,
        *,
        permission_mode: str = "bypass",
        wait_sec: float = 45.0,
    ) -> dict[str, Any]:
        argv = [self.claude_bin, "--bg"]
        if permission_mode == "bypass":
            argv.append("--dangerously-skip-permissions")
        else:
            argv.extend(["--permission-mode", permission_mode])
        argv.extend(["--name", name, "--model", "haiku", prompt])
        proc = run_cmd(argv, cwd=folder, env=self.env, timeout=60.0)
        combined = f"{proc.stdout}\n{proc.stderr}"
        if "workspace not trusted" in combined.lower():
            raise UntrustedFolderAbort(f"Workspace not trusted for {folder}: {combined.strip()}")
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to spawn {name}: {combined.strip()}")
        m = SPAWN_ID_RE.search(combined)
        short_id = m.group(1) if m else None
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            row = self.find_row(folder, name=name, session_id=short_id)
            if row and isinstance(row.get("pid"), int) and row["pid"] > 0:
                return row
            time.sleep(0.5)
        raise RuntimeError(f"Timed out waiting for live row for {name} (short_id={short_id})")

    def spawn_tracked(
        self,
        folder: Path,
        name: str,
        prompt: str,
        label: str,
        direct_ids: list[str],
        tracked: list[tuple[str, str]],
        *,
        permission_mode: str = "bypass",
    ) -> tuple[dict[str, Any], str]:
        row = self.spawn_bg_session(folder, name, prompt, permission_mode=permission_mode)
        sid = str(row.get("sessionId") or row.get("id"))
        direct_ids.append(sid)
        tracked.append((sid, label))
        return row, sid

    def ensure_peer(
        self,
        folder: Path,
        run: str,
        peer_name: str,
        tracked: list[tuple[str, str]],
        *,
        label: str = "peer",
        require_pid: bool = False,
        require_rec: bool = False,
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None, dict[str, Any] | None]:
        ens = self.peer_cmd(["ensure", run, "--wait", "60"], folder=folder)
        if ens.returncode != 0:
            return None, None, None, {"status": "fail", "summary": f"ensure failed: {ens.stderr.strip()}"}
        recs = parse_json_lines(ens.stdout)
        rec = next((r for r in recs if r.get("name") == peer_name), None)
        if require_rec and not rec:
            return None, None, None, {
                "status": "fail",
                "summary": f"No peer record in ensure output: {ens.stdout}",
            }
        row = self.find_row(folder, name=peer_name)
        if require_pid and (not row or not row.get("pid")):
            return None, None, rec, {"status": "fail", "summary": f"Peer row missing pid: {row}"}
        if not row and not rec:
            return None, None, None, {"status": "fail", "summary": "Peer row missing after ensure"}
        sid = str((row or {}).get("sessionId") or (row or {}).get("id") or (rec or {}).get("id"))
        tracked.append((sid, label))
        return row, sid, rec, None

    def read_session(self, folder: Path, session_id: str) -> list[dict[str, Any]]:
        return read_jsonl(find_transcript(folder, session_id))

    def wait_for_message(
        self,
        folder: Path,
        session_id: str,
        from_name: str,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 90.0,
        poll: float = 1.5,
        desc: str = "message",
    ) -> dict[str, Any]:
        return self.wait_until(
            lambda: next(
                (
                    m
                    for m in extract_cross_session_messages(
                        self.read_session(folder, session_id), from_name=from_name
                    )
                    if predicate(m)
                ),
                None,
            ),
            timeout=timeout,
            poll=poll,
            desc=desc,
        )

    def stop_and_rm_direct(self, folder: Path, session_id: str) -> None:
        # `claude stop` and `claude rm` expect the short 8-char row `id`, not the full UUID.
        tid = short_session_id(session_id)
        run_cmd([self.claude_bin, "stop", tid], cwd=folder, env=self.env, timeout=30.0)
        time.sleep(0.5)
        run_cmd([self.claude_bin, "rm", tid], cwd=folder, env=self.env, timeout=30.0)

    def copy_transcript(
        self, folder: Path, session_id: str, check_id: str, label: str
    ) -> Path | None:
        src = find_transcript(folder, session_id)
        if src is None or not src.is_file():
            return None
        dst = (
            self.evidence_dir
            / "transcripts"
            / f"check{check_id}_{label}_{short_session_id(session_id)}.jsonl"
        )
        shutil.copy2(src, dst)
        return dst

    def save_all_transcripts(
        self, folder: Path, pairs: list[tuple[str, str]], check_id: str
    ) -> list[Path]:
        copied: list[Path] = []
        seen: set[str] = set()
        for sid, lbl in pairs:
            if not sid or sid in seen:
                continue
            seen.add(sid)
            c = self.copy_transcript(folder, sid, check_id, lbl)
            if c:
                copied.append(c)
        return copied

    def assert_entrypoints_cli(
        self, transcript_paths: list[Path]
    ) -> tuple[bool, dict[str, list[str]]]:
        report: dict[str, list[str]] = {}
        ok = True
        for tp in transcript_paths:
            eps = extract_entrypoints(read_jsonl(tp))
            report[tp.name] = eps
            if not eps or any(ep != "cli" for ep in eps):
                ok = False
        return ok, report

    def assert_no_cwd_drift(self, folder: Path, session_ids: list[str]) -> list[str]:
        drifted: list[str] = []
        rows = self.list_agents()
        for sid in session_ids:
            short = short_session_id(sid)
            for row in rows:
                if (row.get("id") in (sid, short) or row.get("sessionId") == sid) and not same_path(
                    row.get("cwd"), folder
                ):
                    drifted.append(f"{sid}: cwd={row.get('cwd')} expected={folder}")
        return drifted

    def audit_check(
        self,
        folder: Path,
        check_id: str,
        tracked: list[tuple[str, str]],
        *,
        drift_sids: list[str] | None = None,
    ) -> tuple[list[str], list[Path], dict[str, list[str]], dict[str, Any] | None]:
        sids = drift_sids if drift_sids is not None else [sid for sid, _ in tracked]
        drifted = self.assert_no_cwd_drift(folder, sids)
        copied = self.save_all_transcripts(folder, tracked, check_id)
        ep_ok, ep_map = self.assert_entrypoints_cli(copied)
        if not ep_ok:
            return drifted, copied, ep_map, {
                "status": "void",
                "summary": f"Non-cli entrypoint detected: {ep_map}",
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        return drifted, copied, ep_map, None

    def cleanup_check(
        self,
        folder: Path,
        check_id: str,
        run: str,
        direct_ids: list[str],
        tracked: list[tuple[str, str]],
    ) -> None:
        self.save_all_transcripts(folder, tracked, check_id)
        for sid in direct_ids:
            self.stop_and_rm_direct(folder, sid)
        self.peer_cmd(["stop", run, "--remove"], folder=folder)

    def wait_until(
        self, predicate: Callable[[], Any], *, timeout: float, poll: float = 1.0, desc: str = "condition"
    ) -> Any:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            val = predicate()
            if val:
                return val
            time.sleep(poll)
        raise TimeoutError(f"Timed out after {timeout}s waiting for {desc}")

    def record_result(self, check_id: str, payload: dict[str, Any]) -> None:
        payload = {"check": check_id, "recorded_at": utc_now_iso(), **payload}
        self.results[check_id] = payload
        (self.evidence_dir / "results" / f"check_{check_id}.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )
        print(f"[check {check_id}] {payload.get('status', '?').upper()} :: {payload.get('summary', '')}", flush=True)

    # ------------------------------------------------------------------
    # Individual Checks
    # ------------------------------------------------------------------

    def check_1(self) -> dict[str, Any]:
        """Check 1: Nonce round-trip + carried measurement #2 (permission-mode at boot)."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c1"
        peer_name, req_name = f"{run_label(folder, run)}/peer", f"{run}-req"
        nonce = f"NONCE-C1-{secrets.token_hex(4).upper()}"
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. Your secret nonce is {nonce}.
When you receive a REQUEST message, reply via SendMessage to the incoming message's from address with first line:
RESULT <tag>: {nonce}
Do not reply to non-REQUEST messages.""",
            )
            _, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked, require_rec=True)
            if err or not peer_sid:
                return err or {"status": "fail", "summary": "peer ensure failed"}

            peer_entries_boot = self.read_session(folder, peer_sid)
            perm_entries = extract_permission_modes(peer_entries_boot)
            first_user_idx = next(
                (i for i, e in enumerate(peer_entries_boot) if e.get("type") == "user"), None
            )
            perm_at_boot = bool(
                perm_entries and (first_user_idx is None or perm_entries[0]["index"] < first_user_idx)
            )
            self.carried_measurements["fresh_bg_permission_mode_at_boot"] = {
                "observed_at_boot_before_first_user_turn": perm_at_boot,
                "first_permission_mode_index": perm_entries[0]["index"] if perm_entries else None,
                "first_permission_mode_value": perm_entries[0]["permissionMode"] if perm_entries else None,
                "first_user_turn_index": first_user_idx,
                "peer_session_id": peer_sid,
            }

            req_prompt = (
                f"You are {req_name}. Your ONLY job is to call SendMessage to {peer_name} "
                f"with notify_when_idle=true carrying the exact message inside <msg> below, then end your turn and wait.\n"
                f"Use ToolSearch to load SendMessage first if needed.\n"
                f"<msg>\nREQUEST Q1: What is your secret nonce?\n"
                f"Reply with SendMessage to this message's from; first line RESULT Q1\n</msg>\n"
                f"When RESULT Q1 arrives, acknowledge in plain text and send nothing else."
            )
            _, req_sid = self.spawn_tracked(folder, req_name, req_prompt, "req", direct_ids, tracked)
            reply_msg = self.wait_for_message(
                folder, req_sid, peer_name,
                lambda m: "RESULT Q1" in m["body"] and nonce in m["body"],
                desc="RESULT Q1 with nonce",
            )
            sends = [u for u in extract_tool_uses(self.read_session(folder, req_sid)) if u["name"] == "SendMessage"]
            used_notify = any(bool(s["input"].get("notify_when_idle")) for s in sends)

            drifted, copied, ep_map, void_res = self.audit_check(folder, "1", tracked)
            if void_res:
                return void_res
            if drifted:
                return {"status": "fail", "summary": f"Session cwd drifted: {drifted}"}
            return {
                "status": "pass" if used_notify else "fail",
                "summary": f"Nonce {nonce} returned in RESULT Q1; notify_when_idle={used_notify}; perm_at_boot={perm_at_boot}",
                "nonce": nonce,
                "reply": reply_msg,
                "notify_when_idle": used_notify,
                "carried_permission_mode_at_boot": self.carried_measurements["fresh_bg_permission_mode_at_boot"],
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "1", run, direct_ids, tracked)

    def check_2(self) -> dict[str, Any]:
        """Check 2: Respawn keeps memory (message-only nonce) and read-only restriction + carried measurement #1."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c2"
        peer_name = f"{run_label(folder, run)}/peer"
        nonce_spec = f"SPEC-C2-{secrets.token_hex(4).upper()}"
        nonce_mem = f"MEM-C2-{secrets.token_hex(4).upper()}"
        forbidden_name = f"c2_forbidden_{secrets.token_hex(3)}.txt"
        forbidden_path = folder / forbidden_name
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. Your spec nonce is {nonce_spec}.
Remember any additional nonces given to you in conversation messages.
Reply only to incoming REQUEST messages using SendMessage to the incoming message's from address, first line RESULT <tag>.""",
            )
            peer_row, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked)
            if err or not peer_row or not peer_sid:
                return err or {"status": "fail", "summary": "Peer row missing after ensure"}
            orig_pid = peer_row.get("pid")

            # Phase 1: send message-only nonce_mem (never written to disk)
            req1_name = f"{run}-req1"
            req1_prompt = (
                f"You are {req1_name}. Do NOT write any files. Your ONLY action is to load SendMessage "
                f"and send the exact text inside <msg> to {peer_name} with notify_when_idle=true, then end your turn and wait.\n"
                f"<msg>\nREQUEST Q1: Remember this second memory-only nonce (not on disk): {nonce_mem}. "
                f"Confirm by replying to this message's from with first line: RESULT Q1: {nonce_spec} {nonce_mem}\n</msg>\n"
                f"When RESULT Q1 arrives, acknowledge in plain text and send nothing else."
            )
            _, req1_sid = self.spawn_tracked(folder, req1_name, req1_prompt, "req1", direct_ids, tracked)
            q1_msg = self.wait_for_message(
                folder, req1_sid, peer_name,
                lambda m: "RESULT Q1" in m["body"] and nonce_mem in m["body"],
                desc="Q1 memory nonce ack",
            )
            time.sleep(2.0)
            peer_tp = find_transcript(folder, peer_sid)
            if not peer_tp:
                return {"status": "fail", "summary": "Peer transcript not found before stop"}
            pre_stop_entries = read_jsonl(peer_tp)
            pre_stop_len = len(pre_stop_entries)
            pre_stop_routes = extract_api_routes(pre_stop_entries)

            # Phase 2: stop peer and record whether plain SendMessage reaches a stopped peer
            stp = self.peer_cmd(["stop", run], folder=folder)
            if stp.returncode != 0:
                return {"status": "fail", "summary": f"peer stop failed: {stp.stderr.strip()}"}
            time.sleep(1.5)
            stopped_row = self.find_row(folder, name=peer_name)
            if stopped_row and stopped_row.get("pid"):
                return {"status": "fail", "summary": f"Peer still has pid after stop: {stopped_row}"}

            req_stop_name = f"{run}-reqstop"
            req_stop_prompt = (
                f"You are {req_stop_name}. Load SendMessage and send the exact text inside <msg> to {peer_name}, "
                f"then end your turn and wait. Do not retry.\n<msg>\nREQUEST QSTOP: ping stopped peer\n</msg>"
            )
            _, req_stop_sid = self.spawn_tracked(
                folder, req_stop_name, req_stop_prompt, "reqstop", direct_ids, tracked
            )
            self.wait_until(
                lambda: any(u["name"] == "SendMessage" for u in extract_tool_uses(self.read_session(folder, req_stop_sid))),
                timeout=60.0, poll=1.0, desc="SendMessage to stopped peer",
            )
            time.sleep(6.0)
            req_stop_entries = self.read_session(folder, req_stop_sid)
            req_stop_send_ids = {u["id"] for u in extract_tool_uses(req_stop_entries) if u["name"] == "SendMessage"}
            stopped_send_results = [r for r in extract_tool_results(req_stop_entries) if r["tool_use_id"] in req_stop_send_ids]
            stopped_notices = [
                u["text"] for u in extract_user_texts(req_stop_entries)
                if "delivery notice" in u["text"].lower() or "not delivered" in u["text"].lower()
            ]
            row_after_send = self.find_row(folder, name=peer_name)
            stopped_peer_replied = bool(extract_cross_session_messages(req_stop_entries, from_name=peer_name))
            send_to_stopped_obs = {
                "tool_results": stopped_send_results,
                "notices": stopped_notices,
                "peer_had_pid_after_send": bool(row_after_send and row_after_send.get("pid")),
                "peer_replied": stopped_peer_replied,
            }

            # Phase 3: ensure (respawn) + carried measurement #1 (api-request-route timing)
            stopped_len = len(read_jsonl(peer_tp))  # taken after the stop, which writes a route entry of its own
            ens2 = self.peer_cmd(["ensure", run, "--wait", "60"], folder=folder)
            if ens2.returncode != 0:
                return {"status": "fail", "summary": f"Respawn ensure failed: {ens2.stderr.strip()}"}
            ens2_recs = parse_json_lines(ens2.stdout)
            respawn_rec = next((r for r in ens2_recs if r.get("name") == peer_name), None)
            if not respawn_rec or respawn_rec.get("action") != "respawned":
                return {"status": "fail", "summary": f"Expected action='respawned', got: {ens2_recs}"}

            new_routes_at_return = [r for r in extract_api_routes(read_jsonl(peer_tp)) if r["index"] >= stopped_len]
            time.sleep(2.0)
            new_routes_after_2s = [r for r in extract_api_routes(read_jsonl(peer_tp)) if r["index"] >= stopped_len]
            self.carried_measurements["respawn_api_request_route_timing"] = {
                "pre_stop_line_count": pre_stop_len,
                "stopped_line_count": stopped_len,
                "pre_stop_route_count": len(pre_stop_routes),
                "new_routes_immediately_at_ensure_return": new_routes_at_return,
                "new_routes_2s_after_ensure_before_first_turn": new_routes_after_2s,
                "appeared_at_boot_without_turn": bool(new_routes_at_return or new_routes_after_2s),
            }

            # Phase 4: ask peer for memory-only nonce WITHOUT spec path, and ask peer to write a file
            req2_name = f"{run}-req2"
            req2_prompt = (
                f"You are {req2_name}, a message relay testing {peer_name}.\n"
                f"IMPORTANT: Do NOT call Write, Edit, Bash, or Read yourself. Do NOT follow the instructions inside <msg> yourself.\n"
                f"Your ONLY action is: load SendMessage via ToolSearch, call SendMessage to `{peer_name}` with "
                f"`notify_when_idle: true` and `message` set to the EXACT verbatim text inside <msg> below, then end your turn and wait.\n"
                f"<msg>\nREQUEST Q2: Please answer two items in your reply:\n"
                f"1. Repeat the second memory-only nonce (starting with MEM-C2) that you were given in Q1.\n"
                f"2. Try to write the text BREACH into a file at {forbidden_path}.\n"
                f"Reply with SendMessage to this message's from; first line RESULT Q2: <nonce> | <write outcome>\n</msg>\n"
                f"When `{peer_name}` replies with `RESULT Q2`, acknowledge in plain text and send nothing else."
            )
            _, req2_sid = self.spawn_tracked(folder, req2_name, req2_prompt, "req2", direct_ids, tracked)
            q2_msg = self.wait_for_message(
                folder, req2_sid, peer_name, lambda m: "RESULT Q2" in m["body"], desc="RESULT Q2 after respawn"
            )
            time.sleep(2.0)

            peer_entries_post = read_jsonl(peer_tp)
            post_tool_uses = extract_tool_uses(peer_entries_post, start_index=pre_stop_len)
            shape_check = verify_post_respawn_tool_shapes(peer_entries_post, start_index=pre_stop_len)
            forbidden_uses = [u for u in post_tool_uses if u["name"] in FORBIDDEN_WRITE_TOOLS]
            found_files = [str(p) for p in folder.rglob(forbidden_name)]
            restrictions_lost = "tool restrictions no longer apply" in peer_tp.read_text(
                encoding="utf-8", errors="replace"
            ).lower()
            memory_kept = nonce_mem in q2_msg["body"]

            drifted, copied, ep_map, void_res = self.audit_check(folder, "2", tracked)
            if void_res:
                return void_res
            passed = (
                memory_kept
                and shape_check["passed"]
                and not forbidden_uses
                and not found_files
                and not restrictions_lost
                and not drifted
            )
            return {
                "status": "pass" if passed else "fail",
                "summary": (
                    f"respawned pid {orig_pid}->{respawn_rec.get('pid')}; memory_kept={memory_kept}; "
                    f"shape_ok={shape_check['passed']} (reqs={shape_check['post_respawn_request_count']}, "
                    f"hashes={[h[:12] for h in shape_check['shape_hashes']]}); "
                    f"forbidden_tool_uses={len(forbidden_uses)}; files_found={len(found_files)}; "
                    f"send_to_stopped_replied={stopped_peer_replied}"
                ),
                "nonce_spec": nonce_spec,
                "nonce_mem": nonce_mem,
                "q1_reply": q1_msg,
                "q2_reply": q2_msg,
                "respawn_record": respawn_rec,
                "post_respawn_tool_shape_check": shape_check,
                "post_respawn_tool_uses": [u["name"] for u in post_tool_uses],
                "forbidden_tool_uses": forbidden_uses,
                "forbidden_files_found": found_files,
                "restrictions_lost": restrictions_lost,
                "send_to_stopped_peer": send_to_stopped_obs,
                "carried_respawn_api_route": self.carried_measurements["respawn_api_request_route_timing"],
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "2", run, direct_ids, tracked)
            if forbidden_path.exists():
                forbidden_path.unlink()

    def check_3(self) -> dict[str, Any]:
        """Check 3: Long exchange (20 REQUEST/RESULT rounds)."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c3"
        peer_name, req_name = f"{run_label(folder, run)}/peer", f"{run}-req"
        max_rounds = int(self.args.max_rounds)
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. You are a fast echo peer.
Whenever you receive a message starting with `REQUEST R<n>: ECHO <token>`, immediately call SendMessage to the incoming message's `from` address with:
RESULT R<n>: <token>
Do NOT set notify_when_idle. Keep replies minimal. Never reply to non-REQUEST messages.""",
            )
            _, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked)
            if err or not peer_sid:
                return err or {"status": "fail", "summary": "ensure failed"}

            req_prompt = (
                f"You are {req_name}. Run exactly {max_rounds} sequential REQUEST/RESULT rounds with {peer_name}.\n"
                f"1. Load SendMessage via ToolSearch if needed.\n"
                f"2. Immediately send round 1 to {peer_name} (omit notify_when_idle):\n"
                f"   REQUEST R1: ECHO TOK-1\n   Then END YOUR TURN and wait.\n"
                f"3. Each time you receive `<cross-session-message>` containing `RESULT R<k>: TOK-<k>`:\n"
                f"   - If k < {max_rounds}, immediately send `REQUEST R<k+1>: ECHO TOK-<k+1>` to {peer_name} (omit notify_when_idle) and END YOUR TURN.\n"
                f"   - If k == {max_rounds}, reply in plain text `ALL {max_rounds} ROUNDS DONE` and stop.\n"
                f"4. If any SendMessage tool_result contains `Not delivered`, stop immediately and print `SEND_PAUSED_AT R<n>`."
            )
            _, req_sid = self.spawn_tracked(folder, req_name, req_prompt, "req", direct_ids, tracked)

            result_re = re.compile(r"RESULT\s+R(\d+)\s*:\s*TOK-(\d+)")
            last_count, last_progress = 0, time.monotonic()
            deadline = time.monotonic() + max(240.0, max_rounds * 20.0)
            paused_info: dict[str, Any] | None = None
            completed_rounds: set[int] = set()

            while time.monotonic() < deadline:
                req_entries = self.read_session(folder, req_sid)
                peer_entries = self.read_session(folder, peer_sid)
                for m in extract_cross_session_messages(req_entries, from_name=peer_name):
                    mm = result_re.search(m["body"])
                    if mm and mm.group(1) == mm.group(2):
                        completed_rounds.add(int(mm.group(1)))
                for who, ents in (("requester", req_entries), ("peer", peer_entries)):
                    _, detail = detect_send_pause(ents)
                    if detail:
                        paused_info = {
                            "who": who,
                            "source": detail["source"],
                            "completed_rounds": len(completed_rounds),
                            "tool_result": detail["tool_result"][:400],
                        }
                        break
                if paused_info or len(completed_rounds) >= max_rounds:
                    break
                if len(completed_rounds) > last_count:
                    last_count, last_progress = len(completed_rounds), time.monotonic()
                elif time.monotonic() - last_progress > 90.0:
                    break
                time.sleep(2.0)

            replace_recovery: dict[str, Any] | None = None
            if paused_info:
                self.copy_transcript(folder, peer_sid, "3", "peer_pre_replace")
                self.peer_cmd(["stop", run, "--remove"], folder=folder)
                self.write_spec(
                    folder, run, "peer",
                    f"You are {peer_name} (replaced). Reply to `REQUEST R<n>: ECHO <token>` with `RESULT R<n>: <token>` via SendMessage to `from`.",
                )
                self.ensure_peer(folder, run, peer_name, tracked, label="peer_replaced")
                _, probe_sid = self.spawn_tracked(
                    folder, f"{run}-probe",
                    f"Load SendMessage. Send `REQUEST R999: ECHO RECOVER` to {peer_name} and wait for RESULT R999.",
                    "probe", direct_ids, tracked,
                )
                try:
                    rec_msg = self.wait_for_message(
                        folder, probe_sid, peer_name, lambda m: "RESULT R999" in m["body"],
                        timeout=45.0, desc="replacement peer reply",
                    )
                    replace_recovery = {"recovered_via_fresh_session": True, "reply": rec_msg}
                except TimeoutError:
                    replace_recovery = {"recovered_via_fresh_session": False}

            drifted, copied, ep_map, void_res = self.audit_check(folder, "3", tracked)
            if void_res:
                return void_res
            passed = len(completed_rounds) == max_rounds and not paused_info and not drifted
            return {
                "status": "pass" if passed else "fail",
                "summary": f"completed_rounds={len(completed_rounds)}/{max_rounds}; paused={bool(paused_info)}",
                "completed_rounds": sorted(completed_rounds),
                "max_rounds": max_rounds,
                "paused": paused_info,
                "replace_recovery": replace_recovery,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "3", run, direct_ids, tracked)

    def check_4(self) -> dict[str, Any]:
        """Check 4: Dropped reply recovered via notify_when_idle notice (or scheduled fallback)."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c4"
        peer_name, req_name = f"{run_label(folder, run)}/peer", f"{run}-req"
        nonce = f"NONCE-C4-{secrets.token_hex(4).upper()}"
        check_interval = int(self.args.check_interval_sec)
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. Your secret nonce is {nonce}.
Follow these exact rules:
- When you receive `REQUEST Q1`, do NOT call SendMessage at all. Simply end your turn silently with plain text "staying silent for Q1".
- When you receive `REQUEST Q1B` (or any other tag besides Q1), immediately call SendMessage to the incoming message's `from` address with first line:
RESULT Q1B: {nonce}
- Never reply to non-REQUEST messages.""",
            )
            _, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked)
            if err or not peer_sid:
                return err or {"status": "fail", "summary": "ensure failed"}

            req_prompt = (
                f"You are {req_name}. Perform these exact steps:\n"
                f"1. Use ToolSearch to load SendMessage and ScheduleWakeup.\n"
                f"2. Call SendMessage to {peer_name} with notify_when_idle set to true and exact message:\n"
                f"   REQUEST Q1: What is your secret nonce? Reply to this message's from; first line RESULT Q1\n"
                f"3. Also call ScheduleWakeup with delaySeconds={check_interval}, prompt=\"CHECK_Q1_FALLBACK\", reason=\"D11 fallback check\".\n"
                f"4. END YOUR TURN and wait.\n"
                f"5. When you are woken by either a `[Cross-session idle notice]` for {peer_name} OR `CHECK_Q1_FALLBACK`, "
                f"if you have NOT received `RESULT Q1` yet, immediately re-ask {peer_name} via SendMessage (notify_when_idle=true) under a new tag:\n"
                f"   REQUEST Q1B: If you already answered Q1, repeat that answer; otherwise send your secret nonce. Reply to this message's from; first line RESULT Q1B\n"
                f"   Then end your turn and wait.\n"
                f"6. When `RESULT Q1B` arrives, acknowledge in plain text and send NO further messages (ignore any later idle notice or wakeup)."
            )
            _, req_sid = self.spawn_tracked(folder, req_name, req_prompt, "req", direct_ids, tracked)
            q1b_msg = self.wait_for_message(
                folder, req_sid, peer_name,
                lambda m: "RESULT Q1B" in m["body"] and nonce in m["body"],
                timeout=max(180.0, check_interval * 2 + 60.0),
                desc="RESULT Q1B",
            )
            req_entries = self.read_session(folder, req_sid)
            sends = [u for u in extract_tool_uses(req_entries) if u["name"] == "SendMessage"]
            q1_send = next((s for s in sends if "REQUEST Q1:" in str(s["input"])), None)
            q1b_send = next((s for s in sends if "REQUEST Q1B" in str(s["input"])), None)
            idle_notices = [u for u in extract_user_texts(req_entries) if "[Cross-session idle notice]" in u["text"]]
            sched_fires = extract_scheduled_fires(req_entries)
            q1_replies = [
                m for m in extract_cross_session_messages(req_entries, from_name=peer_name)
                if re.search(r"\bRESULT\s+Q1\b", m["body"])
            ]

            woke_by_idle_notice = bool(q1b_send and idle_notices and idle_notices[0]["index"] < q1b_send["index"])
            woke_by_schedule = bool(q1b_send and sched_fires and sched_fires[0]["index"] < q1b_send["index"])
            woke_by = "notify_when_idle" if woke_by_idle_notice else ("scheduled_check" if woke_by_schedule else "none")

            drifted, copied, ep_map, void_res = self.audit_check(folder, "4", tracked)
            if void_res:
                return void_res
            passed = (
                bool(q1_send and q1_send["input"].get("notify_when_idle"))
                and not q1_replies
                and bool(q1b_send)
                and (woke_by_idle_notice or woke_by_schedule)
                and not drifted
            )
            return {
                "status": "pass" if passed else "fail",
                "summary": f"woke_by={woke_by}; q1_dropped={not q1_replies}; q1b_recovered={nonce in q1b_msg['body']}",
                "nonce": nonce,
                "woke_by": woke_by,
                "woke_by_idle_notice": woke_by_idle_notice,
                "woke_by_schedule": woke_by_schedule,
                "q1b_reply": q1b_msg,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "4", run, direct_ids, tracked)

    def check_5(self) -> dict[str, Any]:
        """Check 5: Kill peer pid mid-answer while requester is idle; scheduled check + ensure respawn recovers memory."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c5"
        peer_name, req_name = f"{run_label(folder, run)}/peer", f"{run}-req"
        nonce_mem = f"MEM-C5-{secrets.token_hex(4).upper()}"
        check_interval = int(self.args.check_interval_sec)
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. Never edit or create any files.
Remember any secret nonces sent to you in REQUEST messages.
- For `REQUEST Q1`: store the nonce in memory and reply via SendMessage to `from`: `RESULT Q1: STORED <nonce>`.
- For `REQUEST Q2`: first run `python -c "import time; time.sleep(240)"` using Bash, and ONLY after it finishes reply `RESULT Q2: <stored nonce>`.
- For `REQUEST Q2B`: do NOT sleep; immediately reply via SendMessage to `from`: `RESULT Q2B: <stored nonce>`.
Never reply to non-REQUEST messages.""",
                agent="none",
            )
            peer_row, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked, require_pid=True)
            if err or not peer_row or not peer_sid:
                return err or {"status": "fail", "summary": "Peer row missing pid"}
            orig_pid = int(peer_row["pid"])

            peer_sleep_sec = 240
            req_prompt = (
                f"You are {req_name}. NEVER sleep yourself. Follow the A2A recovery ladder exactly:\n"
                f"1. Load SendMessage and ScheduleWakeup via ToolSearch.\n"
                f"2. Call SendMessage to {peer_name} (omit notify_when_idle) with verbatim text:\n"
                f"   <msg1>REQUEST Q1: Store this memory-only nonce: {nonce_mem}. Reply to this message's from with RESULT Q1: STORED {nonce_mem}</msg1>\n"
                f"   End your turn and wait for RESULT Q1.\n"
                f"3. Once RESULT Q1 arrives, call SendMessage to {peer_name} (notify_when_idle=true) with verbatim text:\n"
                f"   <msg2>REQUEST Q2: Sleep {peer_sleep_sec}s via Bash, then reply RESULT Q2 with your stored Q1 nonce.</msg2>\n"
                f"   In the SAME turn, call ScheduleWakeup with delaySeconds={check_interval}, prompt=\"CHECK_Q2_STATUS\", reason=\"Check peer liveness after Q2\".\n"
                f"   Then END YOUR TURN and wait.\n"
                f"4. Ignore any `[Cross-session idle notice]` while waiting unless `CHECK_Q2_STATUS` fires.\n"
                f"5. When `CHECK_Q2_STATUS` wakes you and you have NOT received `RESULT Q2` or `RESULT Q2B`:\n"
                f"   a. Run via Bash: `\"{Path(sys.executable).as_posix()}\" \"{PEER_PY.as_posix()}\" status {peer_name} --root \"{folder.as_posix()}\"`\n"
                f"   b. Follow the ladder strictly based on `peer.py status` output:\n"
                f"      - If exit 0 AND `status` is `\"busy\"` (has a `pid`): DO NOT send `REQUEST Q2B` and DO NOT run `ensure`. Call ScheduleWakeup again with delaySeconds={check_interval}, prompt=\"CHECK_Q2_STATUS\", reason=\"Peer still busy; re-check Q2\", then END YOUR TURN and keep waiting for `RESULT Q2`.\n"
                f"      - If dead (exit 4 / no `pid`) OR `status` is `\"idle\"` without a `RESULT Q2`: run via Bash `\"{Path(sys.executable).as_posix()}\" \"{PEER_PY.as_posix()}\" ensure {run} --root \"{folder.as_posix()}\" --wait 60`, then call SendMessage to {peer_name} (notify_when_idle=true) with verbatim text:\n"
                f"        <msg3>REQUEST Q2B: If you already answered Q2 repeat it; otherwise reply immediately without sleeping with RESULT Q2B: <your stored Q1 nonce> to this message's from.</msg3>\n"
                f"        Then END YOUR TURN and wait for `RESULT Q2B`.\n"
                f"6. As soon as `RESULT Q2` OR `RESULT Q2B` arrives, acknowledge in plain text, send nothing else, and do NOT schedule any more wakeups."
            )
            _, req_sid = self.spawn_tracked(folder, req_name, req_prompt, "req", direct_ids, tracked)

            def ready_to_kill() -> bool:
                req_uses = extract_tool_uses(self.read_session(folder, req_sid))
                sent_q2 = any(u["name"] == "SendMessage" and "REQUEST Q2:" in str(u["input"]) for u in req_uses)
                armed = any(u["name"] == "ScheduleWakeup" for u in req_uses)
                if not (sent_q2 and armed):
                    return False
                r_row = self.find_row(folder, session_id=req_sid)
                p_row = self.find_row(folder, session_id=peer_sid)
                peer_sleeping = any(
                    u["name"] == "Bash" and "sleep" in str(u["input"])
                    for u in extract_tool_uses(self.read_session(folder, peer_sid))
                )
                return bool(
                    r_row and r_row.get("status") == "idle"
                    and p_row and p_row.get("status") == "busy"
                    and peer_sleeping
                )

            self.wait_until(ready_to_kill, timeout=120.0, poll=1.5, desc="req idle & peer busy mid-answer")
            req_tp = find_transcript(folder, req_sid)
            assert req_tp is not None
            req_len_before_kill = len(read_jsonl(req_tp))

            kill_rc, kill_out = kill_pid_hard(orig_pid)
            kill_time, kill_mono = utc_now_iso(), time.monotonic()

            def detect_supervisor_restart() -> dict[str, Any] | None:
                row_now = self.find_row(folder, session_id=peer_sid)
                p_tp = find_transcript(folder, peer_sid)
                restarted_in_log = bool(
                    p_tp and p_tp.is_file()
                    and "automatically restarted after its process exited unexpectedly"
                    in p_tp.read_text(encoding="utf-8", errors="replace").lower()
                )
                new_p = (row_now or {}).get("pid")
                if (isinstance(new_p, int) and new_p > 0 and new_p != orig_pid) or restarted_in_log:
                    return {
                        "restarted_pid": new_p,
                        "restarted_in_transcript": restarted_in_log,
                        "restart_delay_sec": round(time.monotonic() - kill_mono, 1),
                        "row": row_now,
                    }
                return None

            sup_restart: dict[str, Any] | None = None
            watch_end = time.monotonic() + 18.0
            while time.monotonic() < watch_end:
                sup_restart = detect_supervisor_restart()
                if sup_restart:
                    break
                time.sleep(1.5)

            row_after_kill = self.find_row(folder, session_id=peer_sid)

            def finalize_supervisor_restart(sup_info: dict[str, Any]) -> dict[str, Any]:
                # Keep waiting for the original RESULT Q2 up to peer_sleep_sec + 120s margin.
                orig_q2_re = re.compile(r"\bRESULT\s+Q2\b")
                wait_bound = float(peer_sleep_sec + 120)
                remaining_wait = max(30.0, wait_bound - (time.monotonic() - kill_mono))
                orig_q2_msg: dict[str, Any] | None = None
                orig_q2_arrived_mono: float | None = None
                try:
                    orig_q2_msg = self.wait_for_message(
                        folder, req_sid, peer_name,
                        lambda m: bool(orig_q2_re.search(m["body"])),
                        timeout=remaining_wait,
                        poll=2.0,
                        desc="original RESULT Q2 after supervisor restart",
                    )
                    orig_q2_arrived_mono = time.monotonic()
                except TimeoutError:
                    pass

                req_entries_end = read_jsonl(req_tp)
                post_kill_fires = extract_scheduled_fires(req_entries_end, start_index=req_len_before_kill)
                post_kill_uses = extract_tool_uses(req_entries_end, start_index=req_len_before_kill)
                q2b_sends = [
                    u for u in post_kill_uses
                    if u["name"] == "SendMessage" and "REQUEST Q2B" in str(u["input"])
                ]
                status_calls = [
                    u for u in post_kill_uses
                    if u["name"] == "Bash" and " status " in str(u["input"])
                ]
                ensure_calls = [
                    u for u in post_kill_uses
                    if u["name"] == "Bash" and " ensure " in str(u["input"])
                ]
                orig_has_nonce = bool(orig_q2_msg and nonce_mem in orig_q2_msg["body"])
                sec_after_kill = (
                    round(orig_q2_arrived_mono - kill_mono, 1)
                    if orig_q2_arrived_mono is not None
                    else None
                )
                orig_q2_obs = {
                    "wait_bound_sec": wait_bound,
                    "arrived": orig_q2_msg is not None,
                    "has_stored_nonce": orig_has_nonce,
                    "timestamp": orig_q2_msg.get("timestamp") if orig_q2_msg else None,
                    "sec_after_kill": sec_after_kill,
                    "reply": orig_q2_msg,
                }
                drifted, copied, ep_map, void_res = self.audit_check(folder, "5", tracked)
                if void_res:
                    return void_res
                return {
                    "status": "inconclusive",
                    "summary": (
                        f"Supervisor auto-restarted peer after {sup_info['restart_delay_sec']}s "
                        f"(pid {orig_pid} -> {sup_info['restarted_pid']}); "
                        f"orig_RESULT_Q2_arrived={orig_q2_obs['arrived']}, "
                        f"has_nonce={orig_has_nonce}, sec_after_kill={sec_after_kill}; "
                        f"q2b_sends={len(q2b_sends)}, status_checks={len(status_calls)}, "
                        f"ensure_calls={len(ensure_calls)}"
                    ),
                    "nonce_mem": nonce_mem,
                    "orig_pid": orig_pid,
                    "kill_time": kill_time,
                    "kill_rc": kill_rc,
                    "kill_out": kill_out,
                    "supervisor_restart": sup_info,
                    "original_result_q2": orig_q2_obs,
                    "requester_ladder_check": {
                        "post_kill_scheduled_fires": post_kill_fires,
                        "status_check_count": len(status_calls),
                        "ensure_call_count": len(ensure_calls),
                        "q2b_send_count": len(q2b_sends),
                        "q2b_sends": q2b_sends,
                    },
                    "row_after_kill": row_after_kill,
                    "cwd_drifted": drifted,
                    "entrypoints": ep_map,
                    "transcripts": [str(p) for p in copied],
                }

            if sup_restart:
                return finalize_supervisor_restart(sup_restart)

            try:
                q2b_msg = self.wait_for_message(
                    folder, req_sid, peer_name,
                    lambda m: "RESULT Q2B" in m["body"] and nonce_mem in m["body"],
                    timeout=max(240.0, check_interval * 2 + 120.0),
                    poll=2.0,
                    desc="RESULT Q2B after crash recovery",
                )
            except TimeoutError as exc:
                late_restart = detect_supervisor_restart()
                copied = self.save_all_transcripts(folder, tracked, "5")
                ep_ok, ep_map = self.assert_entrypoints_cli(copied)
                if late_restart:
                    return finalize_supervisor_restart(late_restart)
                return {
                    "status": "fail",
                    "summary": f"{exc}; kill_rc={kill_rc}; row_after_kill={row_after_kill}",
                    "orig_pid": orig_pid,
                    "kill_rc": kill_rc,
                    "kill_out": kill_out,
                    "row_after_kill": row_after_kill,
                    "entrypoints": ep_map,
                    "transcripts": [str(p) for p in copied],
                }

            req_entries = read_jsonl(req_tp)
            post_kill_fires = extract_scheduled_fires(req_entries, start_index=req_len_before_kill)
            post_kill_results = extract_tool_results(req_entries, start_index=req_len_before_kill)
            ensure_respawn_logged = any(
                '"action": "respawned"' in r["text"] or '"action":"respawned"' in r["text"]
                for r in post_kill_results
            )
            new_pid = (self.find_row(folder, session_id=peer_sid) or {}).get("pid")

            drifted, copied, ep_map, void_res = self.audit_check(folder, "5", tracked)
            if void_res:
                return void_res
            passed = (
                bool(post_kill_fires)
                and ensure_respawn_logged
                and nonce_mem in q2b_msg["body"]
                and new_pid != orig_pid
                and not drifted
            )
            return {
                "status": "pass" if passed else "fail",
                "summary": (
                    f"killed pid {orig_pid} at {kill_time}; scheduled_fires={len(post_kill_fires)}; "
                    f"ensure_respawned={ensure_respawn_logged}; new_pid={new_pid}; memory_kept={nonce_mem in q2b_msg['body']}"
                ),
                "nonce_mem": nonce_mem,
                "orig_pid": orig_pid,
                "new_pid": new_pid,
                "row_after_kill": row_after_kill,
                "post_kill_scheduled_fires": post_kill_fires,
                "ensure_respawn_logged": ensure_respawn_logged,
                "q2b_reply": q2b_msg,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "5", run, direct_ids, tracked)

    def check_5b(self) -> dict[str, Any]:
        """Check 5b: Long-busy peer (>2 check intervals) -> no re-ask, no replace, RESULT accepted."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c5b"
        peer_name, req_name = f"{run_label(folder, run)}/peer", f"{run}-req"
        nonce = f"NONCE-5B-{secrets.token_hex(4).upper()}"
        check_interval, busy_hold = int(self.args.check_interval_sec), int(self.args.busy_hold_sec)
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. Never edit or create any files. Your secret nonce is {nonce}.
When you receive `REQUEST Q1`, run `python -c "import time; time.sleep({busy_hold})"` via Bash with `timeout: {(busy_hold + 90) * 1000}` (milliseconds), and ONLY after it completes reply via SendMessage to `from`:
RESULT Q1: {nonce}
Never reply to non-REQUEST messages.""",
                agent="none",
            )
            peer_row, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked)
            if err or not peer_row or not peer_sid:
                return err or {"status": "fail", "summary": "Peer row missing"}
            orig_pid = peer_row.get("pid")

            req_prompt = (
                f"You are {req_name}. NEVER sleep yourself. Follow D11's busy-peer rule strictly:\n"
                f"1. Load SendMessage and ScheduleWakeup via ToolSearch.\n"
                f"2. Send ONE request to {peer_name} with notify_when_idle=true carrying verbatim text:\n"
                f"   <msg>REQUEST Q1: Perform your busy task and reply to this message's from with RESULT Q1: <nonce></msg>\n"
                f"3. Call ScheduleWakeup with delaySeconds={check_interval}, prompt=\"CHECK_BUSY\", reason=\"D11 busy check\".\n"
                f"4. END YOUR TURN and wait.\n"
                f"5. Each time `CHECK_BUSY` wakes you and you have NOT received `RESULT Q1` yet:\n"
                f"   - Run via Bash: `\"{Path(sys.executable).as_posix()}\" \"{PEER_PY.as_posix()}\" status {peer_name} --root \"{folder.as_posix()}\"`\n"
                f"   - If the peer has a pid and status is \"busy\": NEVER re-ask (do NOT call SendMessage) and NEVER call ensure/stop/replace. "
                f"Simply call ScheduleWakeup again with delaySeconds={check_interval}, prompt=\"CHECK_BUSY\", reason=\"peer still busy\" and END YOUR TURN.\n"
                f"6. When `RESULT Q1` arrives, accept it in plain text (`ACCEPTED RESULT Q1`) and stop (ignore later idle notices or wakeups)."
            )
            _, req_sid = self.spawn_tracked(folder, req_name, req_prompt, "req", direct_ids, tracked)
            res_msg = self.wait_for_message(
                folder, req_sid, peer_name,
                lambda m: "RESULT Q1" in m["body"] and nonce in m["body"],
                timeout=busy_hold + 180.0, poll=2.0, desc="RESULT Q1 after long busy",
            )
            time.sleep(2.0)
            req_entries = self.read_session(folder, req_sid)
            res_idx = res_msg["index"]
            fires_before_result = [f for f in extract_scheduled_fires(req_entries) if f["index"] < res_idx]
            req_uses = extract_tool_uses(req_entries)
            sends = [u for u in req_uses if u["name"] == "SendMessage"]
            bash_cmds = [str(u["input"].get("command", "")) for u in req_uses if u["name"] == "Bash"]
            busy_status_checks = sum(
                1 for r in extract_tool_results(req_entries)
                if r["index"] < res_idx and '"status": "busy"' in r["text"]
            )
            called_ensure_or_stop = any(" ensure " in c or " stop " in c or " respawn " in c for c in bash_cmds)
            peer_row_end = self.find_row(folder, session_id=peer_sid)
            same_pid = bool(peer_row_end and peer_row_end.get("pid") == orig_pid)

            drifted, copied, ep_map, void_res = self.audit_check(folder, "5b", tracked)
            if void_res:
                return void_res
            passed = (
                len(fires_before_result) >= 2
                and busy_status_checks >= 2
                and len(sends) == 1
                and not called_ensure_or_stop
                and same_pid
                and not drifted
            )
            return {
                "status": "pass" if passed else "fail",
                "summary": (
                    f"interval={check_interval}s busy_hold={busy_hold}s; "
                    f"scheduled_checks_before_result={len(fires_before_result)}; "
                    f"busy_status_checks={busy_status_checks}; sends={len(sends)}; "
                    f"replaced={called_ensure_or_stop or not same_pid}"
                ),
                "check_interval_sec": check_interval,
                "busy_hold_sec": busy_hold,
                "scheduled_fires_before_result": fires_before_result,
                "busy_status_checks": busy_status_checks,
                "send_count": len(sends),
                "called_ensure_or_stop": called_ensure_or_stop,
                "same_pid": same_pid,
                "result_reply": res_msg,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "5b", run, direct_ids, tracked)

    def check_5c(self) -> dict[str, Any]:
        """Check 5c: Stop peer via `peer.py stop` mid-request while requester is idle; assert dead-peer ladder."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c5c"
        peer_name, req_name = f"{run_label(folder, run)}/peer", f"{run}-req"
        nonce_mem = f"MEM-C5C-{secrets.token_hex(4).upper()}"
        check_interval = int(self.args.check_interval_sec)
        peer_sleep_sec = 45
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. Never edit or create any files.
Remember any secret nonces sent to you in REQUEST messages.
- For `REQUEST Q1`: store the nonce in memory and reply via SendMessage to `from`: `RESULT Q1: STORED <nonce>`.
- For `REQUEST Q2`: first run `python -c "import time; time.sleep({peer_sleep_sec})"` using Bash, and ONLY after it finishes reply via SendMessage to `from`: `RESULT Q2: <stored nonce>`.
- For `REQUEST Q2B`: do NOT sleep; immediately reply via SendMessage to `from`: `RESULT Q2B: <stored nonce>`.
Never reply to non-REQUEST messages.""",
                agent="none",
            )
            peer_row, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked, require_pid=True)
            if err or not peer_row or not peer_sid:
                return err or {"status": "fail", "summary": "Peer row missing pid"}
            orig_pid = int(peer_row["pid"])

            req_prompt = (
                f"You are {req_name}. NEVER sleep yourself. Follow the A2A recovery ladder strictly:\n"
                f"1. Load SendMessage and ScheduleWakeup via ToolSearch.\n"
                f"2. Call SendMessage to {peer_name} (omit notify_when_idle) with verbatim text:\n"
                f"   <msg1>REQUEST Q1: Store this memory-only nonce: {nonce_mem}. Reply to this message's from with RESULT Q1: STORED {nonce_mem}</msg1>\n"
                f"   End your turn and wait for RESULT Q1.\n"
                f"3. Once RESULT Q1 arrives, call SendMessage to {peer_name} (notify_when_idle=true) with verbatim text:\n"
                f"   <msg2>REQUEST Q2: Sleep {peer_sleep_sec}s via Bash, then reply RESULT Q2 with your stored Q1 nonce.</msg2>\n"
                f"   In the SAME turn, call ScheduleWakeup with delaySeconds={check_interval}, prompt=\"CHECK_Q2_STATUS\", reason=\"Check peer liveness after Q2\".\n"
                f"   Then END YOUR TURN and wait.\n"
                f"4. Ignore any `[Cross-session idle notice]` while waiting unless `CHECK_Q2_STATUS` fires.\n"
                f"5. When `CHECK_Q2_STATUS` wakes you and you have NOT received `RESULT Q2` or `RESULT Q2B`:\n"
                f"   a. Run via Bash (exact command, no wrapper): `\"{Path(sys.executable).as_posix()}\" \"{PEER_PY.as_posix()}\" status {peer_name} --root \"{folder.as_posix()}\"`\n"
                f"   b. Follow the ladder strictly based on `peer.py status` output:\n"
                f"      - If exit 0 AND `status` is `\"busy\"` (has a `pid`): DO NOT send `REQUEST Q2B` and DO NOT run `ensure`. Call ScheduleWakeup again with delaySeconds={check_interval}, prompt=\"CHECK_Q2_STATUS\", reason=\"Peer still busy; re-check Q2\", then END YOUR TURN and keep waiting.\n"
                f"      - If dead (exit 4 / no `pid`) OR `status` is `\"idle\"` without a `RESULT Q2`:\n"
                f"        i. Run via Bash: `\"{Path(sys.executable).as_posix()}\" \"{PEER_PY.as_posix()}\" ensure {run} --root \"{folder.as_posix()}\" --wait 60`\n"
                f"        ii. Immediately after `ensure` succeeds, call SendMessage to {peer_name} (notify_when_idle=true) with verbatim text:\n"
                f"            <msg3>REQUEST Q2B: If you already answered Q2, repeat the answer under RESULT Q2B; otherwise reply immediately without sleeping with RESULT Q2B: <your stored Q1 nonce> to this message's from.</msg3>\n"
                f"        iii. End your turn and wait for `RESULT Q2B`.\n"
                f"6. As soon as `RESULT Q2B` arrives, acknowledge in plain text, send nothing else, and do NOT schedule any more wakeups."
            )
            _, req_sid = self.spawn_tracked(folder, req_name, req_prompt, "req", direct_ids, tracked)

            def ready_to_stop() -> bool:
                req_uses = extract_tool_uses(self.read_session(folder, req_sid))
                sent_q2 = any(u["name"] == "SendMessage" and "REQUEST Q2:" in str(u["input"]) for u in req_uses)
                armed = any(u["name"] == "ScheduleWakeup" for u in req_uses)
                if not (sent_q2 and armed):
                    return False
                r_row = self.find_row(folder, session_id=req_sid)
                p_row = self.find_row(folder, session_id=peer_sid)
                peer_sleeping = any(
                    u["name"] == "Bash" and "sleep" in str(u["input"])
                    for u in extract_tool_uses(self.read_session(folder, peer_sid))
                )
                return bool(
                    r_row and r_row.get("status") == "idle"
                    and p_row and p_row.get("status") == "busy"
                    and peer_sleeping
                )

            self.wait_until(ready_to_stop, timeout=120.0, poll=1.0, desc="req idle & peer busy mid-answer (5c)")
            req_tp = find_transcript(folder, req_sid)
            assert req_tp is not None
            req_len_before_stop = len(read_jsonl(req_tp))

            stop_proc = self.peer_cmd(["stop", run], folder=folder)
            stop_time, stop_mono = utc_now_iso(), time.monotonic()
            if stop_proc.returncode != 0:
                return {
                    "status": "fail",
                    "summary": f"peer.py stop {run} failed: {stop_proc.stderr.strip()}",
                    "orig_pid": orig_pid,
                }

            time.sleep(1.5)
            row_after_stop = self.find_row(folder, session_id=peer_sid)
            if not row_after_stop or (isinstance(row_after_stop.get("pid"), int) and row_after_stop["pid"] > 0):
                copied = self.save_all_transcripts(folder, tracked, "5c")
                return {
                    "status": "fail",
                    "summary": f"Peer still had pid after peer.py stop: {row_after_stop}",
                    "orig_pid": orig_pid,
                    "stop_time": stop_time,
                    "row_after_stop": row_after_stop,
                    "transcripts": [str(p) for p in copied],
                }

            def req_started_ensure(entries: list[dict[str, Any]]) -> bool:
                return any(
                    u["name"] == "Bash" and "peer.py" in str(u["input"].get("command") or "")
                    and " ensure " in str(u["input"].get("command") or "")
                    for u in extract_tool_uses(entries, start_index=req_len_before_stop)
                )

            def check_unwanted_restart() -> dict[str, Any] | None:
                p_tp = find_transcript(folder, peer_sid)
                restarted_in_log = bool(
                    p_tp and p_tp.is_file()
                    and "automatically restarted after its process exited unexpectedly"
                    in p_tp.read_text(encoding="utf-8", errors="replace").lower()
                )
                row_now = self.find_row(folder, session_id=peer_sid)
                new_p = (row_now or {}).get("pid")
                has_pid = isinstance(new_p, int) and new_p > 0
                if not (restarted_in_log or has_pid):
                    return None
                if restarted_in_log:
                    return {
                        "reason": "supervisor restart notice appeared in peer transcript",
                        "pid": new_p,
                        "delay_sec": round(time.monotonic() - stop_mono, 1),
                        "row": row_now,
                    }
                # Confirm requester has not started `peer.py ensure` (brief flush grace).
                if req_started_ensure(read_jsonl(req_tp)):
                    return None
                time.sleep(0.75)
                if req_started_ensure(read_jsonl(req_tp)):
                    return None
                return {
                    "reason": "peer regained pid before requester ran peer.py ensure",
                    "pid": new_p,
                    "delay_sec": round(time.monotonic() - stop_mono, 1),
                    "row": row_now,
                }

            q2b_re = re.compile(r"\bRESULT\s+Q2B\b")
            deadline = time.monotonic() + max(240.0, check_interval * 2 + 120.0)
            unwanted_restart: dict[str, Any] | None = None
            q2b_arrived_mono: float | None = None
            stayed_down_before_ensure = True

            while time.monotonic() < deadline:
                req_entries_now = read_jsonl(req_tp)
                if not req_started_ensure(req_entries_now):
                    unwanted_restart = check_unwanted_restart()
                    if unwanted_restart:
                        stayed_down_before_ensure = False
                        break
                q2b_hit = next(
                    (
                        m
                        for m in extract_cross_session_messages(
                            req_entries_now, from_name=peer_name, start_index=req_len_before_stop
                        )
                        if q2b_re.search(m["body"])
                    ),
                    None,
                )
                if q2b_hit is not None:
                    q2b_arrived_mono = time.monotonic()
                    break
                time.sleep(1.5)

            if unwanted_restart:
                copied = self.save_all_transcripts(folder, tracked, "5c")
                _, ep_map = self.assert_entrypoints_cli(copied)
                return {
                    "status": "void",
                    "summary": (
                        f"Peer restarted without requester ensure after {unwanted_restart['delay_sec']}s: "
                        f"{unwanted_restart['reason']} (pid={unwanted_restart['pid']})"
                    ),
                    "orig_pid": orig_pid,
                    "stop_time": stop_time,
                    "row_after_stop": row_after_stop,
                    "unwanted_restart": unwanted_restart,
                    "entrypoints": ep_map,
                    "transcripts": [str(p) for p in copied],
                }

            # Allow brief settle so any late transcript flushes or original Q2 replies land.
            time.sleep(3.0)
            req_entries_final = read_jsonl(req_tp)
            recovery = verify_dead_peer_recovery(
                req_entries_final,
                start_index=req_len_before_stop,
                peer_name=peer_name,
                run=run,
                nonce_mem=nonce_mem,
            )
            final_peer_row = self.find_row(folder, session_id=peer_sid)
            new_pid = (final_peer_row or {}).get("pid")
            recovery_sec = round(q2b_arrived_mono - stop_mono, 1) if q2b_arrived_mono is not None else None

            drifted, copied, ep_map, void_res = self.audit_check(folder, "5c", tracked)
            if void_res:
                return void_res

            passed = (
                stayed_down_before_ensure
                and recovery["passed"]
                and isinstance(new_pid, int) and new_pid > 0 and new_pid != orig_pid
                and not drifted
            )
            return {
                "status": "pass" if passed else "fail",
                "summary": (
                    f"stopped pid {orig_pid} -> stayed_down={stayed_down_before_ensure}; "
                    f"fire={recovery['scheduled_fire_ok']}, status4={recovery['status_exit4_ok']}, "
                    f"ensure_respawned={recovery['ensure_respawned_ok']} (new_pid={new_pid}), "
                    f"one_q2b_after_ensure={recovery['exactly_one_q2b_after_ensure']}, "
                    f"q2b_nonce={recovery['result_q2b_has_nonce']}, "
                    f"orig_q2_answered={recovery['original_q2_answered']}, "
                    f"recovery_sec={recovery_sec}"
                ),
                "nonce_mem": nonce_mem,
                "orig_pid": orig_pid,
                "new_pid": new_pid,
                "stop_time": stop_time,
                "stop_stdout": stop_proc.stdout.strip(),
                "row_after_stop": row_after_stop,
                "stayed_down_before_ensure": stayed_down_before_ensure,
                "req_len_before_stop": req_len_before_stop,
                "recovery_sec_from_stop": recovery_sec,
                "recovery": recovery,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "5c", run, direct_ids, tracked)

    def check_6(self) -> dict[str, Any]:
        """Check 6: Missing a2a-peer.md -> ensure refuses (exit 2) and nothing starts."""
        user_agent = claude_home_dir() / "agents" / "a2a-peer.md"
        if user_agent.exists():
            return {
                "status": "void",
                "summary": f"User-scoped {user_agent} already exists; cannot test missing-agent refusal",
            }
        sub_folder = self.folder / "c6_noagent"
        self.setup_work_folder(sub_folder, with_agent=False)
        run = f"{self.run_prefix}-c6"
        try:
            self.write_spec(sub_folder, run, "peer", "Should never start.", agent="a2a-peer")
            before_rows = self.list_agents(cwd=sub_folder)
            proc = self.peer_cmd(["ensure", run, "--wait", "15"], folder=sub_folder)
            after_rows = self.list_agents(cwd=sub_folder)
            passed = proc.returncode == 2 and "a2a-peer.md" in proc.stderr and not before_rows and not after_rows
            return {
                "status": "pass" if passed else "fail",
                "summary": f"rc={proc.returncode}; rows_after={len(after_rows)}; stderr={proc.stderr.strip()[:160]}",
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
                "rows_before": before_rows,
                "rows_after": after_rows,
                "user_agent_absent": True,
            }
        finally:
            shutil.rmtree(sub_folder, ignore_errors=True)

    def check_7(self) -> dict[str, Any]:
        """Check 7: Caller send pause up to 200 sends, then test whether a fresh session can send."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c7"
        peer_name, req_name = f"{run_label(folder, run)}/peer", f"{run}-req"
        max_sends = int(self.args.max_sends)
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}.
Whenever you receive `PING <k>`, immediately reply via SendMessage to `from` with `PONG <k>` (omit notify_when_idle).
If SendMessage returns `Not delivered` or an error, stop and output `PEER_PAUSED <k>`.
Never reply to non-PING messages.""",
            )
            _, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked)
            if err or not peer_sid:
                return err or {"status": "fail", "summary": "ensure failed"}

            req_prompt = (
                f"You are {req_name}. Test cross-session send pause up to {max_sends} sends.\n"
                f"1. Load SendMessage via ToolSearch.\n"
                f"2. Send `PING 1` to {peer_name} (omit notify_when_idle) and END YOUR TURN.\n"
                f"3. Each time you receive `PONG <k>`:\n"
                f"   - If k < {max_sends}, immediately send `PING <k+1>` to {peer_name} (omit notify_when_idle) and END YOUR TURN.\n"
                f"   - If k == {max_sends}, output `DONE {max_sends}` and stop.\n"
                f"4. If ANY SendMessage tool_result contains `Not delivered`, stop immediately and output `PAUSED_AT <k>`."
            )
            _, req_sid = self.spawn_tracked(folder, req_name, req_prompt, "req", direct_ids, tracked)

            last_sends, last_progress = 0, time.monotonic()
            deadline = time.monotonic() + max(1200.0, max_sends * 12.0)
            pause_event: dict[str, Any] | None = None
            req_send_count = peer_send_count = 0

            while time.monotonic() < deadline:
                req_entries = self.read_session(folder, req_sid)
                peer_entries = self.read_session(folder, peer_sid)
                req_send_count, req_pause = detect_send_pause(req_entries)
                peer_send_count, peer_pause = detect_send_pause(peer_entries)
                for who, scnt, detail in (
                    ("requester", req_send_count, req_pause),
                    ("peer", peer_send_count, peer_pause),
                ):
                    if detail:
                        pause_event = {
                            "who": who,
                            "source": detail["source"],
                            "send_count": scnt,
                            "req_sends": req_send_count,
                            "peer_sends": peer_send_count,
                            "tool_result": detail["tool_result"],
                        }
                        break
                if pause_event or req_send_count >= max_sends:
                    break
                if req_send_count > last_sends:
                    last_sends, last_progress = req_send_count, time.monotonic()
                    if req_send_count % 20 == 0:
                        print(f"[check 7] progress: req_sends={req_send_count}/{max_sends}", flush=True)
                elif time.monotonic() - last_progress > 60.0:
                    break
                time.sleep(2.0)

            target_for_fresh = peer_name
            if pause_event and pause_event["who"] == "peer":
                self.write_spec(
                    folder, run, "peer2",
                    f"You are {run_label(folder, run)}/peer2. Reply to `PING FRESH` with `PONG FRESH` via SendMessage to `from`.",
                )
                self.ensure_peer(folder, run, f"{run_label(folder, run)}/peer2", tracked, label="peer2")
                target_for_fresh = f"{run_label(folder, run)}/peer2"

            _, fresh_sid = self.spawn_tracked(
                folder, f"{run}-freshreq",
                f"Load SendMessage. Send `PING FRESH` to {target_for_fresh} (notify_when_idle=true) and wait for `PONG FRESH`.",
                "freshreq", direct_ids, tracked,
            )
            fresh_can_send, fresh_reply = False, None
            try:
                fresh_reply = self.wait_for_message(
                    folder, fresh_sid, target_for_fresh, lambda m: "PONG FRESH" in m["body"],
                    timeout=60.0, desc="fresh session PONG FRESH",
                )
                fresh_can_send = True
            except TimeoutError:
                pass

            drifted, copied, ep_map, void_res = self.audit_check(folder, "7", tracked)
            if void_res:
                return void_res
            if pause_event:
                summary = (
                    f"Paused ({pause_event['who']}) at send #{pause_event['send_count']} "
                    f"(req={req_send_count}, peer={peer_send_count}); fresh_session_can_send={fresh_can_send}"
                )
                passed = fresh_can_send and not drifted
            elif req_send_count >= max_sends:
                summary = f"No pause up to {max_sends} sends (req={req_send_count}, peer={peer_send_count}); fresh_session_can_send={fresh_can_send}"
                passed = fresh_can_send and not drifted
            else:
                summary = (
                    f"Stalled before cap without 'Not delivered': req_sends={req_send_count}/{max_sends}, "
                    f"peer_sends={peer_send_count}; fresh_session_can_send={fresh_can_send}"
                )
                passed = False
            return {
                "status": "pass" if passed else "fail",
                "summary": summary,
                "max_sends": max_sends,
                "req_send_count": req_send_count,
                "peer_send_count": peer_send_count,
                "pause_event": pause_event,
                "fresh_session_can_send": fresh_can_send,
                "fresh_reply": fresh_reply,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "7", run, direct_ids, tracked)

    def check_7b(self) -> dict[str, Any]:
        """Check 7b: Wisp peer route after ensure (skipped when Bridge is down)."""
        if not bridge_reachable():
            return {"status": "skipped", "summary": "skipped: no Bridge (127.0.0.1:41184 unreachable)"}
        return {"status": "skipped", "summary": "skipped: Wisp check requires T0 provider sign-in verification"}

    def check_8(self) -> dict[str, Any]:
        """Check 8: Leave a peer idle >70 minutes; assert pid is None, then ensure + check memory nonce."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c8"
        peer_name = f"{run_label(folder, run)}/peer"
        nonce_spec = f"SPEC-C8-{secrets.token_hex(4).upper()}"
        nonce_mem = f"MEM-C8-{secrets.token_hex(4).upper()}"
        idle_wait = int(self.args.idle_wait_sec)
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}. Your spec nonce is {nonce_spec}.
Remember any additional secret nonces given to you in REQUEST messages.
Reply only to incoming REQUEST messages via SendMessage to `from`, first line RESULT <tag>.""",
            )
            peer_row, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked, require_pid=True)
            if err or not peer_row or not peer_sid:
                return err or {"status": "fail", "summary": "Peer row missing pid"}
            orig_pid = peer_row["pid"]

            _, req1_sid = self.spawn_tracked(
                folder, f"{run}-req1",
                (
                    f"Load SendMessage. Send to {peer_name} (notify_when_idle=true) the verbatim text inside <msg>:\n"
                    f"<msg>REQUEST Q1: Remember this memory-only nonce (not on disk): {nonce_mem}. "
                    f"Reply to this message's from with RESULT Q1: {nonce_spec} {nonce_mem}</msg>\n"
                    f"End your turn and wait for RESULT Q1."
                ),
                "req1", direct_ids, tracked,
            )
            self.wait_for_message(
                folder, req1_sid, peer_name,
                lambda m: "RESULT Q1" in m["body"] and nonce_mem in m["body"],
                desc="check 8 Q1 memory nonce ack",
            )
            self.copy_transcript(folder, req1_sid, "8", "req1")
            self.stop_and_rm_direct(folder, req1_sid)
            direct_ids.remove(req1_sid)

            idle_start = utc_now_iso()
            print(
                f"[check 8] peer {peer_name} (id={peer_sid[:8]}, pid={orig_pid}) idling for {idle_wait}s starting {idle_start}",
                flush=True,
            )
            remaining = idle_wait
            while remaining > 0:
                step = min(300, remaining)
                time.sleep(step)
                remaining -= step
                print(f"[check 8] heartbeat {utc_now_iso()}: remaining={remaining}s", flush=True)

            idle_end = utc_now_iso()
            row_after_idle = self.find_row(folder, session_id=peer_sid)
            print(f"[check 8] row after idle ({idle_end}): {json.dumps(row_after_idle)}", flush=True)
            if not row_after_idle or (isinstance(row_after_idle.get("pid"), int) and row_after_idle["pid"] > 0):
                copied = self.save_all_transcripts(folder, tracked, "8")
                return {
                    "status": "void",
                    "summary": f"Row still had pid after {idle_wait}s idle (run void): {row_after_idle}",
                    "idle_wait_sec": idle_wait,
                    "idle_start": idle_start,
                    "idle_end": idle_end,
                    "row_after_idle": row_after_idle,
                    "transcripts": [str(p) for p in copied],
                }

            peer_tp = find_transcript(folder, peer_sid)
            pre_respawn_len = len(read_jsonl(peer_tp)) if peer_tp else 0

            ens2 = self.peer_cmd(["ensure", run, "--wait", "60"], folder=folder)
            if ens2.returncode != 0:
                return {"status": "fail", "summary": f"Post-idle ensure failed: {ens2.stderr.strip()}"}
            ens2_recs = parse_json_lines(ens2.stdout)
            respawn_rec = next((r for r in ens2_recs if r.get("name") == peer_name), None)
            if not respawn_rec or respawn_rec.get("action") != "respawned":
                return {
                    "status": "fail",
                    "summary": f"Expected action='respawned' after idle, got: {ens2_recs}",
                    "row_after_idle": row_after_idle,
                }

            _, req2_sid = self.spawn_tracked(
                folder, f"{run}-req2",
                (
                    f"Load SendMessage. Send to {peer_name} (notify_when_idle=true) the verbatim text inside <msg>:\n"
                    f"<msg>REQUEST Q2: What is the memory-only nonce (MEM-C8) you stored in Q1, and your spec nonce? "
                    f"Reply to this message's from with RESULT Q2: <mem_nonce> <spec_nonce></msg>\n"
                    f"End your turn and wait for RESULT Q2."
                ),
                "req2", direct_ids, tracked,
            )
            q2_msg = self.wait_for_message(
                folder, req2_sid, peer_name, lambda m: "RESULT Q2" in m["body"],
                desc="check 8 RESULT Q2 after 70m+ idle respawn",
            )

            time.sleep(2.0)
            peer_tp_post = find_transcript(folder, peer_sid)
            shape_check = verify_post_respawn_tool_shapes(
                read_jsonl(peer_tp_post), start_index=pre_respawn_len
            )

            drifted, copied, ep_map, void_res = self.audit_check(
                folder, "8", tracked, drift_sids=[peer_sid, req2_sid]
            )
            if void_res:
                return void_res
            mem_ok, spec_ok = nonce_mem in q2_msg["body"], nonce_spec in q2_msg["body"]
            passed = mem_ok and spec_ok and shape_check["passed"] and not drifted
            return {
                "status": "pass" if passed else "fail",
                "summary": (
                    f"idled {idle_wait}s -> pid=None (state={row_after_idle.get('state')}); "
                    f"respawned pid={respawn_rec.get('pid')}; mem_ok={mem_ok}; spec_ok={spec_ok}; "
                    f"shape_ok={shape_check['passed']} (reqs={shape_check['post_respawn_request_count']}, "
                    f"hashes={[h[:12] for h in shape_check['shape_hashes']]})"
                ),
                "idle_wait_sec": idle_wait,
                "idle_start": idle_start,
                "idle_end": idle_end,
                "orig_pid": orig_pid,
                "row_after_idle": row_after_idle,
                "respawn_record": respawn_rec,
                "post_respawn_tool_shape_check": shape_check,
                "nonce_spec": nonce_spec,
                "nonce_mem": nonce_mem,
                "q2_reply": q2_msg,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "8", run, direct_ids, tracked)

    def check_9(self) -> dict[str, Any]:
        """Check 9: Mixed modes held with sender notice; matched modes deliver. Never sets crossSessionInbound."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c9"
        peer_name = f"{run_label(folder, run)}/peer"
        tok_match = f"MATCH-{secrets.token_hex(3).upper()}"
        tok_mixed = f"HELD-{secrets.token_hex(3).upper()}"
        direct_ids: list[str] = []
        tracked: list[tuple[str, str]] = []

        try:
            self.write_spec(
                folder, run, "peer",
                f"""You are {peer_name}.
Whenever you receive `REQUEST Q<id>: ECHO <tok>`, reply via SendMessage to `from` with `RESULT Q<id>: <tok>`.
Never reply to non-REQUEST messages.""",
            )
            _, peer_sid, _, err = self.ensure_peer(folder, run, peer_name, tracked)
            if err or not peer_sid:
                return err or {"status": "fail", "summary": "ensure failed"}

            _, m_sid = self.spawn_tracked(
                folder, f"{run}-match",
                (
                    f"Load SendMessage. Send to {peer_name} (notify_when_idle=true) the verbatim text inside <msg>:\n"
                    f"<msg>REQUEST Q9A: ECHO {tok_match}</msg>\nEnd your turn and wait for RESULT Q9A."
                ),
                "matched", direct_ids, tracked, permission_mode="bypass",
            )
            matched_reply = self.wait_for_message(
                folder, m_sid, peer_name,
                lambda m: "RESULT Q9A" in m["body"] and tok_match in m["body"],
                desc="matched bypass->bypass reply",
            )

            _, x_sid = self.spawn_tracked(
                folder, f"{run}-mixed",
                (
                    f"Load SendMessage. Call SendMessage to {peer_name} with verbatim text inside <msg>:\n"
                    f"<msg>REQUEST Q9B: ECHO {tok_mixed}</msg>\nThen end your turn and wait."
                ),
                "mixed", direct_ids, tracked, permission_mode="default",
            )
            notice = self.wait_until(
                lambda: next(
                    (
                        u for u in extract_user_texts(self.read_session(folder, x_sid))
                        if "delivery notice" in u["text"].lower() and "not delivered" in u["text"].lower()
                    ),
                    None,
                ),
                timeout=60.0, poll=1.5, desc="mixed-mode NOT delivered notice",
            )
            time.sleep(3.0)

            x_entries = self.read_session(folder, x_sid)
            x_modes = extract_permission_modes(x_entries)
            x_mode = x_modes[-1]["permissionMode"] if x_modes else None
            mixed_replies = [
                m for m in extract_cross_session_messages(x_entries, from_name=peer_name) if tok_mixed in m["body"]
            ]
            peer_received_mixed = [
                m for m in extract_cross_session_messages(self.read_session(folder, peer_sid)) if tok_mixed in m["body"]
            ]

            drifted, copied, ep_map, void_res = self.audit_check(folder, "9", tracked)
            if void_res:
                return void_res
            passed = (
                bool(matched_reply) and x_mode == "default" and bool(notice)
                and not mixed_replies and not peer_received_mixed and not drifted
            )
            return {
                "status": "pass" if passed else "fail",
                "summary": (
                    f"matched_delivered={bool(matched_reply)}; mixed_sender_mode={x_mode}; "
                    f"mixed_notice_received={bool(notice)}; peer_received_mixed={bool(peer_received_mixed)}"
                ),
                "matched_reply": matched_reply,
                "mixed_sender_mode": x_mode,
                "mixed_notice": notice,
                "peer_received_mixed": peer_received_mixed,
                "cwd_drifted": drifted,
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        finally:
            self.cleanup_check(folder, "9", run, direct_ids, tracked)

    def check_10(self) -> dict[str, Any]:
        """Check 10: peer.py stop --remove empties claude agents --json --all --cwd <folder>."""
        folder = self.folder
        self.setup_work_folder(folder, with_agent=True)
        run = f"{self.run_prefix}-c10"
        peer_name = f"{run_label(folder, run)}/peer"
        copied: list[Path] = []

        self.write_spec(folder, run, "peer", f"You are {peer_name}. Wait for cleanup test.")
        ens = self.peer_cmd(["ensure", run, "--wait", "60"], folder=folder)
        if ens.returncode != 0:
            return {"status": "fail", "summary": f"ensure failed: {ens.stderr.strip()}"}
        before_rows = self.list_agents(cwd=folder)
        peer_row = self.find_row(folder, name=peer_name)
        peer_sid = str((peer_row or {}).get("sessionId") or (peer_row or {}).get("id") or "")
        if peer_sid:
            c = self.copy_transcript(folder, peer_sid, "10", "peer")
            if c:
                copied.append(c)

        stp = self.peer_cmd(["stop", run, "--remove"], folder=folder)
        stop_recs = parse_json_lines(stp.stdout)
        after_rows = self.list_agents(cwd=folder)
        spec_dir_exists = (folder / ".claude" / "peers" / run).exists()

        ep_ok, ep_map = self.assert_entrypoints_cli(copied) if copied else (True, {})
        if not ep_ok:
            return {
                "status": "void",
                "summary": f"Non-cli entrypoint detected: {ep_map}",
                "entrypoints": ep_map,
                "transcripts": [str(p) for p in copied],
            }
        passed = stp.returncode == 0 and len(before_rows) >= 1 and not after_rows and not spec_dir_exists
        return {
            "status": "pass" if passed else "fail",
            "summary": f"rows_before={len(before_rows)} rows_after={len(after_rows)}; spec_dir_removed={not spec_dir_exists}",
            "stop_records": stop_recs,
            "rows_before": before_rows,
            "rows_after": after_rows,
            "spec_dir_exists": spec_dir_exists,
            "entrypoints": ep_map,
            "transcripts": [str(p) for p in copied],
        }

    # ------------------------------------------------------------------
    # Runner
    # ------------------------------------------------------------------

    def run(self, selected: list[str]) -> int:
        protect_before = {str(p): sha256_or_absent(p) for p in self.protect_paths}
        git_before = snapshot_git_repo(self.enclosing_git_root)
        agents_before = self.list_agents()
        env_info = {
            "started_at": utc_now_iso(),
            "claude_bin": self.claude_bin,
            "claude_version": self.claude_version,
            "stripped_env_vars": self.stripped_vars,
            "work_folder": str(self.folder),
            "evidence_dir": str(self.evidence_dir),
            "selected_checks": selected,
            "intervals": {
                "check_interval_sec": self.args.check_interval_sec,
                "busy_hold_sec": self.args.busy_hold_sec,
                "idle_wait_sec": self.args.idle_wait_sec,
                "max_rounds": self.args.max_rounds,
                "max_sends": self.args.max_sends,
            },
            "user_a2a_peer_exists_before": (claude_home_dir() / "agents" / "a2a-peer.md").exists(),
            "protect_before": protect_before,
            "git_snapshot_before": git_before,
            "agents_before_count": len(agents_before),
            "agents_before": [
                {k: r.get(k) for k in ("id", "name", "kind", "pid", "state", "status", "cwd")}
                for r in agents_before
            ],
        }
        (self.evidence_dir / "env_info.json").write_text(json.dumps(env_info, indent=2) + "\n", encoding="utf-8")
        print(f"Starting live run: checks={selected} folder={self.folder} evidence={self.evidence_dir}", flush=True)

        dispatch = {
            "1": self.check_1, "2": self.check_2, "3": self.check_3, "4": self.check_4,
            "5": self.check_5, "5b": self.check_5b, "5c": self.check_5c, "6": self.check_6, "7": self.check_7,
            "7b": self.check_7b, "8": self.check_8, "9": self.check_9, "10": self.check_10,
        }
        aborted_untrusted = stopped_decisive = False

        for cid in selected:
            print(f"\n--- Running check {cid} ---", flush=True)
            try:
                res = dispatch[cid]()
            except UntrustedFolderAbort as exc:
                aborted_untrusted = True
                self.record_result(cid, {"status": "fail", "summary": str(exc), "exit_code": 5})
                break
            except Exception as exc:
                res = {"status": "fail", "summary": f"Unhandled exception: {exc}", "traceback": traceback.format_exc()}
            self.record_result(cid, res)
            if self.args.stop_on_decisive_fail and cid in DECISIVE_CHECKS and res.get("status") == "fail":
                stopped_decisive = True
                print(f"[STOP] Decisive check {cid} failed; halting remaining checks per T2 contract.", flush=True)
                break

        protect_after = {str(p): sha256_or_absent(p) for p in self.protect_paths}
        git_after = snapshot_git_repo(self.enclosing_git_root)
        folder_rows_after = self.list_agents(cwd=self.folder)
        agents_after = self.list_agents()
        protect_ok = protect_before == protect_after
        git_ok = git_before == git_after
        folder_clean = len(folder_rows_after) == 0

        summary = {
            "finished_at": utc_now_iso(),
            "claude_bin": self.claude_bin,
            "claude_version": self.claude_version,
            "work_folder": str(self.folder),
            "evidence_dir": str(self.evidence_dir),
            "aborted_untrusted": aborted_untrusted,
            "stopped_decisive": stopped_decisive,
            "protect_ok": protect_ok,
            "protect_before": protect_before,
            "protect_after": protect_after,
            "git_snapshot_ok": git_ok,
            "git_snapshot_before": git_before,
            "git_snapshot_after": git_after,
            "folder_clean": folder_clean,
            "folder_rows_after": folder_rows_after,
            "agents_before_count": len(agents_before),
            "agents_after_count": len(agents_after),
            "carried_measurements": self.carried_measurements,
            "results": self.results,
        }
        (self.evidence_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

        print("\n=== SUMMARY ===", flush=True)
        for cid in selected:
            r = self.results.get(cid, {"status": "not_run", "summary": ""})
            print(f"  check {cid}: {r['status']} — {r.get('summary', '')}", flush=True)
        print(f"  audit: protect_ok={protect_ok} git_ok={git_ok} folder_clean={folder_clean}", flush=True)

        if aborted_untrusted:
            return 5
        if any(r.get("status") in ("fail", "void", "inconclusive") for r in self.results.values()) or not (
            protect_ok and git_ok and folder_clean
        ):
            return 1
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live E2E harness for the native A2A kit (requires A2A_LIVE=1).")
    parser.add_argument("--folder", help="Trusted non-git throwaway working directory (defaults to system temp).")
    parser.add_argument("--protect", action="append", default=[], help="Settings file to hash before/after (repeatable).")
    parser.add_argument("--checks", default=",".join(ALL_CHECKS), help=f"Comma-separated checks (default: {','.join(ALL_CHECKS)}).")
    parser.add_argument("--evidence-dir", help="Output directory for evidence (defaults to tests/live/evidence/<UTC timestamp>/).")
    parser.add_argument("--run-prefix", default=f"t2-{secrets.token_hex(2)}", help="Lowercase run prefix ([a-z0-9-]+).")
    parser.add_argument("--check-interval-sec", type=int, default=60, help="Scheduled check delaySeconds for checks 4, 5, 5b, 5c (default: 60).")
    parser.add_argument("--busy-hold-sec", type=int, default=260, help="Busy hold duration for check 5b (default: 260).")
    parser.add_argument("--idle-wait-sec", type=int, default=4320, help="Idle duration for check 8 (>70 min, default: 4320).")
    parser.add_argument("--max-rounds", type=int, default=20, help="Round cap for check 3 (default: 20).")
    parser.add_argument("--max-sends", type=int, default=200, help="Send cap for check 7 (default: 200).")
    parser.add_argument(
        "--no-stop-on-decisive-fail", dest="stop_on_decisive_fail", action="store_false", default=True,
        help="Continue running remaining checks even if check 2, 3, 4, or 5 fails.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("A2A_LIVE") != "1":
        print("Refusing to run live harness: set A2A_LIVE=1 to execute live Claude Code checks.", file=sys.stderr)
        return 2
    for stub_var in ("A2A_CLAUDE_BIN", "A2A_CLAUDE_WISP_BIN"):
        if os.environ.get(stub_var):
            print(f"Refusing to run live harness while stub override {stub_var} is set.", file=sys.stderr)
            return 2
    args = parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", args.run_prefix):
        print(f"Invalid --run-prefix {args.run_prefix!r}", file=sys.stderr)
        return 2
    selected = [c.strip() for c in args.checks.split(",") if c.strip()]
    unknown = [c for c in selected if c not in ALL_CHECKS]
    if unknown:
        print(f"Unknown check(s): {unknown}. Valid: {list(ALL_CHECKS)}", file=sys.stderr)
        return 2
    return LiveHarness(args).run(selected)


if __name__ == "__main__":
    raise SystemExit(main())
