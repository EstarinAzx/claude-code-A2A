"""Unit tests for board.py using the stubbed claude binary."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

from test_peer import REPO_ROOT, STUB_SCRIPT, PeerTestBase

BOARD_PY = REPO_ROOT / "board.py"
RUN = "ticket-loop"


class BoardTestBase(PeerTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.relay_dir = self.root / ".claude" / "relay"
        self.relay_dir.mkdir(parents=True)
        self.state_file = self.relay_dir / f"{RUN}.md"
        self.history_file = self.relay_dir / f"{RUN}.legs.jsonl"
        self.write_state(leg=1)

    def write_state(self, **fields: Any) -> None:
        # The shape relay's own template gives: comments after values, prose below.
        data = {"body": "/preset ticket-loop", "leg": 1, "max_legs": 20, "stop": "false", "stop_reason": "", **fields}
        lines = ["---", *(f"{k}: {v}          # a comment" for k, v in data.items()), "---", "", "## Handoff", "stop: true"]
        self.state_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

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

    def history(self) -> list[dict[str, Any]]:
        if not self.history_file.exists():
            return []
        return [json.loads(line) for line in self.history_file.read_text(encoding="utf-8").splitlines()]

    def write_history(self, *items: dict[str, Any]) -> None:
        self.history_file.write_text("".join(json.dumps(i) + "\n" for i in items), encoding="utf-8")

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

    def test_new_run_drops_the_last_runs_legs_and_a_resume_keeps_them(self) -> None:
        old = ({"leg": 1, "session": "a", "started": 1, "ended": 2, "did": "one"}, {"leg": 2, "session": "b", "started": 3})
        live = [self.leg_row("project/ticket-loop", "row00001", "working")]
        self.set_stub_state(rows=live)
        self.write_history(*old)
        self.board("--leg", "2", session="resumed")  # the chain died in leg 2 and was picked up again
        self.assertEqual([(i["leg"], i["session"]) for i in self.history()], [(1, "a"), (2, "b"), (2, "resumed")])
        self.board("--leg", "1", session="new")
        self.assertEqual([(i["leg"], i["session"]) for i in self.history()], [(1, "new")])

    def test_without_a_session_id_the_legs_own_row_gives_it(self) -> None:
        # SKILL.md's one-liner for nested hosts unsets every CLAUDE* variable.
        self.set_stub_state(rows=[
            self.leg_row("project/ticket-loop", "row00001", "working"),
            self.leg_row("project/ticket-loop/leg2", "leg20001", "working", pid=1, status="busy"),
        ])
        self.assertEqual(self.board("--leg", "2", session=None).returncode, 0)
        self.assertEqual(self.history()[0]["session"], "leg20001-sid")

    def test_a_listing_that_fails_still_records_the_leg_and_exits_1(self) -> None:
        self.stub_claude_bin = self.bin_dir / "no-such-claude"
        proc = self.board("--leg", "1")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
        self.assertEqual(len(self.history()), 1)


class TestLegSettles(BoardTestBase):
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
        ]
        gone = [
            self.leg_row(f"{p}/leg3", "g-done01"),
            self.leg_row(f"{p}/leg2", "g-fail01", "failed"),
            self.leg_row(f"{p}/leg2", "g-idle01", "working", pid=6, status="idle"),  # finished, but judged "working"
            self.leg_row(f"{p}/leg1", "g-stop01", "stopped"),
            self.leg_row("renamed/ticket-loop/leg1", "g-label1"),  # the label is for people, not for matching
            self.leg_row(f"{p}/leg1", "g-tree01", cwd=worktree),
        ]
        self.set_stub_state(rows=keep + gone)
        self.write_state(leg=5)
        proc = self.board("--leg", "4", "--done", "ticket 04")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(a[1] for a in self.calls("rm")), sorted(r["id"] for r in gone))
        self.assertTrue(all(len(a) == 2 for a in self.calls("rm")), "claude rm must run without its force flags")
        self.assertEqual(self.calls("stop") + self.calls("--bg"), [])

    def test_a_leg_that_never_reported_is_recorded_before_its_row_goes(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop/leg1", "leg10001")])
        self.write_state(leg=3)
        self.assertEqual(self.board("--leg", "2", "--done", "ticket 02").returncode, 0)
        self.assertIn({"leg": 1, "session": "leg10001-sid", "started": 1797341418.456}, self.history())
        self.assertIn("claude --resume leg10001-sid", self.board().stdout)

    def test_refused_removal_keeps_the_row_and_is_reported(self) -> None:
        self.set_stub_state(rows=[self.leg_row("project/ticket-loop/leg1", "leg10001")], rm_fail_ids=["leg10001"])
        proc = self.board("--leg", "2", "--done", "ticket 02")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("project/ticket-loop/leg1 stays listed", proc.stderr)
        self.assertIn("unpushed commits", proc.stderr)

    def test_note_is_one_clean_short_line(self) -> None:
        self.set_stub_state(rows=[])
        self.board("--leg", "1", "--done", "tests\r\npass \x1b[31mred\x1b[0m\u202e \t" + "x" * 400)
        did = self.history()[-1]["did"]
        self.assertTrue(did.startswith("tests pass [31mred [0m xxx"), did)
        self.assertLessEqual(len(did), 160)
        self.assertNotRegex(self.board().stdout, r"[\x00-\x09\x0b-\x1f\u202e]")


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
        since = time.strftime("%H:%M", time.localtime(4500))
        self.assertEqual(proc.stdout.splitlines(), [
            f"project/ticket-loop   {self.resolved_root()}",
            "",
            f"├─ leg3      running since {since}",
            "├─ advisor   haiku, read-only",
            "├─ worker    sonnet, full tools",
            "└─ handed off",
            "   ├─ leg2       1h 05m   ticket 02: 9/9 tests pass",
            "   │             claude --resume bbb",
            "   └─ leg1          10m   ticket 01: 7/7 tests pass",
            "                 claude --resume aaa",
            "",
            "leg 3 · 2 done · last: ticket 02: 9/9 tests pass",
        ])
        self.assertEqual(self.get_stub_calls(), [], "printing must not list or touch sessions")

    def test_between_two_legs(self) -> None:
        self.write_state(leg=3)
        self.write_history(*self.legs()[:2])
        out = self.board().stdout
        self.assertIn("├─ leg3      starting", out)
        self.assertTrue(out.rstrip().endswith("leg 3 · 2 done · last: ticket 02: 9/9 tests pass"), out)

    def test_first_leg_has_nothing_handed_off(self) -> None:
        self.write_history({"leg": 1, "session": "aaa", "started": 0})
        out = self.board().stdout
        self.assertIn("└─ leg1      running since", out)
        self.assertNotIn("└─ handed off", out)
        self.assertTrue(out.rstrip().endswith("\nleg 1 · nothing handed off yet"), out)

    def test_finished_and_stopped_runs_say_how_they_ended(self) -> None:
        legs = self.legs()
        legs[2].update(ended=5100, did="ticket 03")
        self.write_history(*legs)
        for reason, words in (("goal_complete", "goal reached"), ("blocked", "blocked"), ("user_stopped", "stopped by you"), ("", "stopped")):
            with self.subTest(reason=reason):
                self.write_state(leg=3, stop="true", stop_reason=reason)
                out = self.board().stdout
                self.assertTrue(out.rstrip().endswith(f"{words} · 3 legs done · last: ticket 03"), out)
                self.assertIn("└─ legs\n   ├─ leg3          10m   ticket 03", out)
                self.assertNotIn("running", out)

    def test_crashed_leg_stays_visible_beside_the_one_that_resumed_it(self) -> None:
        self.write_state(leg=2)
        self.write_history(self.legs()[0], {"leg": 2, "session": "dead", "started": 700}, {"leg": 2, "session": "again", "started": 900})
        out = self.board().stdout
        self.assertEqual(out.count("running since"), 1)
        self.assertRegex(out, r"leg2 +- +no note\n.*claude --resume dead")

    def test_a_leg_under_a_minute(self) -> None:
        self.write_state(leg=2)
        self.write_history({"leg": 1, "session": "aaa", "started": 0, "ended": 40, "did": "quick"})
        self.assertIn("leg1          <1m   quick", self.board().stdout)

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
        plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out)
        self.assertEqual(plain.rstrip().splitlines()[-1], "goal reached · 1 leg done · last: all done")
        self.assertIn("leg 1 · nothing handed off yet", plain)
        self.assertIn("Ctrl+Z goes back to the list", plain)
        # Every write ends a line: no moment where the newest output is an unfinished one.
        self.assertNotRegex(out.replace("\r\n", "\n"), r"[^\n]\x1b\[A")
        self.assertEqual(self.get_stub_calls(), [], "the progress row must not list or touch sessions")

    def test_a_long_run_fits_a_small_window(self) -> None:
        self.write_spec(RUN, "advisor")
        self.write_state(leg=14, stop="true", stop_reason="max_legs")
        self.write_history(*({"leg": i, "session": f"{i}" * 9, "started": 0, "ended": 60, "did": "ticket " * 30} for i in range(1, 14)))
        out = self.finish(self.start(LINES="24", COLUMNS="80"))
        page = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out).replace("\r\n", "\n").splitlines()
        self.assertLess(len(page), 24)
        self.assertLess(max(map(len, page)), 80)
        self.assertIn("leg13", "\n".join(page))
        self.assertRegex("\n".join(page), r"└─ \d+ earlier, in ticket-loop\.legs\.jsonl")

    def test_ends_when_the_state_file_is_gone_but_survives_a_rewrite(self) -> None:
        self.write_history({"leg": 1, "session": "aaa", "started": 0})
        proc = self.start()
        time.sleep(0.7)
        text = self.state_file.read_text(encoding="utf-8")
        self.state_file.unlink()
        time.sleep(0.03)
        self.state_file.write_text(text, encoding="utf-8")
        time.sleep(0.7)
        self.assertIsNone(proc.poll(), "a file that is being rewritten is not gone")
        self.state_file.unlink()
        self.finish(proc)


if __name__ == "__main__":
    unittest.main()
