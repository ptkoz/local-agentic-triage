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
STARTED = 'INFO:local_agentic_triage:agentic_vulcan_started uid=9 result=started'
FAILED = 'ERROR:local_agentic_triage:agentic_vulcan_failed uid=9 result=failed'


def raw_from(sender):
    return b'From: ' + sender + b'\r\n' + DATE


class VulcanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict('os.environ', {'HOME': str(self.root)}))

    def delegate(self, outcome=None):
        with patch('os.posix_spawn', side_effect=outcome, return_value=123) as run, \
             self.assertLogs('local_agentic_triage', level='INFO') as logs:
            self.assertIsNone(delegate_to_vulcan_handler('9', b'raw', make_config()))
        return run, logs.output

    def test_detached_spawn_uses_exact_private_stdin_and_inherits_stdout_and_stderr(self):
        (self.root / 'Library/Logs/local-agentic-triage').mkdir(parents=True, mode=0o700)
        raw = raw_from(b'noreply@vulcan.net.pl')
        seen = {}

        def spawn(*args, **kwargs):
            actions = kwargs['file_actions']
            stdin = os.fstat(actions[0][1])
            seen['private'] = (stat.S_ISREG(stdin.st_mode) and stat.S_IMODE(stdin.st_mode) == 0o600
                               and stdin.st_nlink == 0)
            seen['stdin'] = os.pread(actions[0][1], len(raw) + 1, 0)
            return 123

        with patch('os.posix_spawn', side_effect=spawn) as run, \
             self.assertLogs('local_agentic_triage', level='INFO') as logs:
            delegate_to_vulcan_handler('9', raw, make_config())
        home = str(self.root)
        app = f'{home}/Library/Application Support/agentic-vulcan'
        launcher = f'{home}/.local/bin/agentic-vulcan-orchestrator'
        args, kwargs = run.call_args
        self.assertEqual(args[:2], (launcher, [launcher, '--config', f'{app}/config.json']))
        self.assertEqual(args[2]['HOME'], home)
        actions = kwargs['file_actions']
        self.assertEqual(actions, [(os.POSIX_SPAWN_DUP2, actions[0][1], 0)])
        self.assertIs(kwargs['setsid'], True)
        self.assertEqual(seen, {'stdin': raw, 'private': True})
        self.assertEqual(logs.output, [STARTED])

    def test_stdin_preparation_failure_logs_exception_without_spawning(self):
        with patch('tempfile.TemporaryFile', side_effect=OSError('synthetic preparation failure')):
            run, logs = self.delegate()
        run.assert_not_called()
        self.assertEqual(len(logs), 1)
        self.assertIn(FAILED, logs[0])
        self.assertIn('OSError: synthetic preparation failure', logs[0])

    def test_successful_spawn_stays_started_when_temporary_file_cleanup_fails(self):
        input_file = tempfile.TemporaryFile()

        class CleanupFailure:
            def __enter__(self):
                return input_file

            def __exit__(self, *exc_info):
                input_file.close()
                raise OSError('synthetic cleanup failure')

        with patch('tempfile.TemporaryFile', return_value=CleanupFailure()):
            run, logs = self.delegate()
        run.assert_called_once()
        self.assertEqual(len(logs), 2)
        self.assertIn('agentic_vulcan_cleanup_failed uid=9 result=started', logs[0])
        self.assertIn('OSError: synthetic cleanup failure', logs[0])
        self.assertEqual(logs[1], STARTED)

    def test_delegate_never_waits_polls_retries_or_supervises(self):
        names = [name for name in ('wait', 'waitpid', 'wait3', 'wait4', 'waitid', 'kill', 'killpg')
                 if hasattr(os, name)]
        with ExitStack() as stack:
            guards = [stack.enter_context(patch(f'os.{name}')) for name in names]
            guards.append(stack.enter_context(patch('select.select')))
            guards.append(stack.enter_context(patch('subprocess.Popen')))
            run, logs = self.delegate()
            run.assert_called_once()
            self.assertEqual(logs, [STARTED])
            for outcome in (OSError('synthetic os failure'), RuntimeError('synthetic runtime failure')):
                with self.subTest(outcome=type(outcome).__name__):
                    run, logs = self.delegate(outcome)
                    run.assert_called_once()
                    self.assertEqual(len(logs), 1)
                    self.assertIn(FAILED, logs[0])
                    self.assertIn(f'{type(outcome).__name__}: {outcome}', logs[0])
        for guard in guards:
            guard.assert_not_called()

    def test_real_child_reads_exact_bytes_after_caller_returns(self):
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
            '(home/"done").touch()\n')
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
        (root / 'gate').touch()
        for _ in range(300):
            if (root / 'done').exists():
                break
            time.sleep(0.01)
        self.assertEqual((root / 'received').read_bytes(), raw)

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

    def test_failure_logs_exception_and_triage_continues(self):
        for outcome in (OSError('synthetic spawn failure'),):
            for destination in ('leave', 'archive'):
                with self.subTest(outcome=repr(outcome)[:30], destination=destination):
                    status, box, classify, run, raw, logs = self.run_poll(
                        b'noreply@vulcan.net.pl', outcome, destination)
                    self.assertEqual(status, 0)
                    self.assertIn(FAILED, logs)
                    self.assertIn('OSError: synthetic spawn failure', logs)
                    self.assertNotIn('agentic_vulcan_started', logs)
                    classify.assert_called_once()
                    getattr(box, destination).assert_called_once_with('9')
