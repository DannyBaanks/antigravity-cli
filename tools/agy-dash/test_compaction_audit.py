"""Automated audit test suite for AGYDash compaction lifecycle & session ownership (AGY-01..AGY-12)."""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agy_dash.autocompact as ac
import agy_dash.cli as cli
import agy_dash.compact as cp
import agy_dash.compact_state as cs
import agy_dash.paths as paths
import agy_dash.procs as procs
import agy_dash.sessions as sessions
import agy_dash.tmuxctl as tmuxctl


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    comm: str = "agy",
    state: str = "S",
    start_ticks: int = 12345,
    cmdline: list[str] | None = None,
    presence_conv: str = "",
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # /proc/<pid>/stat: pid (comm) state + 19 fields where index 19 (field 22 overall) is starttime
    fields = [state] + ["0"] * 18 + [str(start_ticks)] + ["0"] * 5
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")
    argv = cmdline if cmdline is not None else ["/home/danny/.local/bin/agy"]
    (pdir / "cmdline").write_bytes(b"\0".join(a.encode("utf-8") for a in argv) + b"\0")
    if presence_conv:
        fddir = pdir / "fd"
        fddir.mkdir(parents=True, exist_ok=True)
        link = fddir / "82"
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(f"/tmp/fake/presence/{presence_conv}.lock", link)


def _mock_nvapi_opener(summary: str = "# Handoff\n- **Tema:** Sesión auditada\n\n## 1. OBJETIVO\nOK"):
    def opener(req, timeout=0):
        body = json.dumps({"choices": [{"message": {"content": summary}}]}).encode("utf-8")
        resp = mock.MagicMock()
        resp.__enter__.return_value = io.BytesIO(body)
        return resp
    return opener


