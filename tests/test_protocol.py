import base64
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import uuid
import zipfile

from jms_ansible_executor.protocol import ProtocolError, receive, safe_archive


def zipped(entries):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        for name, value in entries:
            archive.writestr(name, value)
    return data.getvalue()


def message(value):
    return (json.dumps(value) + '\n').encode()


class ProtocolTest(unittest.TestCase):
    def test_rejects_path_traversal_absolute_duplicates_and_symlinks(self):
        symlink = zipfile.ZipInfo('link')
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entries in ([('../escaped', 'secret')], [('/tmp/escaped', 'secret')],
                        [('safe', 'a'), ('safe', 'b')], [(symlink, '../escaped')],
                        [('a\\b', 'a')], [('.', 'a')]):
            for task_input in (False, True):
                with self.subTest(entries=entries, task_input=task_input), tempfile.TemporaryDirectory() as root:
                    raw = zipped(entries)
                    with self.assertRaises(ProtocolError):
                        safe_archive(io.BytesIO(base64.b64encode(raw)), len(raw), root, task_input=task_input)
                    self.assertEqual(list(Path(root).iterdir()), [])

    def test_task_input_limits_do_not_raise_artifact_limits(self):
        raw = zipped([('image.tar', b'x' * 1024)])
        with tempfile.TemporaryDirectory() as root, patch.multiple(
            'jms_ansible_executor.protocol', MAX_ARCHIVE=128, MAX_EXPANDED=512,
            MAX_TASK_INPUT=2048,
        ):
            safe_archive(io.BytesIO(base64.b64encode(raw)), len(raw), root, task_input=True)
            self.assertEqual((Path(root) / 'image.tar').stat().st_size, 1024)
            with self.assertRaises(ProtocolError):
                safe_archive(io.BytesIO(base64.b64encode(raw)), len(raw), root)
            for length in (2049, 0, -1, True):
                with self.subTest(length=length), self.assertRaises(ProtocolError):
                    safe_archive(io.BytesIO(), length, root, task_input=True)

    def test_task_expansion_is_bounded_and_executable_bit_is_preserved(self):
        executable = zipfile.ZipInfo('wrapper')
        executable.external_attr = (stat.S_IFREG | 0o4755) << 16
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('large', b'x' * 4096)
        raw = data.getvalue()
        with tempfile.TemporaryDirectory() as root, patch(
            'jms_ansible_executor.protocol.MAX_TASK_INPUT', 2048,
        ):
            with self.assertRaises(ProtocolError):
                safe_archive(io.BytesIO(base64.b64encode(raw)), len(raw), root, task_input=True)
            self.assertEqual(list(Path(root).iterdir()), [])
        for task_input, mode in ((False, 0o600), (True, 0o700)):
            with self.subTest(task_input=task_input), tempfile.TemporaryDirectory() as root:
                raw = zipped([(executable, '#!/bin/sh\n')])
                safe_archive(io.BytesIO(base64.b64encode(raw)), len(raw), root, task_input=task_input)
                self.assertEqual(stat.S_IMODE((Path(root) / 'wrapper').stat().st_mode), mode)

    def test_rejects_existing_symlink_parent_and_truncated_archive(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            (Path(root) / 'dir').symlink_to(outside, target_is_directory=True)
            raw = zipped([('dir/file', 'secret')])
            with self.assertRaises(ProtocolError):
                safe_archive(io.BytesIO(base64.b64encode(raw)), len(raw), root)
            self.assertFalse((Path(outside) / 'file').exists())
            with self.assertRaises(ProtocolError):
                safe_archive(io.BytesIO(b'AA'), len(raw), root)

    def test_rejects_unsafe_event_names_counters_and_uuids(self):
        valid = {'event': 'runner_on_ok', 'counter': 1, 'uuid': str(uuid.uuid4())}
        for patch in ({'counter': '../../../escaped'}, {'counter': True},
                      {'uuid': '../escaped'}, {'event': '../escaped'},
                      {'uuid': valid['uuid'] + '_'}, {'uuid': valid['uuid'] + '_x'},
                      {'uuid': valid['uuid'] + '_2/../../escaped'}, {'uuid': valid['uuid'] + '_2\n'},
                      {'uuid': valid['uuid'] + '_' + '1' * 11}, {'uuid': '_2'},
                      {'event': 'write_pid'}, {'event_data': []}):
            with self.subTest(patch=patch), tempfile.TemporaryDirectory() as root:
                with self.assertRaises(ProtocolError):
                    receive(io.BytesIO(message(valid | patch)), root, quiet=True)

    def test_accepts_runner_suffix_for_repeated_plays_and_tasks(self):
        identifier = str(uuid.uuid4())
        raw = zipped([('rc', '0')])
        stream = message({'status': 'successful'})
        for counter, value in enumerate((identifier, identifier + '_2', identifier + '_13'), 1):
            stream += message({'event': 'playbook_on_task_start', 'counter': counter, 'uuid': value})
        stream += message({'zipfile': len(raw)}) + base64.b64encode(raw) + message({'eof': True})
        events = []
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(receive(io.BytesIO(stream), root, events.append, quiet=True), ('successful', 0))
            self.assertEqual([event['uuid'] for event in events],
                             [identifier, identifier + '_2', identifier + '_13'])
            self.assertTrue((Path(root) / 'artifacts' / 'job_events' / f'2-{identifier}_2.json').is_file())

    def test_streams_callbacks_without_remote_pid_or_environment_and_checks_rc(self):
        event = {'event': 'runner_on_ok', 'counter': 1, 'uuid': str(uuid.uuid4()), 'pid': 123}
        raw = zipped([('rc', '2'), ('status', 'failed')])
        stream = (message({'status': 'failed', 'env': {'SECRET': 'hidden'}, 'pid': 321})
                  + message(event) + message({'zipfile': len(raw)})
                  + base64.b64encode(raw) + message({'eof': True}))
        events, statuses = [], []
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(receive(io.BytesIO(stream), root, events.append, statuses.append, True),
                             ('failed', 2))
            self.assertNotIn('pid', events[0])
            self.assertNotIn('env', statuses[0])
            self.assertNotIn('pid', statuses[0])
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ProtocolError):
                receive(io.BytesIO(stream.replace(b'"failed"', b'"successful"')), root, quiet=True)

    def test_missing_terminal_status_or_rc_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ProtocolError):
                receive(io.BytesIO(message({'eof': True})), root)


if __name__ == '__main__':
    unittest.main()
