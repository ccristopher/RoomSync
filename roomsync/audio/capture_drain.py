"""Experimental event-driven native owner thread; unchanged process/QPC API.

No network, logging, FFTs or certification in the native drain. Queue overflow
is fatal. All COM operations and retained native handles stay on one thread.
"""

from __future__ import annotations

import multiprocessing
import queue
import threading
import time

from roomsync.audio.continuity import ProcessQpcCapture


class EventPacketDrain:
    def __init__(self, root, *, capacity=400, factory=ProcessQpcCapture):
        if not 1 <= capacity <= 400:
            raise ValueError("packet_queue_capacity_bound")
        self.root, self.factory = root, factory
        self.items = queue.Queue(maxsize=capacity)
        self.ready = threading.Event()
        self.stopped = threading.Event()
        self.failure = None
        self.thread = threading.Thread(target=self._run, name="experimental-native-drain", daemon=True)
        self.metrics = dict(
            strategy="dedicated-native-event-owner-v1",
            queue_capacity_packets=capacity,
            native_buffer_frames=None,
            packets=0,
            max_queue_packets=0,
            max_batch_packets=0,
            max_read_s=0.0,
            max_wake_interval_s=0.0,
            min_receipt_age_s=None,
            max_receipt_age_s=None,
        )
        self.metrics["max_native_buffer_hold_s"] = 0.0

    def _run(self):
        capture = None
        last_wake = time.perf_counter()
        mmcss_handle = None
        try:
            try:
                import ctypes
                from ctypes import wintypes as W

                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.GetCurrentThread.restype = ctypes.c_void_p
                kernel.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
                kernel.SetThreadPriority.restype = W.BOOL
                prio_ok = kernel.SetThreadPriority(kernel.GetCurrentThread(), 2)
                self.metrics["thread_priority_boosted"] = bool(prio_ok)
                avrt = ctypes.WinDLL("avrt", use_last_error=True)
                avrt.AvSetMmThreadCharacteristicsW.argtypes = [W.LPCWSTR, ctypes.POINTER(W.DWORD)]
                avrt.AvSetMmThreadCharacteristicsW.restype = ctypes.c_void_p
                task_idx = W.DWORD(0)
                mmcss_handle = avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task_idx))
                self.metrics["mmcss_enabled"] = bool(mmcss_handle)
            except Exception:
                pass
            capture = self.factory(self.root)
            capture.start()
            self.metrics["native_buffer_frames"] = capture.buffer_frames
            self.ready.set()
            while not self.stopped.is_set():
                result = capture._kernel.WaitForSingleObject(capture._event, 50)
                if result not in (0, 258):
                    raise RuntimeError("native_event_wait_failed")
                now = time.perf_counter()
                self.metrics["max_wake_interval_s"] = max(self.metrics["max_wake_interval_s"], now - last_wake)
                last_wake = now
                batch = 0
                while not self.stopped.is_set():
                    started = time.perf_counter()
                    packet = capture.read_timed_packet()
                    self.metrics["max_read_s"] = max(self.metrics["max_read_s"], time.perf_counter() - started)
                    self.metrics["max_native_buffer_hold_s"] = getattr(capture, "max_native_buffer_hold_s", 0.0)
                    if packet is None:
                        break
                    # Never block a WASAPI drain behind a slower consumer.
                    self.items.put_nowait(packet)
                    batch += 1
                    self.metrics["packets"] += 1
                    self.metrics["max_queue_packets"] = max(self.metrics["max_queue_packets"], self.items.qsize())
                    age = packet.receipt_perf_s - packet.qpc_100ns / 10_000_000
                    lo, hi = self.metrics["min_receipt_age_s"], self.metrics["max_receipt_age_s"]
                    self.metrics["min_receipt_age_s"] = age if lo is None else min(lo, age)
                    self.metrics["max_receipt_age_s"] = age if hi is None else max(hi, age)
                self.metrics["max_batch_packets"] = max(self.metrics["max_batch_packets"], batch)
        except Exception as exc:
            self.failure = (
                "native_packet_queue_overflow"
                if isinstance(exc, queue.Full)
                else getattr(exc, "code", type(exc).__name__)
            )
        finally:
            if mmcss_handle:
                try:
                    avrt.AvRevertMmThreadCharacteristics.argtypes = [ctypes.c_void_p]
                    avrt.AvRevertMmThreadCharacteristics.restype = W.BOOL
                    avrt.AvRevertMmThreadCharacteristics(mmcss_handle)
                except Exception:
                    pass
            try:
                if capture is not None:
                    capture.stop()
            except Exception as exc:
                self.failure = self.failure or type(exc).__name__
            self.ready.set()

    def start(self):
        self.thread.start()
        if not self.ready.wait(7) or self.failure:
            raise RuntimeError(self.failure or "native_drain_start_timeout")

    def stop(self):
        self.stopped.set()
        if self.thread.ident is not None:
            self.thread.join(7)
        if self.thread.is_alive():
            self.failure = "native_drain_did_not_join"
        if not self.thread.is_alive():
            with self.items.mutex:
                self.items.queue.clear()
        return not self.thread.is_alive()

    def evidence(self):
        return dict(self.metrics, failure=self.failure, owner_thread_joined=not self.thread.is_alive())


