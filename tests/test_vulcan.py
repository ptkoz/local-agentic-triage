import fcntl
import os
import stat
import sys
import tempfile
import time
import unittest
import warnings
import gc
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from helpers import make_config
from local_agentic_triage.mail.pipeline import poll
from local_agentic_triage.mail.vulcan import delegate_to_vulcan_handler

DATE = b'Date: Sat, 31 Oct 2026 01:27:00 +0100\r\n\r\nprivate body\xff\rtrailer'
LOG = 'agentic-vulcan.log'
LIMIT = 10 * 1024 * 1024
STARTED = 'INFO:local_agentic_triage:agentic_vulcan_started uid=9 result=started'
FAILED = 'ERROR:local_agentic_triage:agentic_vulcan_failed uid=9 result=failed'


def raw_from(sender):
    return b'From: ' + sender + b'\r\n' + DATE


def private_logs(root):
    logs = Path(root) / 'Library/Logs/local-agentic-triage'
    logs.mkdir(parents=True, mode=0o700)
    logs.chmod(0o700)
    return logs


def private_file(path, content=b'', size=None):
    path.write_bytes(content)
    if size is not None:
        os.truncate(path, size)
    path.chmod(0o600)
    return path


def foreign_owner(kind):
    """fstat replacement reporting another owner for objects of one file type only."""
    real_fstat = os.fstat

    def fstat(descriptor):
        info = real_fstat(descriptor)
        if stat.S_IFMT(info.st_mode) == kind:
            return os.stat_result((*info[:4], info.st_uid + 1, *info[5:10]))
        return info
    return fstat


class VulcanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict('os.environ', {'HOME': str(self.root)}))
        self.logs = private_logs(self.root)
        self.log_file = self.logs / LOG

    def delegate(self, outcome=None, raw=b'raw'):
        descriptors = []

        def spawn(*args, **kwargs):
            descriptors.append(kwargs['file_actions'][1][1])
            if isinstance(outcome, Exception):
                raise outcome
            return 123
        with patch('os.posix_spawn', side_effect=spawn) as run, \
             self.assertLogs('local_agentic_triage', level='INFO') as logs:
            self.assertIsNone(delegate_to_vulcan_handler('9', raw, make_config()))
        run.descriptors = descriptors
        return run, '\n'.join(logs.output)

    def assert_handoff_refused(self):
        run, logs = self.delegate(raw=b'private raw')
        run.assert_not_called()
        self.assertEqual(logs, FAILED)

    def test_delegate_spawns_detached_orchestrator_with_exact_stdin_and_private_log_output(self):
        raw = raw_from(b'noreply@vulcan.net.pl')
        seen = {}
        events = []
        real_close = os.close

        def spawn(*args, **kwargs):
            actions = kwargs['file_actions']
            stdin = os.fstat(actions[0][1])
            seen['private'] = (stat.S_ISREG(stdin.st_mode) and stat.S_IMODE(stdin.st_mode) == 0o600
                               and stdin.st_nlink == 0)
            seen['stdin'] = os.pread(actions[0][1], len(raw) + 1, 0)
            output = os.fstat(actions[1][1])
            seen['log'] = (output.st_dev, output.st_ino) == (self.log_file.stat().st_dev,
                                                            self.log_file.stat().st_ino)
            flags = fcntl.fcntl(actions[1][1], fcntl.F_GETFL)
            seen['append'] = bool(flags & os.O_APPEND)
            seen['blocking'] = not flags & os.O_NONBLOCK
            events.append('spawn')
            return 123

        def close(descriptor):
            events.append(descriptor)
            real_close(descriptor)

        with patch('os.posix_spawn', side_effect=spawn) as run, \
             patch('os.close', side_effect=close), \
             self.assertLogs('local_agentic_triage', level='INFO') as logs:
            delegate_to_vulcan_handler('9', raw, make_config())
        home = str(self.root)
        app = f'{home}/Library/Application Support/agentic-vulcan'
        launcher = f'{home}/.local/bin/agentic-vulcan-orchestrator'
        args, kwargs = run.call_args
        self.assertEqual(args[:2], (launcher, [launcher, '--config', f'{app}/config.json']))
        self.assertEqual(args[2]['HOME'], home)
        actions = kwargs['file_actions']
        output = actions[1][1]
        self.assertEqual([action[0] for action in actions], [os.POSIX_SPAWN_DUP2] * 3)
        self.assertEqual([action[2] for action in actions], [0, 1, 2])
        self.assertEqual(actions[2][1], output)
        self.assertIs(kwargs['setsid'], True)
        self.assertEqual(seen, {'stdin': raw, 'private': True, 'log': True, 'append': True, 'blocking': True})
        self.assertEqual(events[events.index('spawn') + 1], output)
        self.assertEqual(self.log_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(logs.output, [STARTED])

    def test_successful_spawn_stays_started_when_output_cleanup_fails(self):
        output = None
        real_close = os.close

        def spawn(*args, **kwargs):
            nonlocal output
            output = kwargs['file_actions'][1][1]
            return 123

        def close(descriptor):
            real_close(descriptor)
            if descriptor == output:
                raise OSError('PRIVATE cleanup error')

        with patch('os.posix_spawn', side_effect=spawn) as run, \
             patch('os.close', side_effect=close), \
             self.assertLogs('local_agentic_triage', level='INFO') as logs:
            self.assertIsNone(delegate_to_vulcan_handler('9', b'raw', make_config()))

        run.assert_called_once()
        self.assertEqual(logs.output, [STARTED])

    def test_delegate_never_waits_polls_retries_or_supervises(self):
        names = [name for name in ('wait', 'waitpid', 'wait3', 'wait4', 'waitid', 'kill', 'killpg')
                 if hasattr(os, name)]
        with ExitStack() as stack:
            guards = [stack.enter_context(patch(f'os.{name}')) for name in names]
            guards.append(stack.enter_context(patch('select.select')))
            guards.append(stack.enter_context(patch('subprocess.Popen')))
            close = stack.enter_context(patch('os.close', wraps=os.close))
            run, logs = self.delegate()
            run.assert_called_once()
            self.assertEqual(logs, STARTED)
            for outcome in (OSError('private'), RuntimeError('private')):
                with self.subTest(outcome=type(outcome).__name__):
                    close.reset_mock()
                    run, logs = self.delegate(outcome)
                    run.assert_called_once()
                    self.assertEqual(logs, FAILED)
                    self.assertIn(run.descriptors[0], [call.args[0] for call in close.call_args_list])
        for guard in guards:
            guard.assert_not_called()

    def test_real_child_reads_exact_bytes_and_logs_delayed_output_after_caller_returns(self):
        raw = b'private\x00mail\xff' * 8192
        root = self.root
        launcher = root / '.local/bin/agentic-vulcan-orchestrator'
        launcher.parent.mkdir(parents=True)
        launcher.write_text(
            f'#!{sys.executable}\n'
            'import os, pathlib, sys, time\n'
            'home=pathlib.Path(os.environ["HOME"])\n'
            'gate=home/"gate"\n'
            'for _ in range(300):\n'
            '    if gate.exists(): break\n'
            '    time.sleep(0.01)\n'
            'else: raise SystemExit(3)\n'
            '(home/"received").write_bytes(sys.stdin.buffer.read())\n'
            'sys.stdout.write("synthetic-stdout\\n"); sys.stdout.flush()\n'
            'sys.stderr.write("synthetic-stderr\\n"); sys.stderr.flush()\n'
            '(home/"emitted").touch()\n')
        launcher.chmod(0o700)
        started = time.monotonic()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            with self.assertLogs('local_agentic_triage', level='INFO') as logs:
                delegate_to_vulcan_handler('9', raw, make_config())
            gc.collect()
        self.assertFalse([warning for warning in caught if warning.category is ResourceWarning])
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(logs.output, [STARTED])
        self.assertFalse((root / 'received').exists())
        self.assertEqual(self.log_file.read_bytes(), b'')
        (root / 'gate').touch()
        for _ in range(300):
            if (root / 'emitted').exists():
                break
            time.sleep(0.01)
        self.assertEqual((root / 'received').read_bytes(), raw)
        self.assertEqual(sorted(self.log_file.read_bytes().splitlines()),
                         [b'synthetic-stderr', b'synthetic-stdout'])
        self.assertEqual(self.log_file.stat().st_mode & 0o777, 0o600)

    def test_unsafe_log_objects_are_rejected_without_spawning_or_writing_through(self):
        outside = self.root / 'outside'

        def regular(mode):
            def make():
                private_file(self.log_file).chmod(mode)
            return make
        cases = {
            'symlink': lambda: self.log_file.symlink_to(outside),
            'dangling_symlink': lambda: self.log_file.symlink_to(self.root / 'missing'),
            'hardlink': lambda: os.link(outside, self.log_file),
            'mode_0644': regular(0o644),
            'mode_0400': regular(0o400),
            'mode_0700': regular(0o700),
            'directory': lambda: self.log_file.mkdir(mode=0o700),
            'fifo': lambda: os.mkfifo(self.log_file, 0o600),
        }
        for name, make in cases.items():
            with self.subTest(case=name):
                private_file(outside, b'outside')
                make()
                before = os.lstat(self.log_file)
                self.assert_handoff_refused()
                after = os.lstat(self.log_file)
                self.assertEqual((after.st_ino, after.st_mode, after.st_size),
                                 (before.st_ino, before.st_mode, before.st_size))
                self.assertEqual(outside.read_bytes(), b'outside')
                self.assertEqual(outside.stat().st_mode & 0o777, 0o600)
                self.assertFalse((self.root / 'missing').exists())
                self.assertEqual(sorted(path.name for path in self.logs.iterdir()), [LOG])
                (self.log_file.rmdir if name == 'directory' else self.log_file.unlink)()

    def test_wrong_owner_log_or_directory_is_rejected(self):
        private_file(self.log_file)
        for name, kind in (('file', stat.S_IFREG), ('directory', stat.S_IFDIR)):
            with self.subTest(owner=name), patch('os.fstat', side_effect=foreign_owner(kind)):
                self.assert_handoff_refused()

    def test_unsafe_or_missing_log_directory_is_rejected(self):
        real = self.root / 'real-logs'
        real.mkdir(mode=0o700)
        self.logs.rmdir()
        with self.subTest(case='missing'):
            self.assert_handoff_refused()
            self.assertFalse(self.logs.exists())
        with self.subTest(case='symlink'):
            self.logs.symlink_to(real)
            self.assert_handoff_refused()
            self.assertEqual(list(real.iterdir()), [])
            self.logs.unlink()
        for mode in (0o755, 0o770, 0o701, 0o1700):
            with self.subTest(mode=oct(mode)):
                self.logs.mkdir()
                self.logs.chmod(mode)
                self.assert_handoff_refused()
                self.assertEqual(list(self.logs.iterdir()), [])
                self.logs.rmdir()

    def test_linked_logs_parent_and_unsafe_history_refuse_even_without_rotation(self):
        parent = self.logs.parent
        moved = self.root / 'moved'
        parent.rename(moved)
        parent.symlink_to(moved)
        self.assert_handoff_refused()
        self.assertFalse(self.log_file.exists())
        parent.unlink()
        moved.rename(parent)
        private_file(self.log_file)
        private_file(self.logs / (LOG + '.2')).chmod(0o644)
        self.assert_handoff_refused()

    def test_missing_platform_nofollow_fails_closed(self):
        nofollow = os.O_NOFOLLOW
        del os.O_NOFOLLOW
        try:
            self.assert_handoff_refused()
        finally:
            os.O_NOFOLLOW = nofollow
        self.assertFalse(self.log_file.exists())

    def test_rotation_happens_only_above_ten_mib_and_keeps_two_private_histories(self):
        private_file(self.log_file, b'gen-a', LIMIT)
        run, logs = self.delegate()
        self.assertEqual(logs, STARTED)
        self.assertEqual(sorted(path.name for path in self.logs.iterdir()), [LOG])
        self.assertEqual(self.log_file.stat().st_size, LIMIT)
        for generation, expected in ((b'gen-a', {'.1': b'gen-a'}),
                                     (b'gen-b', {'.1': b'gen-b', '.2': b'gen-a'}),
                                     (b'gen-c', {'.1': b'gen-c', '.2': b'gen-b'})):
            with self.subTest(generation=generation):
                self.log_file.unlink()
                private_file(self.log_file, generation, LIMIT + 1)
                sizes = []
                with patch('os.posix_spawn', side_effect=lambda *a, **k: sizes.append(
                        os.fstat(k['file_actions'][1][1]).st_size)) as run, \
                     self.assertLogs('local_agentic_triage', level='INFO') as logs:
                    delegate_to_vulcan_handler('9', b'raw', make_config())
                run.assert_called_once()
                self.assertEqual(logs.output, [STARTED])
                self.assertEqual(sizes, [0])
                names = sorted(path.name for path in self.logs.iterdir())
                self.assertEqual(names, [LOG] + [LOG + suffix for suffix in sorted(expected)])
                self.assertEqual(self.log_file.read_bytes(), b'')
                for suffix, marker in expected.items():
                    history = self.logs / (LOG + suffix)
                    with history.open('rb') as file:
                        self.assertEqual(file.read(len(marker)), marker)
                    self.assertEqual(history.stat().st_size, LIMIT + 1)
                for path in self.logs.iterdir():
                    info = path.lstat()
                    self.assertTrue(stat.S_ISREG(info.st_mode))
                    self.assertEqual((stat.S_IMODE(info.st_mode), info.st_nlink, info.st_uid),
                                     (0o600, 1, os.geteuid()))

    def test_rotation_discards_old_second_copy_even_if_first_is_missing(self):
        private_file(self.log_file, b'current', LIMIT + 1)
        second = private_file(self.logs / (LOG + '.2'), b'old')
        run, logs = self.delegate()
        run.assert_called_once()
        self.assertEqual(logs, STARTED)
        self.assertEqual((self.logs / (LOG + '.1')).stat().st_size, LIMIT + 1)
        self.assertFalse(second.exists())

    def test_unsafe_history_blocks_rotation_and_spawn(self):
        outside = self.root / 'outside'

        def regular(name, mode):
            def make():
                private_file(self.logs / name, b'history').chmod(mode)
            return make
        cases = {}
        for suffix in ('.1', '.2'):
            name = LOG + suffix
            cases[f'{suffix}_symlink'] = (name, lambda name=name: (self.logs / name).symlink_to(outside))
            cases[f'{suffix}_hardlink'] = (name, lambda name=name: os.link(outside, self.logs / name))
            cases[f'{suffix}_mode'] = (name, regular(name, 0o644))
            cases[f'{suffix}_directory'] = (name, lambda name=name: (self.logs / name).mkdir(mode=0o700))
        for case, (name, make) in cases.items():
            with self.subTest(case=case):
                private_file(outside, b'outside')
                private_file(self.log_file, b'gen-current', LIMIT + 1)
                make()
                current = self.log_file.stat().st_ino
                unsafe = os.lstat(self.logs / name)
                self.assert_handoff_refused()
                self.assertEqual(self.log_file.stat().st_ino, current)
                self.assertEqual(os.lstat(self.logs / name).st_ino, unsafe.st_ino)
                self.assertEqual(sorted(path.name for path in self.logs.iterdir()), sorted([LOG, name]))
                self.assertEqual(outside.read_bytes(), b'outside')
                target = self.logs / name
                (target.rmdir if target.is_dir() and not target.is_symlink() else target.unlink)()
                self.log_file.unlink()

    def test_rotation_failure_or_replaced_current_blocks_spawn(self):
        private_file(self.log_file, b'gen-current', LIMIT + 1)
        with patch('os.rename', side_effect=OSError('private')):
            self.assert_handoff_refused()
        self.assertEqual(sorted(path.name for path in self.logs.iterdir()), [LOG])

        moved = self.logs / 'moved'
        real_open = os.open

        def swapping(path, flags, mode=0o777, *, dir_fd=None):
            descriptor = real_open(path, flags, mode, dir_fd=dir_fd)
            if path == LOG and not moved.exists():
                os.rename(self.log_file, moved)
                private_file(self.log_file, b'other', LIMIT + 1)
            return descriptor
        with patch('os.open', side_effect=swapping):
            self.assert_handoff_refused()
        self.assertEqual(sorted(path.name for path in self.logs.iterdir()), [LOG, 'moved'])
        with self.log_file.open('rb') as file:
            self.assertEqual(file.read(5), b'other')

    def run_poll(self, sender, outcome=None, destination='leave'):
        box = Mock(validity='77')
        raw = raw_from(sender)
        box.candidates.return_value = ['9']
        box.raw.return_value = raw
        summarize = Mock(return_value='synthetic summary')
        classify = Mock(return_value=destination)
        captured = []

        def spawn(*args, **kwargs):
            descriptor = kwargs['file_actions'][0][1]
            captured.append(os.pread(descriptor, len(raw) + 1, 0))
            if isinstance(outcome, Exception):
                raise outcome
            return 123

        runner = Mock(return_value=Mock(returncode=0))
        with patch('os.posix_spawn', side_effect=spawn) as run, \
             self.assertLogs('local_agentic_triage', level='INFO') as logs:
            status = poll(box, make_config(), classify, Mock(return_value=iter([])),
                          summarize=summarize, extract_event_candidates=lambda mail: [], runner=runner)
        run.stdin_bytes = captured
        run.runner = runner
        return status, box, classify, run, raw, '\n'.join(logs.output)

    def test_matching_parsed_sender_delegates_exact_raw_after_classification(self):
        for sender in (b'noreply@vulcan.net.pl', b'NoReply@VULCAN.NET.PL',
                       b'Dziennik VULCAN <noreply@vulcan.net.pl>'):
            for destination in ('leave', 'archive'):
                with self.subTest(sender=sender, destination=destination):
                    status, box, classify, run, raw, logs = self.run_poll(sender, destination=destination)
                    self.assertEqual(status, 0)
                    self.assertEqual(run.stdin_bytes, [raw])
                    classify.assert_called_once()
                    getattr(box, destination).assert_called_once_with('9')
                    self.assertIn(STARTED, logs)
                    self.assertNotIn('private', logs)

    def test_nonmatching_sender_does_not_invoke(self):
        for sender in (b'noreply@vulcan.net.pl.evil.invalid', b'xnoreply@vulcan.net.pl',
                       b'other@example.invalid', b'Dziennik <noreply@vulcan.net.pl.evil.invalid>'):
            with self.subTest(sender=sender):
                status, box, classify, run, raw, logs = self.run_poll(sender)
                self.assertEqual(status, 0)
                run.assert_not_called()
                classify.assert_called_once()
                self.assertNotIn('agentic_vulcan', logs)

    def test_failure_logs_fixed_result_and_triage_continues(self):
        for outcome in (OSError('private'),):
            for destination in ('leave', 'archive'):
                with self.subTest(outcome=repr(outcome)[:30], destination=destination):
                    status, box, classify, run, raw, logs = self.run_poll(
                        b'noreply@vulcan.net.pl', outcome, destination)
                    self.assertEqual(status, 0)
                    self.assertIn(FAILED, logs)
                    self.assertNotIn('private', logs)
                    self.assertNotIn('agentic_vulcan_started', logs)
                    classify.assert_called_once()
                    getattr(box, destination).assert_called_once_with('9')

    def test_rotation_failure_skips_only_the_handoff_and_keeps_notification_and_disposition(self):
        sender = b'noreply@vulcan.net.pl'
        for destination in ('leave', 'archive'):
            with self.subTest(destination=destination):
                self.log_file.unlink(missing_ok=True)
                *_, safe_run, _, _ = self.run_poll(sender, destination=destination)
                safe_run.assert_called_once()
                private_file(self.log_file, b'generation', LIMIT + 1)
                with patch('os.rename', side_effect=OSError('private')) as rename:
                    status, box, classify, run, raw, logs = self.run_poll(sender, destination=destination)
                rename.assert_called_once()
                self.assertEqual(status, 0)
                run.assert_not_called()
                run.runner.assert_called_once()
                self.assertEqual(run.runner.call_args, safe_run.runner.call_args)
                getattr(box, destination).assert_called_once_with('9')
                self.assertIn(FAILED, logs)
                self.assertNotIn('agentic_vulcan_started', logs)
                self.assertNotIn('mail_item_failed', logs)
                for private in ('private', str(self.root), LOG):
                    self.assertNotIn(private, logs)
