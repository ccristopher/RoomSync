"""Out-of-process pywebview desktop supervisor for RoomSync."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from ctypes import wintypes
from pathlib import Path

from roomsync.desktop.preferences import DEFAULT_PREFERENCES_PATH

PKG_ROOT = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIST = PKG_ROOT / "_ui"
ICON_PATH = PKG_ROOT / "roomsync.ico"
APP_HOME = Path.home() / ".roomsync"
DEFAULT_LOG_PATH = APP_HOME / "desktop.log"
WEBVIEW_STORAGE_PATH = APP_HOME / "webview"
WINDOW_TITLE = "RoomSync"
WINDOWS_APP_ID = "RoomSync.Desktop"
DESKTOP_MUTEX_NAME = "Local\\RoomSyncDesktopUI1"
CREATE_NO_WINDOW = 0x08000000
ERROR_ALREADY_EXISTS = 183


class AlreadyRunningError(RuntimeError):
    """Raised when another RoomSync desktop UI instance already holds the mutex."""


class DesktopInstanceLock:
    """Single-instance OS mutex for the RoomSync desktop window."""

    def __init__(self, name: str = DESKTOP_MUTEX_NAME):
        self.name = name
        self.kernel = None
        self.handle = None

    def __enter__(self):
        if os.name != "nt":
            return self
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel.CreateMutexW.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.CreateMutexW(None, False, self.name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            self.__exit__(None, None, None)
            raise AlreadyRunningError("RoomSync is already running.")
        return self

    def __exit__(self, *args):
        if self.handle and self.kernel:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def focus_existing_window(title: str = WINDOW_TITLE) -> bool:
    """Bring an existing RoomSync window to the foreground if present."""
    if os.name != "nt":
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    hwnd = user32.FindWindowW(None, title)
    if not hwnd:
        return False
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return True


def _show_error_dialog(message: str, title: str = "RoomSync") -> None:
    """Show a native Win32 error dialog when running windowless."""
    if os.name == "nt":
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
            user32.MessageBoxW(None, message, title, 0x10)
            return
        except Exception:
            pass
    print(f"{title}: {message}", file=sys.stderr, flush=True)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def ensure_frontend_dist(dist_dir: Path = FRONTEND_DIST) -> Path:
    """Verify the built React UI bundle exists."""
    if (dist_dir / "index.html").is_file():
        return dist_dir
    raise RuntimeError(
        f"UI bundle missing at {dist_dir / 'index.html'}. Build it first:\n"
        "  pnpm --dir ui install --frozen-lockfile && pnpm --dir ui run build"
    )


def _create_supervisor_job(process: subprocess.Popen):
    """Bind child Autopilot to a kill-on-close Job Object that allows nested child jobs."""
    if os.name != "nt":
        return None, None

    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class Io(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic),
            ("IoInfo", Io),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        return None, None
    info = Extended()
    # 0x2000: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    # 0x0800: JOB_OBJECT_LIMIT_BREAKAWAY_OK (compat with child ML jobs)
    info.BasicLimitInformation.LimitFlags = 0x2000 | 0x0800
    if not kernel.SetInformationJobObject(
        handle, 9, ctypes.byref(info), ctypes.sizeof(info)
    ) or not kernel.AssignProcessToJobObject(handle, wintypes.HANDLE(int(process._handle))):
        kernel.CloseHandle(handle)
        return None, None
    return kernel, handle


def _is_pid_in_tree(root_pid: int, target_pid: int | None) -> bool:
    """Return True if target_pid is root_pid or a descendant (e.g. Windows venv redirector child)."""
    if target_pid is None:
        return False
    if target_pid == root_pid:
        return True
    if os.name != "nt":
        return False

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return False
    parents: dict[int, int] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            ok = kernel.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snap)

    cursor = int(target_pid)
    for _ in range(16):
        parent = parents.get(cursor)
        if not parent or parent == cursor:
            return False
        if parent == root_pid:
            return True
        cursor = parent
    return False


def _resolve_python_exe(repo_dir: Path = ROOT) -> Path:
    venv_python = repo_dir / ".venv" / "Scripts" / "python.exe"
    if venv_python.is_file():
        return venv_python
    current = Path(sys.executable)
    if current.name.lower() == "pythonw.exe":
        sibling = current.with_name("python.exe")
        if sibling.is_file():
            return sibling
    return current


def _resolve_pythonw_exe(repo_dir: Path = ROOT) -> Path:
    venv_pythonw = repo_dir / ".venv" / "Scripts" / "pythonw.exe"
    if venv_pythonw.is_file():
        return venv_pythonw
    return _resolve_python_exe(repo_dir)


class DesktopSupervisor:
    """Manages the out-of-process Autopilot daemon and its clean shutdown."""

    def __init__(
        self,
        *,
        port: int = 8765,
        dry_run: bool = False,
        preferences_file: Path | None = DEFAULT_PREFERENCES_PATH,
        provisional_cache_dir: Path | None = None,
        stop_file: Path | None = None,
        log_file: Path | None = DEFAULT_LOG_PATH,
        python_exe: Path | None = None,
    ):
        self.port = _pick_free_port() if port == 0 else int(port)
        self.dry_run = bool(dry_run)
        self.preferences_file = Path(preferences_file) if preferences_file is not None else None
        if provisional_cache_dir is not None:
            self.provisional_cache_dir = Path(provisional_cache_dir)
        elif (APP_HOME / "approximate-v1").is_dir():
            self.provisional_cache_dir = APP_HOME / "approximate-v1"
        else:
            local_cache = ROOT / "experimental_cache" / "approximate-v1"
            self.provisional_cache_dir = local_cache if local_cache.is_dir() else None
        self._explicit_stop_file = stop_file is not None
        self.stop_file = (
            Path(stop_file)
            if stop_file is not None
            else Path(tempfile.gettempdir()) / f"roomsync-stop-{os.getpid()}-{uuid.uuid4().hex}.flag"
        )
        self.log_file = Path(log_file) if log_file is not None else None
        self.python_exe = Path(python_exe) if python_exe is not None else _resolve_python_exe()
        self.process: subprocess.Popen | None = None
        self._job_kernel = None
        self._job_handle = None
        self._log_handle = None
        self._lock = threading.Lock()
        self._stopped = False

    def _open_log(self):
        if self.log_file is None:
            return subprocess.DEVNULL
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.log_file.exists() and self.log_file.stat().st_size > 2 * 1024 * 1024:
                backup = self.log_file.with_suffix(".log.1")
                backup.unlink(missing_ok=True)
                self.log_file.replace(backup)
        except OSError:
            pass
        self._log_handle = self.log_file.open("a", encoding="utf-8", buffering=1)
        self._log_handle.write(f"\n--- RoomSync Desktop session started ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n")
        return self._log_handle

    def build_command(self) -> list[str]:
        cmd = [
            str(self.python_exe),
            "-u",
            "-m",
            "roomsync.engine.autopilot",
            "--state-api-port",
            str(self.port),
            "--stop-file",
            str(self.stop_file),
        ]
        if self.dry_run:
            cmd.append("--dry-run")
        if self.preferences_file is not None:
            cmd.extend(["--preferences-file", str(self.preferences_file)])
        if self.provisional_cache_dir is not None:
            cmd.extend(["--provisional-cache-dir", str(self.provisional_cache_dir)])
        return cmd

    def start(self) -> subprocess.Popen:
        with self._lock:
            if self.process is not None:
                return self.process
            if self._explicit_stop_file and self.stop_file.exists():
                raise FileExistsError(f"Stop-request path already exists: {self.stop_file}")
            if not self._explicit_stop_file:
                self.stop_file.unlink(missing_ok=True)
            self._stopped = False
            stdout_target = self._open_log()
            flags = CREATE_NO_WINDOW if os.name == "nt" else 0
            self.process = subprocess.Popen(
                self.build_command(),
                cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=stdout_target,
                stderr=subprocess.STDOUT if stdout_target is not subprocess.DEVNULL else subprocess.DEVNULL,
                creationflags=flags,
            )
            self._job_kernel, self._job_handle = _create_supervisor_job(self.process)
            return self.process

    def _read_log_tail(self, max_chars: int = 1200) -> str:
        if self.log_file is None or not self.log_file.is_file():
            return ""
        try:
            text = self.log_file.read_text(encoding="utf-8", errors="replace").strip()
            return text[-max_chars:]
        except OSError:
            return ""

    def wait_until_ready(self, timeout_s: float = 20.0) -> dict:
        if self.process is None:
            raise RuntimeError("Autopilot process has not been started.")
        url = f"http://127.0.0.1:{self.port}/api/v1/state"
        deadline = time.monotonic() + timeout_s
        last_error: str | None = None
        mismatch_since: float | None = None
        while time.monotonic() < deadline:
            rc = self.process.poll()
            if rc is not None:
                tail = self._read_log_tail()
                detail = f"\n\nLog tail ({self.log_file}):\n{tail}" if tail else ""
                raise RuntimeError(f"RoomSync Autopilot exited during startup (code {rc}).{detail}")
            req = urllib.request.Request(url, headers={"Accept": "application/json", "Host": f"127.0.0.1:{self.port}"})
            try:
                with urllib.request.urlopen(req, timeout=0.75) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                if isinstance(payload, dict) and "schema_version" in payload:
                    pid = (payload.get("session") or {}).get("pid")
                    if _is_pid_in_tree(self.process.pid, pid):
                        return payload
                    last_error = f"Port {self.port} responded from unexpected PID {pid} (expected {self.process.pid})."
                    if mismatch_since is None:
                        mismatch_since = time.monotonic()
                    elif time.monotonic() - mismatch_since > 2.0:
                        self.stop(timeout_s=3.0)
                        raise RuntimeError(f"Port {self.port} is already in use by PID {pid}.")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                mismatch_since = None
            time.sleep(0.05)
        self.stop(timeout_s=3.0)
        raise TimeoutError(f"Timed out waiting for RoomSync State API on port {self.port}: {last_error}")

    def request_stop(self) -> None:
        try:
            self.stop_file.parent.mkdir(parents=True, exist_ok=True)
            self.stop_file.write_text(f"stop {time.time()}\n", encoding="utf-8")
        except OSError:
            pass

    def stop(self, timeout_s: float = 8.0) -> int | None:
        with self._lock:
            if self._stopped:
                return self.process.returncode if self.process is not None else None
            self._stopped = True
            proc = self.process
            rc: int | None = None
            try:
                if proc is not None:
                    if proc.poll() is None:
                        self.request_stop()
                        try:
                            rc = proc.wait(timeout=timeout_s)
                        except subprocess.TimeoutExpired:
                            proc.terminate()
                            try:
                                rc = proc.wait(timeout=2.0)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                rc = proc.wait(timeout=2.0)
                    else:
                        rc = proc.returncode
            finally:
                if self._job_handle and self._job_kernel:
                    try:
                        self._job_kernel.CloseHandle(self._job_handle)
                    except Exception:
                        pass
                    self._job_handle = None
                if self._log_handle is not None:
                    try:
                        self._log_handle.close()
                    except OSError:
                        pass
                    self._log_handle = None
                try:
                    self.stop_file.unlink(missing_ok=True)
                except OSError:
                    pass
            return rc


def _windows_desktop_dir() -> Path:
    if os.name == "nt":
        try:
            flags = CREATE_NO_WINDOW
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=flags,
                check=True,
            )
            candidate = res.stdout.strip()
            if candidate:
                return Path(candidate)
        except Exception:
            pass
    return Path.home() / "Desktop"


def _run_smoke_probe(window, loaded_event: threading.Event, outcome: dict) -> None:
    try:
        if not loaded_event.wait(12.0):
            raise TimeoutError("WebView2 window did not finish loading within 12s.")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            state = window.evaluate_js(
                "(() => { const app = document.querySelector('.app'); const st = document.querySelector('.system-status') || app; "
                "return { mounted: Boolean(app), "
                "hasRuntimeToggle: Boolean(document.querySelector('.runtime-toggle')), "
                "connection: st && st.getAttribute('data-connection'), "
                "title: document.title }; })()"
            )
            if (
                isinstance(state, dict)
                and state.get("mounted")
                and not state.get("hasRuntimeToggle")
                and state.get("connection") == "connected"
            ):
                outcome["ok"] = True
                outcome["state"] = state
                return
            time.sleep(0.1)
        raise TimeoutError("Frontend did not mount without runtime toggle and reach connection=connected within 10s.")
    except Exception as exc:
        outcome["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            window.destroy()
        except Exception:
            pass


def launch_desktop(args: argparse.Namespace) -> int:
    if os.name == "nt":
        ctypes.oledll.shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_ID)

    try:
        lock = DesktopInstanceLock()
        lock.__enter__()
    except AlreadyRunningError:
        focus_existing_window()
        return 0

    supervisor: DesktopSupervisor | None = None
    sim_process: subprocess.Popen | None = None
    sim_job: tuple = (None, None)
    try:
        ensure_frontend_dist()
        supervisor = DesktopSupervisor(
            port=args.port,
            dry_run=args.dry_run,
            preferences_file=args.preferences_file,
        )
        supervisor.start()
        supervisor.wait_until_ready(timeout_s=20.0)

        if getattr(args, "simulator", False) and not getattr(args, "smoke_test", False):
            sim_port = int(getattr(args, "simulator_port", 8766) or 8766)
            if sim_port == supervisor.port:
                sim_port = supervisor.port + 1
            sim_cmd = [
                str(supervisor.python_exe),
                "-u",
                "-m",
                "roomsync.simulator.server",
                "--mode",
                "live",
                "--port",
                str(sim_port),
                "--app-url",
                f"http://127.0.0.1:{supervisor.port}",
            ]
            flags = CREATE_NO_WINDOW if os.name == "nt" else 0
            sim_process = subprocess.Popen(
                sim_cmd,
                cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            sim_job = _create_supervisor_job(sim_process)

        url = f"http://127.0.0.1:{supervisor.port}/"
        smoke_test = bool(getattr(args, "smoke_test", False))
        headless = bool(getattr(args, "headless", False))
        if smoke_test and headless:
            with urllib.request.urlopen(url, timeout=5) as resp:
                html = resp.read().decode("utf-8")
                if resp.status != 200 or "RoomSync" not in html or "/assets/" not in html:
                    raise RuntimeError("UI index failed headless smoke verification.")
            with urllib.request.urlopen(f"{url}api/v1/state", timeout=5) as resp:
                state = json.loads(resp.read().decode("utf-8"))
                if resp.status != 200 or state.get("schema_version") != 1:
                    raise RuntimeError("State API failed headless smoke verification.")
            exit_code = supervisor.stop(timeout_s=8.0)
            if exit_code != 0:
                raise RuntimeError(f"Autopilot exited with non-zero code {exit_code}.")
            print(
                json.dumps(
                    {
                        "smoke_test": "ok",
                        "mode": "headless",
                        "port": supervisor.port,
                        "autopilot_exit_code": exit_code,
                    }
                ),
                flush=True,
            )
            return 0

        import webview

        from roomsync.desktop.window_frame import install_window_controls

        APP_HOME.mkdir(parents=True, exist_ok=True)
        WEBVIEW_STORAGE_PATH.mkdir(parents=True, exist_ok=True)
        window = webview.create_window(
            WINDOW_TITLE,
            url=url,
            width=1280,
            height=860,
            min_size=(960, 640),
            hidden=smoke_test,
            background_color="#101218",
        )
        install_window_controls(window)
        window.events.closing += lambda: supervisor.request_stop()
        window.events.closed += lambda: supervisor.request_stop()

        smoke_outcome: dict = {}
        start_kwargs = dict(
            gui="edgechromium",
            private_mode=False,
            storage_path=str(WEBVIEW_STORAGE_PATH),
            icon=str(ICON_PATH) if ICON_PATH.is_file() else None,
        )
        if smoke_test:
            loaded_event = threading.Event()
            window.events.loaded += loaded_event.set
            webview.start(_run_smoke_probe, (window, loaded_event, smoke_outcome), **start_kwargs)
        else:
            webview.start(**start_kwargs)

        exit_code = supervisor.stop(timeout_s=8.0)
        if smoke_test:
            if not smoke_outcome.get("ok"):
                raise RuntimeError(smoke_outcome.get("error", "Desktop smoke test failed."))
            print(
                json.dumps(
                    {
                        "smoke_test": "ok",
                        "port": supervisor.port,
                        "autopilot_exit_code": exit_code,
                        "ui": smoke_outcome.get("state"),
                    }
                ),
                flush=True,
            )
        return 0
    except Exception as exc:
        detail = traceback.format_exc()
        try:
            DEFAULT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with DEFAULT_LOG_PATH.open("a", encoding="utf-8") as stream:
                stream.write(f"\n[desktop error] {detail}\n")
        except OSError:
            pass
        if getattr(args, "smoke_test", False):
            raise
        _show_error_dialog(f"Failed to launch RoomSync:\n\n{exc}\n\nDetails logged to:\n{DEFAULT_LOG_PATH}")
        return 1
    finally:
        if sim_process is not None:
            try:
                if sim_process.poll() is None:
                    sim_process.terminate()
                    try:
                        sim_process.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        sim_process.kill()
            except OSError:
                pass
        if sim_job[1] and sim_job[0]:
            try:
                sim_job[0].CloseHandle(sim_job[1])
            except OSError:
                pass
        if supervisor is not None:
            supervisor.stop(timeout_s=8.0)
        lock.__exit__(None, None, None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Launch the RoomSync Windows desktop application.")
    parser.add_argument(
        "--port", type=int, default=8765, help="Loopback State API port (default: 8765, 0 for ephemeral)."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Run Autopilot with simulated fixtures (no BLE/UDP output)."
    )
    parser.add_argument(
        "--simulator",
        action="store_true",
        help="Also launch the Photorealistic Bedroom Simulator mirrored live to this app.",
    )
    parser.add_argument(
        "--simulator-port", type=int, default=8766, help="HTTP port for the Bedroom Simulator sidecar (default: 8766)."
    )
    parser.add_argument(
        "--preferences-file",
        type=Path,
        default=DEFAULT_PREFERENCES_PATH,
        help="JSON file used to remember Autopilot UI preferences.",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Verify live UI mount and clean shutdown in a hidden window, then exit.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run --smoke-test without creating a WebView2 window (for headless CI runners).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not 0 <= args.port <= 65535:
        raise ValueError("Port must be between 0 and 65535.")
    return launch_desktop(args)


if __name__ == "__main__":
    raise SystemExit(main())
