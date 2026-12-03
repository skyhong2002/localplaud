"""Kernel identities for same-host standalone retry recovery."""

from __future__ import annotations

import ctypes
import os
import select
import struct
import sys
import time
import uuid
from functools import lru_cache
from pathlib import Path

# Darwin's struct proc_bsdinfo (sys/proc_info.h), including microsecond birth
# time. The kernel fills this directly in a single per-PID lookup.
_DARWIN_BSDINFO = struct.Struct("=12I48s5Ii2Q")
_DARWIN_PROC_PIDTBSDINFO = 3


def _linux_current_tick() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK") // 1_000_000_000


@lru_cache(maxsize=1)
def _darwin_pidinfo():
    proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    proc_pidinfo.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int
    ]
    proc_pidinfo.restype = ctypes.c_int
    return proc_pidinfo


def _darwin_boot_uuid() -> uuid.UUID | None:
    sysctl = ctypes.CDLL(None).sysctlbyname
    sysctl.argtypes = [
        ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p, ctypes.c_size_t,
    ]
    sysctl.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(37)  # UUID string with its NUL terminator
    size = ctypes.c_size_t(len(buffer))
    if sysctl(b"kern.bootsessionuuid", buffer, ctypes.byref(size), None, 0) == 0:
        return uuid.UUID(buffer.value.decode("ascii"))
    return None


def process_birth(pid: int) -> int | None:
    """Read one PID's start time at the kernel's native resolution."""
    try:
        if sys.platform == "linux":
            # The process name can contain spaces, parentheses and newlines.
            stat = Path(f"/proc/{pid}/stat").read_bytes()
            head, separator, raw_fields = stat.rpartition(b") ")
            if separator and head.startswith(f"{pid} (".encode()):
                fields = raw_fields.split()
                if fields[0] in {b"Z", b"X", b"x"}:
                    # A zombie group leader may still have running threads.
                    return None
                ticks = int(fields[19])  # /proc stat field 22
                if pid == os.getpid() and ticks + 1 >= _linux_current_tick():
                    # Do not capture an identity a future process could reuse
                    # within the same kernel clock tick.
                    return None
                return ticks + 1 if ticks >= 0 else None
        if sys.platform == "darwin":
            buffer = ctypes.create_string_buffer(_DARWIN_BSDINFO.size)
            size = _darwin_pidinfo()(pid, _DARWIN_PROC_PIDTBSDINFO, 0, buffer, len(buffer))
            if size == len(buffer):
                bsd_fields = _DARWIN_BSDINFO.unpack(buffer)
                seconds, micros = bsd_fields[-2:]
                if bsd_fields[3] == pid and seconds > 0 and 0 <= micros < 1_000_000:
                    return seconds * 1_000_000 + micros
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    return None


def process_has_exited(pid: int) -> bool:
    """Check for kernel proof of exit when process birth is unavailable."""
    if sys.platform == "linux" and hasattr(os, "pidfd_open"):
        try:
            fd = os.pidfd_open(pid)
            try:
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                return any(events & select.POLLIN for _, events in poller.poll(0))
            finally:
                os.close(fd)
        except ProcessLookupError:
            return True
        except OSError:
            pass
    # A missing birth reading can also mean permission or procfs restrictions.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


@lru_cache(maxsize=1)
def local_process_scope(pid: int) -> str | None:
    """Return a boot and PID namespace identity, cached per local process."""
    try:
        if sys.platform == "darwin":
            # Darwin PIDs are kernel-wide. The random boot-session UUID also
            # distinguishes hosts without exposing a hardware identifier.
            boot = _darwin_boot_uuid()
            return f"darwin:{boot.hex}" if boot is not None and boot.version == 4 else None
        if sys.platform == "linux":
            boot = uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip())
            if boot.version != 4:
                return None
            # A procfs mount from an ancestor PID namespace can resolve the
            # same number to a different process. Require our own PID view.
            status = Path("/proc/self/status").read_text()
            if not any(line.split() == ["NSpid:", str(pid)] for line in status.splitlines()):
                return None
            pid_ns = os.readlink("/proc/self/ns/pid")
            if os.readlink("/proc/self/ns/time") != os.readlink("/proc/self/ns/time_for_children"):
                return None
            offsets = Path("/proc/self/timens_offsets").read_text().splitlines()
            boottime = next(line.split()[1:] for line in offsets if line.startswith("boottime "))
            seconds, nanos = map(int, boottime)
            # nsfs inode numbers can be reused. Bind the inode to the namespace
            # init's birth tick and require that tick to have elapsed. A later
            # namespace reusing the inode cannot have an init from that tick.
            init_birth = process_birth(1)
            if init_birth is not None and init_birth < _linux_current_tick():
                return f"linux:{boot.hex}:{pid_ns}:{init_birth}:{seconds}:{nanos}"
    except (OSError, ValueError, AttributeError, StopIteration):
        pass
    return None


if hasattr(os, "register_at_fork"):
    # A fork into a child PID namespace can have the same numeric PID.
    os.register_at_fork(after_in_child=local_process_scope.cache_clear)
