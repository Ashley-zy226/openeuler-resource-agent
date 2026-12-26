import json, tempfile, unittest, uuid, threading
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from importlib.machinery import SourceFileLoader
from importlib.util import spec_from_loader, module_from_spec

loader = SourceFileLoader("candidate", "./resourcectl")
c = module_from_spec(spec_from_loader("candidate", loader))
loader.exec_module(c)


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c.RUNTIME_PATH = Path(tmp.name)
        c.SCX = c.RUNTIME_PATH / 'kernel'
        (c.SCX/'root').mkdir(parents=True)
        (c.SCX/'state').write_text('disabled')
        (c.SCX/'enable_seq').write_text('1')

    def switch(self, target='default', rid=None):
        return c.switch(SimpleNamespace(target=target, request_id=rid or uuid.uuid4().hex))

    def fake(self):
        (c.SCX/'state').write_text('enabled')
        (c.SCX/'root/ops').write_text(c.BUILDS['scx_lavd'][1])
        self.entry = dict(pid=345678, policy='scx_lavd', start_ticks=90, exe='/tmp/fake')
        c.write_json_atomic(c.RUNTIME_PATH/'candidate.json', self.entry)

    def test_unknown_suffix(self):
        self.fake()
        (c.SCX/'root/ops').write_text(c.BUILDS['scx_lavd'][1]+'_other')
        with patch.object(c,'identity',return_value=self.entry):
            self.assertIsNone(c.sample_active_policy())
            self.assertFalse(self.switch()['ok'])

    def test_reused_pid_or_wrong_exe(self):
        self.fake()
        with patch.object(c,'unload_scheduler') as stop:
            for field, value in [('start_ticks',91),('exe','/other'),('seq','2')]:
                with patch.object(c,'identity',return_value={**self.entry,field:value}):
                    self.assertFalse(self.switch()['ok'])
            stop.assert_not_called()

    def test_external(self):
        self.fake()
        (c.RUNTIME_PATH/'candidate.json').unlink()
        self.assertIsNone(c.sample_active_policy())
        self.assertFalse(self.switch()['ok'])

    def test_load_failure(self):
        with patch.object(c,'load_scheduler',side_effect=OSError('mock load error')):
            r=self.switch('scx_lavd')
            self.assertEqual((r['error_code'],r['recovery']),('LOAD_FAILED','restored_default'))
            self.assertEqual(c.request_snapshot().read()['last_switch_result'],r)

    def test_unconfirmed_recovery(self):
        def fail(target):
            (c.SCX/'state').write_text('enabled')
            raise OSError('mock conflict')
        with patch.object(c,'load_scheduler',side_effect=fail):
            self.assertEqual(self.switch('scx_rusty')['recovery'],'recovery_failed')

    def test_same_target(self):
        self.fake()
        with patch.object(c,'identity',return_value=self.entry), patch.object(c,'load_scheduler') as load:
            self.assertTrue(self.switch('scx_lavd')['ok'])
            self.assertFalse(self.switch('scx_rusty')['ok'])
            load.assert_not_called()

    def test_duplicate_id(self):
        self.assertTrue(self.switch(rid='one')['ok'])
        self.switch(rid='two')
        self.assertEqual(self.switch(rid='one')['error_code'],'BUSY')

    def test_busy(self):
        ready,done=threading.Event(),threading.Event()
        def hold():
            ready.set()
            done.wait(4)
            return dict(schema_version='1.1',request_id='held',ok=True)
        thread=threading.Thread(target=c.request_snapshot().execute,args=('held',hold))
        thread.start()
        try:
            self.assertTrue(ready.wait(2))
            self.assertEqual(self.switch()['error_code'],'BUSY')
            self.assertEqual(c.request_snapshot().read()['in_flight_request_id'],'held')
        finally:
            done.set()
            thread.join()

    def test_invalid_target(self):
        self.assertEqual(self.switch('scx_unknown')['error_code'],'INVALID_TARGET')


if __name__=='__main__':
    unittest.main(verbosity=2)
