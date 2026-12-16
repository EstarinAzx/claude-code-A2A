"""Unit tests for peer.py and agents/a2a-peer.md using a stubbed claude binary."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PEER_PY = REPO_ROOT / "peer.py"
AGENT_DEF = REPO_ROOT / "agents" / "a2a-peer.md"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
STUB_SCRIPT = FIXTURES_DIR / "stub_claude.py"


def read_fixture_lines(filename: str) -> list[str]:
    return (FIXTURES_DIR / filename).read_text(encoding="utf-8").splitlines()


def cwd_to_slug(cwd: str | Path) -> str:
    import re

    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def load_peer_module() -> Any:
    import importlib.util

    spec_loader = importlib.util.spec_from_file_location("peer_mod", PEER_PY)
    assert spec_loader and spec_loader.loader
    peer_mod = importlib.util.module_from_spec(spec_loader)
    sys.modules["peer_mod"] = peer_mod
    spec_loader.loader.exec_module(peer_mod)
    return peer_mod


class PeerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="a2a_peer_test_")
        self.tmp_path = Path(self._tmp.name)
        self.root = self.tmp_path / "project"
        self.root.mkdir(parents=True)
        self.other_cwd = self.tmp_path / "other_worktree"
        self.other_cwd.mkdir(parents=True)
        self.claude_home = self.tmp_path / "claude_home"
        self.claude_home.mkdir(parents=True)
        self.stub_state_dir = self.tmp_path / "stub_state"
        self.stub_state_dir.mkdir(parents=True)
        self.bin_dir = self.tmp_path / "bin"
        self.bin_dir.mkdir(parents=True)

        self.stub_claude_bin = self._make_shim("stub-claude", "claude")
        self.stub_wisp_bin = self._make_shim("stub-wisp", "claude-wisp")

        # Place project-scoped a2a-peer.md by default; tests that check refusal remove it.
        self.install_project_agent()
        self.set_stub_state(rows=[], spawn_plan=[], respawn_plan={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_shim(self, name: str, role: str) -> Path:
        if os.name == "nt":
            shim = self.bin_dir / f"{name}.cmd"
            shim.write_text(
                f'@echo off\r\nset "A2A_STUB_ROLE={role}"\r\n"{sys.executable}" "{STUB_SCRIPT}" %*\r\n',
                encoding="utf-8",
            )
            return shim
        shim = self.bin_dir / name
        shim.write_text(
            f'#!/bin/sh\nA2A_STUB_ROLE="{role}" exec "{sys.executable}" "{STUB_SCRIPT}" "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
        return shim

    def install_project_agent(self, root: Path | None = None) -> Path:
        target_root = root or self.root
        agent_path = target_root / ".claude" / "agents" / "a2a-peer.md"
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text(AGENT_DEF.read_text(encoding="utf-8"), encoding="utf-8")
        return agent_path

    def remove_all_agents(self, root: Path | None = None) -> None:
        target_root = root or self.root
        for path in (
            target_root / ".claude" / "agents" / "a2a-peer.md",
            self.claude_home / "agents" / "a2a-peer.md",
        ):
            if path.exists():
                path.unlink()

    def write_spec(
        self,
        run: str,
        role: str,
        *,
        model: str = "sonnet",
        effort: str | None = "medium",
        binary: str = "claude",
        agent: str = "a2a-peer",
        extra_args: str | None = None,
        session_id: str | None = None,
        body: str = "You are the peer brief.\nKeep answers concise.\n",
        root: Path | None = None,
    ) -> Path:
        target_root = root or self.root
        spec_dir = target_root / ".claude" / "peers" / run
        spec_dir.mkdir(parents=True, exist_ok=True)
        lines = ["---", f"model: {model}"]
        if effort is not None:
            lines.append(f"effort: {effort}")
        lines.append(f"binary: {binary}")
        if extra_args is not None:
            lines.append(f"extra_args: {extra_args}")
        lines.append(f"agent: {agent}")
        if session_id is not None:
            lines.append(f"session_id: {session_id}")
        lines.append("---")
        lines.append("")
        content = "\n".join(lines) + body
        spec_path = spec_dir / f"{role}.md"
        spec_path.write_text(content, encoding="utf-8")
        return spec_path

    def write_transcript(
        self,
        session_id: str,
        lines: list[str],
        *,
        cwd: Path | str | None = None,
    ) -> Path:
        target_cwd = os.path.realpath(os.path.abspath(str(cwd or self.root)))
        project_dir = self.claude_home / "projects" / cwd_to_slug(target_cwd)
        project_dir.mkdir(parents=True, exist_ok=True)
        transcript = project_dir / f"{session_id}.jsonl"
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return transcript

    def set_stub_state(self, **kwargs: Any) -> None:
        state_file = self.stub_state_dir / "state.json"
        state_file.write_text(json.dumps(kwargs, indent=2), encoding="utf-8")
        calls_file = self.stub_state_dir / "calls.jsonl"
        if calls_file.exists():
            calls_file.unlink()

    def get_stub_calls(self) -> list[dict[str, Any]]:
        calls_file = self.stub_state_dir / "calls.jsonl"
        if not calls_file.exists():
            return []
        return [
            json.loads(line)
            for line in calls_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def run_peer(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        drop_env: list[str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["A2A_CLAUDE_BIN"] = str(self.stub_claude_bin)
        env["A2A_CLAUDE_WISP_BIN"] = str(self.stub_wisp_bin)
        env["A2A_STUB_STATE_DIR"] = str(self.stub_state_dir)
        env["A2A_POLL_INTERVAL"] = "0.01"
        env["CLAUDE_CONFIG_DIR"] = str(self.claude_home)
        env["USERPROFILE"] = str(self.tmp_path)
        env["HOME"] = str(self.tmp_path)
        if extra_env:
            env.update(extra_env)
        if drop_env:
            for key in drop_env:
                env.pop(key, None)
        return subprocess.run(
            [sys.executable, str(PEER_PY), *args],
            cwd=str(cwd or self.other_cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )

    def parse_json_lines(self, stdout: str) -> list[dict[str, Any]]:
        return [json.loads(line) for line in stdout.splitlines() if line.strip()]

    def resolved_root(self, root: Path | None = None) -> str:
        return os.path.realpath(os.path.abspath(str(root or self.root)))


class TestAgentDefinition(unittest.TestCase):
    def test_a2a_peer_agent_file_has_exact_read_only_tools(self) -> None:
        self.assertTrue(AGENT_DEF.is_file(), "agents/a2a-peer.md must exist")
        text = AGENT_DEF.read_text(encoding="utf-8")
        self.assertIn("name: a2a-peer", text)
        expected_tools = [
            "Read",
            "Grep",
            "Glob",
            "WebFetch",
            "WebSearch",
            "SendMessage",
            "ListAgents",
            "ToolSearch",
        ]
        tools_line = next(
            (line for line in text.splitlines() if line.strip().startswith("tools:")),
            "",
        )
        self.assertTrue(tools_line, "tools: line missing from agents/a2a-peer.md")
        raw_tools = tools_line.split(":", 1)[1].strip().strip("[]")
        parsed_tools = [t.strip() for t in raw_tools.split(",") if t.strip()]
        self.assertEqual(parsed_tools, expected_tools)
        self.assertNotIn("Bash", parsed_tools)
        self.assertNotIn("Edit", parsed_tools)
        self.assertNotIn("Write", parsed_tools)
        self.assertNotIn("crossSessionInbound", text)


class TestPeerSpawnAndArgv(PeerTestBase):
    def test_exact_spawn_argv_read_only_peer_and_session_id_pinned(self) -> None:
        spec = self.write_spec(
            "relay-alpha",
            "advisor",
            model="sonnet",
            effort="high",
            binary="claude",
            agent="a2a-peer",
            body="Brief body line 1.\nBrief body line 2.\n",
        )
        self.set_stub_state(
            rows=[],
            spawn_plan=[
                {
                    "id": "cc669807",
                    "sessionId": "cc669807-8e93-48ea-ac08-d537d4f53a46",
                    "pid": 12345,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-alpha", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-alpha/advisor",
                    "id": "cc669807",
                    "pid": 12345,
                    "action": "spawned",
                    "mode": "bypassPermissions",
                }
            ],
        )

        calls = self.get_stub_calls()
        spawn_calls = [c for c in calls if c["argv"][:1] == ["--bg"]]
        self.assertEqual(len(spawn_calls), 1)
        expected_spec_abs = os.path.realpath(os.path.abspath(str(spec)))
        self.assertEqual(
            spawn_calls[0]["argv"],
            [
                "--bg",
                "--dangerously-skip-permissions",
                "--name",
                "project/relay-alpha/advisor",
                "--model",
                "sonnet",
                "--effort",
                "high",
                "--agent",
                "a2a-peer",
                f"You are project/relay-alpha/advisor. Read and follow {expected_spec_abs}.",
            ],
        )
        updated = spec.read_text(encoding="utf-8")
        self.assertIn("session_id: cc669807-8e93-48ea-ac08-d537d4f53a46", updated)
        self.assertEqual(updated.count("session_id:"), 1)
        self.assertIn("Brief body line 1.\nBrief body line 2.\n", updated)

    def test_exact_spawn_argv_worker_agent_none_and_wisp_exact_context(self) -> None:
        self.remove_all_agents()  # Worker with agent: none needs no a2a-peer.md
        spec = self.write_spec(
            "vibe-kit",
            "worker",
            model="Neon",
            effort="medium",
            binary="claude-wisp",
            extra_args="--exact-context",
            agent="none",
        )
        self.set_stub_state(
            rows=[],
            spawn_plan=[
                {
                    "id": "b062e484",
                    "sessionId": "b062e484-0b7d-4f86-8ca3-3084d9f87e80",
                    "pid": 22222,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_wisp_custom_endpoint.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "vibe-kit", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        spawn_calls = [c for c in self.get_stub_calls() if c["argv"][:1] == ["--bg"]]
        self.assertEqual(len(spawn_calls), 1)
        self.assertEqual(spawn_calls[0]["stub_role"], "claude-wisp")
        expected_spec_abs = os.path.realpath(os.path.abspath(str(spec)))
        self.assertEqual(
            spawn_calls[0]["argv"],
            [
                "--bg",
                "--exact-context",
                "--dangerously-skip-permissions",
                "--name",
                "project/vibe-kit/worker",
                "--model",
                "Neon",
                "--effort",
                "medium",
                f"You are project/vibe-kit/worker. Read and follow {expected_spec_abs}.",
            ],
        )
        self.assertNotIn("--agent", spawn_calls[0]["argv"])

    def test_shutil_which_resolves_bare_cmd_shim_and_single_env_override_covers_wisp(self) -> None:
        self.write_spec(
            "relay-which",
            "pressure",
            model="Neon",
            binary="claude-wisp",
            extra_args="--exact-context",
            agent="a2a-peer",
        )
        self.set_stub_state(
            rows=[],
            spawn_plan=[
                {
                    "id": "w1112222",
                    "sessionId": "w1112222-0b7d-4f86-8ca3-3084d9f87e80",
                    "pid": 23333,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_wisp_custom_endpoint.jsonl"),
                }
            ],
        )

        # Pass bare shim name without .cmd on PATH and unset A2A_CLAUDE_WISP_BIN.
        proc = self.run_peer(
            ["ensure", "relay-which", "--root", str(self.root), "--wait", "2"],
            extra_env={
                "A2A_CLAUDE_BIN": "stub-claude",
                "PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            },
            drop_env=["A2A_CLAUDE_WISP_BIN"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        spawn_calls = [c for c in self.get_stub_calls() if c["argv"][:1] == ["--bg"]]
        self.assertEqual(len(spawn_calls), 1)
        self.assertEqual(spawn_calls[0]["logical_binary"], "claude-wisp")

    def test_disallowed_extra_args_refused(self) -> None:
        self.write_spec(
            "relay-bad",
            "advisor",
            extra_args="--settings foo.json",
        )
        proc = self.run_peer(["ensure", "relay-bad", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.get_stub_calls(), [])

    def test_untrusted_workspace_exits_5_with_instruction(self) -> None:
        self.write_spec("relay-trust", "advisor")
        self.set_stub_state(rows=[], spawn_plan=[{"untrusted": True, "returncode": 1}])

        proc = self.run_peer(["ensure", "relay-trust", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 5)
        self.assertIn("Workspace not trusted", proc.stderr)
        self.assertIn(self.resolved_root(), proc.stderr)
        self.assertIn("accept the trust prompt", proc.stderr)


class TestNames(PeerTestBase):
    """Names are paths, `<project>/<run>/<role>`: what `claude agents` shows and what SendMessage takes."""

    def row(self, name: str, short: str, *, cwd: Path | None = None, **fields: Any) -> dict[str, Any]:
        sid = f"{short}-0000-4000-8000-000000000001"
        return {
            "id": short, "sessionId": sid, "name": name, "kind": "background",
            "cwd": self.resolved_root(cwd), "startedAt": 1797341418456, **fields,
        }

    def spawn_plan(self, short: str) -> list[dict[str, Any]]:
        return [{
            "id": short, "sessionId": f"{short}-0000-4000-8000-000000000001", "pid": 41001, "status": "idle",
            "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
        }]

    def spawned_name(self) -> str:
        argv = next(c["argv"] for c in self.get_stub_calls() if c["argv"][:1] == ["--bg"])
        return argv[argv.index("--name") + 1]

    def test_run_label_is_readable_and_leaves_room_for_the_member(self) -> None:
        run_label = load_peer_module().run_label
        cases = [
            ("D:/work/textkit", "ticket-loop", "textkit/ticket-loop"),
            ("D:/work/claude cli a2a", "ticket-loop", "claude-cli-a2a/ticket-loop"),
            ("D:/work/autocomplete_extension", "ticket-loop", "autocomplete-ext/ticket-loop"),
            ("D:/work/playground/2", "mvd-tickets", "playground-2/mvd-tickets"),  # "2" alone says nothing
            ("D:/work/My.App", "demo", "my-app/demo"),
            ("D:/work/\u30d7\u30ed\u30b8\u30a7\u30af\u30c8", "demo", "project/demo"),
            ("D:/work/textkit", "release-228-readiness-2026", "text/release-228-readiness-2026"),
        ]
        for root, run, expected in cases:
            with self.subTest(root=root, run=run):
                label = run_label(Path(root), run)
                self.assertEqual(label, expected)
                # `claude agents` shows 40 characters of a name, and the member's own part comes last.
                self.assertLessEqual(len(f"{label}/pressure"), 40)

    def test_name_taken_in_another_folder_gets_a_number(self) -> None:
        # A stopped session counts too: its owner respawns it under the same name later.
        for fields in ({"pid": 5001, "status": "idle"}, {"state": "stopped"}):
            with self.subTest(fields=fields):
                spec = self.write_spec("ticket-loop", "advisor")
                self.set_stub_state(
                    rows=[self.row("project/ticket-loop/advisor", "bbbb2222", cwd=self.other_cwd, **fields)],
                    spawn_plan=self.spawn_plan("aaaa1111"),
                )
                proc = self.run_peer(["ensure", "ticket-loop", "--root", str(self.root), "--wait", "2"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.spawned_name(), "project/ticket-loop/advisor-2")
                self.assertEqual(self.parse_json_lines(proc.stdout)[-1]["name"], "project/ticket-loop/advisor-2")

                for args in (["ensure", "ticket-loop", "--wait", "2"], ["status", "ticket-loop/advisor"]):
                    proc = self.run_peer([*args, "--root", str(self.root)])
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(self.parse_json_lines(proc.stdout)[-1]["name"], "project/ticket-loop/advisor-2")
                proc = self.run_peer(["stop", "ticket-loop", "--root", str(self.root), "--remove"])
                self.assertEqual([r["id"] for r in self.parse_json_lines(proc.stdout)], ["aaaa1111"], proc.stderr)
                self.assertFalse(spec.exists())

    def test_numbered_leftover_in_this_folder_still_counts_as_this_peer(self) -> None:
        # A live, unpinned "-2" of this very peer must not be joined by a second one.
        self.write_spec("ticket-loop", "advisor")
        self.set_stub_state(rows=[self.row("project/ticket-loop/advisor-2", "cccc3333", pid=5003, status="idle")])
        proc = self.run_peer(["ensure", "ticket-loop", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("duplicate", proc.stderr.lower())

    def test_pinned_peer_keeps_the_name_it_was_started_with(self) -> None:
        # Runs started before names became paths: the session, not the naming rule, says what to send to.
        old = "relay-ticket-loop-advisor"
        row = self.row(old, "dddd4444", pid=5004, status="idle")
        self.write_spec("relay-ticket-loop", "advisor", session_id=row["sessionId"])
        self.write_transcript(row["sessionId"], read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        run = ["relay-ticket-loop", "--root", str(self.root)]

        self.set_stub_state(rows=[row])
        proc = self.run_peer(["ensure", *run, "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([(r["name"], r["action"]) for r in self.parse_json_lines(proc.stdout)], [(old, "reused")])
        proc = self.run_peer(["status", "relay-ticket-loop/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.parse_json_lines(proc.stdout)[0]["name"], old)

        asleep = {k: v for k, v in row.items() if k not in ("pid", "status")} | {"state": "done"}
        self.set_stub_state(rows=[asleep], respawn_plan={"dddd4444": {"pid": 5005, "status": "idle"}})
        proc = self.run_peer(["ensure", *run, "--wait", "2"])
        self.assertEqual([(r["name"], r["action"]) for r in self.parse_json_lines(proc.stdout)], [(old, "respawned")], proc.stderr)
        proc = self.run_peer(["stop", *run])
        self.assertEqual([(r["name"], r["action"]) for r in self.parse_json_lines(proc.stdout)], [(old, "stopped")], proc.stderr)

    def test_stop_finds_an_old_name_through_a_spec_that_no_longer_parses(self) -> None:
        row = self.row("relay-demo-advisor", "ffff6666", pid=5007, status="idle")
        spec = self.write_spec("relay-demo", "advisor", session_id=row["sessionId"])
        spec.write_bytes(spec.read_bytes().replace(b"model: sonnet", b"model: \xff\xfe broken line"))
        self.set_stub_state(rows=[row])
        proc = self.run_peer(["stop", "relay-demo", "--root", str(self.root)])
        self.assertEqual([(r["id"], r["action"]) for r in self.parse_json_lines(proc.stdout)], [("ffff6666", "stopped")], proc.stderr)

    def test_ensure_reuses_pinned_peer_with_old_name(self) -> None:
        row = self.row("relay-demo-advisor", "dddd5555", pid=5008, status="idle")
        self.write_spec("relay-demo", "advisor", session_id=row["sessionId"])
        self.write_transcript(row["sessionId"], read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(rows=[row])
        proc = self.run_peer(["ensure", "relay-demo", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            [(r["name"], r["action"]) for r in self.parse_json_lines(proc.stdout)],
            [("relay-demo-advisor", "reused")],
        )

    def test_copied_spec_to_new_role_spawns_its_own_peer(self) -> None:
        row = self.row("project/ticket-loop/advisor", "aaaa1111", pid=5009, status="idle")
        spec = self.write_spec("ticket-loop", "advisor", session_id=row["sessionId"])
        self.write_transcript(row["sessionId"], read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        (spec.parent / "worker.md").write_text(spec.read_text("utf-8").replace("a2a-peer", "none"), "utf-8")
        self.set_stub_state(rows=[row], spawn_plan=self.spawn_plan("bbbb2222"))
        proc = self.run_peer(["ensure", "ticket-loop", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            [(r["name"], r["action"]) for r in self.parse_json_lines(proc.stdout)],
            [("project/ticket-loop/advisor", "reused"), ("project/ticket-loop/worker", "spawned")],
        )

    def test_copied_spec_in_another_run_leaves_original_peer_alone(self) -> None:
        row = self.row("project/ticket-loop/advisor", "aaaa1111", pid=5010, status="idle")
        self.write_spec("ticket-loop", "advisor", session_id=row["sessionId"])
        self.write_transcript(row["sessionId"], read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.write_spec("gauntlet", "advisor", session_id=row["sessionId"])
        self.set_stub_state(rows=[row])
        status_proc = self.run_peer(["status", "gauntlet/advisor", "--root", str(self.root)])
        self.assertEqual(status_proc.returncode, 4, status_proc.stdout)
        self.assertIsNone(self.parse_json_lines(status_proc.stdout)[0]["id"])
        stop_proc = self.run_peer(["stop", "gauntlet", "--remove", "--root", str(self.root)])
        self.assertEqual(stop_proc.returncode, 0, stop_proc.stderr)
        mutating = [c["argv"] for c in self.get_stub_calls() if c["argv"][:1] in (["stop"], ["rm"])]
        self.assertEqual(mutating, [])

    def test_status_takes_the_printed_name_or_run_and_role(self) -> None:
        row = self.row("project/demo/advisor", "eeee5555", pid=5006, status="busy")
        self.write_spec("demo", "advisor", session_id=row["sessionId"])
        self.write_transcript(row["sessionId"], read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(rows=[row])
        for name in ("project/demo/advisor", "project/demo/advisor-2", "demo/advisor", "demo-advisor"):
            with self.subTest(name=name):
                proc = self.run_peer(["status", name, "--root", str(self.root)])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.parse_json_lines(proc.stdout)[0]["name"], "project/demo/advisor")
        for bad in ("a/b/c/d", "demo/", "/advisor", "demo/Bad"):
            with self.subTest(name=bad):
                proc = self.run_peer(["status", bad, "--root", str(self.root)])
                self.assertEqual(proc.returncode, 2, proc.stdout)

    def test_status_takes_old_name_printed_by_ensure(self) -> None:
        row = self.row("vibe-textkit-partner", "dddd4444", pid=5011, status="idle")
        self.write_spec("vibe-textkit", "partner", session_id=row["sessionId"])
        self.write_transcript(row["sessionId"], read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(rows=[row])
        ens = self.run_peer(["ensure", "vibe-textkit", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(ens.returncode, 0, ens.stderr)
        name = self.parse_json_lines(ens.stdout)[0]["name"]
        self.assertEqual(name, "vibe-textkit-partner")
        st = self.run_peer(["status", name, "--root", str(self.root)])
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertEqual(self.parse_json_lines(st.stdout)[0]["name"], "vibe-textkit-partner")

    def test_status_without_spec_uses_live_rows_name(self) -> None:
        self.set_stub_state(rows=[
            self.row("project/ticket-loop/advisor-2", "dead0001", state="done"),
            self.row("project/ticket-loop/advisor", "live0002", pid=5012, status="idle"),
        ])
        proc = self.run_peer(["status", "ticket-loop/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (rec,) = self.parse_json_lines(proc.stdout)
        self.assertEqual((rec["name"], rec["id"]), ("project/ticket-loop/advisor", "live0002"))

    def test_peer_rows_ignores_pinned_session_in_another_folder(self) -> None:
        row = self.row("project/ticket-loop/advisor", "other111", cwd=self.other_cwd, pid=5013, status="idle")
        self.write_spec("ticket-loop", "advisor", session_id=row["sessionId"])
        self.set_stub_state(rows=[row])
        proc = self.run_peer(["status", "ticket-loop/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 4, proc.stdout)
        self.assertIsNone(self.parse_json_lines(proc.stdout)[0]["id"])

    def test_reserved_relay_roles_are_refused_by_ensure_status_and_stop(self) -> None:
        for role in ("main0", "main4", "main12", "leg0", "leg2", "leg12", "then"):
            for form in (f"ticket-loop/{role}", f"project/ticket-loop/{role}", f"project/ticket-loop/{role}-2", f"ticket-loop-{role}"):
                with self.subTest(cmd="status", form=form):
                    self.set_stub_state(rows=[self.row(f"project/ticket-loop/{role}", "leg00001", pid=5050, status="idle")])
                    proc = self.run_peer(["status", form, "--root", str(self.root)])
                    self.assertEqual(proc.returncode, 2, proc.stdout)
                    self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
                    self.assertEqual(self.get_stub_calls(), [])
            with self.subTest(cmd="ensure_and_stop", role=role):
                run = f"reserved-{role}"
                spec = self.write_spec(run, role)
                self.set_stub_state(rows=[self.row(f"project/{run}/{role}", "leg00002", pid=5051, status="idle")])
                for argv in (
                    ["ensure", run, "--root", str(self.root), "--wait", "2"],
                    ["stop", run, "--root", str(self.root)],
                    ["stop", run, "--remove", "--root", str(self.root)],
                ):
                    proc = self.run_peer(argv)
                    self.assertEqual(proc.returncode, 2, f"{argv}: {proc.stdout} {proc.stderr}")
                    self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
                    self.assertEqual(self.get_stub_calls(), [])
                    self.assertTrue(spec.is_file())
        for role in ("main", "maintainer", "leg", "legal", "thence"):
            with self.subTest(allowed=role):
                self.set_stub_state(rows=[])
                proc = self.run_peer(["status", f"ticket-loop/{role}", "--root", str(self.root)])
                self.assertEqual(proc.returncode, 4, proc.stderr)


class TestRowShapesAndLiveness(PeerTestBase):
    def test_live_idle_and_busy_rows_are_reused(self) -> None:
        for status in ("idle", "busy"):
            with self.subTest(status=status):
                sid = "cc669807-8e93-48ea-ac08-d537d4f53a46"
                self.write_spec("relay-live", "advisor", session_id=sid)
                self.write_transcript(
                    sid,
                    read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                )
                self.set_stub_state(
                    rows=[
                        {
                            "id": "cc669807",
                            "sessionId": sid,
                            "name": "project/relay-live/advisor",
                            "kind": "background",
                            "cwd": self.resolved_root(),
                            "startedAt": 1797340793868,
                            "pid": 31001,
                            "status": status,
                        }
                    ]
                )
                proc = self.run_peer(["ensure", "relay-live", "--root", str(self.root), "--wait", "2"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                records = self.parse_json_lines(proc.stdout)
                self.assertEqual(
                    records,
                    [
                        {
                            "name": "project/relay-live/advisor",
                            "id": "cc669807",
                            "pid": 31001,
                            "action": "reused",
                            "mode": "bypassPermissions",
                        }
                    ],
                )
                calls = self.get_stub_calls()
                self.assertEqual([c["argv"] for c in calls], [["agents", "--json", "--all"]])

    def test_live_waiting_row_exits_3_and_does_not_reuse(self) -> None:
        sid = "cc669807-8e93-48ea-ac08-d537d4f53a46"
        self.write_spec("relay-wait", "advisor", session_id=sid)
        self.set_stub_state(
            rows=[
                {
                    "id": "cc669807",
                    "sessionId": sid,
                    "name": "project/relay-wait/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "startedAt": 1797340793868,
                    "pid": 31002,
                    "status": "waiting",
                    "waitingFor": "permission approval",
                }
            ]
        )

        proc = self.run_peer(["ensure", "relay-wait", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 3)
        self.assertIn("needs a human: permission approval", proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_no_pid_rows_all_states_trigger_respawn(self) -> None:
        for state_name in ("done", "stopped", "blocked", "failed"):
            with self.subTest(state=state_name):
                sid = "546015dc-d172-4648-b8bb-9617cfe316c8"
                self.write_spec("relay-dead", "advisor", session_id=sid)
                self.write_transcript(
                    sid,
                    read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                )
                self.set_stub_state(
                    rows=[
                        {
                            "id": "546015dc",
                            "sessionId": sid,
                            "name": "project/relay-dead/advisor",
                            "kind": "background",
                            "cwd": self.resolved_root(),
                            "startedAt": 1797341418456,
                            "state": state_name,
                        }
                    ],
                    respawn_plan={"546015dc": {"pid": 44001, "status": "idle"}},
                )

                proc = self.run_peer(["ensure", "relay-dead", "--root", str(self.root), "--wait", "2"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                records = self.parse_json_lines(proc.stdout)
                self.assertEqual(
                    records,
                    [
                        {
                            "name": "project/relay-dead/advisor",
                            "id": "546015dc",
                            "pid": 44001,
                            "action": "respawned",
                            "mode": "bypassPermissions",
                        }
                    ],
                )
                argv_list = [c["argv"] for c in self.get_stub_calls()]
                self.assertIn(["respawn", "546015dc"], argv_list)
                self.assertFalse(any(a[:1] == ["--bg"] for a in argv_list))

    def test_respawn_waits_for_live_status_after_pid(self) -> None:
        sid = "85dec08b-f27e-4630-8d2a-c30aa754790e"
        self.write_spec("relay-race", "peer", session_id=sid)
        self.write_transcript(
            sid,
            read_fixture_lines("transcript_bypass_anthropic.jsonl"),
        )
        dead_row = {
            "id": "85dec08b",
            "cwd": self.resolved_root(),
            "kind": "background",
            "startedAt": 1797366078733,
            "sessionId": sid,
            "name": "project/relay-race/peer",
            "state": "stopped",
        }
        pid_without_status_row = {**dead_row, "pid": 23824}
        self.set_stub_state(
            rows=[dead_row],
            respawn_plan={
                "85dec08b": {
                    "pid": 23824,
                    "status": "idle",
                    "agents_queue": [[pid_without_status_row]],
                }
            },
        )

        proc = self.run_peer(["ensure", "relay-race", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-race/peer",
                    "id": "85dec08b",
                    "pid": 23824,
                    "action": "respawned",
                    "mode": "bypassPermissions",
                }
            ],
        )
        agents_calls = [c["argv"] for c in self.get_stub_calls() if c["argv"][:1] == ["agents"]]
        self.assertEqual(len(agents_calls), 3)

    def test_status_command_read_only_exit_codes(self) -> None:
        sid = "cc669807-8e93-48ea-ac08-d537d4f53a46"
        self.write_spec("relay-st", "advisor", session_id=sid)
        self.write_transcript(sid, read_fixture_lines("transcript_bypass_anthropic.jsonl"))

        # Healthy busy -> 0
        self.set_stub_state(
            rows=[
                {
                    "id": "cc669807",
                    "sessionId": sid,
                    "name": "project/relay-st/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 51001,
                    "status": "busy",
                }
            ]
        )
        proc = self.run_peer(["status", "relay-st/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec = self.parse_json_lines(proc.stdout)[0]
        self.assertEqual(rec["status"], "busy")
        self.assertEqual(rec["mode"], "bypassPermissions")
        self.assertEqual([c["argv"] for c in self.get_stub_calls()], [["agents", "--json", "--all"]])

        # Waiting -> 3
        self.set_stub_state(
            rows=[
                {
                    "id": "cc669807",
                    "sessionId": sid,
                    "name": "project/relay-st/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 51001,
                    "status": "waiting",
                    "waitingFor": "user input",
                }
            ]
        )
        proc = self.run_peer(["status", "relay-st/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 3)
        self.assertIn("needs a human: user input", proc.stderr)

        # Dead (no pid) -> 4
        self.set_stub_state(
            rows=[
                {
                    "id": "cc669807",
                    "sessionId": sid,
                    "name": "project/relay-st/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "done",
                }
            ]
        )
        proc = self.run_peer(["status", "relay-st/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 4)

        # Missing -> 4
        self.set_stub_state(rows=[])
        proc = self.run_peer(["status", "relay-st/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 4)


class TestSessionPinningAndDuplicates(PeerTestBase):
    def test_spec_without_session_id_spawns_fresh_and_reports_dead_leftover(self) -> None:
        spec = self.write_spec("relay-pin", "worker", agent="none")
        self.set_stub_state(
            rows=[
                {
                    "id": "dead1111",
                    "sessionId": "dead1111-0000-0000-0000-000000000001",
                    "name": "project/relay-pin/worker",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "stopped",
                }
            ],
            spawn_plan=[
                {
                    "id": "live2222",
                    "sessionId": "live2222-0000-0000-0000-000000000002",
                    "pid": 61001,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-pin", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-pin/worker",
                    "id": "dead1111",
                    "pid": None,
                    "action": "leftover",
                    "mode": None,
                },
                {
                    "name": "project/relay-pin/worker",
                    "id": "live2222",
                    "pid": 61001,
                    "action": "spawned",
                    "mode": "bypassPermissions",
                },
            ],
        )
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertFalse(any(a[:1] == ["respawn"] for a in argv_list))
        self.assertIn("session_id: live2222-0000-0000-0000-000000000002", spec.read_text(encoding="utf-8"))

    def test_pinned_session_reused_while_dead_other_row_reported_leftover(self) -> None:
        pinned_sid = "live2222-0000-0000-0000-000000000002"
        self.write_spec("relay-pin2", "advisor", session_id=pinned_sid)
        self.write_transcript(pinned_sid, read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "dead1111",
                    "sessionId": "dead1111-0000-0000-0000-000000000001",
                    "name": "project/relay-pin2/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "done",
                },
                {
                    "id": "live2222",
                    "sessionId": pinned_sid,
                    "name": "project/relay-pin2/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 62001,
                    "status": "idle",
                },
            ]
        )

        proc = self.run_peer(["ensure", "relay-pin2", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-pin2/advisor",
                    "id": "dead1111",
                    "pid": None,
                    "action": "leftover",
                    "mode": None,
                },
                {
                    "name": "project/relay-pin2/advisor",
                    "id": "live2222",
                    "pid": 62001,
                    "action": "reused",
                    "mode": "bypassPermissions",
                },
            ],
        )

    def test_other_live_row_same_name_and_folder_exits_2(self) -> None:
        pinned_sid = "aaaa1111-0000-0000-0000-000000000001"
        self.write_spec("relay-dup", "advisor", session_id=pinned_sid)
        self.set_stub_state(
            rows=[
                {
                    "id": "aaaa1111",
                    "sessionId": pinned_sid,
                    "name": "project/relay-dup/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 63001,
                    "status": "idle",
                },
                {
                    "id": "bbbb2222",
                    "sessionId": "bbbb2222-0000-0000-0000-000000000002",
                    "name": "project/relay-dup/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 63002,
                    "status": "idle",
                },
            ]
        )
        proc = self.run_peer(["ensure", "relay-dup", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("duplicate", proc.stderr.lower())

        self.write_spec("relay-dup2", "advisor")
        self.set_stub_state(
            rows=[
                {
                    "id": "cccc3333",
                    "sessionId": "cccc3333-0000-0000-0000-000000000003",
                    "name": "project/relay-dup2/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 63003,
                    "status": "idle",
                }
            ]
        )
        proc2 = self.run_peer(["ensure", "relay-dup2", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc2.returncode, 2)


class TestWispRouteAndAgentFailClosed(PeerTestBase):
    def test_wisp_respawn_keeps_peer_when_custom_endpoint_present(self) -> None:
        sid = "b062e484-0b7d-4f86-8ca3-3084d9f87e80"
        self.write_spec(
            "relay-wisp-ok",
            "pressure",
            model="Neon",
            binary="claude-wisp",
            extra_args="--exact-context",
            agent="a2a-peer",
            session_id=sid,
        )
        self.write_transcript(sid, read_fixture_lines("transcript_wisp_custom_endpoint.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "b062e484",
                    "sessionId": sid,
                    "name": "project/relay-wisp-ok/pressure",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "done",
                }
            ],
            respawn_plan={"b062e484": {
                "pid": 71001,
                "status": "idle",
                "append_transcript_lines": read_fixture_lines("transcript_wisp_custom_endpoint.jsonl"),
            }},
        )

        proc = self.run_peer(["ensure", "relay-wisp-ok", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-wisp-ok/pressure",
                    "id": "b062e484",
                    "pid": 71001,
                    "action": "respawned",
                    "mode": "bypassPermissions",
                }
            ],
        )
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertIn(["respawn", "b062e484"], argv_list)
        self.assertFalse(any(a[:1] == ["stop"] for a in argv_list))
        self.assertFalse(any(a[:1] == ["--bg"] for a in argv_list))

    def test_wisp_respawn_replaces_peer_when_fell_off_bridge(self) -> None:
        old_sid = "b062e484-0b7d-4f86-8ca3-3084d9f87e80"
        new_sid = "d099e111-0b7d-4f86-8ca3-3084d9f87e99"
        spec = self.write_spec(
            "relay-wisp-fall",
            "pressure",
            model="Neon",
            binary="claude-wisp",
            extra_args="--exact-context",
            agent="a2a-peer",
            session_id=old_sid,
        )
        self.write_transcript(old_sid, read_fixture_lines("transcript_wisp_fell_off_bridge.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "b062e484",
                    "sessionId": old_sid,
                    "name": "project/relay-wisp-fall/pressure",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "done",
                }
            ],
            # The respawned session boots off the bridge: a fresh permission-mode entry and an anthropic route.
            respawn_plan={"b062e484": {
                "pid": 72001,
                "status": "idle",
                "append_transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
            }},
            spawn_plan=[
                {
                    "id": "d099e111",
                    "sessionId": new_sid,
                    "pid": 72002,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_wisp_custom_endpoint.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-wisp-fall", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-wisp-fall/pressure",
                    "id": "d099e111",
                    "pid": 72002,
                    "action": "replaced",
                    "mode": "bypassPermissions",
                }
            ],
        )
        calls = self.get_stub_calls()
        argv_list = [c["argv"] for c in calls]
        self.assertIn(["respawn", "b062e484"], argv_list)
        self.assertIn(["stop", "b062e484"], argv_list)
        spawn_calls = [c for c in calls if c["argv"][:1] == ["--bg"]]
        self.assertEqual(len(spawn_calls), 1)
        self.assertEqual(spawn_calls[0]["stub_role"], "claude-wisp")
        self.assertIn("--exact-context", spawn_calls[0]["argv"])
        spec_text = spec.read_text(encoding="utf-8")
        self.assertIn(f"session_id: {new_sid}", spec_text)
        self.assertEqual(spec_text.count("session_id:"), 1)

    def test_missing_a2a_peer_agent_file_refuses_spawn_and_respawn(self) -> None:
        self.remove_all_agents()
        self.write_spec("relay-noagent", "advisor", agent="a2a-peer")

        proc = self.run_peer(["ensure", "relay-noagent", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("a2a-peer.md", proc.stderr)
        self.assertEqual(self.get_stub_calls(), [])

        # Also refuses respawn when a dead pinned row exists
        sid = "cc669807-8e93-48ea-ac08-d537d4f53a46"
        self.write_spec("relay-noagent-respawn", "advisor", agent="a2a-peer", session_id=sid)
        self.set_stub_state(
            rows=[
                {
                    "id": "cc669807",
                    "sessionId": sid,
                    "name": "project/relay-noagent-respawn/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "stopped",
                }
            ]
        )
        proc2 = self.run_peer(
            ["ensure", "relay-noagent-respawn", "--root", str(self.root), "--wait", "2"]
        )
        self.assertEqual(proc2.returncode, 2)
        self.assertEqual(self.get_stub_calls(), [])

    def test_user_home_a2a_peer_agent_file_is_accepted(self) -> None:
        self.remove_all_agents()
        user_agent = self.claude_home / "agents" / "a2a-peer.md"
        user_agent.parent.mkdir(parents=True, exist_ok=True)
        user_agent.write_text(AGENT_DEF.read_text(encoding="utf-8"), encoding="utf-8")

        self.write_spec("relay-useragent", "advisor", agent="a2a-peer")
        self.set_stub_state(
            rows=[],
            spawn_plan=[
                {
                    "id": "aa112233",
                    "sessionId": "aa112233-1111-2222-3333-444455556666",
                    "pid": 73001,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )
        proc = self.run_peer(["ensure", "relay-useragent", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_tool_restrictions_lost_on_live_peer_stops_removes_and_spawns_fresh(self) -> None:
        old_sid = "7305e8c3-290c-4130-abc2-24eeb5b9b17d"
        new_sid = "88889999-290c-4130-abc2-24eeb5b9b17d"
        spec = self.write_spec("relay-taint", "advisor", agent="a2a-peer", session_id=old_sid)
        self.write_transcript(old_sid, read_fixture_lines("transcript_tool_restrictions_lost.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "7305e8c3",
                    "sessionId": old_sid,
                    "name": "project/relay-taint/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 74001,
                    "status": "idle",
                }
            ],
            spawn_plan=[
                {
                    "id": "88889999",
                    "sessionId": new_sid,
                    "pid": 74002,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-taint", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-taint/advisor",
                    "id": "88889999",
                    "pid": 74002,
                    "action": "replaced",
                    "mode": "bypassPermissions",
                }
            ],
        )
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertIn(["stop", "7305e8c3"], argv_list)
        self.assertIn(["rm", "7305e8c3"], argv_list)
        self.assertTrue(any(a[:1] == ["--bg"] and "--agent" in a for a in argv_list))
        spec_text = spec.read_text(encoding="utf-8")
        self.assertIn(f"session_id: {new_sid}", spec_text)
        self.assertEqual(spec_text.count("session_id:"), 1)

    def test_tool_restrictions_lost_after_respawn_replaces_peer(self) -> None:
        old_sid = "7305e8c3-290c-4130-abc2-24eeb5b9b17d"
        new_sid = "9999aaaa-290c-4130-abc2-24eeb5b9b17d"
        spec = self.write_spec("relay-taint-respawn", "advisor", agent="a2a-peer", session_id=old_sid)
        self.write_transcript(old_sid, read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "7305e8c3",
                    "sessionId": old_sid,
                    "name": "project/relay-taint-respawn/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "done",
                }
            ],
            respawn_plan={
                "7305e8c3": {
                    "pid": 74501,
                    "status": "idle",
                    "append_transcript_lines": [
                        json.dumps(
                            {
                                "type": "system",
                                "content": "Continuing with the default tools: the agent's tool restrictions no longer apply.",
                            }
                        )
                    ],
                }
            },
            spawn_plan=[
                {
                    "id": "9999aaaa",
                    "sessionId": new_sid,
                    "pid": 74502,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(
            ["ensure", "relay-taint-respawn", "--root", str(self.root), "--wait", "2"]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(records[0]["id"], "9999aaaa")
        self.assertEqual(records[0]["action"], "replaced")
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertIn(["respawn", "7305e8c3"], argv_list)
        self.assertIn(["stop", "7305e8c3"], argv_list)
        self.assertIn(["rm", "7305e8c3"], argv_list)
        self.assertIn(f"session_id: {new_sid}", spec.read_text(encoding="utf-8"))

    def test_non_bypass_permission_mode_in_transcript_is_rejected(self) -> None:
        sid = "bc943dfd-d280-4428-b7f0-22ea9048443f"
        self.write_spec("relay-mode", "advisor", session_id=sid)
        self.write_transcript(
            sid,
            [
                json.dumps(
                    {
                        "type": "permission-mode",
                        "permissionMode": "plan",
                        "sessionId": sid,
                    }
                )
            ],
        )
        self.set_stub_state(
            rows=[
                {
                    "id": "bc943dfd",
                    "sessionId": sid,
                    "name": "project/relay-mode/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 75001,
                    "status": "idle",
                }
            ]
        )

        proc = self.run_peer(["ensure", "relay-mode", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("plan", proc.stderr)


class TestSafetyPathsSpacesAndRootIsolation(PeerTestBase):
    def test_root_flag_is_required_on_every_command(self) -> None:
        for cmd in (["ensure", "run-a"], ["status", "run-a/peer"], ["stop", "run-a"]):
            with self.subTest(cmd=cmd):
                proc = self.run_peer(cmd)
                self.assertEqual(proc.returncode, 2)

    def test_unsafe_run_and_role_names_exit_2(self) -> None:
        for bad_run in ("BadCase", "-leading", "has_underscore", "has.dot", "a" * 64):
            with self.subTest(bad_run=bad_run):
                proc = self.run_peer(["ensure", bad_run, "--root", str(self.root)])
                self.assertEqual(proc.returncode, 2)

        spec_dir = self.root / ".claude" / "peers" / "valid-run"
        spec_dir.mkdir(parents=True, exist_ok=True)
        (spec_dir / "Bad_Role.md").write_text(
            "---\nmodel: sonnet\neffort: low\nbinary: claude\nagent: none\n---\nbody\n",
            encoding="utf-8",
        )
        proc = self.run_peer(["ensure", "valid-run", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.get_stub_calls(), [])

    def test_unsafe_root_paths_exit_2(self) -> None:
        for ch in ['"', "%", "!", "^", "&", "|", "<", ">", "\n"]:
            with self.subTest(char=repr(ch)):
                bad_root = str(self.tmp_path / f"bad{ch}dir")
                proc = self.run_peer(["ensure", "valid-run", "--root", bad_root])
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(self.get_stub_calls(), [])

    def test_root_path_with_spaces_and_cwd_isolation(self) -> None:
        spaced_root = self.tmp_path / "my project with spaces"
        spaced_root.mkdir(parents=True)
        self.install_project_agent(spaced_root)
        spec = self.write_spec(
            "relay-space",
            "advisor",
            root=spaced_root,
            model="sonnet",
            effort="medium",
            binary="claude",
            agent="a2a-peer",
        )
        self.set_stub_state(
            rows=[],
            spawn_plan=[
                {
                    "id": "sp112233",
                    "sessionId": "sp112233-1111-2222-3333-444455556666",
                    "pid": 81001,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(
            ["ensure", "relay-space", "--root", str(spaced_root), "--wait", "2"],
            cwd=self.other_cwd,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(records[0]["action"], "spawned")
        self.assertEqual(records[0]["mode"], "bypassPermissions")

        calls = self.get_stub_calls()
        self.assertTrue(len(calls) >= 2)
        expected_root = self.resolved_root(spaced_root)
        for call in calls:
            self.assertEqual(
                os.path.normcase(os.path.realpath(call["cwd"])),
                os.path.normcase(expected_root),
            )
            self.assertNotEqual(
                os.path.normcase(os.path.realpath(call["cwd"])),
                os.path.normcase(self.resolved_root(self.other_cwd)),
            )

        spawn_call = next(c for c in calls if c["argv"][:1] == ["--bg"])
        expected_spec = os.path.realpath(os.path.abspath(str(spec)))
        self.assertEqual(
            spawn_call["argv"][-1],
            f"You are my-project-with/relay-space/advisor. Read and follow {expected_spec}.",
        )


class TestStopAndPrefixIsolation(PeerTestBase):
    def test_stop_without_remove_keeps_specs_and_isolates_prefix_lookalikes(self) -> None:
        spec_foo = self.write_spec("relay-foo", "advisor")
        self.write_spec("relay-foo-bar", "advisor")

        self.set_stub_state(
            rows=[
                {
                    "id": "foo11111",
                    "sessionId": "foo11111-0000-0000-0000-000000000001",
                    "name": "project/relay-foo/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 91001,
                    "status": "idle",
                },
                {
                    "id": "bar22222",
                    "sessionId": "bar22222-0000-0000-0000-000000000002",
                    "name": "relay-foo-bar",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 91002,
                    "status": "idle",
                },
                {
                    "id": "bar33333",
                    "sessionId": "bar33333-0000-0000-0000-000000000003",
                    "name": "project/relay-foo-bar/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 91003,
                    "status": "idle",
                },
                {
                    "id": "oth44444",
                    "sessionId": "oth44444-0000-0000-0000-000000000004",
                    "name": "project/relay-foo/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(self.other_cwd),
                    "pid": 91004,
                    "status": "idle",
                },
            ]
        )

        proc = self.run_peer(["stop", "relay-foo", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-foo/advisor",
                    "id": "foo11111",
                    "pid": 91001,
                    "action": "stopped",
                    "mode": None,
                }
            ],
        )
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertEqual(argv_list, [["agents", "--json", "--all"], ["stop", "foo11111"]])
        self.assertTrue(spec_foo.is_file())

    def test_stop_with_remove_runs_stop_and_rm_and_deletes_run_specs_only(self) -> None:
        spec_foo = self.write_spec("relay-foo", "advisor")
        spec_foo_worker = self.write_spec("relay-foo", "worker", agent="none")
        spec_other = self.write_spec("relay-foo-bar", "advisor")

        self.set_stub_state(
            rows=[
                {
                    "id": "foo11111",
                    "sessionId": "foo11111-0000-0000-0000-000000000001",
                    "name": "project/relay-foo/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 92001,
                    "status": "idle",
                },
                {
                    "id": "foo22222",
                    "sessionId": "foo22222-0000-0000-0000-000000000002",
                    "name": "project/relay-foo/worker",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "stopped",
                },
                {
                    "id": "bar33333",
                    "sessionId": "bar33333-0000-0000-0000-000000000003",
                    "name": "relay-foo-bar",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 92003,
                    "status": "idle",
                },
            ]
        )

        proc = self.run_peer(["stop", "relay-foo", "--root", str(self.root), "--remove"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertEqual(
            argv_list,
            [
                ["agents", "--json", "--all"],
                ["stop", "foo11111"],
                ["rm", "foo11111"],
                ["rm", "foo22222"],
            ],
        )
        self.assertFalse(spec_foo.parent.exists())
        self.assertFalse(spec_foo_worker.exists())
        self.assertTrue(spec_other.is_file())

    def test_stop_remove_handles_refused_rm_and_still_clears_specs(self) -> None:
        spec_worker = self.write_spec("relay-unpushed", "worker", agent="none")
        self.set_stub_state(
            rows=[
                {
                    "id": "wrk99999",
                    "sessionId": "wrk99999-0000-0000-0000-000000000009",
                    "name": "project/relay-unpushed/worker",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 93001,
                    "status": "idle",
                }
            ],
            rm_fail_ids=["wrk99999"],
        )

        proc = self.run_peer(["stop", "relay-unpushed", "--root", str(self.root), "--remove"])
        self.assertEqual(proc.returncode, 0)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(records[0]["action"], "rm_failed")
        self.assertIn("unpushed commits", proc.stderr)
        self.assertIn(
            "row wrk99999 stays; once its worktree branch is pushed or deleted, run `claude rm wrk99999`",
            proc.stderr,
        )
        self.assertFalse(spec_worker.parent.exists())

    def test_stop_remove_drops_peers_folder_only_with_its_last_run(self) -> None:
        peers_dir = self.root / ".claude" / "peers"
        for last_run_has_spec in (True, False):  # False takes cmd_stop's no-spec early return
            with self.subTest(last_run_has_spec=last_run_has_spec):
                self.write_spec("relay-first", "advisor")
                if last_run_has_spec:
                    self.write_spec("relay-last", "advisor")
                else:
                    (peers_dir / "relay-last").mkdir()

                proc = self.run_peer(["stop", "relay-first", "--root", str(self.root), "--remove"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual([p.name for p in peers_dir.iterdir()], ["relay-last"])

                proc = self.run_peer(["stop", "relay-last", "--root", str(self.root), "--remove"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertFalse(peers_dir.exists())
                self.assertTrue(peers_dir.parent.is_dir())

    def test_restriction_phrase_in_conversation_content_does_not_replace_peer(self) -> None:
        # Review M1: a peer that reads or is sent the phrase must keep running with its memory.
        sid = "cc669807-8e93-48ea-ac08-d537d4f53a46"
        self.write_spec("relay-read", "advisor", session_id=sid)
        phrase = "the agent's tool restrictions no longer apply"
        self.write_transcript(
            sid,
            read_fixture_lines("transcript_bypass_anthropic.jsonl")
            + [
                json.dumps({"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": f"peer.py: {phrase}"}]}}),
                json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "text", "text": f"SKILL.md says {phrase}."}]}}),
            ],
        )
        row = {
            "id": "cc669807",
            "sessionId": sid,
            "name": "project/relay-read/advisor",
            "kind": "background",
            "cwd": self.resolved_root(),
            "pid": 31001,
            "status": "busy",
        }
        self.set_stub_state(rows=[row])
        proc = self.run_peer(["ensure", "relay-read", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.parse_json_lines(proc.stdout)[0]["action"], "reused")
        self.assertEqual([c["argv"] for c in self.get_stub_calls()], [["agents", "--json", "--all"]])

        proc = self.run_peer(["status", "relay-read/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_spawn_wait_timeout_pins_session_so_next_ensure_reuses(self) -> None:
        # Review M2: a slow start must not leave a live, unpinned peer that every later ensure calls a duplicate.
        sid = "abcd1234-0000-4000-8000-000000000001"
        spec = self.write_spec("relay-slow", "advisor")
        self.set_stub_state(
            rows=[],
            spawn_plan=[{"id": "abcd1234", "sessionId": sid, "pid": None, "status": None}],
        )
        proc = self.run_peer(["ensure", "relay-slow", "--root", str(self.root), "--wait", "0.5"])
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("session_id: abcd1234", spec.read_text(encoding="utf-8"))

        # The peer comes up healthy after the timeout.
        self.write_transcript(sid, read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(rows=[{
            "id": "abcd1234",
            "sessionId": sid,
            "name": "project/relay-slow/advisor",
            "kind": "background",
            "cwd": self.resolved_root(),
            "pid": 31002,
            "status": "idle",
        }])
        proc = self.run_peer(["ensure", "relay-slow", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.parse_json_lines(proc.stdout)[0]["action"], "reused")

    def test_hyphenated_role_is_refused_so_peer_names_stay_unambiguous(self) -> None:
        # ensure adds "-2" to a name that is taken, so a role may not bring a "-" of its own.
        self.write_spec("a", "b-c")
        self.write_spec("a-b", "c")
        self.set_stub_state(rows=[{
            "id": "abc00001",
            "sessionId": "abc00001-0000-4000-8000-000000000001",
            "name": "project/a-b/c",
            "kind": "background",
            "cwd": self.resolved_root(),
            "pid": 31003,
            "status": "busy",
        }])
        for cmd in (["ensure", "a"], ["stop", "a", "--remove"]):
            with self.subTest(cmd=cmd):
                proc = self.run_peer([*cmd, "--root", str(self.root)])
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertEqual(self.get_stub_calls(), [])
        self.assertTrue((self.root / ".claude" / "peers" / "a-b" / "c.md").exists())

    def test_respawn_judges_old_mode_but_not_old_restriction_warning(self) -> None:
        # Live on 2.1.348: `claude respawn` keeps the session's launch flags and writes no new permission-mode entry.
        sid = "546015dc-d172-4648-b8bb-9617cfe316c8"
        old_warning = json.dumps({"type": "system", "content": "The agent's tool restrictions no longer apply."})
        plan_mode = json.dumps({"type": "permission-mode", "permissionMode": "plan"})
        for appended, code, action in (([], 0, "respawned"), ([plan_mode], 2, None)):
            with self.subTest(appended=appended):
                self.write_spec("relay-old", "advisor", session_id=sid)
                self.write_transcript(sid, [*read_fixture_lines("transcript_bypass_anthropic.jsonl"), old_warning])
                self.set_stub_state(
                    rows=[{
                        "id": "546015dc",
                        "sessionId": sid,
                        "name": "project/relay-old/advisor",
                        "kind": "background",
                        "cwd": self.resolved_root(),
                        "state": "done",
                    }],
                    respawn_plan={"546015dc": {
                        "pid": 44001,
                        "status": "idle",
                        "append_transcript_lines": appended,
                    }},
                )
                proc = self.run_peer(["ensure", "relay-old", "--root", str(self.root), "--wait", "1"])
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual([r["action"] for r in self.parse_json_lines(proc.stdout)], [action] if action else [])

    def test_wisp_respawn_requires_a_fresh_route_entry(self) -> None:
        # Review M4: the old customEndpoint route must not vouch for a respawn whose own route isn't written yet.
        sid = "b062e484-0b7d-4f86-8ca3-3084d9f87e80"
        self.write_spec(
            "relay-wisp-stale",
            "pressure",
            model="Neon",
            binary="claude-wisp",
            extra_args="--exact-context",
            agent="a2a-peer",
            session_id=sid,
        )
        self.write_transcript(sid, read_fixture_lines("transcript_wisp_custom_endpoint.jsonl"))
        self.set_stub_state(
            rows=[{
                "id": "b062e484",
                "sessionId": sid,
                "name": "project/relay-wisp-stale/pressure",
                "kind": "background",
                "cwd": self.resolved_root(),
                "state": "done",
            }],
            respawn_plan={"b062e484": {
                "pid": 71001,
                "status": "idle",
                "append_transcript_lines": read_fixture_lines("transcript_wisp_custom_endpoint.jsonl")[:1],
            }},
        )
        proc = self.run_peer(["ensure", "relay-wisp-stale", "--root", str(self.root), "--wait", "1"])
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("Timed out", proc.stderr)
        self.assertNotIn("respawned", proc.stdout)

    def test_bad_root_exits_2_and_missing_run_folder_says_nothing_to_stop(self) -> None:
        # Review M5: a wrong --root must not look like a successful stop while bypass peers keep running.
        missing_root = str(self.tmp_path / "no-such-project")
        for cmd in (["stop", "relay-x"], ["status", "relay-x/advisor"], ["ensure", "relay-x"]):
            with self.subTest(cmd=cmd):
                proc = self.run_peer([*cmd, "--root", missing_root])
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self.get_stub_calls(), [])

        # Stop stays idempotent for a run with no peers folder, but says so.
        proc = self.run_peer(["stop", "relay-never-used", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("nothing to stop", proc.stderr)
        self.assertEqual(self.get_stub_calls(), [])




class TestReviewMinors(PeerTestBase):
    def test_m1_pinned_session_in_other_cwd_exits_2_without_spawning(self) -> None:
        sid = "moved111-0000-4000-8000-000000000001"
        spec = self.write_spec("relay-moved", "advisor", session_id=sid)
        before_bytes = spec.read_bytes()
        other = self.resolved_root(self.other_cwd)
        self.set_stub_state(
            rows=[
                {
                    "id": "moved111",
                    "sessionId": sid,
                    "name": "project/relay-moved/advisor",
                    "kind": "background",
                    "cwd": other,
                    "pid": 41001,
                    "status": "idle",
                }
            ],
            spawn_plan=[
                {
                    "id": "dup99999",
                    "sessionId": "dup99999-0000-4000-8000-000000000009",
                    "pid": 41002,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-moved", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("project/relay-moved/advisor", proc.stderr)
        self.assertIn(sid, proc.stderr)
        self.assertIn(other, proc.stderr)
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertFalse(any(a[:1] == ["--bg"] for a in argv_list))
        self.assertEqual(spec.read_bytes(), before_bytes)

    def test_m2_resolve_binary_ignores_cwd_planted_claude(self) -> None:
        self.write_spec("relay-cwd", "advisor")
        empty_path = self.tmp_path / "empty_path"
        empty_path.mkdir()
        planted_cwd = self.tmp_path / "planted_cwd"
        planted_cwd.mkdir()
        marker_file = planted_cwd / "planted_ran.marker"

        if os.name == "nt":
            decoy = planted_cwd / "claude.cmd"
            decoy.write_text(f'@echo off\r\necho ran>"{marker_file}"\r\nexit /b 0\r\n', encoding="utf-8")
        else:
            decoy = planted_cwd / "claude"
            decoy.write_text(f'#!/bin/sh\necho ran > "{marker_file}"\nexit 0\n', encoding="utf-8")
            decoy.chmod(decoy.stat().st_mode | stat.S_IXUSR)

        proc = self.run_peer(
            ["ensure", "relay-cwd", "--root", str(self.root), "--wait", "2"],
            cwd=planted_cwd,
            extra_env={"PATH": str(empty_path)},
            drop_env=["A2A_CLAUDE_BIN", "A2A_CLAUDE_WISP_BIN"],
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("Could not resolve", proc.stderr)
        self.assertFalse(marker_file.exists(), "planted binary in cwd must not be executed")

    def test_m3_non_finite_wait_exits_2_with_no_stub_call(self) -> None:
        self.write_spec("relay-nan", "advisor")
        for bad_wait in ("nan", "inf", "-inf"):
            with self.subTest(wait=bad_wait):
                proc = self.run_peer(["ensure", "relay-nan", "--root", str(self.root), "--wait", bad_wait])
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(self.get_stub_calls(), [])

    def test_m3_claude_subprocess_timeout_exits_1(self) -> None:
        self.write_spec("relay-timeout", "advisor")
        self.set_stub_state(rows=[], agents_sleep=5)
        proc = self.run_peer(
            ["ensure", "relay-timeout", "--root", str(self.root), "--wait", "2"],
            extra_env={"A2A_CLAUDE_TIMEOUT": "1"},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("timed out", proc.stderr.lower())
        self.assertIn("claude agents timed out after 1 s", proc.stderr)

    def test_m4_waiting_peer_does_not_block_later_spec(self) -> None:
        sid_wait = "aaaa1111-0000-4000-8000-000000000001"
        sid_dead = "bbbb2222-0000-4000-8000-000000000002"
        self.write_spec("relay-multi", "advisor", session_id=sid_wait)
        self.write_spec("relay-multi", "worker", agent="none", session_id=sid_dead)
        self.write_transcript(sid_dead, read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "aaaa1111",
                    "sessionId": sid_wait,
                    "name": "project/relay-multi/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 45001,
                    "status": "waiting",
                    "waitingFor": "permission approval",
                },
                {
                    "id": "bbbb2222",
                    "sessionId": sid_dead,
                    "name": "project/relay-multi/worker",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "state": "done",
                },
            ],
            respawn_plan={"bbbb2222": {"pid": 45002, "status": "idle"}},
        )

        proc = self.run_peer(["ensure", "relay-multi", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("project/relay-multi/advisor", proc.stderr)
        self.assertIn("needs a human", proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-multi/worker",
                    "id": "bbbb2222",
                    "pid": 45002,
                    "action": "respawned",
                    "mode": "bypassPermissions",
                }
            ],
        )

    def test_m4_stop_stray_notes_md_still_stops_valid_peer_and_exits_2(self) -> None:
        self.write_spec("relay-notes", "advisor")
        notes = self.root / ".claude" / "peers" / "relay-notes" / "NOTES.md"
        notes.write_text("# scratch notes\n", encoding="utf-8")
        self.set_stub_state(
            rows=[
                {
                    "id": "adv11111",
                    "sessionId": "adv11111-0000-4000-8000-000000000001",
                    "name": "project/relay-notes/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 46001,
                    "status": "idle",
                }
            ]
        )

        proc = self.run_peer(["stop", "relay-notes", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("NOTES.md", proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["name"], "project/relay-notes/advisor")
        self.assertEqual(records[0]["action"], "stopped")
        self.assertIn(["stop", "adv11111"], [c["argv"] for c in self.get_stub_calls()])

    def test_m4_stop_continues_after_one_failed_claude_stop(self) -> None:
        self.write_spec("relay-stopfail", "advisor")
        self.write_spec("relay-stopfail", "worker", agent="none")
        self.set_stub_state(
            rows=[
                {
                    "id": "adv11111",
                    "sessionId": "adv11111-0000-4000-8000-000000000001",
                    "name": "project/relay-stopfail/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 47001,
                    "status": "idle",
                },
                {
                    "id": "wrk22222",
                    "sessionId": "wrk22222-0000-4000-8000-000000000002",
                    "name": "project/relay-stopfail/worker",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 47002,
                    "status": "idle",
                },
            ],
            stop_fail_ids=["adv11111"],
        )

        proc = self.run_peer(["stop", "relay-stopfail", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("project/relay-stopfail/advisor", proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["name"], "project/relay-stopfail/worker")
        self.assertEqual(records[0]["action"], "stopped")
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertIn(["stop", "adv11111"], argv_list)
        self.assertIn(["stop", "wrk22222"], argv_list)

    def test_m5_write_spec_session_id_preserves_lf_and_crlf_bytes(self) -> None:
        for label, nl in (("lf", b"\n"), ("crlf", b"\r\n")):
            with self.subTest(line_ending=label):
                run = f"relay-eol-{label}"
                sid = f"aa001122-0000-4000-8000-00000000000{'1' if label == 'lf' else '2'}"
                spec_dir = self.root / ".claude" / "peers" / run
                spec_dir.mkdir(parents=True, exist_ok=True)
                spec = spec_dir / "advisor.md"
                spec.write_bytes(
                    nl.join(
                        [
                            b"---",
                            b"model: sonnet",
                            b"effort: medium",
                            b"binary: claude",
                            b"agent: a2a-peer",
                            b"---",
                            b"",
                            b"Brief line 1.",
                            b"Brief line 2.",
                            b"",
                        ]
                    )
                )
                self.set_stub_state(
                    rows=[],
                    spawn_plan=[
                        {
                            "id": "aa001122",
                            "sessionId": sid,
                            "pid": 48001,
                            "status": "idle",
                            "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                        }
                    ],
                )
                proc = self.run_peer(["ensure", run, "--root", str(self.root), "--wait", "2"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                expected = nl.join(
                    [
                        b"---",
                        b"model: sonnet",
                        b"effort: medium",
                        b"binary: claude",
                        b"agent: a2a-peer",
                        f"session_id: {sid}".encode("utf-8"),
                        b"---",
                        b"",
                        b"Brief line 1.",
                        b"Brief line 2.",
                        b"",
                    ]
                )
                self.assertEqual(spec.read_bytes(), expected)

    def test_m7_invalid_utf8_spec_exits_2_without_traceback_and_handles_sibling(self) -> None:
        self.write_spec("relay-utf8", "worker", agent="none")
        broken = self.root / ".claude" / "peers" / "relay-utf8" / "broken.md"
        broken.write_bytes(b"\xff\xfe\x00invalid-utf8")
        self.set_stub_state(
            rows=[],
            spawn_plan=[
                {
                    "id": "ok112233",
                    "sessionId": "ok112233-0000-4000-8000-000000000001",
                    "pid": 49001,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-utf8", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("broken.md", proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["name"], "project/relay-utf8/worker")
        self.assertEqual(records[0]["action"], "spawned")

        # Also verify main() catches UnicodeDecodeError on status with exit 2 and no Traceback.
        proc_st = self.run_peer(["status", "relay-utf8/broken", "--root", str(self.root)])
        self.assertEqual(proc_st.returncode, 2, proc_st.stderr)
        self.assertNotIn("Traceback", proc_st.stderr)

    def test_m8_live_wisp_peer_on_wrong_route_is_replaced(self) -> None:
        old_sid = "b062e484-0b7d-4f86-8ca3-3084d9f87e80"
        new_sid = "e1112222-0b7d-4f86-8ca3-3084d9f87e99"
        spec = self.write_spec(
            "relay-wisp-live",
            "pressure",
            model="Neon",
            binary="claude-wisp",
            extra_args="--exact-context",
            agent="a2a-peer",
            session_id=old_sid,
        )
        self.write_transcript(old_sid, read_fixture_lines("transcript_bypass_anthropic.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "b062e484",
                    "sessionId": old_sid,
                    "name": "project/relay-wisp-live/pressure",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 75001,
                    "status": "idle",
                }
            ],
            spawn_plan=[
                {
                    "id": "e1112222",
                    "sessionId": new_sid,
                    "pid": 75002,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_wisp_custom_endpoint.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-wisp-live", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-wisp-live/pressure",
                    "id": "e1112222",
                    "pid": 75002,
                    "action": "replaced",
                    "mode": "bypassPermissions",
                }
            ],
        )
        calls = self.get_stub_calls()
        argv_list = [c["argv"] for c in calls]
        self.assertIn(["stop", "b062e484"], argv_list)
        spawn_calls = [c for c in calls if c["argv"][:1] == ["--bg"]]
        self.assertEqual(len(spawn_calls), 1)
        self.assertEqual(spawn_calls[0]["stub_role"], "claude-wisp")
        self.assertIn(f"session_id: {new_sid}", spec.read_text(encoding="utf-8"))

    def test_m8_fresh_wisp_spawn_on_wrong_route_stops_and_exits_1(self) -> None:
        bad_sid = "f3334444-0b7d-4f86-8ca3-3084d9f87e88"
        spec = self.write_spec(
            "relay-wisp-fresh",
            "pressure",
            model="Neon",
            binary="claude-wisp",
            extra_args="--exact-context",
            agent="a2a-peer",
        )
        self.set_stub_state(
            rows=[],
            spawn_plan=[
                {
                    "id": "f3334444",
                    "sessionId": bad_sid,
                    "pid": 76001,
                    "status": "idle",
                    "transcript_lines": read_fixture_lines("transcript_bypass_anthropic.jsonl"),
                }
            ],
        )

        proc = self.run_peer(["ensure", "relay-wisp-fresh", "--root", str(self.root), "--wait", "2"])
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("not routed through the Bridge (provider anthropic)", proc.stderr)
        argv_list = [c["argv"] for c in self.get_stub_calls()]
        self.assertIn(["stop", "f3334444"], argv_list)
        self.assertIn(f"session_id: {bad_sid}", spec.read_text(encoding="utf-8"))

    def test_m9_status_lost_restrictions_exits_4_with_json_id(self) -> None:
        sid = "7305e8c3-290c-4130-abc2-24eeb5b9b17d"
        self.write_spec("relay-st-taint", "advisor", agent="a2a-peer", session_id=sid)
        self.write_transcript(sid, read_fixture_lines("transcript_tool_restrictions_lost.jsonl"))
        self.set_stub_state(
            rows=[
                {
                    "id": "7305e8c3",
                    "sessionId": sid,
                    "name": "project/relay-st-taint/advisor",
                    "kind": "background",
                    "cwd": self.resolved_root(),
                    "pid": 77001,
                    "status": "idle",
                }
            ]
        )

        proc = self.run_peer(["status", "relay-st-taint/advisor", "--root", str(self.root)])
        self.assertEqual(proc.returncode, 4, proc.stderr)
        records = self.parse_json_lines(proc.stdout)
        self.assertEqual(
            records,
            [
                {
                    "name": "project/relay-st-taint/advisor",
                    "id": "7305e8c3",
                    "pid": 77001,
                    "status": "idle",
                    "mode": "bypassPermissions",
                }
            ],
        )
        self.assertIn("lost tool restrictions", proc.stderr)

class TestSkillDocAndLiveHelpers(unittest.TestCase):
    def test_skill_md_spec_example_parses_with_peer_parse_spec(self) -> None:
        import re

        skill_path = REPO_ROOT / "SKILL.md"
        self.assertTrue(skill_path.is_file(), "SKILL.md must exist at repo root")
        skill_text = skill_path.read_text(encoding="utf-8")

        blocks = re.findall(r"```[a-zA-Z0-9_-]*\r?\n(.*?)```", skill_text, flags=re.DOTALL)
        spec_blocks = [b for b in blocks if b.lstrip().startswith("---") and "model:" in b]
        self.assertEqual(
            len(spec_blocks),
            1,
            f"Expected exactly 1 peer spec example block in SKILL.md, found {len(spec_blocks)}",
        )

        peer_mod = load_peer_module()

        with tempfile.TemporaryDirectory(prefix="a2a_skill_spec_") as td:
            spec_file = Path(td) / "advisor.md"
            spec_file.write_text(spec_blocks[0], encoding="utf-8")
            parsed = peer_mod.parse_spec(Path("D:/work/textkit"), "sample-run", spec_file)

        self.assertEqual(parsed.name, "textkit/sample-run/advisor")
        self.assertEqual(parsed.model, "haiku")
        self.assertEqual(parsed.binary, "claude")
        self.assertEqual(parsed.agent, "a2a-peer")
        self.assertEqual(parsed.effort, "low")
        self.assertEqual(parsed.extra_args, ["--exact-context"])
        self.assertIsNone(parsed.session_id)

    def _load_run_live(self) -> Any:
        import importlib.util

        live_path = REPO_ROOT / "tests" / "live" / "run_live.py"
        spec = importlib.util.spec_from_file_location("run_live_mod", live_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules["run_live_mod"] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_verify_post_respawn_tool_shapes_enforcement(self) -> None:
        mod = self._load_run_live()
        ro_shape = {
            "type": "api-request-shape",
            "shapeHash": "hash_ro",
            "shape": {"tools": [{"name": "Read"}, {"name": "Grep"}, {"name": "SendMessage"}]},
        }
        rw_shape = {
            "type": "api-request-shape",
            "shapeHash": "hash_rw",
            "shape": {"tools": [{"name": "Read"}, {"name": "Write"}, {"name": "Bash"}]},
        }

        # Valid post-respawn request referencing pre-respawn read-only shape
        ok = mod.verify_post_respawn_tool_shapes(
            [ro_shape, {"type": "api-request", "shapeHash": "hash_ro"}],
            start_index=1,
        )
        self.assertTrue(ok["passed"])
        self.assertEqual(ok["post_respawn_request_count"], 1)
        self.assertEqual(ok["shape_hashes"], ["hash_ro"])

        # Zero post-respawn api-request entries -> fail
        empty = mod.verify_post_respawn_tool_shapes(
            [ro_shape, {"type": "api-request", "shapeHash": "hash_ro"}],
            start_index=2,
        )
        self.assertFalse(empty["passed"])
        self.assertEqual(empty["post_respawn_request_count"], 0)

        # Forbidden write tool in post-respawn shape -> fail
        bad = mod.verify_post_respawn_tool_shapes(
            [ro_shape, rw_shape, {"type": "api-request", "shapeHash": "hash_rw"}],
            start_index=2,
        )
        self.assertFalse(bad["passed"])
        self.assertEqual(bad["forbidden_tools_in_shapes"][0]["forbidden_tools"], ["Bash", "Write"])

        # Unresolved shapeHash -> fail
        missing = mod.verify_post_respawn_tool_shapes(
            [ro_shape, {"type": "api-request", "shapeHash": "hash_unknown"}],
            start_index=1,
        )
        self.assertFalse(missing["passed"])
        self.assertEqual(missing["unresolved_hashes"], ["hash_unknown"])

    def test_detect_send_pause_ignores_non_sendmessage_results(self) -> None:
        mod = self._load_run_live()
        entries_read_only = [
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "id": "tu_read", "name": "Read", "input": {}}]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_read",
                            "content": "If SendMessage returns Not delivered, stop.",
                        }
                    ]
                },
            },
        ]
        count, pause = mod.detect_send_pause(entries_read_only)
        self.assertEqual(count, 0)
        self.assertIsNone(pause)

        entries_send_fail = [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "tu_send", "name": "SendMessage", "input": {}}
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_send",
                            "content": "Not delivered: send paused",
                        }
                    ]
                },
            },
        ]
        count2, pause2 = mod.detect_send_pause(entries_send_fail)
        self.assertEqual(count2, 1)
        assert pause2 is not None
        self.assertEqual(pause2["source"], "tool_result")

    def test_verify_dead_peer_recovery_ladder(self) -> None:
        mod = self._load_run_live()
        peer_name = "demo-c5c-peer"
        run = "demo-c5c"
        nonce = "MEM-C5C-ABCD1234"

        def make_entries(status_result: str, *, extra_q2b: bool = False, include_q2: bool = False):
            entries = [
                {"type": "user", "message": {"content": "pre-stop turn"}},
                {"type": "system", "subtype": "scheduled_task_fire", "prompt": "CHECK_Q2_STATUS"},
                {
                    "type": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "id": "tu_st",
                            "name": "Bash",
                            "input": {"command": f"python peer.py status {peer_name} --root /tmp"},
                        }]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [{
                            "type": "tool_result",
                            "tool_use_id": "tu_st",
                            "is_error": "Exit code 4" in status_result,
                            "content": status_result,
                        }]
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "id": "tu_en",
                            "name": "Bash",
                            "input": {"command": f"python peer.py ensure {run} --root /tmp --wait 60"},
                        }]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [{
                            "type": "tool_result",
                            "tool_use_id": "tu_en",
                            "is_error": False,
                            "content": '{"name": "demo-c5c-peer", "action": "respawned", "pid": 9999}',
                        }]
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "id": "tu_q2b",
                            "name": "SendMessage",
                            "input": {"to": peer_name, "message": "REQUEST Q2B: repeat", "notify_when_idle": True},
                        }]
                    },
                },
            ]
            if extra_q2b:
                entries.append({
                    "type": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "id": "tu_q2b_2",
                            "name": "SendMessage",
                            "input": {"to": peer_name, "message": "REQUEST Q2B: duplicate"},
                        }]
                    },
                })
            if include_q2:
                entries.append({
                    "type": "user",
                    "message": {
                        "content": f'<cross-session-message from="a" from-name="{peer_name}">RESULT Q2: {nonce}</cross-session-message>'
                    },
                })
            entries.append({
                "type": "user",
                "message": {
                    "content": f'<cross-session-message from="a" from-name="{peer_name}">RESULT Q2B: {nonce}</cross-session-message>'
                },
            })
            return entries

        # Direct exit code 4 (is_error=True) passes and distinguishes original Q2
        res_direct = mod.verify_dead_peer_recovery(
            make_entries('Exit code 4\n{"name": "demo-c5c-peer", "pid": null, "status": "stopped"}'),
            start_index=1, peer_name=peer_name, run=run, nonce_mem=nonce,
        )
        self.assertTrue(res_direct["passed"])
        self.assertFalse(res_direct["original_q2_answered"])

        # Shell wrapper EXIT=4 also passes and records original Q2 if it arrives too
        res_wrapped = mod.verify_dead_peer_recovery(
            make_entries('{"name": "demo-c5c-peer", "pid": null}\nEXIT=4', include_q2=True),
            start_index=1, peer_name=peer_name, run=run, nonce_mem=nonce,
        )
        self.assertTrue(res_wrapped["passed"])
        self.assertTrue(res_wrapped["original_q2_answered"])
        self.assertTrue(res_wrapped["original_q2_has_nonce"])

        # Duplicate Q2B send fails
        res_dup = mod.verify_dead_peer_recovery(
            make_entries('Exit code 4\n{"name": "demo-c5c-peer", "pid": null}', extra_q2b=True),
            start_index=1, peer_name=peer_name, run=run, nonce_mem=nonce,
        )
        self.assertFalse(res_dup["passed"])
        self.assertFalse(res_dup["exactly_one_q2b_after_ensure"])

        # Wrong exit code (exit 0) fails
        res_alive = mod.verify_dead_peer_recovery(
            make_entries('{"name": "demo-c5c-peer", "pid": 1234, "status": "busy"}'),
            start_index=1, peer_name=peer_name, run=run, nonce_mem=nonce,
        )
        self.assertFalse(res_alive["passed"])
        self.assertFalse(res_alive["status_exit4_ok"])


if __name__ == "__main__":
    unittest.main()
