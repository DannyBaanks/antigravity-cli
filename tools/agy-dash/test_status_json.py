#!/usr/bin/env python3
"""`agy-dash status --json` rows: the contract ISyMCP dash.sessions reads."""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agy_dash import cli, procs, sessions  # noqa: E402


def _sess(**kw) -> sessions.AgySession:
    base = dict(conversation_id="c0ffee00-1111-2222-3333-444455556666", title="T", preview="",
                step_count=7, last_modified="", workspace="/w", db_status="CASCADE_RUN_STATUS_IDLE",
                not_fully_idle=False, last_modified_ts=1700000000.5)
    base.update(kw)
    return sessions.AgySession(**base)


class StatusJsonTests(unittest.TestCase):
    def test_live_row_carries_tty_and_pid(self) -> None:
        s = _sess(proc=procs.ProcMemInfo(pid=4242, tty="pts/9", pss_kb=2048), dash_win_idx="2")
        row = cli.session_json_row(s)
        self.assertEqual(row["session_id"], s.conversation_id)
        self.assertEqual(row["state"], "IDLE")
        self.assertEqual((row["pid"], row["tty"], row["location"]), (4242, "pts/9", "tab:2"))
        self.assertEqual(row["ram_mb"], 2.0)
        self.assertEqual(row["cwd"], "/w")

    def test_saved_row_has_no_tty(self) -> None:
        row = cli.session_json_row(_sess())
        self.assertEqual(row["state"], "SAVED")
        self.assertIsNone(row["pid"])
        self.assertIsNone(row["tty"])

    def test_unknown_tty_is_null(self) -> None:
        row = cli.session_json_row(_sess(proc=procs.ProcMemInfo(pid=1, tty="?")))
        self.assertIsNone(row["tty"])

    def test_cmd_status_json_respects_limit(self) -> None:
        many = [_sess(conversation_id=f"id-{i}") for i in range(5)]
        with mock.patch.object(sessions, "load_sessions", return_value=(1, {}, many)):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.cmd_status(cli.argparse.Namespace(json=True, limit=2))
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual([r["session_id"] for r in data["sessions"]], ["id-0", "id-1"])


if __name__ == "__main__":
    unittest.main()
