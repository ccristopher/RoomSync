"""Windows process-tree loopback. PCM stays in memory; no device fallback.

Uses the same float32 decoder/AudioPacket interface as device loopback. Activation
is separate because the virtual device does not implement endpoint GetMixFormat.
This is an experimental source, NOT an automatic acquisition approval.
"""

from __future__ import annotations

import ctypes as C
from dataclasses import dataclass
import json
import subprocess
import sys
import threading
import uuid

from roomsync.audio.capture import WasapiLoopbackCapture


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    name: str
    created: str
    audio_service: bool = False


def process_snapshot():
    """Include creation time for PID-reuse comparisons; return no command lines."""
    if sys.platform != "win32":
        raise RuntimeError("Process loopback requires Windows 10 build 20348+.")
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CreationDate,"
            '@{Name="AudioService";Expression={$_.CommandLine -like "*--utility-sub-type=audio.mojom.AudioService*"}} | ConvertTo-Json -Compress',
        ],
        capture_output=True,
        text=True,
        timeout=8,
        creationflags=0x08000000,
        check=True,
    )
    rows = json.loads(result.stdout)
    if isinstance(rows, dict):
        rows = [rows]
    return [
        Process(
            int(p["ProcessId"]),
            int(p["ParentProcessId"]),
            p["Name"],
            str(p["CreationDate"]),
            bool(p.get("AudioService")),
        )
        for p in rows
    ]


def _find_cider_root_win32():
    """Fast (~0.5ms) native Win32 lookup of Cider.exe PID + creation timestamp."""
    from ctypes import wintypes as W

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = C.c_void_p(-1).value

    class PROCESSENTRY32W(C.Structure):
        _fields_ = [
            ("dwSize", W.DWORD),
            ("cntUsage", W.DWORD),
            ("th32ProcessID", W.DWORD),
            ("th32DefaultHeapID", C.c_void_p),
            ("th32ModuleID", W.DWORD),
            ("cntThreads", W.DWORD),
            ("th32ParentProcessID", W.DWORD),
            ("pcPriClassBase", C.c_long),
            ("dwFlags", W.DWORD),
            ("szExeFile", W.WCHAR * 260),
        ]

    class FILETIME(C.Structure):
        _fields_ = [("dwLowDateTime", W.DWORD), ("dwHighDateTime", W.DWORD)]

    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = W.HANDLE
    kernel.Process32FirstW.argtypes = [W.HANDLE, C.POINTER(PROCESSENTRY32W)]
    kernel.Process32FirstW.restype = W.BOOL
    kernel.Process32NextW.argtypes = [W.HANDLE, C.POINTER(PROCESSENTRY32W)]
    kernel.Process32NextW.restype = W.BOOL
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.GetProcessTimes.argtypes = [
        W.HANDLE,
        C.POINTER(FILETIME),
        C.POINTER(FILETIME),
        C.POINTER(FILETIME),
        C.POINTER(FILETIME),
    ]
    kernel.GetProcessTimes.restype = W.BOOL
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.CloseHandle.restype = W.BOOL

    snap = kernel.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        raise OSError("CreateToolhelp32Snapshot failed")
    matches = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = C.sizeof(PROCESSENTRY32W)
        ok = kernel.Process32FirstW(snap, C.byref(entry))
        while ok:
            if entry.szExeFile.casefold() == "cider.exe":
                pid = int(entry.th32ProcessID)
                proc = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if proc:
                    try:
                        created, exited, kernel_t, user_t = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                        if kernel.GetProcessTimes(
                            proc, C.byref(created), C.byref(exited), C.byref(kernel_t), C.byref(user_t)
                        ):
                            ft = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
                            started_ms = (ft - 116444736000000000) // 10000
                            matches.append(
                                Process(pid, int(entry.th32ParentProcessID), "Cider.exe", f"/Date({started_ms})/")
                            )
                    finally:
                        kernel.CloseHandle(proc)
            ok = kernel.Process32NextW(snap, C.byref(entry))
    finally:
        kernel.CloseHandle(snap)
    if len(matches) != 1:
        raise RuntimeError(f"Expected one Cider host; found {len(matches)}. Capture unavailable.")
    return matches[0]


