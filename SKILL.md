---
name: native-a2a
description: Run and message persistent named Claude Code background peers (advisor, partner, pressure, worker) via peer.py and native SendMessage. Use in standalone relay, vibe/init, or any multi-turn A2A workflow when Traycer tools are absent and peers need memory across turns or legs.
---

# Native A2A Kit

Persistent named background peers over Claude Code's native `--bg` runtime and `SendMessage`.

## Peers vs subagents

- **Use a persistent peer** (`peer.py` + `SendMessage`) when a role needs memory across waves, rebuttals, or relay legs (advisor, partner, pressure, persistent worker).
- **Use a native subagent** (`Agent` tool) for isolated, one-shot tasks with no cross-turn state.

## Peer specs and `peer.py`

Install: copy `peer.py`, `board.py` and `SKILL.md` to `~/.claude/skills/a2a/`, and `agents/a2a-peer.md` to `~/.claude/agents/` or `<root>/.claude/agents/`. Below, `peer.py` and `board.py` mean `python "$HOME/.claude/skills/a2a/peer.py"` and `python "$HOME/.claude/skills/a2a/board.py"`.

Write one Markdown spec per peer at `<project_root>/.claude/peers/<run>/<role>.md`. `<role>` uses only `a-z` and `0-9` (`main<n>`, legacy `leg<n>` and `then` are reserved for relay). Keep `<run>` short: `claude agents` shows 40 characters of a name.

`ensure` names the peer `<project>/<run>/<role>`, such as `textkit/ticket-loop/advisor`, and prints that name. Send to the name on the line whose `pid` isn't `null`: when another project's session already has the name, yours ends in a number (`advisor-2`).

```markdown
---
model: haiku
binary: claude
agent: a2a-peer
effort: low
extra_args: --exact-context
---

Role instructions for the peer...

This run's sessions take turns. Each may ask you for what an earlier one decided or had you remember.
```

Keep that last line in every spec. Without it, a Haiku advisor refused a later session in 2 of 4 tries, because "a different session" had given it the answer.

Fields: `model` (`haiku`, `sonnet`, `opus`, `Neon`, etc.), `binary` (`claude` or `claude-wisp`), `agent` (`a2a-peer` for read-only or `none` for full tools), optional `effort` (`none` omits `--effort`), optional `extra_args` (only `--exact-context` is allowed). Frontmatter skips whole-line `#` comments only — omit inline `#` comments on value lines. `peer.py` pins `session_id:` into the frontmatter on first spawn so old leftover rows are never respawned.

Always pass `--root <project_root>` on every `peer.py` call (relay legs in worktrees lack the gitignored `.claude/`). From a normal Claude Code session, run it as is. Only inside another host (Traycer, an MCP client) unset that host's variables first, in the same command, so peers start as plain CLI sessions. Keep an `ANTHROPIC_API_KEY` or `CLAUDE_CONFIG_DIR` you rely on:

```bash
for v in $(env | cut -d= -f1 | grep -E '^CLAUDE|TRAYCER|ANTHROPIC|^MCP'); do unset "$v"; done
```

| Command | Behavior | Exit codes (`peer.py` constants) |
| --- | --- | --- |
| `python peer.py ensure <run> --root <root>` | Run right before every `REQUEST`. Processes every spec file in `<run>`. Judges liveness strictly by `pid`: spawns if no row, reuses `pid` + `idle`/`busy`, respawns (keeping memory) if no `pid`, errors on two live rows or a pinned session in another cwd. Fail-closed: refuses if `a2a-peer.md` is missing; replaces if the harness logs `"tool restrictions no longer apply"` as a `system` transcript entry or if a live or respawned `claude-wisp` peer drops `customEndpoint` (stops and fails a fresh `claude-wisp` spawn off `customEndpoint`, keeping its pin). | `0` ok; `1` binary resolution, `claude` CLI/spawn/respawn/stop/rm failure or timeout (`A2A_CLAUDE_TIMEOUT`, default 120 s), unexpected status, fresh `claude-wisp` off `customEndpoint`, OS error, or `--wait` timeout (`pid` + `idle`/`busy`/`waiting` status, or a `permission-mode` entry, plus `api-request-route` for `claude-wisp`, which must be new after a respawn); `2` bad args/name/path/spec (including non-finite `--wait` and non-UTF-8 specs), missing spec dir/files, missing `a2a-peer.md`, permission-mode mismatch, pinned session in another cwd, or duplicate live row; `3` `waiting` on human; `5` untrusted workspace. Across multiple failures, every peer/spec is handled and the highest-severity code wins: `5 > 2 > 1 > 3 > 0` |
| `python peer.py status <run>/<role> --root <root>` | Read-only health check. Prints JSON (`name`, `id`, `pid`, `status`, `mode`), including on lost-restrictions exit `4`. | `0` live (`idle`/`busy`); `1` binary resolution, `claude agents` failure/timeout, unexpected live status, or OS error; `2` bad args/name/path/spec (including non-UTF-8 specs), duplicate live row, or permission-mode mismatch; `3` `waiting` on human; `4` missing, dead (no `pid`), or `a2a-peer` lost tool restrictions |
| `python peer.py stop <run> --root <root> [--remove]` | Stops every peer in `<run>`, continuing past individual bad spec files or failed stops. Add `--remove` to also `claude rm` rows and delete `.claude/peers/<run>/` (specs are still deleted when `claude rm` is refused so a new run on the same slug cannot respawn old memory; row `<id>` stays until its worktree branch is pushed or deleted, then run `claude rm <id>`). | `0` ok, also for a run with no peers folder ("nothing to stop" on stderr); a `claude rm` refusal logs a warning with the manual `claude rm <id>` step and emits `action: "rm_failed"`, still `0`; `1` binary resolution, `claude agents` / `claude stop` failure or timeout, or OS error; `2` bad args, run/role name (stray `.md`), or a `--root` that is not a directory. Across multiple failures, highest-severity code wins: `2 > 1 > 0` |

