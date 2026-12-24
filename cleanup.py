#!/usr/bin/python3 -I
"""Root-only PAM helper. Kill all tasks of a leased UID before deleting its home."""
import ctypes
import errno
import os
from pathlib import Path
import shutil
import signal
import stat
import sys
import time


def open_proc_dir(pid):
    return os.open(f'/proc/{pid}', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)


def probe_pidfd():
    opener = os.pidfd_open
    try:
        fd = opener(os.getpid())
    except OSError as exc:
        if exc.errno != errno.ENOSYS:
            raise
        # EL8 backports pidfd_send_signal for proc directory FDs, but not pidfd_open.
        opener = open_proc_dir
        fd = opener(os.getpid())
    try:
        signal.pidfd_send_signal(fd, 0)
    except OSError as exc:
        if opener is open_proc_dir and exc.errno == errno.ENOSYS:
            return None
        raise
    finally:
        os.close(fd)
    return opener


def signal_as_uid(uid, pids):
    # Only this forked helper may signal numeric PIDs. The kernel rechecks the
    # sender's credentials at delivery, even if a PID changed owners after the scan.
    os.setgroups([])
    os.setresgid(uid, uid, uid)
    os.setresuid(uid, uid, uid)
    if os.getresuid() != (uid,) * 3 or os.getresgid() != (uid,) * 3 or os.getgroups():
        raise RuntimeError('Unexpected cleanup credentials')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), 'Unable to protect cleanup helper')
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    status.setdefault('CapAmb', '0')  # CapAmb was added upstream in Linux 4.3.
    if any(int(status[name], 16) for name in ('CapInh', 'CapEff', 'CapPrm', 'CapAmb')):
        raise RuntimeError('Cleanup helper retained Linux capabilities')
    for pid in pids:
        if pid <= 1:
            raise ValueError('Invalid task PID')
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def kill_as_uid(uid, pids, deadline):
    # Keep the sender waitable even when launched from a monitor ignoring SIGCHLD.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    child = os.fork()
    if child == 0:
        try:
            # Preserve only PAM's lease guard (fd 3) until _exit. An orphaned,
            # paused sender must not be able to signal a later user of this UID.
            os.closerange(0, 3)
            os.closerange(4, max(map(int, os.listdir('/proc/self/fd'))) + 1)
            signal_as_uid(uid, pids)
        except BaseException:
            os._exit(1)
        os._exit(0)
    while True:
        done, status = os.waitpid(child, os.WNOHANG)
        if done:
            if status != 0:
                raise RuntimeError('Unprivileged task cleanup failed')
            return
        if time.monotonic() >= deadline:
            # The helper is our own unreaped child, so its PID cannot be reused.
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
            raise RuntimeError('Unprivileged task cleanup timed out')
        time.sleep(0.01)


def clean_shared(uid, deadline):
    # A task can bypass TMPDIR. UID reuse must not expose its 0600 files, FIFOs
    # or shared-memory objects in the image's public directories.
    for shared in ('/tmp', '/var/tmp', '/dev/shm', '/dev/mqueue', '/run/lock'):
        if not Path(shared).exists():
            continue
        def check_error(exc):
            if exc.errno != errno.ENOENT:
                raise exc
        # Directory FDs bind operations to the walked directory; no symlinks are followed.
        for _, directories, files, directory_fd in os.fwalk(
                shared, topdown=False, follow_symlinks=False, onerror=check_error):
            if time.monotonic() >= deadline:
                raise RuntimeError('Shared task cleanup timed out; refusing UID reuse')
            for name in files + directories:
                try:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if info.st_uid != uid:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        os.rmdir(name, dir_fd=directory_fd)
                    else:
                        os.unlink(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass


def clean(uid):
    if os.geteuid() != 0 or not 100001 <= uid <= 165535:
        raise RuntimeError('Invalid cleanup identity')
    open_pidfd = probe_pidfd()
    deadline = time.monotonic() + 5
    while True:
        alive = False
        pids = []
        for entry in Path('/proc').iterdir():
            if not entry.name.isdecimal():
                continue
            fd = None
            try:
                # pidfd binds the signal to this process, even if its numeric PID is reused.
                if open_pidfd:
                    fd = open_pidfd(int(entry.name))
                status = dict(line.split(':', 1) for line in (entry / 'status').read_text().splitlines())
                uids = status['Uid'].split()
                if str(uid) not in uids:
                    continue
                # A zombie thread-group leader can still have live worker threads.
                if status['State'].strip().startswith('Z') and int(status['Threads']) == 1:
                    continue
                alive = True
                if fd is None:
                    if uids != [str(uid)] * 4:
                        raise RuntimeError('Mixed task credentials; refusing UID reuse')
                    pids.append(int(entry.name))
                else:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            except (FileNotFoundError, ProcessLookupError):
                pass
            finally:
                if fd is not None:
                    os.close(fd)
        if not alive:
            break
        if pids:
            kill_as_uid(uid, pids, deadline)
        if time.monotonic() >= deadline:
            raise RuntimeError('Executor UID still has live processes; refusing reuse')
        time.sleep(0.05)
    home = Path('/home/jms-executor') / f'jms_{uid - 100000}'
    if home.is_symlink():
        raise RuntimeError('Unexpected home symlink')
    if home.exists():
        # Python's fd-based rmtree does not follow job-controlled symlinks.
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError('Safe directory cleanup is unavailable')
        shutil.rmtree(home)
    clean_shared(uid, time.monotonic() + 5)


if __name__ == '__main__':
    clean(int(sys.argv[1]))
