"""Emulate EL8 or kernels without either pidfd syscall under Docker's seccomp policy."""
import ctypes
import errno
import os
import platform
import signal
import sys


class Filter(ctypes.Structure):
    _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte),
                ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint)]


class Program(ctypes.Structure):
    _fields_ = [('length', ctypes.c_ushort), ('filters', ctypes.POINTER(Filter))]


if platform.machine() not in ('x86_64', 'aarch64'):
    raise RuntimeError('The pidfd test filter supports the executor CI architectures only')
# Both syscalls have the same numbers on x86_64 and aarch64. Other calls
# remain subject to Docker's existing filter; this adds no permissions.
both = os.environ.get('JMS_EXECUTOR_TEST_NO_PIDFD') == 'both'
instructions = [Filter(0x20, 0, 0, 0)]  # load seccomp_data.nr
for syscall in ((434, 424) if both else (434,)):  # pidfd_open, pidfd_send_signal
    instructions.append(Filter(0x15, 0, 1, syscall))
    instructions.append(Filter(0x06, 0, 0, 0x50000 | errno.ENOSYS))
instructions.append(Filter(0x06, 0, 0, 0x7fff0000))
filters = (Filter * len(instructions))(*instructions)
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(38, 1, 0, 0, 0) != 0:     # PR_SET_NO_NEW_PRIVS
    raise OSError(ctypes.get_errno(), 'Unable to set no-new-privileges')
if libc.prctl(22, 2, ctypes.byref(Program(len(filters), filters)), 0, 0) != 0:
    raise OSError(ctypes.get_errno(), 'Unable to install the pidfd test filter')
try:
    fd = os.pidfd_open(os.getpid())
except OSError as exc:
    if exc.errno != errno.ENOSYS:
        raise
else:
    os.close(fd)
    raise RuntimeError('The test filter did not deny pidfd_open')
fd = os.open('/proc/self', os.O_RDONLY | os.O_DIRECTORY)
try:
    signal.pidfd_send_signal(fd, 0)
except OSError as exc:
    if not both or exc.errno != errno.ENOSYS:
        raise
else:
    if both:
        raise RuntimeError('The test filter did not deny pidfd_send_signal')
finally:
    os.close(fd)
command = sys.argv[1:] or ['/usr/local/libexec/jms-executor-start']
os.execv(command[0], command)