On exit `5` (untrusted workspace), stop and ask the user to run `claude` interactively in `<root>` once and accept the trust prompt. Leave trust settings untouched.

## Run board

`board.py` keeps a relay run readable in `claude agents`: one progress row per run, named `<project>/<run>`. Each numbered `main<n>` is a relay leg. Use its number with `--leg`.

| Command | What it does |
| --- | --- |
| `python board.py <run> --root <root>` | Prints the run: the current leg, the peers, and every handed-off leg with what it did and the `claude --resume <id>` that reopens it. Answer "how is the run going?" with this. It can't tell whether that leg is alive or waiting for the user; look at its row in `claude agents --json --all` too. |
| `python board.py <run> --root <root> --leg <k>` | Leg k starts: notes it and brings up the progress row. |
| `python board.py <run> --root <root> --leg <k> --done "<note>"` | Leg k has settled: notes what it did, and takes older legs off the list if they're idle and ask nothing. Their conversations stay. |

- For the user: Enter on the progress row opens the same tree, Ctrl+Z leaves it, and Ctrl+S in `claude agents` groups the list by project from then on.
- It is a display: when it fails, carry on with the work. Decide nothing from `<run>.legs.jsonl` beside relay's state file.

## REQUEST / RESULT contract

```text
REQUEST Q<n>: <the ask; batch all questions whose inputs are settled>
...
Reply with SendMessage to this message's "from"; start with RESULT Q<n>
```

- **Only `REQUEST` messages receive replies.** Peers ignore notices, acknowledgements, and non-request messages to stop ping-pong.
- **Match a reply by its start, `RESULT Q<n>`.** The answer may follow on the same line; small models put it there even when told not to.
- **One open `REQUEST` per peer.** Run `peer.py ensure` right before sending, pass `notify_when_idle: true` on `SendMessage`, and schedule one wake check in every kind of session (next `/loop` tick in relay; otherwise one-shot `CronCreate`, or `ScheduleWakeup` in a `--bg` session), re-armed while the request is open. Once `RESULT Q<n>` is in, `CronDelete` the one-shot you armed for it, and only that one.

### Recovery ladder

Expect one idle notice per `REQUEST`, right after its `RESULT` and often once `Q<n+1>` is already out. It belongs to the answered `Q<n>`: end the turn. A wake check whose request is already answered ends the turn too.

Otherwise, when woken without `RESULT Q<n>`, check `peer.py status <name> --root <root>` first:

1. **Busy (`exit 0`, `pid` present, `status: "busy"`)** — keep waiting. Re-check on backoff **10 min → 30 min → 60 min** up to a per-request ceiling (default **2 h**), then report `"needs a human"`. Leave a busy peer alone; never re-ask or replace it.
2. **Waiting (`exit 3`, `status: "waiting"`)** — report `"needs a human"` with `waitingFor`; hold off sending.
3. **Idle without `RESULT`, or dead (`exit 4` / `pid: null`)**:
   1. Run `python peer.py ensure <run> --root <root>`.
   2. Re-ask under a new tag (`REQUEST Q<n>b`: *"if you already answered Q<n>, repeat it"*).
   3. If still unanswered, replace that single peer from its spec:
      1. `python peer.py status <name> --root <root>` to get its 8-character `id`.
      2. `claude stop <id>` then `claude rm <id>`.
      3. Delete that peer's `session_id:` line from `<root>/.claude/peers/<run>/<role>.md`.
      4. `python peer.py ensure <run> --root <root>`, then re-ask once more.
      - **Warning:** never use `peer.py stop <run> --remove` to replace one peer — it removes every peer's row in `<run>` and deletes the whole `.claude/peers/<run>/` spec folder.
   4. If still unanswered, hand off to the caller's failure path.
4. **Transient startup (`exit 1` with `Unexpected status None` from `ensure` or `status`)** — the row has a `pid` without a status yet, such as right after a supervisor auto-restart. Wait ~15 s and re-run the same command once; a second exit `1` hands off to the caller's failure path.
5. **Caller send pause (`Not delivered` on send)** — relay rotates to a fresh leg; vibe halts as `blocked`.

