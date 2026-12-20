"""Shared hardware ownership for Autopilot and standalone lighting sessions."""

from contextlib import nullcontext

ERROR_ALREADY_EXISTS = 183


class InstanceLock:
    """Reserve the fixtures across live RoomSync processes in this Windows session."""

    name = "Local\\RoomSyncAutopilot18"

    def __enter__(self):
        import ctypes
        from ctypes import wintypes as W

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateMutexW.argtypes = [ctypes.c_void_p, W.BOOL, W.LPCWSTR]
        self.kernel.CreateMutexW.restype = W.HANDLE
        self.handle = self.kernel.CreateMutexW(None, False, self.name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            self.__exit__(None, None, None)
            raise RuntimeError("Another RoomSync process already owns the lighting hardware.")
        return self

    def __exit__(self, *args):
        from ctypes import wintypes as W

        self.kernel.CloseHandle.argtypes = [W.HANDLE]
        self.kernel.CloseHandle(self.handle)


def hardware_session(*, live: bool):
    return InstanceLock() if live else nullcontext()
