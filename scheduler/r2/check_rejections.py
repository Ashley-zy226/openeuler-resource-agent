"""Copy beside A's test_mock.py and resourcectl. Run from that directory."""
from contextlib import redirect_stdout
from io import StringIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_mock


class RejectionTests(unittest.TestCase):
    def check_rejection(self, target, expected):
        fixture = test_mock.Tests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.fake()
        ctl = test_mock.c
        with (patch.object(ctl, "identity", return_value=fixture.entry),
              patch.object(ctl, "load_scheduler") as load,
              patch.object(ctl, "unload_scheduler") as stop):
            success = fixture.switch("scx_lavd", rid="confirmed")
            self.assertTrue(success["ok"])
            previous = ctl.request_snapshot().read()
            self.assertEqual(previous["last_switch_result"], success)
            output = StringIO()
            args = SimpleNamespace(target=target, request_id="rejected")
            with redirect_stdout(output), self.assertRaises(SystemExit) as exit_info:
                ctl.cmd_sched_switch(args)
            self.assertEqual(exit_info.exception.code, 1)
            reply = json.loads(output.getvalue())
            self.assertEqual(reply["error_code"], expected)
            self.assertFalse(reply["ok"])
            self.assertEqual(reply["request_id"], "rejected")
            load.assert_not_called()
            stop.assert_not_called()
            self.assertEqual(ctl.request_snapshot().read(), previous)

    def test_direct_switch_keeps_snapshot(self):
        self.check_rejection("scx_rusty", "BUSY")

    def test_invalid_target_keeps_snapshot(self):
        self.check_rejection("scx_unknown", "INVALID_TARGET")


if __name__ == "__main__":
    unittest.main(verbosity=2)