## Permissions, held messages, and file-editing peers

- **Bypass only.** Orchestrator and every peer run in `bypassPermissions` (`--dangerously-skip-permissions`). Leave `crossSessionInbound` unset.
- **Held messages.** Sending across permission classes (e.g. `default` → `bypass`) delivers nothing to the receiver and returns a `[Cross-session delivery notice]` to the sender stating the message was **`NOT delivered`**. Fix the sender's mode to bypass rather than weakening receiver settings.
- **Project setting for editing peers/legs.** For projects whose worker peers or relay legs edit files, set `{"worktree": {"bgIsolation": "none"}}` in `<project_root>/.claude/settings.json`. Per the Claude Code `agent-view` docs (not measured directly in T2), `--bg` sessions otherwise move into an isolated git worktree before their first edit, changing `cwd` (breaking `cwd == root` matching) and leaving unpushed worktree branches that block `claude rm`.

## Handing code to read-only peers

`a2a-peer` exposes `Read, Grep, Glob, WebFetch, WebSearch, SendMessage, ListAgents, ToolSearch` (no `Bash`, `Edit`, or `Write`) and runs in `<project_root>`. Include **absolute worktree file paths** or a **diff file path** inside the `REQUEST` body so the peer inspects the exact code with `Read`/`Grep`/`Glob`.

## Lifecycle by outcome

- **Resumable outcomes** (`user_stopped`, `max_legs`, `blocked`, `failed`, `halted`): run `peer.py stop <run> --root <root>` (no `--remove`). Stopped rows and specs remain so resuming keeps peer memory.
- **Terminal outcomes** (`goal_complete` in relay, `fired` in vibe): run `peer.py stop <run> --root <root> --remove`.
- **Reusing a run slug:** run `peer.py stop <run> --root <root> --remove` before you write the new run's specs, because it deletes every spec in the folder. If new specs may already be there (vibe writes relay's), go file by file instead: a `session_id:` line marks a spec an earlier run used. For each of those, take the `id` from `peer.py status`, run `claude stop <id>` and `claude rm <id>`, and delete that file.

## Measured gotchas (Claude Code 2.1.347 and 2.1.348)

- **Scheduling in `--bg` sessions:** both `ScheduleWakeup` and one-shot `CronCreate` wake idle `--bg` sessions. `ScheduleWakeup` enforces a 60 s minimum and snaps to minute boundaries.
- **Sending starts nothing:** `SendMessage` to a stopped or never-spawned peer fails with `No agent named '...' is reachable` or, when another session has a similar name, `No agent is named '...' exactly` plus that session's `[ref]`. Always call `peer.py ensure` first and send to the name it prints. If you only have a peer's name, take its root from the `cwd` of the row in `claude agents --json --all` whose `name` equals it. A looser match also finds chats that only mention the peer, your own included. No equal row means no such peer: ask the user for its root.
- **Idle stop (>70 min) and respawn enforcement:** idle `--bg` peers stop automatically (`pid` clears, `state: "done"`; verified at 72 min). `peer.py ensure` respawns them with conversation memory intact and `a2a-peer` read-only tool enforcement preserved (verified on both stop/respawn and 72-min idle respawn via post-respawn `api-request` `shapeHash` tool-list checks).
- **Crash auto-restart:** hard-killing a `--bg` peer triggers the native supervisor to auto-restart it in ~12–14 s (keeping memory; verified by the restarted peer answering the original `REQUEST Q2` with its stored nonce after retrying the interrupted tool call). Always check `peer.py status` before treating a peer as dead.
- **Dead-peer recovery (5c):** stopping a busy `--bg` peer with `peer.py stop` (`claude stop`) leaves it stopped without supervisor auto-restart (the interrupted in-flight request is dropped rather than auto-retried). The dead-peer recovery branch (`ScheduleWakeup` wake → `peer.py status` exit `4` → `peer.py ensure` `action: "respawned"` → single `REQUEST Q2B` → `RESULT Q2B` with stored memory) was verified live in check 5c: **89.1 s** from stop to `RESULT Q2B` (including the 60 s cron-aligned wake wait) and **11.7 s** from scheduled wake to `RESULT Q2B` (`ensure` respawn took ~2.1 s).
- **Boot transcript entries:** a fresh spawn writes `permission-mode` at boot. A respawn keeps the original launch flags, writes no new `permission-mode`, and often writes nothing until its first message. So `ensure` can time out (exit `1`) on a respawned `claude-wisp` peer, which needs a new `api-request-route` (not tested live).
- **Send pause cap:** no caller send pause occurred up to 200 sends (`req=200`, `peer=199`), and a fresh session can send immediately.
- **Short IDs:** `claude stop`/`rm` require the 8-char row `id` (`peer.py` handles this).

## Deferred-mailbox triggers (D9)

Keep the Stop-hook file mailbox unbuilt unless either trigger fires:

1. T0 shows `Neon` cannot drive native `SendMessage`.
2. A realistic run hits the caller send pause and a fresh session does not clear it.
