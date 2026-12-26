"""Check intermediate writes and the ownership recheck independently."""
import unittest
from unittest.mock import patch
import request_snapshot
import test_mock


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_mock.Tests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ctl = test_mock.c

    def test_no_transient_writes(self):
        self.fixture.fake()
        ctl = self.ctl
        with patch.object(ctl, 'identity', return_value=self.fixture.entry):
            self.assertTrue(self.fixture.switch('scx_lavd')['ok'])
            markers = ctl.RUNTIME_PATH / 'candidate-ids'
            old = set(markers.iterdir())
            with patch.object(request_snapshot, 'write_json_atomic',
                              wraps=request_snapshot.write_json_atomic) as write:
                for target in ('bogus', 'scx_rusty'):
                    self.assertFalse(self.fixture.switch(target)['ok'])
                write.assert_not_called()
                self.assertEqual(set(markers.iterdir()), old)

    def test_change_after_admission(self):
        ctl = self.ctl
        with patch.object(ctl, 'current_status', side_effect=[
                ('enabled', 'scx_lavd', 12), ('enabled', 'scx_lavd', 13)]), \
                patch.object(ctl, 'unload_scheduler') as stop:
            reply = self.fixture.switch('default')
            stop.assert_not_called()
            self.assertEqual(reply['error_code'], 'VERIFY_FAILED')
            self.assertEqual(ctl.request_snapshot().read(),
                             dict(in_flight_request_id=None, last_switch_result=reply))


if __name__ == '__main__':
    unittest.main(verbosity=2)
