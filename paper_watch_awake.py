"""Keep the Windows desktop available while the Paper watcher is running."""

from contextlib import contextmanager
import ctypes


_CONTINUOUS = 0x80000000
_SYSTEM_REQUIRED = 0x00000001
_DISPLAY_REQUIRED = 0x00000002


@contextmanager
def keep_paper_watch_awake():
    """Hold an idle-power request on the calling thread for this run."""
    set_state = ctypes.WinDLL("kernel32").SetThreadExecutionState
    set_state.argtypes = [ctypes.c_uint32]
    set_state.restype = ctypes.c_uint32
    previous = set_state(_CONTINUOUS | _SYSTEM_REQUIRED | _DISPLAY_REQUIRED)
    if not previous:
        raise OSError("Windows did not grant the Paper watch display and system power request")
    try:
        yield
    finally:
        set_state(previous | _CONTINUOUS)
