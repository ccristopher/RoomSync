import unittest
from unittest.mock import Mock
from roomsync.audio_diagnose import AudioPacket
from roomsync.feature_recorder import SongFeatureRecorder
from roomsync.cider import CiderTrack

class TestCaptureBoundaries(unittest.TestCase):
    def track(self, state, pos):
        return CiderTrack(title='Test', artist='Artist', album='Album', track_id='1',
                          state=state, current_time_s=pos, duration_ms=1000)

    def test_armed_start_retains_acquired_packets_before_playing_poll(self):
        capture=Mock(sample_rate=1000,is_active=True)
        capture.read_timed_packet.side_effect=[AudioPacket([0.]*20,0,100),None,
                                               AudioPacket([0.]*980,20,100.02),None]
        r=SongFeatureRecorder(wasapi_capture=capture)
        r._startup_history_seconds=.5
        r.process_step(self.track('paused',0),now_perf=100.02)
        r.process_step(self.track('playing',.04),now_perf=100.04)
        self.assertTrue(r.current_profile.validate_completeness().is_valid)

    def test_natural_end_drains_real_final_packet(self):
        capture=Mock(sample_rate=1000,is_active=True)
        capture.read_timed_packet.side_effect=[AudioPacket([0.]*980,0,100),None,
                                               AudioPacket([0.]*20,980,100.98),None]
        r=SongFeatureRecorder(wasapi_capture=capture)
        r.process_step(self.track('playing',0),now_perf=100)
        r.process_step(self.track('stopped',1),now_perf=101)
        self.assertTrue(r.current_profile.validate_completeness().is_valid)

    def test_natural_end_cannot_invent_absent_tail(self):
        r=SongFeatureRecorder()
        r.process_step(self.track('playing',0),[0.]*47040,now_perf=100)
        r.process_step(self.track('stopped',1),[],now_perf=101)
        self.assertFalse(r.current_profile.validate_completeness().is_valid)
