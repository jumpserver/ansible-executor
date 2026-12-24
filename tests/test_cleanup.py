import errno
import importlib.util
import io
from pathlib import Path
import signal
import unittest
from unittest.mock import call, patch


spec = importlib.util.spec_from_file_location('executor_cleanup', Path(__file__).parents[1] / 'cleanup.py')
cleanup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleanup)


class CleanupTests(unittest.TestCase):
    def test_transient_error_rescans_processes_and_preserves_deadline(self):
        first, second = Path('/proc/123'), Path('/proc/456')
        with patch.object(cleanup.os, 'geteuid', return_value=0), \
                patch.object(cleanup, 'probe_pidfd', return_value=None), \
                patch.object(Path, 'iterdir', side_effect=[[first], [second], []]), \
                patch.object(Path, 'read_text', return_value='Uid: 100001 100001 100001 100001\nState: S'), \
                patch.object(cleanup, 'kill_as_uid', side_effect=[OSError(errno.EAGAIN, 'busy'), None]) as kill, \
                patch.object(cleanup, 'clean_home') as home, patch.object(cleanup, 'clean_shared') as shared, \
                patch.object(cleanup.time, 'monotonic', side_effect=[0, 1, 2, 3, 4]), \
                patch.object(cleanup.time, 'sleep'), patch.object(cleanup.sys, 'stderr', io.StringIO()) as log:
            cleanup.clean(100001, 'open')
            self.assertEqual(kill.call_args_list, [call(100001, [123], 5), call(100001, [456], 5)])
            home.assert_called_once()
            shared.assert_called_once()
            self.assertEqual(log.getvalue().splitlines(), [
                'jms-executor-clean uid=100001 open/processes 1/3 retry EAGAIN',
                'jms-executor-clean uid=100001 open 2/3 recovered',
            ])

    def test_sender_error_is_reported_once(self):
        for code, detail, expected in (
                (errno.EAGAIN, b'EAGAIN', 'EAGAIN'),
                (1, b'kill pid=123 EPERM', 'kill pid=123 EPERM'),
                (1, b'', 'sender exit=1')):
            with self.subTest(code=code), patch.object(cleanup.os, 'waitpid', return_value=(42, code << 8)):
                with self.assertRaises((OSError, RuntimeError)) as raised:
                    cleanup.wait_sender(42, 5, io.BytesIO(detail))
                self.assertEqual(cleanup.error_detail(raised.exception), expected)
                self.assertEqual(isinstance(raised.exception, OSError), code == errno.EAGAIN)

    def test_process_and_file_cleanup_share_two_retries(self):
        with patch.object(cleanup.os, 'geteuid', return_value=0), \
                patch.object(cleanup, 'clean_processes', side_effect=[OSError(errno.EINTR, 'interrupted'), None]) as scan, \
                patch.object(cleanup, 'clean_home', side_effect=OSError(errno.EBUSY, 'busy', '/tmp/secret')) as files, \
                patch.object(cleanup, 'clean_shared') as shared, \
                patch.object(cleanup.time, 'sleep') as sleep, patch.object(cleanup.sys, 'stderr', io.StringIO()) as log:
            with self.assertRaises(OSError) as raised:
                cleanup.clean(100001, 'close')
            self.assertEqual(raised.exception.errno, errno.EBUSY)
            self.assertEqual(sleep.call_args_list, [call(0.1), call(0.2)])
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(files.call_count, 2)
            self.assertEqual(files.call_args_list[0], files.call_args_list[1])
            shared.assert_not_called()
            self.assertIn('close/home 3/3 abort EBUSY', log.getvalue())
            self.assertNotIn('secret', log.getvalue())

    def test_no_retry_on_permission_error_or_exhausted_deadline(self):
        for code in (errno.EPERM, errno.EACCES, errno.EAGAIN):
            with self.subTest(code=code), patch.object(cleanup.os, 'geteuid', return_value=0), \
                    patch.object(cleanup, 'probe_pidfd', side_effect=OSError(code, 'failure')) as probe, \
                    patch.object(cleanup.time, 'monotonic', side_effect=[0, 4.99] if code == errno.EAGAIN else [0]), \
                    patch.object(cleanup.time, 'sleep') as sleep, patch.object(cleanup, 'clean_home') as files, \
                    patch.object(cleanup.sys, 'stderr', io.StringIO()) as log:
                with self.assertRaises(OSError):
                    cleanup.clean(100001)
                probe.assert_called_once()
                files.assert_not_called()
                sleep.assert_not_called()
                self.assertIn(f'1/3 abort {errno.errorcode[code]}', log.getvalue())

    def test_only_two_enosys_errors_select_uid_cleanup(self):
        missing = OSError(errno.ENOSYS, 'unsupported')
        with patch.object(cleanup.os, 'pidfd_open', create=True, return_value=42) as native, \
                patch.object(cleanup.os, 'open', return_value=43) as proc, \
                patch.object(cleanup.os, 'close') as close, \
                patch.object(cleanup.signal, 'pidfd_send_signal', create=True) as send:
            self.assertIs(cleanup.probe_pidfd(), native)
            proc.assert_not_called()
            native.side_effect = missing
            self.assertIs(cleanup.probe_pidfd(), cleanup.open_proc_dir)
            proc.assert_called_once_with(f'/proc/{cleanup.os.getpid()}', cleanup.os.O_RDONLY
                                         | cleanup.os.O_DIRECTORY | cleanup.os.O_CLOEXEC | cleanup.os.O_NOFOLLOW)
            send.side_effect = missing
            self.assertIsNone(cleanup.probe_pidfd())
            self.assertEqual(send.call_args_list, [call(42, 0), call(43, 0), call(43, 0)])
            self.assertEqual(close.call_args_list, [call(42), call(43), call(43)])
            for error in (errno.EPERM, errno.EACCES):
                send.side_effect = PermissionError(error, 'denied')
                with self.assertRaises(PermissionError):
                    cleanup.probe_pidfd()

    def test_permission_and_resource_errors_do_not_enable_the_fallback(self):
        for error in (errno.EPERM, errno.EMFILE):
            with self.subTest(error=error), \
                    patch.object(cleanup.os, 'pidfd_open', create=True, side_effect=OSError(error, 'failure')), \
                    patch.object(cleanup.os, 'open') as proc:
                with self.assertRaises(OSError) as raised:
                    cleanup.probe_pidfd()
                self.assertEqual(raised.exception.errno, error)
                proc.assert_not_called()

    def run_cleanup(self, *, survives=False, failure=None):
        target, other, zombie = (Path('/proc') / str(pid) for pid in (123, 456, 789))
        statuses = {
            target / 'status': 'Uid:\t100001\t100001\t100001\t100001\nState:\tS\n',
            other / 'status': 'Uid:\t100002\t100002\t100002\t100002\nState:\tS\n',
            zombie / 'status': 'Uid:\t100001\t100001\t100001\t100001\nState:\tZ\nThreads:\t1\n',
        }
        with patch.object(cleanup.os, 'geteuid', return_value=0), \
                patch.object(cleanup.os, 'pidfd_open', create=True, return_value=42), \
                patch.object(cleanup.os, 'close') as close, \
                patch.object(Path, 'iterdir', side_effect=[[target, other, zombie], []]), \
                patch.object(Path, 'read_text', autospec=True, side_effect=lambda path: statuses[path]), \
                patch.object(Path, 'exists', return_value=True), \
                patch.object(Path, 'is_symlink', return_value=False), \
                patch.object(cleanup.shutil, 'rmtree') as remove_home, \
                patch.object(cleanup.signal, 'pidfd_send_signal', create=True, side_effect=failure) as send, \
                patch.object(cleanup, 'clean_shared') as shared, \
                patch.object(cleanup.time, 'sleep'), \
                patch.object(cleanup.time, 'monotonic', side_effect=[0, 6] if survives else [0, 1, 2, 3]):
            if survives or failure:
                with self.assertRaises(OSError if failure else RuntimeError):
                    cleanup.clean(100001)
                remove_home.assert_not_called()
                shared.assert_not_called()
            else:
                cleanup.clean(100001)
                remove_home.assert_called_once_with(Path('/home/jms-executor/jms_1'))
                shared.assert_called_once()
            if failure:
                send.assert_called_once_with(42, 0)
                close.assert_called_once_with(42)
            else:
                self.assertEqual(send.call_args_list, [call(42, 0), call(42, signal.SIGKILL)])
                self.assertEqual(close.call_count, 4)

    def test_cleanup_signals_only_live_processes_of_the_leased_uid(self):
        self.run_cleanup()

    def test_survivors_and_missing_signal_support_prevent_file_cleanup(self):
        self.run_cleanup(survives=True)
        self.run_cleanup(failure=OSError(errno.ENOSYS, 'pidfd_send_signal unavailable'))
        self.run_cleanup(failure=PermissionError(errno.EPERM, 'pidfd_send_signal denied'))

    def test_legacy_cleanup_rescans_and_refuses_reuse_on_failure(self):
        pid = Path('/proc/123')
        with patch.object(cleanup.os, 'geteuid', return_value=0), \
                patch.object(cleanup, 'probe_pidfd', return_value=None), \
                patch.object(Path, 'iterdir', side_effect=[[pid], [pid], []]), \
                patch.object(Path, 'read_text', return_value='Uid:\t100001\t100001\t100001\t100001\nState:\tS\n'), \
                patch.object(cleanup, 'kill_as_uid', side_effect=[None, RuntimeError('failed')]) as kill, \
                patch.object(cleanup, 'clean_shared') as shared, \
                patch.object(cleanup.shutil, 'rmtree') as remove_home, \
                patch.object(cleanup.time, 'monotonic', return_value=1), patch.object(cleanup.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'failed'):
                cleanup.clean(100001)
            self.assertEqual(kill.call_args_list, [call(100001, [123], 6)] * 2)
            shared.assert_not_called()
            remove_home.assert_not_called()

    def test_mixed_credentials_block_legacy_cleanup(self):
        with patch.object(cleanup.os, 'geteuid', return_value=0), \
                patch.object(cleanup, 'probe_pidfd', return_value=None), \
                patch.object(Path, 'iterdir', return_value=[Path('/proc/123')]), \
                patch.object(Path, 'read_text', return_value='Uid:\t0\t0\t0\t100001\nState:\tS\n'), \
                patch.object(cleanup, 'kill_as_uid') as kill:
            with self.assertRaisesRegex(RuntimeError, 'Mixed task credentials'):
                cleanup.clean(100001)
            kill.assert_not_called()

    def test_sender_must_drop_all_privileges_before_signaling(self):
        uid = 100001
        with patch.object(cleanup.os, 'setgroups'), \
                patch.object(cleanup.os, 'setresuid', create=True), \
                patch.object(cleanup.os, 'setresgid', create=True), \
                patch.object(cleanup.os, 'getresgid', create=True, return_value=(uid,) * 3), \
                patch.object(cleanup.os, 'getresuid', create=True, return_value=(uid, uid, 0)) as ids, \
                patch.object(cleanup.os, 'getgroups', return_value=[]), \
                patch.object(cleanup.ctypes, 'CDLL') as libc, \
                patch.object(Path, 'read_text', return_value='CapInh: 0\nCapEff: 20\nCapPrm: 20\nCapAmb: 0') as status, \
                patch.object(cleanup.os, 'kill') as kill:
            with self.assertRaisesRegex(RuntimeError, 'credentials'):
                cleanup.signal_as_uid(uid, [123])
            ids.return_value = (uid,) * 3
            libc.return_value.prctl.return_value = 0
            with self.assertRaisesRegex(RuntimeError, 'capabilities'):
                cleanup.signal_as_uid(uid, [123])
            status.return_value = 'CapInh: 0\nCapEff: 0\nCapPrm: 0\nCapAmb: 1'
            with self.assertRaisesRegex(RuntimeError, 'capabilities'):
                cleanup.signal_as_uid(uid, [123])
            status.return_value = 'CapInh: 0\nCapEff: 0'
            with self.assertRaisesRegex(KeyError, 'CapPrm'):
                cleanup.signal_as_uid(uid, [123])
            kill.assert_not_called()
            status.return_value = 'CapInh: 0\nCapEff: 0\nCapPrm: 0'
            cleanup.signal_as_uid(uid, [123])
            kill.assert_called_once_with(123, signal.SIGKILL)


if __name__ == '__main__':
    unittest.main()