def find_cider_root():
    """Find the Cider loopback target without querying WMI or spawning PowerShell."""
    if sys.platform != "win32":
        raise RuntimeError("Process loopback requires Windows 10 build 20348+.")
    try:
        return _find_cider_root_win32()
    except RuntimeError:
        raise
    except Exception:
        pass
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$hosts = @(Get-Process -Name Cider -ErrorAction SilentlyContinue); "
            "ConvertTo-Json -Compress -InputObject @($hosts | ForEach-Object { "
            "@{Pid=$_.Id; Started=$_.StartTime.ToUniversalTime().ToFileTimeUtc()} })",
        ],
        capture_output=True,
        text=True,
        timeout=8,
        creationflags=0x08000000,
        check=True,
    )
    rows = json.loads(result.stdout)
    if len(rows) != 1:
        raise RuntimeError(f"Expected one Cider host; found {len(rows)}. Capture unavailable.")
    row = rows[0]
    # Keep the same Unix-millisecond identity that ProcessQpcCapture validates.
    started_ms = (row["Started"] - 116444736000000000) // 10000
    return Process(row["Pid"], 0, "Cider.exe", f"/Date({started_ms})/")


def select_cider_tree(processes):
    """Select a unique Cider host, never a generic WebView or the desktop parent."""
    roots = [p for p in processes if p.name.casefold() == "cider.exe"]
    if len(roots) != 1:
        raise RuntimeError(f"Expected one Cider host; found {len(roots)}. Capture unavailable.")
    root = roots[0]
    ids = {root.pid}
    while True:
        expanded = ids | {p.pid for p in processes if p.parent in ids}
        if expanded == ids:
            break
        ids = expanded
    return root, tuple(sorted((p for p in processes if p.pid in ids), key=lambda p: p.pid))


def select_cider_audio(processes):
    root, tree = select_cider_tree(processes)
    candidates = [p for p in tree if p.name.casefold() == "msedgewebview2.exe" and p.audio_service]
    if len(candidates) != 1:
        raise RuntimeError("Cider AudioService is missing or ambiguous; do not capture another WebView.")
    return root, candidates[0], tree


class GUID(C.Structure):
    _fields_ = [("raw", C.c_ubyte * 16)]

    def __init__(self, value):
        super().__init__((C.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le))


def _method(ptr, index, result, *args):
    table = C.cast(ptr, C.POINTER(C.POINTER(C.c_void_p))).contents
    return C.WINFUNCTYPE(result, C.c_void_p, *args)(table[index])


def _release(ptr):
    if ptr:
        _method(ptr, 2, C.c_ulong)(ptr)


def _check(hr, operation):
    if hr < 0:
        raise RuntimeError(f"{operation}: 0x{hr & 0xFFFFFFFF:08X}")


# Timed-out COM callbacks must outlive the OS operation, even after a failed start.
_pending_activations = []


