"""Unit tests for board.py using the stubbed claude binary."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

from test_peer import REPO_ROOT, STUB_SCRIPT, PeerTestBase

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
import board  # noqa: E402

BOARD_PY = REPO_ROOT / "board.py"
RUN = "ticket-loop"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class BoardTestBase(PeerTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.relay_dir = self.root / ".claude" / "relay"
        self.relay_dir.mkdir(parents=True)
        self.state_file = self.relay_dir / f"{RUN}.md"
        self.history_file = self.relay_dir / f"{RUN}.legs.jsonl"
        self.write_state(leg=1)

    def write_state(self, path: Path | None = None, **fields: Any) -> None:
        # The shape relay's own template gives: comments after values, prose below.
        target = path or self.state_file
        target.parent.mkdir(parents=True, exist_ok=True)
        data = {"body": "/preset ticket-loop", "leg": 1, "max_legs": 20, "stop": "false", "stop_reason": "", **fields}
        lines = ["---", *(f"{k}: {v}          # a comment" for k, v in data.items()), "---", "", "## Handoff", "stop: true"]
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def env(self, session: str | None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
        env.update(
            A2A_CLAUDE_BIN=str(self.stub_claude_bin), A2A_STUB_STATE_DIR=str(self.stub_state_dir),
            A2A_BOARD_TICK="0.02", CLAUDE_CONFIG_DIR=str(self.claude_home), PYTHONIOENCODING="utf-8",
        )
        if session:
            env["CLAUDE_CODE_SESSION_ID"] = session
        return env

    def board(self, *args: str, session: str | None = "s-own", root: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(BOARD_PY), RUN, "--root", str(root or self.root), *args],
            cwd=str(self.other_cwd), env=self.env(session), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60, check=False,
        )

    def history(self, path: Path | None = None) -> list[dict[str, Any]]:
        target = path or self.history_file
        if not target.exists():
            return []
        return [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]

    def write_history(self, *items: dict[str, Any], path: Path | None = None) -> None:
        target = path or self.history_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(json.dumps(i) + "\n" for i in items), encoding="utf-8")

    def leg_row(self, name: str, short: str, state: str = "done", cwd: Path | str | None = None, **more: Any) -> dict[str, Any]:
        return {
            "id": short, "sessionId": f"{short}-sid", "name": name, "kind": "background",
            "cwd": self.resolved_root(Path(cwd) if cwd else None), "startedAt": 1797341418456, "state": state, **more,
        }

    def calls(self, verb: str) -> list[list[str]]:
        return [c["argv"] for c in self.get_stub_calls() if c["argv"][:1] == [verb]]


class TestLegStarts(BoardTestBase):
    def test_first_call_records_the_leg_and_starts_the_progress_row(self) -> None:
        self.set_stub_state(rows=[])
        proc = self.board("--leg", "1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (item,) = self.history()
        self.assertEqual((item["leg"], item["session"]), (1, "s-own"))
        self.assertAlmostEqual(item["started"], time.time(), delta=30)

        (argv,) = self.calls("--bg")
        self.assertEqual(argv[:4], ["--bg", "--name", "project/ticket-loop", "--exec"])
        command = shlex.split(argv[4])
        self.assertEqual(command, [sys.executable, str(BOARD_PY), RUN, "--root", self.resolved_root(), "--watch"])

    def test_second_call_changes_nothing_while_the_row_lives(self) -> None:
        # A quiet or prompting shell row reads "blocked"; it is alive all the same.
        for state in ("working", "blocked"):
            with self.subTest(state=state):
                self.history_file.unlink(missing_ok=True)
                self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", state)])
                for _ in range(2):
                    self.assertEqual(self.board("--leg", "2").returncode, 0)
                self.assertEqual(len(self.history()), 1)
                self.assertEqual(self.calls("--bg") + self.calls("rm"), [])

    def test_dead_progress_row_of_this_folder_is_replaced(self) -> None:
        for state in ("done", "failed", "stopped"):
            with self.subTest(state=state):
                self.set_stub_state(rows=[
                    self.leg_row("project/ticket-loop", "dead0001", state),
                    self.leg_row("project/ticket-loop", "other001", state, cwd=self.other_cwd),
                    self.leg_row("project/ticket-loop-2", "other002", state),
                ])
                self.assertEqual(self.board("--leg", "2").returncode, 0)
                self.assertEqual(self.calls("rm"), [["rm", "dead0001"]])
                self.assertEqual(len(self.calls("--bg")), 1)

    def test_user_session_with_same_run_suffix_is_not_the_progress_row(self) -> None:
        for state in ("done", "working"):
            with self.subTest(state=state):
                self.set_stub_state(rows=[self.leg_row(f"feat/{RUN}", "users001", state)])
                proc = self.board("--leg", "1")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.calls("rm"), [])
                self.assertEqual(len(self.calls("--bg")), 1)

    def test_new_run_drops_the_last_runs_legs_and_a_resume_keeps_them(self) -> None:
        old = ({"leg": 1, "session": "a", "started": 1, "ended": 2, "did": "one"}, {"leg": 2, "session": "b", "started": 3})
        live = [self.leg_row("project/ticket-loop", "row00001", "working")]
        self.set_stub_state(rows=live)
        self.write_history(*old)
        self.board("--leg", "2", session="resumed")  # the chain died in leg 2 and was picked up again
        self.assertEqual([(i["leg"], i["session"]) for i in self.history()], [(1, "a"), (2, "b"), (2, "resumed")])
        self.board("--leg", "1", session="new")
        self.assertEqual([(i["leg"], i["session"]) for i in self.history()], [(1, "new")])

    def test_resuming_a_run_blocked_in_leg_1_keeps_its_history(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        self.board("--leg", "1", session="first")
        self.write_state(leg=1, stop="true", stop_reason="blocked")
        self.board("--leg", "1", "--done", "01-06 done, 07 needs a key", session="first")
        self.assertNotIn("over", self.history()[-1])
        self.write_state(leg=1)
        self.board("--leg", "1", session="second")
        self.assertEqual([(i["leg"], i["session"]) for i in self.history()], [(1, "first"), (1, "first"), (1, "second")])
        self.assertIn("claude --resume first", self.board().stdout)

    def test_new_run_after_goal_complete_in_leg_1_clears_old_history(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        self.board("--leg", "1", session="first")
        self.write_state(leg=1, stop="true", stop_reason="goal_complete")
        self.board("--leg", "1", "--done", "finished in one leg", session="first")
        self.assertIs(self.history()[-1].get("over"), True)
        self.write_state(leg=1)
        self.board("--leg", "1", session="second")
        self.assertEqual([(i["leg"], i["session"]) for i in self.history()], [(1, "second")])

    def test_crashed_leg_1_without_note_keeps_history_when_revived(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        self.board("--leg", "1", session="crashed")
        self.board("--leg", "1", session="revived")
        self.assertEqual([(i["leg"], i["session"]) for i in self.history()], [(1, "crashed"), (1, "revived")])

    def test_without_session_id_leg_and_done_refuse_and_touch_nothing(self) -> None:
        tree = self.root / ".claude" / "worktrees" / "project"
        tree.mkdir(parents=True)
        self.write_state(leg=2)
        rows = [
            self.leg_row("project/ticket-loop", "row00001", "working"),
            self.leg_row("project/ticket-loop/leg2", "abcd1234", "working", pid=1, status="idle"),
            self.leg_row("project/ticket-loop/leg2", "tree0001", "working", cwd=tree, pid=2, status="busy"),
        ]
        self.set_stub_state(rows=rows)
        for args in (("--leg", "2"), ("--leg", "2", "--done", "note")):
            proc = self.board(*args, session=None)
            self.assertEqual(proc.returncode, 1, args)
            lines = proc.stderr.strip().splitlines()
            self.assertEqual(len(lines), 1, proc.stderr)
            self.assertIn("CLAUDE_CODE_SESSION_ID", lines[0])
        self.assertEqual(self.history(), [])
        self.assertEqual(self.get_stub_calls(), [])

        self.write_state(leg=4)
        proc = self.board("--leg", "4", "--done", "done", session="s4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("rm"), [])

        # Existing history and settled rows are also untouched when the variable is missing.
        before = [{"leg": 1, "session": "old1-sid", "started": 1}, {"leg": 4, "session": "s4", "ended": 2, "did": "done"}]
        self.write_history(*before)
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop/leg1", "old1", "done")])
        for args in (("--leg", "1"), ("--leg", "4", "--done", "ignored")):
            proc = self.board(*args, session=None)
            self.assertEqual(proc.returncode, 1, args)
            self.assertIn("CLAUDE_CODE_SESSION_ID", proc.stderr)
        self.assertEqual(self.history(), before)
        self.assertEqual(self.get_stub_calls(), [])

    def test_a_listing_that_fails_still_records_the_leg_and_exits_1(self) -> None:
        self.stub_claude_bin = self.bin_dir / "no-such-claude"
        proc = self.board("--leg", "1")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
        self.assertEqual(len(self.history()), 1)

    def test_progress_row_spawn_failure_exits_1_with_one_line(self) -> None:
        self.set_stub_state(rows=[], exec_fail="daemon refused\nsecond detail line")
        proc = self.board("--leg", "1")
        self.assertEqual(proc.returncode, 1)
        lines = proc.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, proc.stderr)
        self.assertIn("progress row not started:", lines[0])
        self.assertIn("daemon refused second detail line", lines[0])

    def test_leg_prints_only_summary_while_stopped_done_prints_whole_tree(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        start_proc = self.board("--leg", "1", session="s1")
        self.assertEqual(start_proc.returncode, 0, start_proc.stderr)
        self.assertEqual(start_proc.stdout.splitlines(), ["main 1 · nothing handed off yet"])

        running_done = self.board("--leg", "1", "--done", "step one", session="s1")
        self.assertEqual(running_done.returncode, 0, running_done.stderr)
        self.assertEqual(running_done.stdout.splitlines(), ["main 1 · 1 done · last: step one"])

        self.write_state(leg=1, stop="true", stop_reason="goal_complete")
        stopped_done = self.board("--leg", "1", "--done", "all done", session="s1")
        self.assertEqual(stopped_done.returncode, 0, stopped_done.stderr)
        lines = stopped_done.stdout.splitlines()
        self.assertTrue(lines[0].startswith("project/ticket-loop   "), lines)
        self.assertIn("└─ mains", lines)
        self.assertEqual(lines[-1], "goal reached · 1 main done · last: all done")


class TestLegSettles(BoardTestBase):
    def test_mixed_names_only_clear_recorded_sessions(self) -> None:
        self.write_history(
            {"leg": 1, "session": "old00001-sid", "started": 1},
            {"leg": 2, "session": "new00002-sid", "started": 2},
        )
        self.set_stub_state(rows=[
            self.leg_row("project/ticket-loop/leg1", "old00001"),
            self.leg_row("project/ticket-loop/main2", "new00002"),
            self.leg_row("project/ticket-loop/main2", "unknown2"),
        ])
        proc = self.board("--leg", "3", "--done", "ticket 03")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertCountEqual(self.calls("rm"), [["rm", "old00001"], ["rm", "new00002"]])

    def test_done_clears_only_older_settled_legs_of_this_run_and_project(self) -> None:
        worktree = self.root / ".claude" / "worktrees" / "leg-1-x"
        worktree.mkdir(parents=True)
        near_miss = self.root / ".claude" / "worktrees-old"
        near_miss.mkdir()
        p = "project/ticket-loop"
        keep = [
            self.leg_row(f"{p}/leg2", "k-stuck1", "blocked"),
            self.leg_row(f"{p}/leg2", "k-asking", "blocked", pid=7, status="idle"),
            self.leg_row(f"{p}/leg2", "k-busy01", "working", pid=8, status="busy"),
            self.leg_row(f"{p}/leg2", "k-start1", "working"),
            self.leg_row(f"{p}/leg4", "k-self01", "working", pid=9, status="busy"),
            self.leg_row(f"{p}/leg5", "k-next01", "done"),
            self.leg_row(f"{p}/leg1", "k-folder", cwd=self.other_cwd),
            self.leg_row(f"{p}/leg1", "k-near01", cwd=near_miss),
            self.leg_row("project/ticket-loop-2/leg1", "k-run001"),
            self.leg_row(f"{p}/advisor", "k-peer01"),
            self.leg_row(f"{p}/leg1-notes", "k-name01"),
            self.leg_row(p, "k-row001", "working"),
            {**self.leg_row(f"{p}/leg1", "k-inter1"), "kind": "interactive"},
            self.leg_row(f"{p}/leg1", "k-unk001"),  # never reported to this run
        ]
        gone = [
            self.leg_row(f"{p}/leg3", "g-done01"),
            self.leg_row(f"{p}/leg2", "g-fail01", "failed"),
            self.leg_row(f"{p}/leg2", "g-idle01", "working", pid=6, status="idle"),  # finished, but judged "working"
            self.leg_row(f"{p}/leg1", "g-stop01", "stopped"),
            self.leg_row("renamed/ticket-loop/leg1", "g-label1"),  # root reached through a junction
            self.leg_row("renamed/ticket-loop/leg1", "g-tree01", cwd=worktree),
        ]
        known_history = [
            {"leg": int(r["name"].rsplit("leg", 1)[1]), "session": r["sessionId"], "started": 1}
            for r in (*gone, *keep)
            if r["id"] != "k-unk001" and "/leg" in r["name"] and r["name"].rsplit("leg", 1)[1].isdigit()
        ]
        self.write_history(*known_history)
        self.set_stub_state(rows=keep + gone)
        self.write_state(leg=5)
        proc = self.board("--leg", "4", "--done", "ticket 04")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(a[1] for a in self.calls("rm")), sorted(r["id"] for r in gone))
        self.assertTrue(all(len(a) == 2 for a in self.calls("rm")), "claude rm must run without its force flags")
        self.assertEqual(self.calls("stop") + self.calls("--bg"), [])

    def test_worktree_run_with_same_slug_keeps_its_legs(self) -> None:
        tree = self.root / ".claude" / "worktrees" / "feature-x"
        tree.mkdir(parents=True)
        self.set_stub_state(rows=[self.leg_row(f"feature-x/{RUN}/leg2", "otherrun", "working", cwd=tree, pid=5, status="idle")])
        self.write_state(leg=4)
        proc = self.board("--leg", "4", "--done", "ticket 04", session="s4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("rm"), [])

    def test_same_label_worktree_run_keeps_its_idle_leg(self) -> None:
        tree = self.root / ".claude" / "worktrees" / "project"
        self.write_state(path=tree / "docs" / "relay" / f"{RUN}.md", leg=2)
        self.set_stub_state(rows=[
            self.leg_row(f"project/{RUN}/leg2", "abcd1234", "working", cwd=tree, pid=5, status="idle"),
        ])
        self.write_state(leg=4)
        proc = self.board("--leg", "4", "--done", "done", session="s4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("rm"), [])
        self.assertEqual([e["session"] for e in self.history()], ["s4"])

    def test_copied_history_does_not_remove_worktree_with_own_state_file(self) -> None:
        with self.subTest("docs/relay state protects worktree root and nested cwd"):
            shutil.rmtree(self.relay_dir)
            tree = self.root / ".claude" / "worktrees" / "feature"
            sub = tree / "packages" / "app"
            sub.mkdir(parents=True)
            self.write_state(path=tree / "docs" / "relay" / f"{RUN}.md", leg=2)
            self.set_stub_state(rows=[
                self.leg_row(f"feature/{RUN}", "row00001", "working", cwd=tree),
                self.leg_row(f"feature/{RUN}/leg2", "feat0002", "working", cwd=tree, pid=5, status="idle"),
                self.leg_row(f"feature/{RUN}/leg3", "feat0003", "done", cwd=sub),
            ])
            self.assertEqual(self.board("--leg", "2", root=tree, session="feat0002-sid").returncode, 0)
            self.assertEqual(self.board("--leg", "3", root=tree, session="feat0003-sid").returncode, 0)
            shutil.copytree(tree / "docs", self.root / "docs")
            self.write_state(path=self.root / "docs" / "relay" / f"{RUN}.md", leg=4)
            self.set_stub_state(rows=[
                self.leg_row(f"feature/{RUN}/leg2", "feat0002", "working", cwd=tree, pid=5, status="idle"),
                self.leg_row(f"feature/{RUN}/leg3", "feat0003", "done", cwd=sub),
            ])
            proc = self.board("--leg", "4", "--done", "done", session="s4")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(self.calls("rm"), [])

        with self.subTest("legacy .claude/relay state also protects worktree"):
            tree = self.root / ".claude" / "worktrees" / "legacy-wt"
            self.write_state(path=tree / ".claude" / "relay" / f"{RUN}.md", leg=2)
            self.write_history({"leg": 2, "session": "legw0002-sid", "started": 1}, path=self.root / "docs" / "relay" / f"{RUN}.legs.jsonl")
            self.set_stub_state(rows=[self.leg_row(f"legacy-wt/{RUN}/leg2", "legw0002", "done", cwd=tree)])
            proc = self.board("--leg", "4", "--done", "done", session="s4")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(self.calls("rm"), [])

        with self.subTest("a project deeper in the worktree keeps its rows"):
            app = self.root / ".claude" / "worktrees" / "deep-wt" / "packages" / "app"
            self.write_state(path=app / "docs" / "relay" / f"{RUN}.md", leg=2)
            self.write_history({"leg": 2, "session": "deep0002-sid", "started": 1}, path=self.root / "docs" / "relay" / f"{RUN}.legs.jsonl")
            self.set_stub_state(rows=[self.leg_row(f"app/{RUN}/main2", "deep0002", "done", cwd=app)])
            proc = self.board("--leg", "4", "--done", "done", session="s4")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(self.calls("rm"), [])

        with self.subTest("a state file that is being rewritten still counts"):
            tree = self.root / ".claude" / "worktrees" / "plain-wt"
            doc = tree / "docs" / "relay" / f"{RUN}.md"
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text("---\nbody: /preset ticket-loop\n", encoding="utf-8")
            self.write_history({"leg": 2, "session": "plai0002-sid", "started": 1}, path=self.root / "docs" / "relay" / f"{RUN}.legs.jsonl")
            self.set_stub_state(rows=[self.leg_row(f"plain-wt/{RUN}/leg2", "plai0002", "done", cwd=tree)])
            proc = self.board("--leg", "4", "--done", "done", session="s4")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(self.calls("rm"), [])

    def test_old_runs_done_row_does_not_reappear_in_new_runs_history(self) -> None:
        old_row = self.leg_row(f"project/{RUN}/leg2", "oldleg02", "done")
        self.set_stub_state(rows=[self.leg_row(f"project/{RUN}", "row00001", "working"), old_row])
        self.write_history(
            {"leg": 1, "session": "old1", "started": 1, "ended": 2, "did": "old one"},
            {"leg": 2, "session": "oldleg02-sid", "started": 3, "ended": 4, "did": "old two", "over": True},
        )
        self.write_state(leg=1)
        self.assertEqual(self.board("--leg", "1", session="new1").returncode, 0)
        self.write_state(leg=3)
        self.assertEqual(self.board("--leg", "3", "--done", "new three", session="new3").returncode, 0)
        self.assertEqual(self.calls("rm"), [])
        self.assertEqual([(e["leg"], e["session"]) for e in self.history()], [(1, "new1"), (3, "new3")])

    def test_pinned_peer_named_leg2_is_not_removed_by_done(self) -> None:
        self.write_spec(RUN, "leg2", session_id="abcd1234-sid")
        self.set_stub_state(rows=[self.leg_row(f"project/{RUN}/leg2", "abcd1234", "working", pid=5, status="idle")])
        self.write_state(leg=4)
        proc = self.board("--leg", "4", "--done", "done", session="s4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("rm"), [])

    def test_a_leg_that_never_reported_stays_listed_and_is_not_recorded(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop/leg1", "leg10001")])
        self.write_state(leg=3)
        self.assertEqual(self.board("--leg", "2", "--done", "ticket 02").returncode, 0)
        self.assertEqual(self.calls("rm"), [])
        self.assertEqual([e["leg"] for e in self.history()], [2])
        self.assertNotIn("leg10001-sid", self.board().stdout)

    def test_cleared_leg_keeps_its_recorded_start_time(self) -> None:
        self.write_history({"leg": 1, "session": "leg10001-sid", "started": 12345})
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop/leg1", "leg10001", startedAt=1797341418456)])
        self.write_state(leg=2)
        proc = self.board("--leg", "2", "--done", "ticket 02", session="s2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls("rm"), [["rm", "leg10001"]])
        leg1_entries = [e for e in self.history() if e["leg"] == 1]
        self.assertEqual(leg1_entries, [{"leg": 1, "session": "leg10001-sid", "started": 12345}])

    def test_cleared_row_with_null_started_at_does_not_crash(self) -> None:
        self.write_history({"leg": 1, "session": "leg10001-sid", "started": 1})
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop/leg1", "leg10001", startedAt=None)])
        self.write_state(leg=2)
        proc = self.board("--leg", "2", "--done", "ticket 02")
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertEqual(self.calls("rm"), [["rm", "leg10001"]])

    def test_refused_removal_keeps_the_row_and_is_reported(self) -> None:
        self.write_history({"leg": 1, "session": "leg10001-sid", "started": 1})
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop/leg1", "leg10001")], rm_fail_ids=["leg10001"])
        proc = self.board("--leg", "2", "--done", "ticket 02")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("project/ticket-loop/leg1 stays listed", proc.stderr)
        self.assertIn("unpushed commits", proc.stderr)

    def test_note_is_one_clean_short_line(self) -> None:
        self.set_stub_state(rows=[])
        self.board("--leg", "1", "--done", "tests\r\npass \x1b[31mred\x1b[0m\u200b\u2028\u202e\u2066 \t" + "x" * 400)
        did = self.history()[-1]["did"]
        self.assertTrue(did.startswith("tests pass [31mred [0m xxx"), did)
        self.assertLessEqual(len(did), 160)
        self.assertNotRegex(self.board().stdout, r"[\x00-\x09\x0b-\x1f\u200b\u2028\u202e\u2066]")

    def test_done_without_leg_exits_2(self) -> None:
        proc = self.board("--done", "orphan")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
        self.assertIn("--leg", proc.stderr)


class TestPrintedTree(BoardTestBase):
    def legs(self) -> list[dict[str, Any]]:
        return [
            {"leg": 1, "session": "aaa", "started": 0, "ended": 600, "did": "ticket 01: 7/7 tests pass"},
            {"leg": 2, "session": "bbb", "started": 600, "ended": 4500, "did": "ticket 02: 9/9 tests pass"},
            {"leg": 3, "session": "ccc", "started": 4500},
        ]

    def test_running(self) -> None:
        self.write_state(leg=3)
        self.write_spec(RUN, "advisor", model="haiku")
        self.write_spec(RUN, "worker", model="sonnet", agent="none")
        self.write_history(*self.legs())
        proc = self.board()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        started = time.strftime("%Y-%m-%d %H:%M", time.localtime(4500))
        self.assertEqual(proc.stdout.splitlines(), [
            f"project/ticket-loop   {self.resolved_root()}",
            "",
            f"├─ main3     started {started}",
            "├─ advisor   haiku, read-only",
            "├─ worker    sonnet, full tools",
            "└─ handed off",
            "   ├─ main2      1h 05m   ticket 02: 9/9 tests pass",
            "   │             claude --resume bbb",
            "   └─ main1         10m   ticket 01: 7/7 tests pass",
            "                 claude --resume aaa",
            "",
            "main 3 · 2 done · last: ticket 02: 9/9 tests pass",
        ])
        self.assertEqual(self.get_stub_calls(), [], "printing must not list or touch sessions")

    def test_between_two_legs(self) -> None:
        self.write_state(leg=3)
        self.write_history(*self.legs()[:2])
        out = self.board().stdout
        self.assertIn("├─ main3     starting", out)
        self.assertTrue(out.rstrip().endswith("main 3 · 2 done · last: ticket 02: 9/9 tests pass"), out)

    def test_first_leg_has_nothing_handed_off(self) -> None:
        self.write_history({"leg": 1, "session": "aaa", "started": 0})
        out = self.board().stdout
        self.assertRegex(out, r"└─ main1     started \d{4}-\d{2}-\d{2} \d{2}:\d{2}")
        self.assertNotIn("running since", out)
        self.assertNotIn("└─ handed off", out)
        self.assertTrue(out.rstrip().endswith("\nmain 1 · nothing handed off yet"), out)

    def test_finished_and_stopped_runs_say_how_they_ended(self) -> None:
        legs = self.legs()
        legs[2].update(ended=5100, did="ticket 03")
        self.write_history(*legs)
        for reason, words in (("goal_complete", "goal reached"), ("blocked", "blocked"), ("user_stopped", "stopped by you"), ("max_legs", "main limit reached"), ("", "stopped")):
            with self.subTest(reason=reason):
                self.write_state(leg=3, stop="true", stop_reason=reason)
                out = self.board().stdout
                self.assertTrue(out.rstrip().endswith(f"{words} · 3 mains done · last: ticket 03"), out)
                self.assertIn("└─ mains\n   ├─ main3         10m   ticket 03", out)
                self.assertNotIn("started ", out)

    def test_crashed_leg_stays_visible_beside_the_one_that_resumed_it(self) -> None:
        self.write_state(leg=2)
        self.write_history(self.legs()[0], {"leg": 2, "session": "dead", "started": 700}, {"leg": 2, "session": "again", "started": 900})
        out = self.board().stdout
        self.assertEqual(out.count("started "), 1)
        self.assertRegex(out, r"main2 +- +no note\n.*claude --resume dead")

    def test_a_leg_under_a_minute(self) -> None:
        self.write_state(leg=2)
        self.write_history({"leg": 1, "session": "aaa", "started": 0, "ended": 40, "did": "quick"})
        self.assertIn("main1         <1m   quick", self.board().stdout)

    def test_run_without_relay_shows_its_peers(self) -> None:
        self.state_file.unlink()
        self.write_spec(RUN, "advisor", model="haiku")
        proc = self.board()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("└─ advisor   haiku, read-only", proc.stdout)

    def test_unknown_run_exits_2(self) -> None:
        self.state_file.unlink()
        proc = self.board()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("ticket-loop", proc.stderr)

    def test_non_utf8_byte_in_history_does_not_crash_board(self) -> None:
        self.history_file.write_bytes(b'{"leg": 1, "session": "a", "started": 1, "ended": 2, "did": "na\xefve"}\n')
        self.set_stub_state(rows=[])
        proc = self.board("--leg", "2")
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))

    def test_broken_history_lines_are_ignored(self) -> None:
        self.history_file.write_text(
            '{not json\n{"leg": 1}\n{"leg": 1, "session": "aaa", "started": 1, "ended": 61, "did": "kept"}\n',
            encoding="utf-8",
        )
        self.write_state(leg=2)
        proc = self.board()
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertIn("kept", proc.stdout)

    def test_peers_field_selects_recorded_folder_or_none_for_null(self) -> None:
        self.write_spec(f"relay-{RUN}", "advisor", model="haiku")
        self.write_spec(RUN, "fallback", model="sonnet", agent="none")

        with self.subTest("recorded peers folder"):
            self.write_state(leg=2, peers=f".claude/peers/relay-{RUN}")
            out = self.board().stdout
            self.assertIn("advisor   haiku, read-only", out)
            self.assertNotIn("fallback", out)

        with self.subTest("explicit null hides specs"):
            self.write_state(leg=2, peers="null")
            out = self.board().stdout
            self.assertNotIn("advisor", out)
            self.assertNotIn("fallback", out)

        with self.subTest("no peers line falls back to run name"):
            self.write_state(leg=2)
            out = self.board().stdout
            self.assertIn("fallback  sonnet, full tools", out)
            self.assertNotIn("advisor", out)

        with self.subTest("invalid peers path shows none"):
            self.write_state(leg=2, peers="../../etc")
            out = self.board().stdout
            self.assertNotIn("advisor", out)
            self.assertNotIn("fallback", out)


class TestRelayFolder(BoardTestBase):
    def test_run_in_docs_relay_folder(self) -> None:
        shutil.rmtree(self.relay_dir)
        new_state = self.root / "docs" / "relay" / f"{RUN}.md"
        new_history = self.root / "docs" / "relay" / f"{RUN}.legs.jsonl"
        self.write_state(path=new_state, leg=1)
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        self.assertEqual(self.board("--leg", "1", session="s1").returncode, 0)
        self.assertEqual(self.board("--leg", "1", "--done", "in docs", session="s1").returncode, 0)
        self.assertTrue(new_history.is_file())
        self.assertFalse(self.relay_dir.exists())
        self.assertIn("in docs", self.board().stdout)

    def test_run_in_legacy_claude_relay_folder(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        self.assertEqual(self.board("--leg", "1", session="s1").returncode, 0)
        self.assertTrue(self.history_file.is_file())
        self.assertFalse((self.root / "docs" / "relay").exists())

    def test_both_folders_picks_most_recently_written_and_docs_relay_on_tie(self) -> None:
        new_state = self.root / "docs" / "relay" / f"{RUN}.md"
        new_history = self.root / "docs" / "relay" / f"{RUN}.legs.jsonl"
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])

        with self.subTest("newer old file wins"):
            self.write_state(path=new_state, leg=1, stop="false")
            self.write_state(path=self.state_file, leg=2, stop="true", stop_reason="blocked")
            os.utime(new_state, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            os.utime(self.state_file, ns=(1_700_000_100_000_000_000, 1_700_000_100_000_000_000))
            self.assertIn("blocked", self.board().stdout)

        with self.subTest("newer docs file wins even if stopped while old is running"):
            self.write_state(path=self.state_file, leg=2, stop="false")
            self.write_state(path=new_state, leg=1, stop="true", stop_reason="goal_complete")
            os.utime(self.state_file, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            os.utime(new_state, ns=(1_700_000_200_000_000_000, 1_700_000_200_000_000_000))
            self.assertIn("goal reached", self.board().stdout)

        with self.subTest("equal mtime prefers docs/relay"):
            self.history_file.unlink(missing_ok=True)
            new_history.unlink(missing_ok=True)
            self.write_state(path=self.state_file, leg=2, stop="false")
            self.write_state(path=new_state, leg=1, stop="false")
            same = 1_700_000_300_000_000_000
            os.utime(self.state_file, ns=(same, same))
            os.utime(new_state, ns=(same, same))
            self.assertEqual(self.board("--leg", "1", session="tie-run").returncode, 0)
            self.assertTrue(new_history.is_file())
            self.assertFalse(self.history_file.exists())

    def test_legacy_run_keeps_its_history_file_when_stopping_despite_older_docs_state(self) -> None:
        new_state = self.root / "docs" / "relay" / f"{RUN}.md"
        new_history = self.root / "docs" / "relay" / f"{RUN}.legs.jsonl"
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        self.write_state(path=new_state, leg=1, stop="true", stop_reason="goal_complete")
        self.write_state(path=self.state_file, leg=4, stop="false")
        os.utime(new_state, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        os.utime(self.state_file, ns=(1_700_000_100_000_000_000, 1_700_000_100_000_000_000))
        self.assertEqual(self.board("--leg", "4", session="s4").returncode, 0)
        self.write_state(path=self.state_file, leg=4, stop="true", stop_reason="blocked")
        os.utime(self.state_file, ns=(1_700_000_200_000_000_000, 1_700_000_200_000_000_000))
        proc = self.board("--leg", "4", "--done", "closed", session="s4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.rstrip().splitlines()[-1], "blocked · 1 main done · last: closed")
        self.assertFalse(new_history.exists())
        self.assertEqual(len(self.history()), 2)

    def test_ordinary_markdown_is_not_a_state_file(self) -> None:
        shutil.rmtree(self.relay_dir)
        doc = self.root / "docs" / "relay" / f"{RUN}.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        for label, body in (
            ("plain heading", "# my brief\n"),
            ("prose body line", "# my brief\nbody: fake\nstop: false\n"),
            ("frontmatter without body", "---\ntitle: brief\n---\nbody: fake\n"),
            ("unclosed frontmatter", "---\nbody: fake\n"),
        ):
            with self.subTest(case=label):
                doc.write_text(body, encoding="utf-8")
                self.set_stub_state(rows=[])
                for args in ((), ("--leg", "1"), ("--leg", "1", "--done", "note")):
                    proc = self.board(*args)
                    self.assertEqual(proc.returncode, 2, f"{label} {args}: {proc.stdout}")
                    self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
                self.assertFalse((doc.parent / f"{RUN}.legs.jsonl").exists())
                self.assertEqual(self.get_stub_calls(), [])

        with self.subTest("invalid docs file does not mask valid old state"):
            doc.write_text("# my brief\n", encoding="utf-8")
            self.write_state(path=self.state_file, leg=3)
            os.utime(self.state_file, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            os.utime(doc, ns=(1_700_000_500_000_000_000, 1_700_000_500_000_000_000))
            self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
            proc = self.board("--leg", "3", session="s3")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(self.history_file.is_file())
            self.assertFalse((doc.parent / f"{RUN}.legs.jsonl").exists())

    def test_leg_and_done_without_state_file_exit_2_and_create_nothing(self) -> None:
        shutil.rmtree(self.relay_dir)
        self.write_spec(RUN, "advisor", model="haiku")
        for args in (("--leg", "1"), ("--leg", "1", "--done", "nothing")):
            with self.subTest(args=args):
                proc = self.board(*args)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
                self.assertFalse((self.root / "docs" / "relay").exists())
                self.assertFalse(self.relay_dir.exists())


class TestWatch(BoardTestBase):
    """`claude agents` shows a shell row's newest line, and flags a line without a newline as waiting for the user."""

    def start(self, **env: str) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(
            [sys.executable, str(BOARD_PY), RUN, "--root", str(self.root), "--watch"],
            cwd=str(self.other_cwd), env={**self.env(None), **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def finish(self, proc: subprocess.Popen[bytes]) -> str:
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, out)
        return out.decode("utf-8")

    def test_prints_whole_lines_and_ends_with_the_last_legs_note(self) -> None:
        self.write_state(leg=1)
        self.write_history({"leg": 1, "session": "aaa", "started": 0})
        proc = self.start()
        time.sleep(1.0)
        self.assertIsNone(proc.poll(), "must keep running while the run does")
        self.write_state(leg=1, stop="true", stop_reason="goal_complete")
        time.sleep(0.5)
        self.assertIsNone(proc.poll(), "relay stops the run first and notes the last leg second")
        with self.history_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"leg": 1, "session": "aaa", "ended": 60, "did": "all done"}) + "\n")
        out = self.finish(proc)
        self.assertTrue(out.endswith("\n"))
        plain = ANSI_RE.sub("", out)
        self.assertEqual(plain.rstrip().splitlines()[-1], "goal reached · 1 main done · last: all done")
        self.assertIn("main 1 · nothing handed off yet", plain)
        self.assertIn("Ctrl+Z goes back to the list", plain)
        # Every write ends a line: no moment where the newest output is an unfinished one.
        self.assertNotRegex(out.replace("\r\n", "\n"), r"[^\n]\x1b\[A")
        self.assertEqual(self.get_stub_calls(), [], "the progress row must not list or touch sessions")

    def test_watch_updates_in_place_in_one_write(self) -> None:
        self.write_state(leg=1)
        leg = {"leg": 1, "session": "aaa", "started": 0}
        self.write_history(leg)
        chunks: list[str] = []

        class RecordingWriter(io.StringIO):
            def write(self, s: str) -> int:
                chunks.append(s)
                return super().write(s)

        ticks = 0
        real = board.describe

        def step(*args: Any, **kwargs: Any) -> tuple[list[str], str]:
            nonlocal ticks
            ticks += 1
            if ticks == 3:
                self.write_state(leg=1, stop="true", stop_reason="goal_complete")
                self.write_history({**leg, "ended": 60, "did": "done"})
            return real(*args, **kwargs)

        prev_tick = os.environ.get("A2A_BOARD_TICK")
        board.describe, os.environ["A2A_BOARD_TICK"] = step, "0.01"
        try:
            with contextlib.redirect_stdout(RecordingWriter()):
                board.watch(board.Run(Path(self.resolved_root()), RUN))
        finally:
            board.describe = real
            if prev_tick is None:
                os.environ.pop("A2A_BOARD_TICK", None)
            else:
                os.environ["A2A_BOARD_TICK"] = prev_tick
        in_place = [c for c in chunks if "\x1b[A" in c]
        self.assertTrue(in_place, "expected at least one in-place summary tick")
        for chunk in in_place:
            self.assertTrue(chunk.endswith("\n"), f"in-place tick must be one complete write: {chunk!r}")

    def test_watch_disables_line_wrap_and_restores_it_on_exit_and_error(self) -> None:
        self.write_state(leg=1, stop="true", stop_reason="goal_complete")
        self.write_history({"leg": 1, "session": "aaa", "started": 0, "ended": 60, "did": "done"})
        out = io.StringIO()
        prev_tick = os.environ.get("A2A_BOARD_TICK")
        os.environ["A2A_BOARD_TICK"] = "0.01"
        try:
            with contextlib.redirect_stdout(out):
                board.watch(board.Run(Path(self.resolved_root()), RUN))
        finally:
            if prev_tick is None:
                os.environ.pop("A2A_BOARD_TICK", None)
            else:
                os.environ["A2A_BOARD_TICK"] = prev_tick
        normal = out.getvalue()
        self.assertTrue(normal.startswith("\x1b[?7l"), repr(normal[:20]))
        self.assertEqual(normal.count("\x1b[?7l"), 1)
        self.assertIn("\x1b[?7h", normal[-10:])
        self.assertEqual(normal.count("\x1b[?7h"), 1)

        err_out = io.StringIO()
        real = board.describe

        def boom(*args: Any, **kwargs: Any) -> tuple[list[str], str]:
            raise RuntimeError("boom")

        board.describe = boom
        try:
            with contextlib.redirect_stdout(err_out):
                with self.assertRaises(RuntimeError):
                    board.watch(board.Run(Path(self.resolved_root()), RUN))
        finally:
            board.describe = real
        aborted = err_out.getvalue()
        self.assertTrue(aborted.startswith("\x1b[?7l"), repr(aborted))
        self.assertTrue(aborted.endswith("\x1b[?7h"), repr(aborted))

    def test_watch_draws_note_that_lands_during_describe(self) -> None:
        self.write_state(leg=1, stop="true", stop_reason="goal_complete")
        leg = {"leg": 1, "session": "a", "started": 0}
        self.write_history(leg)
        real, out = board.describe, io.StringIO()

        def describe(*args: Any, **kwargs: Any) -> tuple[list[str], str]:
            seen = real(*args, **kwargs)
            self.write_history({**leg, "ended": 60, "did": "all done"})
            return seen

        prev_tick = os.environ.get("A2A_BOARD_TICK")
        board.describe, os.environ["A2A_BOARD_TICK"] = describe, "0.01"
        try:
            with contextlib.redirect_stdout(out):
                board.watch(board.Run(Path(self.resolved_root()), RUN))
        finally:
            board.describe = real
            if prev_tick is None:
                os.environ.pop("A2A_BOARD_TICK", None)
            else:
                os.environ["A2A_BOARD_TICK"] = prev_tick
        self.assertIn("all done", out.getvalue().splitlines()[-1])

    def test_leg_resumed_in_own_chat_records_new_start_and_watch_waits_for_new_note(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
        self.board("--leg", "3", session="s3")
        self.write_state(leg=3, stop="true", stop_reason="blocked")
        self.board("--leg", "3", "--done", "blocked: needs a key", session="s3")
        self.write_state(leg=3)
        self.board("--leg", "3", session="s3")
        tree = self.board().stdout
        self.assertNotIn("starting", tree)
        self.assertIn("started ", tree)
        self.assertNotIn("blocked: needs a key", tree)

        self.write_state(leg=3, stop="true", stop_reason="goal_complete")
        proc = self.start()
        time.sleep(0.5)
        self.assertIsNone(proc.poll(), "the page ended before the leg's new closing note was written")
        self.board("--leg", "3", "--done", "resumed and finished", session="s3")
        out = ANSI_RE.sub("", self.finish(proc))
        self.assertEqual(out.rstrip().splitlines()[-1], "goal reached · 1 main done · last: resumed and finished")

    def test_a_long_run_fits_a_small_window(self) -> None:
        self.write_spec(RUN, "advisor")
        self.write_state(leg=14, stop="true", stop_reason="max_legs")
        self.write_history(*({"leg": i, "session": f"{i}" * 9, "started": 0, "ended": 60, "did": "ticket " * 30} for i in range(1, 14)))
        out = self.finish(self.start(LINES="24", COLUMNS="80"))
        page = ANSI_RE.sub("", out).replace("\r\n", "\n").splitlines()
        self.assertLess(len(page), 24)
        self.assertLess(max(map(len, page)), 80)
        self.assertIn("main13", "\n".join(page))
        self.assertRegex("\n".join(page), r"└─ \d+ earlier, in ticket-loop\.legs\.jsonl")

    def test_ends_when_the_state_file_is_gone_but_survives_a_rewrite(self) -> None:
        self.write_state(leg=2)
        self.write_history({"leg": 1, "session": "aaa", "started": 0, "ended": 60, "did": "one"})
        proc = self.start()
        time.sleep(0.7)
        text = self.state_file.read_text(encoding="utf-8")
        self.state_file.unlink()
        time.sleep(0.03)
        self.state_file.write_text(text, encoding="utf-8")
        time.sleep(0.7)
        self.assertIsNone(proc.poll(), "a file that is being rewritten is not gone")
        self.state_file.unlink()
        out = ANSI_RE.sub("", self.finish(proc))
        self.assertIn("main 2 · 1 done · last: one", out)
        self.assertNotIn("main 1 ·", out)

    def test_watch_waits_for_highest_legs_newest_session(self) -> None:
        with self.subTest("late note from earlier leg does not end watch"):
            self.write_state(leg=2, stop="true", stop_reason="blocked")
            self.write_history(
                {"leg": 2, "session": "s2", "started": 100},
                {"leg": 1, "session": "s1", "ended": 105, "did": "previous"},
            )
            proc = self.start()
            time.sleep(0.5)
            self.assertIsNone(proc.poll(), "must not exit on earlier leg's note")
            with self.history_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"leg": 2, "session": "s2", "ended": 120, "did": "blocked on key"}) + "\n")
            out = ANSI_RE.sub("", self.finish(proc))
            self.assertEqual(out.rstrip().splitlines()[-1], "blocked · 2 mains done · last: blocked on key")

        with self.subTest("earlier session on same highest leg does not end watch"):
            self.write_state(leg=2, stop="true", stop_reason="blocked")
            self.write_history(
                {"leg": 2, "session": "s2a", "started": 100, "ended": 120, "did": "first try"},
                {"leg": 2, "session": "s2b", "started": 200},
            )
            proc = self.start()
            time.sleep(0.5)
            self.assertIsNone(proc.poll(), "must wait for newest session of highest leg")
            with self.history_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"leg": 2, "session": "s2b", "ended": 240, "did": "second try"}) + "\n")
            out = ANSI_RE.sub("", self.finish(proc))
            self.assertEqual(out.rstrip().splitlines()[-1], "blocked · 2 mains done · last: second try")

    def test_tree_and_watch_agree_when_newest_session_has_only_ended(self) -> None:
        with self.subTest("ended-only session beats earlier started session"):
            self.write_state(leg=2)
            self.set_stub_state(rows=[self.leg_row("project/ticket-loop", "row00001", "working")])
            self.assertEqual(self.board("--leg", "2", session="first").returncode, 0)
            self.write_state(leg=2, stop="true", stop_reason="blocked")
            self.assertEqual(self.board("--leg", "2", "--done", "blocked: need key", session="first").returncode, 0)
            self.write_state(leg=2)
            self.assertEqual(self.board("--leg", "2", session=None).returncode, 1)
            self.write_state(leg=2, stop="true", stop_reason="goal_complete")
            closing = self.board("--leg", "2", "--done", "delivered", session="second-sid")
            self.assertEqual(closing.returncode, 0, closing.stderr)
            self.assertEqual(closing.stdout.rstrip().splitlines()[-1], "goal reached · 2 mains done · last: delivered")
            self.assertLess(closing.stdout.index("claude --resume second-sid"), closing.stdout.index("claude --resume first"))

            watched = ANSI_RE.sub("", self.finish(self.start()))
            self.assertEqual(watched.rstrip().splitlines()[-1], "goal reached · 2 mains done · last: delivered")
            self.assertLess(watched.index("claude --resume second-sid"), watched.index("claude --resume first"))

        with self.subTest("later entry wins on equal timestamp tie"):
            self.write_state(leg=2, stop="true", stop_reason="goal_complete")
            self.write_history(
                {"leg": 2, "session": "first", "started": 200, "ended": 200, "did": "blocked: need key"},
                {"leg": 2, "session": "second-sid", "ended": 200, "did": "delivered"},
            )
            printed = self.board().stdout
            self.assertEqual(printed.rstrip().splitlines()[-1], "goal reached · 2 mains done · last: delivered")
            self.assertLess(printed.index("claude --resume second-sid"), printed.index("claude --resume first"))
            watched = ANSI_RE.sub("", self.finish(self.start()))
            self.assertEqual(watched.rstrip().splitlines()[-1], "goal reached · 2 mains done · last: delivered")

    def test_watch_line_budget_uses_recorded_peers_folder(self) -> None:
        peers_dir = f"relay-{RUN}"
        for role in ("advisor", "partner", "pressure", "worker"):
            self.write_spec(peers_dir, role, model="haiku")
        self.write_state(leg=14, stop="true", stop_reason="max_legs", peers=f".claude/peers/{peers_dir}")
        self.write_history(*({"leg": i, "session": f"{i}" * 9, "started": 0, "ended": 60, "did": "ticket"} for i in range(1, 14)))
        out = self.finish(self.start(LINES="24", COLUMNS="80"))
        page = ANSI_RE.sub("", out).replace("\r\n", "\n").splitlines()
        self.assertLess(len(page), 24, page)
        text_page = "\n".join(page)
        for role in ("advisor", "partner", "pressure", "worker"):
            self.assertIn(role, text_page)


if __name__ == "__main__":
    unittest.main()
