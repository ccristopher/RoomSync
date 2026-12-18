"""Event-owner and epoch policy tests. No native audio or HTTP."""
import threading
import time
import unittest
from types import SimpleNamespace

from roomsync.experimental_drain import EventPacketDrain, IsolatedPacketDrain
from roomsync.process_continuity import ProcessQpcContinuity, ProcessContinuityError
from roomsync.approximate_acquisition import can_restart_waiting_epoch
from tests.test_supervised_acquisition import packet


class FakeCapture:
    owners = []
    count = 8
    def __init__(self, root):
        self.left = list(range(self.count))
        self._kernel = self
        self._event = 1
        self.buffer_frames = 480
        self.owners.append(('create', threading.get_ident()))
    def start(self): self.owners.append(('start', threading.get_ident()))
    def WaitForSingleObject(self, handle, timeout):
        time.sleep(.001); return 0
    def read_timed_packet(self):
        self.owners.append(('read', threading.get_ident()))
        return packet(self.left.pop(0)) if self.left else None
    def stop(self): self.owners.append(('stop', threading.get_ident()))


class Draining(unittest.TestCase):
    def test_isolated_capture_preserves_packet_chain_and_joins(self):
        drain = IsolatedPacketDrain(None, factory=FakeCapture)
        try:
            drain.start()
            packets = [drain.items.get(timeout=2) for _ in range(8)]
            validator = ProcessQpcContinuity(packets[0].source)
            for item in packets:
                validator.accept(item)
            self.assertEqual(validator.frames, 8 * 480)
            self.assertIsNone(drain.failure)
        finally:
            self.assertTrue(drain.stop())
        self.assertEqual(drain.evidence()['process_exitcode'], 0)
        self.assertTrue(drain.evidence()['owner_thread_joined'])
        self.assertTrue(drain.stop())

    def test_isolated_reader_exit_is_reported_before_stale_audio_timeout(self):
        drain = IsolatedPacketDrain(None, factory=FakeCapture)
        try:
            drain.start()
            drain.process.terminate()
            drain.process.join(2)
            self.assertEqual(drain.failure, 'native_capture_process_exited')
            self.assertEqual(drain.failure, 'native_capture_process_exited')
        finally:
            self.assertTrue(drain.stop())

    def test_com_lifetime_and_drain_have_one_owner(self):
        FakeCapture.owners = []
        drain = EventPacketDrain(None, factory=FakeCapture)
        drain.start()
        received = [drain.items.get(timeout=1) for _ in range(8)]
        drain.stop()
        self.assertIsNone(drain.failure)
        self.assertEqual(len({owner for _,owner in FakeCapture.owners}), 1)
        self.assertNotEqual(FakeCapture.owners[0][1], threading.get_ident())
        self.assertEqual([p.qpc_100ns for p in received], sorted(p.qpc_100ns for p in received))
        validator = ProcessQpcContinuity(received[0].source)
        for p in received: validator.accept(p)
        self.assertEqual(validator.frames, 8*480)

    def test_consumer_queue_overflow_is_fatal(self):
        drain = EventPacketDrain(None, capacity=1, factory=FakeCapture)
        drain.start(); drain.thread.join(1); drain.stop()
        self.assertEqual(drain.failure, 'native_packet_queue_overflow')
        self.assertEqual(drain.metrics['packets'], 1)

    def test_omitted_packet_still_rejected_after_queue_delivery(self):
        drain = EventPacketDrain(None, factory=FakeCapture); drain.start()
        received = [drain.items.get(timeout=1) for _ in range(8)]; drain.stop()
        validator = ProcessQpcContinuity(received[0].source)
        validator.accept(received[0])
        with self.assertRaisesRegex(ProcessContinuityError, 'qpc_gap'):
            validator.accept(received[2])

    def test_factory_failure_is_reported_and_joined(self):
        def fail(root): raise ValueError('setup')
        drain = EventPacketDrain(None, factory=fail)
        with self.assertRaises(RuntimeError): drain.start()
        self.assertTrue(drain.stop())
        self.assertEqual(drain.failure, 'ValueError')

    def test_capacity_bounded(self):
        with self.assertRaises(ValueError): EventPacketDrain(None, capacity=401)