class ProcessLoopbackCapture(WasapiLoopbackCapture):
    backend = "wasapi-process-tree-v1"
    approved_for_automatic_acquisition = False

    def __init__(self, root: Process):
        super().__init__()
        self.root = root
        self._com_initialized = False
        self._event = None
        self.buffer_frames = 0

    @property
    def provenance(self):
        return dict(
            backend=self.backend,
            target_pid=self.root.pid,
            process_created=self.root.created,
            mode="include-target-process-tree",
            sample_rate_hz=self.sample_rate,
            channels=self.channels,
            buffer_frames=self.buffer_frames,
            isolation="experimental; automatic acquisition disabled",
        )

    def start(self):
        if sys.platform != "win32" or sys.getwindowsversion().build < 20348:
            raise RuntimeError("Process loopback requires Windows build 20348+.")
        if self.is_active:
            return
        ole = C.OleDLL("ole32")
        ole.CoInitializeEx.restype = C.c_long
        _check(ole.CoInitializeEx(None, 0), "CoInitializeEx(MTA)")
        self._com_initialized = True
        try:
            self._activate()
            self._initialize_client()
        except BaseException:
            self.stop()
            raise

    def _activate(self):
        if _pending_activations:
            raise RuntimeError("A prior activation timed out; restart this diagnostic process before retrying.")
        from ctypes import wintypes as W

        class Params(C.Structure):
            _fields_ = [("activation", W.DWORD), ("pid", W.DWORD), ("mode", C.c_int)]

        class Blob(C.Structure):
            _fields_ = [("size", W.ULONG), ("data", C.c_void_p)]

        class Value(C.Union):
            _fields_ = [("blob", Blob), ("padding", C.c_ubyte * 16)]

        class Variant(C.Structure):
            _fields_ = [("vt", W.WORD), ("reserved", W.WORD * 3), ("value", Value)]

        params = Params(1, self.root.pid, 0)  # PROCESS_LOOPBACK, INCLUDE_TREE
        variant = Variant(65, (W.WORD * 3)(), Value(blob=Blob(C.sizeof(params), C.addressof(params))))
        event = threading.Event()
        outcome = {}
        known = {
            uuid.UUID(s).bytes_le
            for s in (
                "00000000-0000-0000-c000-000000000046",
                "41d949ab-9862-444a-80f6-c261334da5eb",
                "94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90",
            )
        }
        query_type = C.WINFUNCTYPE(C.c_long, C.c_void_p, C.c_void_p, C.POINTER(C.c_void_p))
        ref_type = C.WINFUNCTYPE(W.ULONG, C.c_void_p)
        complete_type = C.WINFUNCTYPE(C.c_long, C.c_void_p, C.c_void_p)
        refs = [1]

        def query(this, iid, output):
            if C.string_at(iid, 16) in known:
                output[0] = this
                refs[0] += 1
                return 0
            output[0] = None
            return -2147467262

        def addref(this):
            refs[0] += 1
            return refs[0]

        def release(this):
            refs[0] -= 1
            return refs[0]

        def complete(this, operation):
            unknown = C.c_void_p()
            try:
                result = C.c_long()
                _check(
                    _method(operation, 3, C.c_long, C.POINTER(C.c_long), C.POINTER(C.c_void_p))(
                        operation, C.byref(result), C.byref(unknown)
                    ),
                    "GetActivateResult",
                )
                _check(result.value, "Activate process loopback")
                client = C.c_void_p()
                client_iid = GUID("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
                _check(
                    _method(unknown, 0, C.c_long, C.POINTER(GUID), C.POINTER(C.c_void_p))(
                        unknown, C.byref(client_iid), C.byref(client)
                    ),
                    "QueryInterface IAudioClient",
                )
                outcome["client"] = client
            except Exception as exc:
                outcome["error"] = exc
            finally:
                _release(unknown)
                event.set()
            return 0

        callbacks = (query_type(query), ref_type(addref), ref_type(release), complete_type(complete))
        table = (C.c_void_p * 4)(*(C.cast(f, C.c_void_p).value for f in callbacks))
        obj = C.pointer(C.cast(table, C.c_void_p))
        self._activation_lifetime = (callbacks, table, obj, params, variant, outcome)
        api = C.WinDLL("Mmdevapi").ActivateAudioInterfaceAsync
        api.argtypes = [W.LPCWSTR, C.POINTER(GUID), C.c_void_p, C.c_void_p, C.POINTER(C.c_void_p)]
        api.restype = C.c_long
        operation = C.c_void_p()
        iid = GUID("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
        _check(
            api("VAD\\Process_Loopback", C.byref(iid), C.byref(variant), obj, C.byref(operation)),
            "ActivateAudioInterfaceAsync",
        )
        if not event.wait(5):
            _pending_activations.append((callbacks, table, obj, params, variant, outcome, operation))
            raise TimeoutError("Process-loopback activation exceeded 5 seconds.")
        _release(operation)
        if "error" in outcome:
            raise outcome["error"]
        self._p_audio_client = outcome["client"]

    def _initialize_client(self):
        from ctypes import wintypes as W

        class Format(C.Structure):
            _pack_ = 1
            _fields_ = [
                ("tag", W.WORD),
                ("channels", W.WORD),
                ("rate", W.DWORD),
                ("bytes_sec", W.DWORD),
                ("align", W.WORD),
                ("bits", W.WORD),
                ("extra", W.WORD),
            ]

        fmt = Format(3, 2, 48000, 48000 * 8, 8, 32, 0)
        client = self._p_audio_client
        # Same explicit shared format for every output device; the virtual device
        # performs conversion. Eventcallback is required by this virtual source.
        _check(
            _method(client, 3, C.c_long, C.c_int, W.DWORD, C.c_int64, C.c_int64, C.c_void_p, C.c_void_p)(
                client, 0, 0x00020000 | 0x00040000 | 0x80000000, 0, 0, C.byref(fmt), None
            ),
            "Initialize",
        )
        frames = W.UINT()
        _check(_method(client, 4, C.c_long, C.POINTER(W.UINT))(client, C.byref(frames)), "GetBufferSize")
        self.buffer_frames = frames.value
        kernel = C.WinDLL("kernel32", use_last_error=True)
        kernel.CreateEventW.argtypes = [C.c_void_p, W.BOOL, W.BOOL, W.LPCWSTR]
        kernel.CreateEventW.restype = W.HANDLE
        self._event = kernel.CreateEventW(None, False, False, None)
        if not self._event:
            raise C.WinError(C.get_last_error())
        _check(_method(client, 13, C.c_long, W.HANDLE)(client, self._event), "SetEventHandle")
        capture = C.c_void_p()
        iid = GUID("c8adbd64-e71e-48a0-a4de-185c395cd317")
        _check(
            _method(client, 14, C.c_long, C.POINTER(GUID), C.POINTER(C.c_void_p))(
                client, C.byref(iid), C.byref(capture)
            ),
            "GetService",
        )
        self._p_capture_client = capture
        self._get_buffer_fn = _method(
            capture,
            3,
            C.c_long,
            C.POINTER(C.POINTER(C.c_float)),
            C.POINTER(W.UINT),
            C.POINTER(W.DWORD),
            C.POINTER(C.c_uint64),
            C.POINTER(C.c_uint64),
        )
        self._release_buffer_fn = _method(capture, 4, C.c_long, W.UINT)
        self._get_packet_size_fn = _method(capture, 5, C.c_long, C.POINTER(W.UINT))
        self._stop_fn = _method(client, 11, C.c_long)
        _check(_method(client, 10, C.c_long)(client), "Start")
        self._started = self._initialized = True

    def stop(self):
        super().stop()
        _release(self._p_capture_client)
        _release(self._p_audio_client)
        self._p_capture_client = self._p_audio_client = None
        if self._event:
            from ctypes import wintypes as W

            close = C.WinDLL("kernel32").CloseHandle
            close.argtypes = [W.HANDLE]
            close(self._event)
            self._event = None
        if self._com_initialized:
            C.OleDLL("ole32").CoUninitialize()
            self._com_initialized = False


def memory(pid: int | None = None) -> dict[str, int]:
    """Return Windows process memory counters for the current or given PID."""
    from ctypes import wintypes as W

    class _Counters(C.Structure):
        _fields_ = [("cb", W.DWORD), ("PageFaultCount", W.DWORD)] + [
            (name, C.c_size_t)
            for name in (
                "PeakWorkingSetSize",
                "WorkingSetSize",
                "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage",
                "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage",
                "PagefileUsage",
                "PeakPagefileUsage",
                "PrivateUsage",
            )
        ]

    kernel = C.windll.kernel32
    kernel.GetCurrentProcess.restype = W.HANDLE
    kernel.OpenProcess.restype = W.HANDLE
    kernel.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
    kernel.CloseHandle.argtypes = (W.HANDLE,)
    get_info = C.windll.psapi.GetProcessMemoryInfo
    get_info.argtypes = (W.HANDLE, C.POINTER(_Counters), W.DWORD)
    handle = kernel.OpenProcess(0x0400 | 0x0010, False, pid) if pid else kernel.GetCurrentProcess()
    counter = _Counters()
    counter.cb = C.sizeof(counter)
    try:
        if not handle or not get_info(handle, C.byref(counter), counter.cb):
            raise C.WinError()
        return dict(
            working_set_bytes=counter.WorkingSetSize,
            peak_working_set_bytes=counter.PeakWorkingSetSize,
            private_bytes=counter.PrivateUsage,
            peak_commit_bytes=counter.PeakPagefileUsage,
        )
    finally:
        if pid and handle:
            kernel.CloseHandle(handle)
