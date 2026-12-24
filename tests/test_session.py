import importlib.util
from pathlib import Path
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('executor_session', Path(__file__).parents[1] / 'session.py')
session = importlib.util.module_from_spec(spec)
spec.loader.exec_module(session)


class SessionTests(unittest.TestCase):
    def test_only_ambient_capabilities_may_be_absent(self):
        uid = 100001
        account = SimpleNamespace(pw_dir='/home/jms-executor/jms_1')
        home = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=uid, st_gid=uid)
        with patch.object(session, 'os') as os, \
                patch.object(session.pwd, 'getpwuid', return_value=account), \
                patch.object(Path, 'lstat', return_value=home), \
                patch.object(Path, 'read_text') as status, \
                patch.object(session.ctypes, 'CDLL') as libc, \
                patch.object(session.tempfile, 'mkdtemp', return_value='/tmp/example'):
            os.getuid.return_value = os.getgid.return_value = uid
            os.geteuid.return_value = os.getegid.return_value = uid
            os.getgroups.return_value = []
            libc.return_value.prctl.return_value = 0
            status.return_value = 'CapEff: 0\nCapPrm: 0'
            session.prepare_session()
            libc.return_value.prctl.assert_called_once_with(38, 1, 0, 0, 0)
            status.return_value = 'CapEff: 0\nCapPrm: 0\nCapAmb: 1'
            with self.assertRaisesRegex(RuntimeError, 'capabilities'):
                session.prepare_session()
            status.return_value = 'CapEff: 0'
            with self.assertRaisesRegex(KeyError, 'CapPrm'):
                session.prepare_session()


if __name__ == '__main__':
    unittest.main()
