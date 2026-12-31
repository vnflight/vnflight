"""Real open-file ownership, also runnable with stdlib unittest on POSIX."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from vnflight import lib, log_retention as logs, session_runtime
from vnflight.bridge import GameState


@unittest.skipUnless(os.name == 'posix', 'POSIX can unlink an open file')
class LiveLogRetentionTests(unittest.TestCase):
    def setUp(self):
        parent = os.environ.get('VNFLIGHT_TEST_ARTIFACT_DIR')
        self.temp = tempfile.TemporaryDirectory(prefix='owned-log-', dir=parent)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.limits = patch.dict(logs.LOG_RETENTION_LIMITS, {
            'game_': (0, 0), 'startup_': (0, 0), 'playthrough_': (0, 0)})
        self.limits.start(); self.addCleanup(self.limits.stop)
        retention = patch.dict(os.environ, VNFLIGHT_LOG_RETENTION='on')
        retention.start(); self.addCleanup(retention.stop)

    def stale(self, path):
        stamp = time.time() - 3 * logs.LOG_RETENTION_LIVE_SECONDS
        os.utime(path, (stamp, stamp))

    def test_idle_transcript_stays_linked_until_the_bridge_closes_it(self):
        state = GameState(storage_dir=str(self.root))
        try:
            state._open_log()
            path = Path(state._log_path)
            self.stale(path)
            self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [])
            self.assertTrue(path.exists())
            state._log_file.write('late line\n'); state._log_file.flush()
            self.assertEqual(path.read_text(), 'late line\n')
            state._close_log()
            self.stale(path)
            self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [path.name])
        finally:
            state._close_log()
            state._durability.close()

    def test_child_stdout_stays_linked_after_the_launcher_closes_its_handle(self):
        path = self.root / 'game_child.log'
        processes = []
        original = subprocess.Popen
        def spawn(*args, **kwargs):
            proc = original(*args, **kwargs)
            processes.append(proc)
            return proc
        try:
            with patch.object(lib.subprocess, 'Popen', spawn):
                pid, error = lib._launch_subprocess([
                    sys.executable, '-u', '-c', 'import time; print("ready"); time.sleep(120)'],
                    log_file=str(path), environment={})
            self.assertFalse(error, error)
            self.assertEqual(pid, processes[0].pid)
            deadline = time.monotonic() + 5
            while path.read_text() != 'ready\n':
                self.assertLess(time.monotonic(), deadline, 'Owned child did not become ready')
                time.sleep(.01)
            self.stale(path)
            self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [])
            self.assertTrue(path.exists())
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=30)
        self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [path.name])

    def test_startup_stdout_is_protected_before_spawn(self):
        paths = []
        def spawn(*args, **kwargs):
            stream = kwargs['stdout']
            stream.write(b'startup diagnostic\n'); stream.flush()
            path = Path(stream.name); paths.append(path)
            self.stale(path)
            self.assertEqual(logs.prune_owned_logs(str(path.parent), force=True), [])
            self.assertTrue(path.exists())
            raise OSError('owned fixture stops before spawning')
        with patch.object(session_runtime.subprocess, 'Popen', spawn):
            with self.assertRaisesRegex(OSError, 'owned fixture'):
                session_runtime.start_session_bridge('http://127.0.0.1:8385', self.root)
        self.assertEqual(paths[0].read_bytes(), b'startup diagnostic\n')
        self.assertEqual(logs.prune_owned_logs(str(paths[0].parent), force=True), [paths[0].name])

    def closed_log(self, name='game_closed.log'):
        path = self.root / name
        path.write_text('closed log')
        logs.note_owned_log(str(path))
        self.stale(path)
        return path

    def test_unsupported_file_locks_preserve_files_instead_of_guessing(self):
        path = self.closed_log()
        for available in (True, False):
            context = (patch.object(logs._log_fcntl, 'flock', side_effect=OSError('unsupported'))
                       if available else patch.object(logs, '_log_fcntl', None))
            with context:
                self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [])
            self.assertEqual(path.read_text(), 'closed log')

    def test_failed_writer_lock_does_not_add_a_new_log_to_retention(self):
        path = self.root / 'game_no_lock.log'
        with path.open('w') as output:
            with patch.object(logs._log_fcntl, 'flock', side_effect=OSError('unsupported')):
                logs.note_owned_log(str(path), handle=output)
        self.assertFalse((self.root / logs.OWNED_LOGS_MANIFEST).exists())
        self.assertTrue(path.exists())

    def test_a_replaced_path_is_never_deleted_under_the_old_files_lock(self):
        path = self.closed_log()
        original_stat = os.stat
        changed = []
        def stat(pathname, *args, **kwargs):
            if str(pathname) == str(path) and kwargs.get('follow_symlinks') is False and not changed:
                changed.append(True)
                path.rename(self.root / 'retained-original')
                path.write_text('replacement is unowned')
            return original_stat(pathname, *args, **kwargs)
        with patch.object(logs.os, 'stat', stat):
            self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [])
        self.assertEqual(changed, [True])
        self.assertEqual(path.read_text(), 'replacement is unowned')

    def test_symlink_does_not_acquire_authority_over_its_target(self):
        target = self.root / 'manual.log'
        target.write_text('not ours'); self.stale(target)
        path = self.root / 'game_link.log'
        path.symlink_to(target)
        logs.note_owned_log(str(path))
        self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [])
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_text(), 'not ours')

    def test_recent_write_between_listing_and_lock_is_preserved(self):
        path = self.closed_log()
        original_lock = logs._log_fcntl.flock
        def lock(fd, flags):
            if flags & logs._log_fcntl.LOCK_EX:
                path.write_text('new data since the listing')
            return original_lock(fd, flags)
        with patch.object(logs._log_fcntl, 'flock', lock):
            self.assertEqual(logs.prune_owned_logs(str(self.root), force=True), [])
        self.assertEqual(path.read_text(), 'new data since the listing')


if __name__ == '__main__':
    unittest.main()