class _AuditTempMixin:
    def _setup_temp_env(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.accounts = self.root / "accounts"
        self.compacted = self.root / "compacted"
        self.heartbeats = self.root / "heartbeats"
        self.brain = self.root / "brain"
        self.home.mkdir(parents=True, exist_ok=True)
        self.accounts.mkdir(parents=True, exist_ok=True)
        self.compacted.mkdir(parents=True, exist_ok=True)
        self.heartbeats.mkdir(parents=True, exist_ok=True)
        self.brain.mkdir(parents=True, exist_ok=True)
        self._patches = [
            mock.patch.object(paths, "HOME", self.home),
            mock.patch.object(paths, "ACCOUNTS_DIR", self.accounts),
            mock.patch.object(paths, "COMPACTED_DIR", self.compacted),
            mock.patch.object(paths, "HEARTBEATS_DIR", self.heartbeats),
            mock.patch.object(paths, "BRAIN_DIR", self.brain),
            mock.patch.object(paths, "SELF_PATH", self.root / "agy_dashboard.py"),
            mock.patch.object(cp._accounts, "load_accounts_registry", return_value={}),
            mock.patch.object(cp, "_shells_now", return_value=""),
            mock.patch.object(
                cp,
                "load_nvapi_config",
                return_value={
                    "api_key": "nvapi-SECRET-DO-NOT-LOG-99999",
                    "base_url": "https://integrate.api.nvidia.com/v1",
                    "model": "nvidia/nemotron-3-ultra-550b-a55b",
                },
            ),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def _write_transcript(self, conv_id: str, events: list[dict]) -> Path:
        tdir = self.brain / conv_id / ".system_generated" / "logs"
        tdir.mkdir(parents=True, exist_ok=True)
        tpath = tdir / "transcript.jsonl"
        tpath.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
        return tpath

    def _read_events(self) -> list[dict]:
        ef = cs.events_file()
        if not ef.is_file():
            return []
        return [json.loads(ln) for ln in ef.read_text(encoding="utf-8").splitlines() if ln.strip()]


class CompactionAuditTests(_AuditTempMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_temp_env()

    # ------------------------------------------------------------------
    # AGY-01 — Baseline lifecycle & sanitized event trace
    # ------------------------------------------------------------------
    def test_agy01_baseline_lifecycle_and_sanitized_events(self) -> None:
        cid = "11111111-aaaa-bbbb-cccc-000000000001"
        self._write_transcript(
            cid,
            [
                {"type": "USER_INPUT", "status": "DONE", "content": "SECRET_PROMPT_PRIVATE_42"},
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "usage": {"inputTokens": 2500, "cacheReadInputTokens": 260000, "outputTokens": 307},
                },
            ],
        )
        sess = sessions.AgySession(
            conversation_id=cid,
            title="Baseline Audit",
            preview="",
            step_count=10,
            last_modified="",
            workspace=str(self.root),
            db_status="CASCADE_RUN_STATUS_IDLE",
            not_fully_idle=False,
        )

        tmux_calls: list[tuple] = []

        def fake_tmux(*args, **kwargs):
            tmux_calls.append(args)
            if args[0] == "list-windows":
                return subprocess.CompletedProcess(
                    args, 0, f"@11|%11|2|Baseline|{cid}|/dev/pts/9|0\n", ""
                )
            if args[0] == "display-message":
                if "#{@agy_conv_id}" in args[-1] and "|" not in args[-1]:
                    return subprocess.CompletedProcess(args, 0, f"{cid}\n", "")
                if "#{pane_dead}" in args[-1]:
                    return subprocess.CompletedProcess(args, 0, "0 0\n", "")
                return subprocess.CompletedProcess(
                    args, 0, f"@11|%11|2|Baseline|{cid}|0|/dev/pts/9\n", ""
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        orig_compact = cp.compact_conversation_with_nvapi

        def wrapped_compact(s, **kw):
            kw["opener"] = _mock_nvapi_opener()
            return orig_compact(s, **kw)

        args = argparse.Namespace(
            target=cid,
            cwd=str(self.root),
            win="",
            win_id="",
            pane_id="",
            op_id="",
            resume_prompt="seguir baseline",
            model="",
            wait=5.0,
            bg=False,
            bg_worker=False,
            hook_cut=False,
            in_place=True,
            no_respawn=False,
            respawn_only=False,
        )

        with mock.patch.object(cli._sessions, "load_sessions", return_value=(100, {}, [sess])), \
             mock.patch.object(cli._sessions, "refresh_session", return_value=sess), \
             mock.patch.object(cli._sessions, "is_transcript_turn_active", return_value=False), \
             mock.patch.object(cli._tmuxctl, "tmux_cmd", side_effect=fake_tmux), \
             mock.patch.object(cp, "await_pane_alive", return_value=(True, "")), \
             mock.patch.object(cli._compact, "compact_conversation_with_nvapi", side_effect=wrapped_compact), \
             mock.patch("time.sleep", return_value=None):
            rc = cli.cmd_self_compact(args)

        self.assertEqual(rc, 0)
        hfile = self.compacted / f"{cid[:8]}_handoff.md"
        self.assertTrue(hfile.is_file())
        op = cs.load_op(cid)
        self.assertIsNotNone(op)
        self.assertEqual(op["state"], "READY")
        self.assertEqual(op["compactor_calls"], 1)
        self.assertEqual(op["relaunch_attempts"], 1)
        # Verify tmux respawn targeted immutable @11, not mutable agy:2
        respawns = [c for c in tmux_calls if c[0] == "respawn-pane"]
        self.assertEqual(len(respawns), 1)
        self.assertIn("@11", respawns[0])
        # Verify stale @agy_conv_id was cleared after respawn
        unsets = [c for c in tmux_calls if c[:2] == ("set-window-option", "-u") and "@agy_conv_id" in c]
        self.assertEqual(len(unsets), 1)
        # Verify structured event log contains full lifecycle and NO secrets / private prompts
        raw_events = cs.events_file().read_text(encoding="utf-8")
        self.assertNotIn("nvapi-SECRET", raw_events)
        self.assertNotIn("SECRET_PROMPT_PRIVATE_42", raw_events)
        states_seen = [ev["new_state"] for ev in self._read_events() if ev.get("new_state")]
        for expected_state in ("QUIESCING", "SNAPSHOTTING", "COMPACTING", "HANDOFF_COMMITTED", "RELAUNCHING", "RESTORING_CONTEXT", "READY"):
            self.assertIn(expected_state, states_seen)

    # ------------------------------------------------------------------
    # AGY-02 — 100-request hook storm (concurrent threads)
    # ------------------------------------------------------------------
    def test_agy02_hook_storm_100_concurrent_requests_single_op(self) -> None:
        cid = "22222222-aaaa-bbbb-cccc-000000000002"
        proc_root = self.root / "proc"
        worker_pid = 91002
        _write_fake_proc(
            proc_root,
            worker_pid,
            comm="python3",
            start_ticks=777001,
            cmdline=["python3", "agy_dashboard.py", "self-compact", cid],
        )

        spawn_calls: list[list[str]] = []
        spawn_lock = threading.Lock()

        def fake_spawn(argv):
            with spawn_lock:
                spawn_calls.append(argv)
            return mock.Mock(pid=worker_pid)

        results: list[dict] = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(20)

        def worker_fn(idx: int) -> None:
            barrier.wait()
            for j in range(5):
                out = ac.decide(
                    {
                        "conversationId": cid,
                        "invocationNum": 0,
                        "lastUserInput": "sigue con el audit",
                        "cwd": str(self.root),
                    },
                    env={"AGY_DASH_MACHINE_COMPACT": "1", "AGY_DASH_AUTO_COMPACT_TOKENS": "250000"},
                    measure=lambda *a, **k: {"used_tokens": 270000},
                    spawn=fake_spawn,
                    running=lambda c: ac.compaction_running(c, proc_root=proc_root),
                    now=1000.0 + idx * 0.001 + j * 0.0001,
                    proc_root=proc_root,
                )
                with results_lock:
                    results.append(out)

        threads = [threading.Thread(target=worker_fn, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(results), 100)
        # Exactly ONE compaction spawned across all 100 concurrent hook invocations!
        self.assertEqual(len(spawn_calls), 1)
        # Every single invocation terminated the turn cleanly
        self.assertTrue(all(r.get("terminationBehavior") == "terminate" for r in results))
        # Terminal flood protection: far fewer than 100 visible injectSteps messages (1 initial + rate-limited)
        visible = [r for r in results if "injectSteps" in r]
        self.assertLessEqual(len(visible), 6)
        # Queue has NO duplicates of the initial resume_prompt
        self.assertEqual(cs.peek_queue(cid), [])

    # ------------------------------------------------------------------
    # AGY-03 — Busy agent: snapshot boundary + MCP child non-blocking + cut prompt idle
    # ------------------------------------------------------------------
    def test_agy03_busy_agent_snapshot_boundary_and_mcp_non_blocking(self) -> None:
        cid = "33333333-aaaa-bbbb-cccc-000000000003"
        tpath = self._write_transcript(
            cid,
            [
                {"type": "USER_INPUT", "status": "DONE", "content": "paso 1"},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "hecho 1"},
            ],
        )
        snapshot = tpath.read_bytes()
        # Agent keeps writing AFTER snapshot was taken
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "status": "DONE", "content": "POST_SNAPSHOT_MUTATION"}) + "\n")

        digest, orig_bytes = cp.build_compaction_digest(
            cid, "Busy Test", str(self.root), snapshot_bytes=snapshot
        )
        self.assertEqual(orig_bytes, len(snapshot))
        self.assertNotIn("POST_SNAPSHOT_MUTATION", digest)

        # MCP stdio server child (`reverseport mcp`, comm=MainThread) must NOT block close/compaction
        proc_root = self.root / "proc"
        _write_fake_proc(
            proc_root,
            55001,
            comm="MainThread",
            start_ticks=100,
            cmdline=["/home/danny/.nvm/versions/node/v24.22.2/bin/node", "/tmp/node_modules/.bin/reverseport", "mcp"],
        )
        p_mcp_only = procs.ProcMemInfo(pid=55000, active_children=["MainThread(55001)"])
        self.assertFalse(procs.has_blocking_children(p_mcp_only, proc_root=proc_root))

        # Real user blocking child (`pytest`) MUST still block close
        _write_fake_proc(
            proc_root,
            55002,
            comm="pytest",
            start_ticks=101,
            cmdline=["python3", "-m", "pytest", "slow_suite.py"],
        )
        p_real_work = procs.ProcMemInfo(pid=55000, active_children=["MainThread(55001)", "pytest(55002)"])
        self.assertTrue(procs.has_blocking_children(p_real_work, proc_root=proc_root))

        # Trailing USER_INPUT cut by our own PreInvocation hook does NOT cause 600s stall
        cut_tpath = self._write_transcript(
            cid + "-cut",
            [{"type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\nCONTINUA\n</USER_REQUEST>"}],
        )
        mtime = cut_tpath.stat().st_mtime
        cut_hash = cs.prompt_hash("CONTINUA")
        self.assertTrue(sessions.is_transcript_turn_active(cid + "-cut", max_recent_sec=3.0, now=mtime + 10.0))
        self.assertFalse(
            sessions.is_transcript_turn_active(
                cid + "-cut", max_recent_sec=3.0, now=mtime + 10.0, ignored_cut_hashes={cut_hash}
            )
        )

    # ------------------------------------------------------------------
    # AGY-04 — Tab switching, renumbering, /clear ownership guard, title non-contamination
    # ------------------------------------------------------------------
    def test_agy04_tab_switch_renumber_clear_and_title_isolation(self) -> None:
        cid_a = "44444444-aaaa-0000-0000-00000000000a"
        cid_b = "44444444-bbbb-0000-0000-00000000000b"
        cid_cleared = "de59f378-a9a2-4e8b-8a53-2113cf197a03"
        hfile = self.compacted / f"{cid_a[:8]}_handoff.md"
        hfile.write_text("# Handoff A\n", encoding="utf-8")

        sess_a = sessions.AgySession(
            conversation_id=cid_a, title="iLoader Fast Refresh", preview="", step_count=10,
            last_modified="", workspace=str(self.root), db_status="", not_fully_idle=False,
        )

        # 4a. Window @14 moved from index 3 -> index 1 while user switched tabs: immutable @14 still matches
        calls: list[tuple] = []

        def tmux_renumbered(*args, **kwargs):
            calls.append(args)
            if args[0] == "display-message":
                # Even though index changed to 1, @14 still belongs to cid_a
                return subprocess.CompletedProcess(
                    args, 0, f"@14|%14|1|iLoader|{cid_a}|0|/dev/pts/4\n", ""
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(tmuxctl, "tmux_cmd", side_effect=tmux_renumbered):
            msg = cp.respawn_compacted_session_in_place(
                sess_a, hfile, win_idx="3", win_id="@14", pane_id="%14", verify=lambda t: (True, "")
            )
        self.assertIn("continuada in-place", msg)
        respawns = [c for c in calls if c[0] == "respawn-pane"]
        self.assertEqual(len(respawns), 1)
        self.assertIn("@14", respawns[0])  # Targeted immutable @14, NOT stale agy:3!

        # 4b. Tab @14 was taken over by cid_b (or /clear -> cid_cleared): MUST refuse respawn!
        ac.enqueue(cid_a, "mensaje que no se puede perder", 10.0)
        calls.clear()

        def tmux_hijacked(*args, **kwargs):
            calls.append(args)
            if args[0] == "display-message":
                return subprocess.CompletedProcess(
                    args, 0, f"@14|%14|1|Decimalbolge|{cid_b}|0|/dev/pts/4\n", ""
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(tmuxctl, "tmux_cmd", side_effect=tmux_hijacked):
            msg = cp.respawn_compacted_session_in_place(
                sess_a, hfile, win_id="@14", pane_id="%14", verify=lambda t: (True, "")
            )
        self.assertIn("no se reemplazó la pestaña", msg)
        self.assertIn(cid_b[:8], msg)
        self.assertFalse([c for c in calls if c[0] == "respawn-pane"])
        # Pending message MUST still be preserved in the durable queue!
        self.assertEqual([x["text"] for x in cs.peek_queue(cid_a)], ["mensaje que no se puede perder"])

        # 4c. Live `/clear` BEFORE TUI updates `@agy_conv_id`: /proc/<pane_pid>/fd presence lock catches it!
        proc_root = self.root / "proc"
        _write_fake_proc(proc_root, 66001, comm="agy", start_ticks=555, presence_conv=cid_cleared)

        def tmux_stale_tag(*args, **kwargs):
            if args[0] == "display-message":
                # Tag is STILL cid_a, but pane_pid 66001 already holds presence lock for cid_cleared!
                return subprocess.CompletedProcess(
                    args, 0, f"@14|%14|1|iLoader|{cid_a}|66001|/dev/pts/4\n", ""
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(procs, "live_conv_of_pid", side_effect=lambda pid: procs.live_conv_of_pid.__wrapped__(pid) if hasattr(procs.live_conv_of_pid, "__wrapped__") else cid_cleared):
            ok_own, why_own, _info = tmuxctl.verify_window_ownership(
                "@14", cid_a, expected_pane_id="%14", tmux=tmux_stale_tag
            )
        self.assertFalse(ok_own)
        self.assertIn(cid_cleared[:8], why_own)
        # Also test live_conv_of_pid directly against fake proc_root
        self.assertEqual(procs.live_conv_of_pid(66001, proc_root=proc_root), cid_cleared)

        # 4d. ⚡DASH window is ALWAYS protected
        def tmux_dash(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, "@0|%0|0|⚡DASH||7954|/dev/pts/2\n", "")

        ok_dash, why_dash, _ = tmuxctl.verify_window_ownership("@0", cid_a, tmux=tmux_dash)
        self.assertFalse(ok_dash)
        self.assertIn("DASH", why_dash)

        # 4e. Cross-session title contamination guard in sync_led_tmux_tabs
        real_sess = sessions.AgySession(
            conversation_id=cid_b, title="Agydash Compaction Lifecycle Audit", preview="", step_count=20,
            last_modified="", workspace=str(self.root), db_status="", not_fully_idle=False,
            dash_win_idx="2", dash_win_name="🗜Decimalbolge-Ex",
        )
        generic_sess = sessions.AgySession(
            conversation_id=cid_a, title="Nvidia Nemotron Context Handoff", preview="", step_count=2,
            last_modified="", workspace=str(self.root), db_status="", not_fully_idle=False,
            dash_win_idx="3", dash_win_name="🗜iLoader-Fast",
        )
        with mock.patch.object(tmuxctl, "tmux_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")), \
             mock.patch.object(tmuxctl, "take_tab_title", side_effect=lambda n: "Decimalbolge Exact" if "Decimal" in n else "iLoader Fast Refresh"):
            renames = tmuxctl.sync_led_tmux_tabs([real_sess, generic_sess], 0, {"2": "●prev2", "3": "●prev3"}, {})
        # Real title MUST NOT be overwritten; generic handoff title MAY adopt its full topic
        rename_map = dict(renames)
        self.assertNotIn(cid_b, rename_map)
        self.assertEqual(rename_map.get(cid_a), "iLoader Fast Refresh")

    # ------------------------------------------------------------------
    # AGY-05 — Concurrent compaction of two distinct sessions (no cross-contamination)
    # ------------------------------------------------------------------
    def test_agy05_two_sessions_compact_concurrently_without_contamination(self) -> None:
        cid1 = "55555551-0000-0000-0000-000000000001"
        cid2 = "55555552-0000-0000-0000-000000000002"
        self._write_transcript(cid1, [{"type": "USER_INPUT", "status": "DONE", "content": "CANARY_ALPHA_111"}])
        self._write_transcript(cid2, [{"type": "USER_INPUT", "status": "DONE", "content": "CANARY_BETA_222"}])
        s1 = sessions.AgySession(cid1, "Alpha Session", "", 5, "", str(self.root), "", False)
        s2 = sessions.AgySession(cid2, "Beta Session", "", 5, "", str(self.root), "", False)

        ac.enqueue(cid1, "MSG_CANARY_ALPHA", 1.0)
        ac.enqueue(cid2, "MSG_CANARY_BETA", 1.0)

        in_flight = 0
        max_parallel = 0
        par_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def concurrent_opener(req, timeout=0):
            nonlocal in_flight, max_parallel
            payload = json.loads(req.data.decode("utf-8"))
            user_msg = payload["messages"][-1]["content"]
            with par_lock:
                in_flight += 1
                max_parallel = max(max_parallel, in_flight)
            barrier.wait(timeout=3.0)
            with par_lock:
                in_flight -= 1
            if "CANARY_ALPHA_111" in user_msg:
                summary = "## 1. OBJETIVO\nCANARY_ALPHA_111"
            else:
                summary = "## 1. OBJETIVO\nCANARY_BETA_222"
            resp = mock.MagicMock()
            resp.__enter__.return_value = io.BytesIO(
                json.dumps({"choices": [{"message": {"content": summary}}]}).encode("utf-8")
            )
            return resp

        outcomes: dict[str, tuple] = {}

        def run_one(sess):
            with cs.session_lock(sess.conversation_id):
                outcomes[sess.conversation_id] = cp.compact_conversation_with_nvapi(
                    sess, opener=concurrent_opener
                )

        t1 = threading.Thread(target=run_one, args=(s1,))
        t2 = threading.Thread(target=run_one, args=(s2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Proves per-session locking allows true concurrent compaction (NOT global lock)
        self.assertEqual(max_parallel, 2)
        ok1, _, hf1 = outcomes[cid1]
        ok2, _, hf2 = outcomes[cid2]
        self.assertTrue(ok1 and ok2)
        text1 = hf1.read_text(encoding="utf-8")
        text2 = hf2.read_text(encoding="utf-8")
        self.assertIn("CANARY_ALPHA_111", text1)
        self.assertNotIn("CANARY_BETA_222", text1)
        self.assertIn("CANARY_BETA_222", text2)
        self.assertNotIn("CANARY_ALPHA_111", text2)
        # Queues remain isolated
        self.assertEqual([m["text"] for m in cs.peek_queue(cid1)], ["MSG_CANARY_ALPHA"])
        self.assertEqual([m["text"] for m in cs.peek_queue(cid2)], ["MSG_CANARY_BETA"])

    # ------------------------------------------------------------------
    # AGY-06 — PID reuse safety (terminate_verified + worker reconciliation)
    # ------------------------------------------------------------------
    def test_agy06_pid_reuse_never_kills_unrelated_process(self) -> None:
        proc_root = self.root / "proc"
        pid = 77777
        # PID 77777 was originally agy with start_ticks=1000, now recycled as agy with start_ticks=9999
        _write_fake_proc(proc_root, pid, comm="agy", start_ticks=9999, cmdline=["/home/danny/.local/bin/agy"])
        killed: list[tuple[int, int]] = []
        ok, why = procs.terminate_verified(
            procs.ProcMemInfo(pid=pid, start_ticks=1000),
            proc_root=proc_root,
            kill_fn=lambda p, sig: killed.append((p, sig)),
        )
        self.assertFalse(ok)
        self.assertIn("reutilizado", why)
        self.assertEqual(killed, [])

        # Even if start_ticks matched, a non-agy binary MUST NOT be signaled
        _write_fake_proc(proc_root, pid, comm="bash", start_ticks=1000, cmdline=["/bin/bash", "-l"])
        ok2, why2 = procs.terminate_verified(
            procs.ProcMemInfo(pid=pid, start_ticks=1000),
            proc_root=proc_root,
            kill_fn=lambda p, sig: killed.append((p, sig)),
        )
        self.assertFalse(ok2)
        self.assertIn("ya no es agy", why2)
        self.assertEqual(killed, [])

        # Worker PID reuse: stale op pointing to recycled PID is reconciled to FAILED
        cid = "66666666-0000-0000-0000-000000000006"
        cs.save_op(
            cid,
            {
                "operation_id": "op-stale-pid",
                "session_id": cid,
                "state": "COMPACTING",
                "worker_pid": pid,
                "worker_start_ticks": 1000,
            },
        )
        self.assertIsNone(cs.active_op(cid, proc_root=proc_root, reconcile=True))
        self.assertEqual(cs.load_op(cid)["state"], "FAILED")
        self.assertEqual(cs.load_op(cid)["reason"], "worker_dead_reconciled")

    # ------------------------------------------------------------------
    # AGY-07 — Pending messages: FIFO, dedupe, survive relaunch fail, acked on success
    # ------------------------------------------------------------------
    def test_agy07_pending_messages_fifo_survive_failure_and_ack_on_success(self) -> None:
        cid = "77777777-0000-0000-0000-000000000007"
        hfile = self.compacted / f"{cid[:8]}_handoff.md"
        hfile.write_text("# Handoff 7\n", encoding="utf-8")
        sess = sessions.AgySession(cid, "Queue Test", "", 5, "", str(self.root), "", False)

        self.assertTrue(ac.enqueue(cid, "primero", 1.0))
        self.assertFalse(ac.enqueue(cid, " primero ", 2.0))  # deduped
        self.assertTrue(ac.enqueue(cid, "segundo", 3.0))
        self.assertTrue(ac.enqueue(cid, "tercero", 4.0))
        self.assertEqual([m["text"] for m in cs.peek_queue(cid)], ["primero", "segundo", "tercero"])

        # Failed relaunch (pane dies on startup): messages MUST survive!
        with mock.patch.object(
            tmuxctl, "tmux_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")
        ):
            msg_fail = cp.respawn_compacted_session_in_place(
                sess, hfile, win_idx="2", verify=lambda t: (False, "agy murió al arrancar")
            )
        self.assertIn("agy murió", msg_fail)
        self.assertEqual([m["text"] for m in cs.peek_queue(cid)], ["primero", "segundo", "tercero"])

        # Successful relaunch: messages included in FIFO order AND acked after verify!
        sent_cmds: list[str] = []

        def ok_tmux(*args, **kwargs):
            if args[0] == "respawn-pane":
                sent_cmds.append(args[-1])
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(tmuxctl, "tmux_cmd", side_effect=ok_tmux):
            msg_ok = cp.respawn_compacted_session_in_place(
                sess, hfile, win_idx="2", verify=lambda t: (True, "")
            )
        self.assertIn("continuada in-place", msg_ok)
        self.assertEqual(len(sent_cmds), 1)
        self.assertIn("primero | segundo | tercero", sent_cmds[0])
        self.assertEqual(cs.peek_queue(cid), [])

    # ------------------------------------------------------------------
    # AGY-08 — NVIDIA NIM failure preserves transcript, vault handoff, and queue
    # ------------------------------------------------------------------
    def test_agy08_nvapi_failures_preserve_existing_handoff_and_queue(self) -> None:
        cid = "88888888-0000-0000-0000-000000000008"
        tpath = self._write_transcript(cid, [{"type": "USER_INPUT", "status": "DONE", "content": "keep me"}])
        existing_handoff = self.compacted / f"{cid[:8]}_handoff.md"
        existing_handoff.write_text("# Valid previous handoff\n", encoding="utf-8")
        ac.enqueue(cid, "mensaje pendiente importante", 1.0)
        sess = sessions.AgySession(cid, "NVAPI Fail", "", 5, "", str(self.root), "", False)

        # 1. Timeout
        def opener_timeout(req, timeout=0):
            raise urllib.error.URLError(TimeoutError("timed out"))

        ok, msg, hf = cp.compact_conversation_with_nvapi(sess, opener=opener_timeout)
        self.assertFalse(ok)
        self.assertIsNone(hf)
        self.assertEqual(existing_handoff.read_text(encoding="utf-8"), "# Valid previous handoff\n")
        self.assertTrue(tpath.is_file())
        self.assertEqual([m["text"] for m in cs.peek_queue(cid)], ["mensaje pendiente importante"])

        # 2. HTTP 500
        def opener_http500(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, io.BytesIO(b"boom"))

        ok2, _, _ = cp.compact_conversation_with_nvapi(sess, opener=opener_http500)
        self.assertFalse(ok2)
        self.assertEqual(existing_handoff.read_text(encoding="utf-8"), "# Valid previous handoff\n")

        # 3. Invalid JSON / empty content
        def opener_bad_json(req, timeout=0):
            resp = mock.MagicMock()
            resp.__enter__.return_value = io.BytesIO(b"{not-valid-json")
            return resp

        ok3, _, _ = cp.compact_conversation_with_nvapi(sess, opener=opener_bad_json)
        self.assertFalse(ok3)
        self.assertEqual(existing_handoff.read_text(encoding="utf-8"), "# Valid previous handoff\n")
        self.assertEqual([m["text"] for m in cs.peek_queue(cid)], ["mensaje pendiente importante"])

    # ------------------------------------------------------------------
    # AGY-09 — Crash recovery, stale generation rejection, missing handoff guard
    # ------------------------------------------------------------------
    def test_agy09_crash_recovery_stale_generation_and_handoff_before_relaunch(self) -> None:
        cid = "99999999-0000-0000-0000-000000000009"
        proc_root = self.root / "proc"
        proc_root.mkdir(parents=True, exist_ok=True)

        # Simulate crash in every active state -> reconciled cleanly to FAILED
        for crashed_state in ("REQUESTED", "QUIESCING", "SNAPSHOTTING", "COMPACTING", "RELAUNCHING"):
            cs.save_op(
                cid,
                {
                    "operation_id": f"op-crash-{crashed_state}",
                    "session_id": cid,
                    "state": crashed_state,
                    "worker_pid": 999999,  # dead
                    "worker_start_ticks": 123,
                },
            )
            self.assertIsNone(cs.active_op(cid, proc_root=proc_root, reconcile=True))
            self.assertEqual(cs.load_op(cid)["state"], "FAILED")

        # Stale operation_id CANNOT transition a newer generation
        cs.save_op(
            cid,
            {
                "operation_id": "op-new-gen",
                "session_id": cid,
                "state": "COMPACTING",
                "worker_pid": os.getpid(),
                "worker_start_ticks": 0,
            },
        )
        res_stale = cs.transition_op(cid, "op-old-gen", "RELAUNCHING", reason="stale")
        self.assertIsNone(res_stale)
        self.assertEqual(cs.load_op(cid)["state"], "COMPACTING")

        # Missing or empty handoff file MUST block relaunch unconditionally (even if verify is provided)
        sess = sessions.AgySession(cid, "No Handoff", "", 5, "", str(self.root), "", False)
        missing_hf = self.compacted / "does_not_exist.md"
        empty_hf = self.compacted / "empty.md"
        empty_hf.write_text("", encoding="utf-8")
        tmux_calls: list[tuple] = []
        with mock.patch.object(tmuxctl, "tmux_cmd", side_effect=lambda *a, **k: tmux_calls.append(a)):
            m1 = cp.respawn_compacted_session_in_place(sess, missing_hf, win_idx="2", verify=lambda t: (True, ""))
            m2 = cp.respawn_compacted_session_in_place(sess, empty_hf, win_idx="2", verify=lambda t: (True, ""))
        self.assertIn("handoff no encontrado", m1)
        self.assertIn("handoff no encontrado", m2)
        self.assertEqual(tmux_calls, [])

    # ------------------------------------------------------------------
    # AGY-10 — Manual vault recovery opens a new tab without touching active sessions
    # ------------------------------------------------------------------
    def test_agy10_vault_recovery_never_replaces_other_sessions(self) -> None:
        cid = "aaaaaaaa-0000-0000-0000-000000000010"
        hfile = self.compacted / f"{cid[:8]}_handoff.md"
        hfile.write_text("# Vault handoff\n- **Tema:** Recuperación manual\n", encoding="utf-8")
        sess = sessions.AgySession(cid, "Old Session", "", 5, "", str(self.root), "", False)

        calls: list[tuple] = []

        def fake_tmux(*args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(tmuxctl, "tmux_cmd", side_effect=fake_tmux):
            msg = cp.open_compacted_session_in_tab(sess, hfile, switch_to=True)

        self.assertIn("compactada", msg.lower())
        self.assertTrue(any(c[0] == "new-window" for c in calls))
        # MUST NOT respawn or kill any existing window!
        self.assertFalse(any(c[0] in ("respawn-pane", "kill-window", "kill-pane") for c in calls))

    # ------------------------------------------------------------------
    # AGY-12 — Context token count parity between trigger and vault handoff
    # ------------------------------------------------------------------
    def test_agy12_token_count_parity_between_trigger_and_vault(self) -> None:
        cid = "cccccccc-0000-0000-0000-000000000012"
        # Replicate OBS-03: 512KB transcript (~128k bytes/4) with PLANNER_RESPONSE usage = 262,807 tokens!
        filler = "x" * 2000
        events = [{"type": "USER_INPUT", "status": "DONE", "content": filler} for _ in range(240)]
        events.append(
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "input_tokens": 2992,
                "cache_read_tokens": 259505,
                "output_tokens": 310,
                "model": "gemini-4-neon-medium",
            }
        )
        tpath = self._write_transcript(cid, events)
        trigger_metrics = cp.measure_session_context(cid, transcript_path=tpath)
        self.assertEqual(trigger_metrics["source"], "transcript_usage")
        self.assertEqual(trigger_metrics["used_tokens"], 262807)

        sess = sessions.AgySession(cid, "Token Parity", "", len(events), "", str(self.root), "", False)
        ok, msg, hfile = cp.compact_conversation_with_nvapi(sess, opener=_mock_nvapi_opener())
        self.assertTrue(ok, msg)
        self.assertIn("~262,807", msg)
        self.assertIn("~262,807 tokens", hfile.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Explicit local handoff protocol (anti-prompt-injection false positives)
    # ------------------------------------------------------------------
    def test_handoff_boot_prompt_is_explicit_and_avoids_injection_triggers(self) -> None:
        hfile = self.root / "compacted" / "deadbeef_handoff.md"
        prompt = cp.build_handoff_boot_prompt(
            "Decimalbolge RSA 2048",
            "deadbeef-0000-0000-0000-000000000000",
            hfile,
            resume_prompt="revisa montgomery y karatsuba",
            queued_clause="Mensajes de Danny que llegaron mientras se compactaba: hola",
        )
        self.assertTrue(prompt.startswith("[agy-dash:handoff]"))
        self.assertIn(str(hfile), prompt)
        self.assertIn("Petición actual del usuario:\nrevisa montgomery y karatsuba", prompt)
        self.assertIn("Mensajes de Danny que llegaron mientras se compactaba: hola", prompt)
        for red_flag in ("Ejecuta ÚNICAMENTE", "continúa inmediatamente", "agy_handoff_context"):
            self.assertNotIn(red_flag, prompt)

        prompt_no_resume = cp.build_handoff_boot_prompt("Solo contexto", "deadbeef-0000", hfile)
        self.assertTrue(prompt_no_resume.startswith("[agy-dash:handoff]"))
        self.assertNotIn("Petición actual del usuario:", prompt_no_resume)
        self.assertIn("listo para continuar", prompt_no_resume)

    def test_system_prompt_and_vault_header_are_descriptive_and_parseable(self) -> None:
        self.assertIn("PENDIENTES AL MOMENTO DE COMPACTAR (SOLO CONTEXTO)", cp.SYSTEM_PROMPT)
        self.assertIn("NO escribas órdenes imperativas", cp.SYSTEM_PROMPT)
        self.assertNotIn("SIGUIENTE PASO ACCIONABLE INMEDIATO", cp.SYSTEM_PROMPT)

        cid = "dddddddd-0000-0000-0000-000000000013"
        self._write_transcript(cid, [{"type": "USER_INPUT", "status": "DONE", "content": "hola"}])
        sess = sessions.AgySession(cid, "Header Check", "", 1, "", str(self.root), "", False)
        ok, msg, hfile = cp.compact_conversation_with_nvapi(sess, opener=_mock_nvapi_opener())
        self.assertTrue(ok, msg)
        text = hfile.read_text(encoding="utf-8")
        self.assertIn("- **Tipo:** Resumen descriptivo de continuidad generado localmente por agy-dash", text)
        meta = cp.parse_handoff_metadata(hfile)
        self.assertEqual(meta["conv_id"], cid)
        self.assertEqual(meta["title"], "Header Check")
        self.assertEqual(meta["model"], "nvidia/nemotron-3-ultra-550b-a55b")
        self.assertEqual(meta["workspace"], str(self.root))

    def test_ensure_handoff_rule_prepends_relocates_and_is_idempotent(self) -> None:
        gmd = self.root / "GEMINI.md"
        # Simulate a >25 KB GEMINI.md with the old handoff block stuck at the bottom (truncated by AGY's ~24 KB cap)
        big_body = "<!-- isymem:setup begin -->\n" + ("x" * 25000) + "\n<!-- isymem:setup end -->\n"
        gmd.write_text(f"{big_body}\n{cp.HANDOFF_RULE_BLOCK}", encoding="utf-8")
        os.chmod(gmd, 0o600)

        self.assertTrue(cp.ensure_handoff_rule(gmd))
        content = gmd.read_text(encoding="utf-8")
        # Must sit at byte 0 so AGY's ~24 KB truncation can never clip it
        self.assertTrue(content.startswith(cp.HANDOFF_RULE_BEGIN))
        self.assertIn("[agy-dash:handoff]", content)
        self.assertIn(cp.HANDOFF_RULE_END, content)
        self.assertLess(content.index(cp.HANDOFF_RULE_END), content.index("<!-- isymem:setup begin -->"))
        self.assertEqual(content.count(cp.HANDOFF_RULE_BEGIN), 1)
        self.assertEqual(os.stat(gmd).st_mode & 0o777, 0o600)
        # Second call is a strict no-op
        self.assertFalse(cp.ensure_handoff_rule(gmd))

    def test_ensure_handoff_rule_preserves_symlinks_and_syncs_all_accounts(self) -> None:
        root_gmd = self.home / ".gemini" / "GEMINI.md"
        root_gmd.parent.mkdir(parents=True, exist_ok=True)
        root_gmd.write_text("# Root rules\n", encoding="utf-8")

        slot_a = self.accounts / "danny" / "home" / ".gemini" / "GEMINI.md"
        slot_a.parent.mkdir(parents=True, exist_ok=True)
        slot_a.write_text("# Danny rules\n\n" + cp.HANDOFF_RULE_BLOCK, encoding="utf-8")

        slot_link = self.accounts / "maydoni" / "home" / ".gemini" / "GEMINI.md"
        slot_link.parent.mkdir(parents=True, exist_ok=True)
        slot_link.symlink_to(root_gmd)

        updated = cp.ensure_handoff_rule_all_accounts(base_home=self.home, accounts_dir=self.accounts)
        self.assertEqual(len(updated), 2)
        self.assertTrue(slot_link.is_symlink())
        self.assertEqual(slot_link.resolve(), root_gmd.resolve())
        self.assertTrue(root_gmd.read_text(encoding="utf-8").startswith(cp.HANDOFF_RULE_BEGIN))
        self.assertTrue(slot_a.read_text(encoding="utf-8").startswith(cp.HANDOFF_RULE_BEGIN))
        # Idempotent on second sweep
        self.assertEqual(cp.ensure_handoff_rule_all_accounts(base_home=self.home, accounts_dir=self.accounts), [])

    # ------------------------------------------------------------------
    # Blocking background children with idle turn -> fallback to new tab
    # ------------------------------------------------------------------
    def test_blocking_children_idle_turn_falls_back_to_new_tab_preserving_original(self) -> None:
        cid = "6b8b4e4f-a166-464e-9b75-0a2016832b33"
        self._write_transcript(
            cid,
            [
                {"type": "USER_INPUT", "status": "DONE", "content": "Esperando 16 mutantes"},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Corriendo negative_controls_phase6.py"},
            ],
        )
        proc = procs.ProcMemInfo(
            pid=2657060,
            start_ticks=13232288,
            tty="/dev/pts/5",
            active_children=["python3(2701547)"],
        )
        sess = sessions.AgySession(
            cid, "Decimalbolge Phase VI", "", 1, "", str(self.root), "CASCADE_RUN_STATUS_IDLE", False,
            proc=proc,
        )
        ac.enqueue(cid, "también revisa DEC-77 al terminar", 100.0)

        tmux_calls: list[tuple] = []

        def fake_tmux(*args, **kwargs):
            tmux_calls.append(args)
            if args and args[0] == "list-windows":
                return subprocess.CompletedProcess(
                    args, 0, f"@48|%48|1|Decimalbolge|{cid}|0|/dev/pts/5\n", ""
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        orig_compact = cp.compact_conversation_with_nvapi

        def wrapped_compact(s, **kw):
            kw["opener"] = _mock_nvapi_opener()
            return orig_compact(s, **kw)

        args = argparse.Namespace(
            target=cid,
            cwd=str(self.root),
            win="",
            win_id="@48",
            pane_id="%48",
            op_id="",
            resume_prompt="COTNINUA",
            model="",
            wait=60.0,
            child_grace=0.0,
            bg=False,
            bg_worker=False,
            hook_cut=True,
            in_place=True,
            no_respawn=False,
            respawn_only=False,
        )

        fake_shells = [procs.ShellProc(2701547, 4600.0, "python3 tests/negative_controls_phase6.py")]
        with mock.patch.object(cli._sessions, "load_sessions", return_value=(100, {}, [sess])), \
             mock.patch.object(cli._sessions, "refresh_session", return_value=sess), \
             mock.patch.object(cli._sessions, "is_transcript_turn_active", return_value=False), \
             mock.patch.object(cli._procs, "has_blocking_children", return_value=True), \
             mock.patch.object(cli._procs, "shells_of", return_value=fake_shells), \
             mock.patch.object(cli._tmuxctl, "tmux_cmd", side_effect=fake_tmux), \
             mock.patch.object(cli._compact, "interrupt_cut_turn", return_value=True), \
             mock.patch.object(cli._compact, "compact_conversation_with_nvapi", side_effect=wrapped_compact), \
             mock.patch("time.sleep", return_value=None):
            rc = cli.cmd_self_compact(args)

        self.assertEqual(rc, 0)
        # MUST NOT respawn or kill the original pane with running background children
        self.assertFalse(any(c[0] in ("respawn-pane", "kill-window", "kill-pane") for c in tmux_calls))
        new_wins = [c for c in tmux_calls if c[0] == "new-window"]
        self.assertEqual(len(new_wins), 1)
        launched_cmd = new_wins[0][-1]
        self.assertIn("COTNINUA", launched_cmd)
        self.assertIn("negative_controls_phase6.py", launched_cmd)
        self.assertIn("DEC-77", launched_cmd)
        # Queued messages must be acknowledged after verified new-window launch
        self.assertEqual(ac.peek_queue(cid), [])
        op = cs.load_op(cid)
        self.assertIsNotNone(op)
        self.assertEqual(op["state"], "READY")
        self.assertEqual(op["reason"], "compaction_complete_new_tab")

    def test_active_turn_with_blocking_children_waits_instead_of_duplicating_tab(self) -> None:
        cid = "7c9c5f5a-a166-464e-9b75-0a2016832b44"
        self._write_transcript(
            cid,
            [
                {"type": "USER_INPUT", "status": "DONE", "content": "corre tests"},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "ejecutando"},
            ],
        )
        proc = procs.ProcMemInfo(pid=3001, start_ticks=999, tty="/dev/pts/8", active_children=["python3(3002)"])
        sess_busy = sessions.AgySession(
            cid, "Active Turn", "", 2, "", str(self.root), "CASCADE_RUN_STATUS_RUNNING", False,
            proc=proc,
        )
        args = argparse.Namespace(
            target=cid,
            cwd=str(self.root),
            win="",
            win_id="@50",
            pane_id="%50",
            op_id="",
            resume_prompt="sigue",
            model="",
            wait=0.05,
            child_grace=0.0,
            bg=False,
            bg_worker=False,
            hook_cut=False,
            in_place=True,
            no_respawn=False,
            respawn_only=False,
        )
        tmux_calls: list[tuple] = []

        def fake_tmux(*a, **kw):
            tmux_calls.append(a)
            return subprocess.CompletedProcess(a, 0, "", "")

        orig_compact = cp.compact_conversation_with_nvapi

        def wrapped_compact(s, **kw):
            kw["opener"] = _mock_nvapi_opener()
            return orig_compact(s, **kw)

        with mock.patch.object(cli._sessions, "load_sessions", return_value=(100, {}, [sess_busy])), \
             mock.patch.object(cli._sessions, "refresh_session", return_value=sess_busy), \
             mock.patch.object(cli._sessions, "is_transcript_turn_active", return_value=False), \
             mock.patch.object(cli._procs, "has_blocking_children", return_value=True), \
             mock.patch.object(cli._tmuxctl, "tmux_cmd", side_effect=fake_tmux), \
             mock.patch.object(cli._compact, "compact_conversation_with_nvapi", side_effect=wrapped_compact):
            rc = cli.cmd_self_compact(args)

        # Because the LLM turn itself is RUNNING, it must NOT open a duplicate tab; it defers cleanly
        self.assertEqual(rc, 2)
        self.assertFalse(any(c[0] in ("new-window", "respawn-pane") for c in tmux_calls))
        op = cs.load_op(cid)
        self.assertIsNotNone(op)
        self.assertEqual(op["state"], "FAILED")
        self.assertEqual(op["reason"], "busy_timeout")

    def test_open_compacted_session_in_tab_failure_preserves_queued_messages(self) -> None:
        cid = "bbbbbbbb-0000-0000-0000-000000000099"
        hfile = self.compacted / f"{cid[:8]}_handoff.md"
        hfile.write_text("# Vault handoff\n- **Tema:** Fallo tmux\n", encoding="utf-8")
        sess = sessions.AgySession(cid, "Fail Tab", "", 5, "", str(self.root), "", False)
        ac.enqueue(cid, "no perder este mensaje", 200.0)

        def fail_tmux(*args, **kwargs):
            return subprocess.CompletedProcess(args, 1, "", "can't find session: agy")

        with mock.patch.object(tmuxctl, "tmux_cmd", side_effect=fail_tmux):
            msg = cp.open_compacted_session_in_tab(sess, hfile, switch_to=True, resume_prompt="seguir")

        self.assertTrue(msg.startswith("⚠"))
        queued = ac.peek_queue(cid)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["text"], "no perder este mensaje")


if __name__ == "__main__":
    unittest.main()
