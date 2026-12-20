"""Extend the Windows client area into the caption, keeping the sizing frame."""

from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
import logging
import sys


def install_window_controls(window):
    if sys.platform != "win32":
        return

    # Loaded lazily so importing the desktop supervisor doesn't initialize .NET.
    frame = None
    prepared = False

    def prepare():
        view = window.native.webview

        def ready(sender, args):
            nonlocal prepared
            if not args.IsSuccess:
                return
            try:
                # WebView2 reads this setting at navigation time.
                core = sender.CoreWebView2
                core.Settings.IsNonClientRegionSupportEnabled = True
                core.WindowCloseRequested += close_requested
                prepared = bool(core.Settings.IsNonClientRegionSupportEnabled)
            except Exception:
                logging.exception("Retaining the standard Windows title bar")

        def close_requested(sender, args):
            if frame is not None and sender.Source.rstrip("/") == window.original_url.rstrip("/"):
                window.native.Close()

        view.CoreWebView2InitializationCompleted += ready

    window.events.before_show += prepare

    def window_control(action):
        nonlocal frame
        from System import Action

        result = None

        def dispatch():
            nonlocal frame, result
            try:
                form = window.native
                core = form.webview.CoreWebView2
                if core.Source.rstrip("/") != window.original_url.rstrip("/"):
                    return
                if frame is None:
                    if not prepared or action not in ("dark", "light"):
                        return
                    frame = _Caption(form.Handle.ToInt64())
                result = frame.command(action)
                if action in ("dark", "light"):
                    from System.Drawing import ColorTranslator

                    # Match the header across the native top resize strip.
                    form.BackColor = ColorTranslator.FromHtml("#15161a" if action == "dark" else "#f2f0ec")
                # Leave the upper sizing strip to Windows instead of WebView2.
                if action in ("dark", "light", "state"):
                    from System.Windows.Forms import Padding

                    inset = 0 if result else max(4, round(5 * form.DeviceDpi / 96))
                    frame.top_inset = inset
                    if form.Padding.Top != inset:
                        form.Padding = Padding(0, inset, 0, 0)
            except Exception:
                logging.exception("RoomSync window controls unavailable")

        window.native.Invoke(Action(dispatch))
        return result

    window.expose(window_control)


class _WindowPos(ct.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("after", wt.HWND),
        ("x", ct.c_int),
        ("y", ct.c_int),
        ("width", ct.c_int),
        ("height", ct.c_int),
        ("flags", wt.UINT),
    ]


class _Caption:
    def __init__(self, hwnd):
        self.hwnd = hwnd
        self._restoring = None
        self._caption_height = 0
        self.user = ct.WinDLL("user32", use_last_error=True)
        self.comctl = ct.WinDLL("comctl32", use_last_error=True)
        self.top_inset = 0
        self.user.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
        self.user.IsZoomed.argtypes = [wt.HWND]
        self.user.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        self.user.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT]
        args = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        callback = ct.WINFUNCTYPE(ct.c_ssize_t, *args, ct.c_size_t, ct.c_size_t)
        self.comctl.DefSubclassProc.argtypes = args
        self.comctl.DefSubclassProc.restype = ct.c_ssize_t
        self.comctl.SetWindowSubclass.argtypes = [wt.HWND, callback, ct.c_size_t, ct.c_size_t]
        self.comctl.RemoveWindowSubclass.argtypes = [wt.HWND, callback, ct.c_size_t]
        self.proc = callback(self._message)
        if not self.comctl.SetWindowSubclass(hwnd, self.proc, 1, 0):
            raise ct.WinError(ct.get_last_error())
        # SWP_FRAMECHANGED without moving, resizing, activating or reordering.
        if not self.user.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x37):
            self.comctl.RemoveWindowSubclass(hwnd, self.proc, 1)
            raise ct.WinError(ct.get_last_error())

    def _message(self, hwnd, msg, wp, lp, subclass_id, ref):
        default = self.comctl.DefSubclassProc
        if msg == 0x0084:  # WM_NCHITTEST
            hit = default(hwnd, msg, wp, lp)
            # Only the uncovered padding reaches the form. The WebView handles
            # the header and all interactive content below this strip.
            if hit == 1 and not self.user.IsZoomed(hwnd):
                rect = wt.RECT()
                if self.user.GetWindowRect(hwnd, ct.byref(rect)):
                    y = ct.c_short(lp >> 16).value - rect.top
                    if 0 <= y <= self.top_inset:
                        return 12  # HTTOP
            return hit
        if msg == 0x0083 and lp:  # WM_NCCALCSIZE starts with a RECT in both forms.
            rect = wt.RECT.from_address(lp)
            left, top = rect.left, rect.top
            default(hwnd, msg, wp, lp)
            # Retain the current DPI's frame inset, including when maximized.
            original_top = rect.top
            # Leave the native top border visible, but no remnants of the title.
            rect.top = top + (rect.left - left if self.user.IsZoomed(hwnd) else 1)
            self._caption_height = original_top - rect.top
            return 0
        if msg == 0x0047:  # WM_WINDOWPOSCHANGED
            pos = _WindowPos.from_address(lp)
            if pos.flags & 0x8000:  # SWP_STATECHANGED
                self._restoring = (pos.width, pos.height)
                try:
                    return default(hwnd, msg, wp, lp)
                finally:
                    self._restoring = None
        if msg == 0x0046 and self._restoring:  # WM_WINDOWPOSCHANGING
            # WinForms tries to add the removed caption back to the restored
            # client height during this same Windows state change.
            pos = _WindowPos.from_address(lp)
            width, height = self._restoring
            if pos.width == width and pos.height == height + self._caption_height:
                pos.height = height
        if msg == 0x0082:  # WM_NCDESTROY
            self.comctl.RemoveWindowSubclass(hwnd, self.proc, subclass_id)
        return default(hwnd, msg, wp, lp)

    def command(self, action):
        maximized = bool(self.user.IsZoomed(self.hwnd))
        commands = {"minimize": 0xF020, "maximize": 0xF120 if maximized else 0xF030}
        if action in commands:
            # WM_SYSCOMMAND preserves Windows' restore placement.
            self.user.PostMessageW(self.hwnd, 0x0112, commands[action], 0)
        return maximized
