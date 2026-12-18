import ctypes as ct
import unittest
from ctypes import wintypes as wt
from unittest.mock import Mock

from roomsync.window_frame import _Caption, _WindowPos


class WindowFrameTests(unittest.TestCase):
    def setUp(self):
        self.frame = object.__new__(_Caption)
        self.frame.user = Mock()
        self.frame.user.IsZoomed.return_value = False
        self.frame.comctl = Mock()
        self.frame.hwnd = 1
        self.frame._restoring = None

    def test_caption_respects_maximized_border(self):
        def native_frame(hwnd, msg, wp, lp):
            rect = wt.RECT.from_address(lp)
            rect.left += 8
            rect.top += 31
            return 0

        self.frame.comctl.DefSubclassProc.side_effect = native_frame
        for maximized, top in [(False, 1), (True, 8)]:
            self.frame.user.IsZoomed.return_value = maximized
            rect = wt.RECT(-100, -50, 1000, 600)
            self.frame._message(1, 0x83, 1, ct.addressof(rect), 1, 0)
            self.assertEqual((rect.left, rect.top), (-92, -50 + top))

    def test_restore_does_not_grow_by_caption_height(self):
        self.frame._caption_height = 30
        restored = _WindowPos(width=1266, height=780, flags=0x8000)
        resize = _WindowPos(width=1266, height=810)

        def native_resize(hwnd, msg, wp, lp):
            if msg == 0x47:
                self.frame._message(1, 0x46, 0, ct.addressof(resize), 1, 0)
            return 0

        self.frame.comctl.DefSubclassProc.side_effect = native_resize
        self.frame._message(1, 0x47, 0, ct.addressof(restored), 1, 0)
        self.assertEqual(resize.height, 780)
        # A user's subsequent resize to the same dimensions must still work.
        resize.height = 810
        self.frame._message(1, 0x46, 0, ct.addressof(resize), 1, 0)
        self.assertEqual(resize.height, 810)