def _capture_process(root, packets, stopped, status, factory):
    drain = EventPacketDrain(root, factory=factory)
    drain.items = packets
    drain.stopped = stopped
    # The broker may already have abandoned an epoch with packets in flight.
    packets.cancel_join_thread()
    try:
        drain.start()
        status.send(("ready", drain.metrics["native_buffer_frames"]))
        parent = multiprocessing.parent_process()
        while drain.thread.is_alive():
            if not parent.is_alive():
                stopped.set()
            drain.thread.join(0.5)
    except Exception as exc:
        drain.failure = drain.failure or str(exc)
        stopped.set()
        if drain.thread.ident is not None:
            drain.thread.join(7)
    finally:
        try:
            status.send(("ended", drain.evidence()))
        except (EOFError, BrokenPipeError):
            pass
        finally:
            status.close()


class IsolatedPacketDrain:
    """Give the native reader its own interpreter and a bounded IPC queue."""

    def __init__(self, root, *, factory=ProcessQpcCapture):
        context = multiprocessing.get_context("spawn")
        self.items = context.Queue(maxsize=400)
        self.stopped = context.Event()
        self.status, self.sender = context.Pipe(duplex=False)
        self.process = context.Process(
            target=_capture_process,
            args=(root, self.items, self.stopped, self.sender, factory),
            daemon=True,
            name="roomsync-native-capture",
        )
        self.metrics = {}
        self.problem = None
        self.ended = False
        self.closed = False

    def _receive(self, timeout=0):
        if self.ended:
            return False
        try:
            if not self.status.poll(timeout):
                return None
            kind, value = self.status.recv()
        except (EOFError, OSError):
            self.ended = True
            self.problem = self.problem or "native_capture_process_exited"
            return False
        if kind == "ready":
            self.metrics["native_buffer_frames"] = value
            return True
        self.metrics.update(value)
        self.ended = True
        self.problem = value["failure"]
        return False

    def start(self):
        self.process.start()
        self.sender.close()
        ready = self._receive(timeout=10)
        if ready is None:
            raise RuntimeError("native_drain_start_timeout")
        if not ready:
            raise RuntimeError(self.problem or "native_capture_process_exited")

    @property
    def failure(self):
        if not self.closed:
            self._receive()
        return self.problem

    def stop(self):
        if self.closed:
            return True
        self.stopped.set()
        if self.process.pid is not None:
            self.process.join(7)
            if self.process.is_alive():
                self.problem = "native_capture_process_stop_timeout"
                self.process.terminate()
                self.process.join(2)
            if self.process.is_alive():
                return False
            self._receive()
        self.metrics["process_exitcode"] = self.process.exitcode
        self.process.close()
        self.items.close()
        self.sender.close()
        self.status.close()
        self.closed = True
        return True

    def evidence(self):
        return dict(self.metrics, isolated_process=True, failure=self.problem)