class Epochs(unittest.TestCase):
    def test_waiting_gap_can_restart(self):
        self.assertTrue(can_restart_waiting_epoch(SimpleNamespace(failure='qpc_gap_or_overlap', identity=None), 0))
    def test_selected_song_must_never_restart(self):
        self.assertFalse(can_restart_waiting_epoch(SimpleNamespace(failure='qpc_gap_or_overlap', identity=object()), 0))
    def test_only_three_retirements(self):
        self.assertFalse(can_restart_waiting_epoch(SimpleNamespace(failure='qpc_gap_or_overlap', identity=None), 3))
    def test_source_or_queue_failure_not_excused(self):
        self.assertFalse(can_restart_waiting_epoch(SimpleNamespace(failure='native_packet_queue_overflow', identity=None), 0))


class CounterObservations(unittest.TestCase):
    def armed(self):
        from roomsync.approximate_acquisition import ProvisionalAcquisition
        from tests.test_supervised_acquisition import fill, observe
        e=ProvisionalAcquisition();fill(e,0,20)
        observe(e,10.1,state='paused',duration_ms=24000)
        observe(e,10.2,duration_ms=24000)
        return e

    def test_observed_startup_clock_reanchor_is_not_a_counter_seek(self):
        from tests.test_supervised_acquisition import observe
        e=self.armed()
        for t in (10.3,10.5,10.8,11.1): observe(e,t,duration_ms=24000)
        observe(e,11.2277155,position=.580287,duration_ms=24000)
        for t in (11.4,11.8,12.1): observe(e,t,position=.580287,duration_ms=24000)
        observe(e,12.2345197,position=1.027492,duration_ms=24000)
        self.assertIsNone(e.failure)
        self.assertTrue(e.observations[-1]['clock_seek'])
        self.assertFalse(e.observations[-1]['acquisition_counter_seek'])

    def test_forward_counter_jump_rejected(self):
        from tests.test_supervised_acquisition import observe
        e=self.armed();observe(e,10.4,position=4.,duration_ms=24000)
        self.assertEqual(e.failure,'seek_or_replay')

    def test_one_hz_ending_requires_stable_next_identity(self):
        from tests.test_supervised_acquisition import observe
        e=self.armed()
        # 24s catalog; last counter 23.2, then a natural ending handoff.
        for i in range(1,24):
            observe(e,10.2+i,position=float(i)+.2,duration_ms=24000)
        observe(e,34.3,'B',position=0.,state='paused')
        self.assertIsNone(e.failure)
        self.assertIsNone(e.end_pair)
        observe(e,34.4,'B',position=0.,state='paused')
        self.assertIsNotNone(e.end_pair)
        self.assertEqual(e.terminal,'catalog-near-end-stabilized-identity-handoff')

    def test_two_second_missing_ending_still_rejected(self):
        from tests.test_supervised_acquisition import observe
        e=self.armed()
        for i in range(1,23): observe(e,10.2+i,position=float(i),duration_ms=24000)
        observe(e,33.,'B',position=0.,state='paused')
        self.assertEqual(e.failure,'ending_not_observed_close_enough_to_catalog_end')

    def test_established_cadence_stale_counter_independent_of_next_duration(self):
        from tests.test_supervised_acquisition import observe
        e=self.armed()
        for i in range(1,24): observe(e,10.2+i,position=float(i)+.2,duration_ms=24000)
        observe(e,34.3,'B',position=23.2,state='paused',duration_ms=2000)
        self.assertIsNone(e.failure)
        self.assertIsNotNone(e.pending_handoff)
        observe(e,34.4,'B',position=0.,state='paused')
        observe(e,34.5,'B',position=0.,state='paused')
        self.assertIsNone(e.failure)
        self.assertEqual(e.end_pair[1].track.current_time_s,23.2)
        self.assertTrue(any(event['kind']=='track_identity_change_observed' for event in e.events))

    def test_backward_counter_jump_rejected(self):
        from tests.test_supervised_acquisition import observe
        e=self.armed();observe(e,11.2,position=1.,duration_ms=24000)
        observe(e,11.3,position=.5,duration_ms=24000)
        self.assertEqual(e.failure,'seek_or_replay')


if __name__=='__main__':unittest.main()
