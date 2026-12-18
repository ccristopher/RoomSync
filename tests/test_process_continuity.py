"""Deterministic tests; actual Cider/stall/reference evidence lives in reports."""
from array import array
import ctypes as C
from dataclasses import replace
import unittest
from unittest.mock import patch

from roomsync.audio_diagnose import AudioPacket
from roomsync.capture_timeline import SampleTimeline
from roomsync.feature_recorder import SongFeatureProfile
from roomsync.process_continuity import (
    ProcessSource,ProcessAudioPacket,ProcessQpcContinuity,ProcessContinuityError,ProcessQpcCapture,
    TICKS_PER_SECOND,SENTINEL)
from roomsync.process_loopback import Process


def source(): return ProcessSource('capture-A',10,134000000000000000)


def packet(index=0,frames=480,**changes):
    return replace(ProcessAudioPacket(array('f',[.1])*frames,source(),
        1_000_000_000_000+index*100000,0,0,100000.02+index*.01),**changes)


class ContinuityTests(unittest.TestCase):
    def assert_rejected(self,packets,code):
        validator=ProcessQpcContinuity(source())
        with self.assertRaises(ProcessContinuityError) as error:
            for value in packets:validator.accept(value)
        self.assertEqual(error.exception.code,code)
        self.assertEqual(validator.evidence()['failure'],code)
        return validator

    def test_raw_zero_positions_preserved_and_logical_offsets_separate(self):
        validator=ProcessQpcContinuity(source())
        first,second=validator.accept(packet()),validator.accept(packet(1))
        self.assertEqual(first.stream_frame_offset,0)
        self.assertEqual(second.stream_frame_offset,480)
        self.assertEqual(second.packet.device_position_raw,0)
        self.assertEqual(second.packet.qpc_100ns,1_000_000_100_000)
        self.assertFalse(hasattr(second.packet,'device_position'))

    def test_variable_frame_counts_use_actual_previous_duration(self):
        validator=ProcessQpcContinuity(source());offset=0
        for frames in (48,432,960,240,240):
            span=validator.accept(packet(frames=frames,qpc_100ns=1_000_000_000_000+offset*TICKS_PER_SECOND//48000))
            self.assertEqual(span.stream_frame_offset,offset);offset+=frames
        self.assertEqual(validator.frames,1920)

    def test_integer_rounding_with_one_frame_packets_is_allowed(self):
        validator=ProcessQpcContinuity(source())
        for offset in range(1000):
            validator.accept(packet(frames=1,qpc_100ns=1_000_000_000_000+round(offset*TICKS_PER_SECOND/48000)))
        self.assertLessEqual(validator.evidence()['max_cumulative_residual_100ns'],1)

    def test_missing_packet_detected_without_glitch_flag(self):
        self.assert_rejected([packet(),packet(2)],'qpc_gap_or_overlap')

    def test_qpc_failure_diagnostics_preserve_signed_mismatch(self):
        for observed, residual in ((1_000_000_200_000, 100000),
                                   (1_000_000_050_000, -50000)):
            validator=self.assert_rejected([packet(),packet(qpc_100ns=observed)],'qpc_gap_or_overlap')
            diagnostic=validator.evidence()['qpc_failure_diagnostic']
            self.assertEqual(diagnostic['expected_qpc_100ns'],1_000_000_100_000)
            self.assertEqual(diagnostic['observed_qpc_100ns'],observed)
            self.assertEqual(diagnostic['signed_residual_100ns'],residual)
            self.assertEqual(diagnostic['packet_frames'],480)
            self.assertEqual(diagnostic['flags'],0)
            self.assertEqual(diagnostic['tolerance_100ns'],1)
            self.assertEqual(validator.packets,1)
            with self.assertRaises(ProcessContinuityError): validator.accept(packet(1))
            self.assertEqual(validator.evidence()['qpc_failure_diagnostic'],diagnostic)

    def test_one_missing_sample_is_not_hidden_by_tolerance(self):
        self.assert_rejected([packet(frames=479),packet(1)],'qpc_gap_or_overlap')

    def test_duplicate_timestamp_is_rejected(self):
        self.assert_rejected([packet(),packet()],'repeated_or_backward_qpc')

    def test_reordered_packets_are_rejected(self):
        self.assert_rejected([packet(),packet(2),packet(1)],'qpc_gap_or_overlap')

    def test_backward_timestamp_is_rejected(self):
        self.assert_rejected([packet(1),packet()],'repeated_or_backward_qpc')

    def test_overlap_with_strictly_increasing_qpc_is_rejected(self):
        self.assert_rejected([packet(),packet(1,qpc_100ns=1_000_000_050_000)],'qpc_gap_or_overlap')

    def test_accumulating_one_tick_per_packet_drift_is_rejected(self):
        self.assert_rejected([packet(),packet(1,qpc_100ns=1_000_000_100_001),
            packet(2,qpc_100ns=1_000_000_200_002)],'cumulative_qpc_drift')

    def test_discontinuity_flag_is_fatal_including_first_packet(self):
        for flags in (1,3,5,7):
            self.assert_rejected([packet(flags=flags)],'timestamp_error_flag' if flags & 4 else 'discontinuity_flag')

    def test_timestamp_error_flag_is_fatal(self):
        self.assert_rejected([packet(),packet(1,flags=4)],'timestamp_error_flag')

    def test_unknown_flags_are_rejected(self):
        self.assert_rejected([packet(flags=8)],'unknown_buffer_flags')

    def test_acquired_silence_counts_and_absent_packet_does_not(self):
        validator=ProcessQpcContinuity(source())
        validator.accept(packet(samples=array('f',[0.])*480,flags=2))
        self.assertEqual(validator.frames,480)
        self.assertEqual(validator.silent_packets,1)
        self.assertEqual(validator.evidence()['state'],'qpc-consistent-delivery')

    def test_silent_flag_cannot_accompany_nonzero_samples(self):
        self.assert_rejected([packet(flags=2)],'silent_flag_pcm_not_zero')

    def test_empty_and_nonfinite_pcm_are_rejected(self):
        for values in (array('f'),array('f',[float('nan')]),array('f',[float('inf')])):
            self.assert_rejected([packet(samples=values)],'empty_or_nonfinite_pcm')

    def test_invalid_timestamps_are_rejected(self):
        for value in (0,-1,1.,True,None,float('nan'),SENTINEL):
            self.assert_rejected([packet(qpc_100ns=value)],'invalid_timestamp')
        self.assert_rejected([packet(receipt_perf_s=float('nan'))],'invalid_timestamp')

    def test_changed_epoch_pid_creation_or_format_rejected(self):
        for changes in (dict(capture_epoch='capture-B'),dict(target_pid=11),
                        dict(creation_filetime_100ns=134000000000000001),dict(sample_rate_hz=44100),
                        dict(channels=1),dict(loopback_mode='exclude-target-process-tree')):
            self.assert_rejected([packet(),packet(1,source=replace(source(),**changes))],
                                 'source_or_capture_epoch_changed')

    def test_unsupported_start_source_is_not_promoted(self):
        for changes in (dict(timing_mode='endpoint'),dict(sample_rate_hz=44100),dict(channels=1),
                        dict(capture_epoch=''),dict(target_pid=0),dict(creation_filetime_100ns=0)):
            with self.assertRaises(ProcessContinuityError):ProcessQpcContinuity(replace(source(),**changes))

    def test_nonzero_device_positions_require_a_different_explicit_mode(self):
        self.assert_rejected([packet(device_position_raw=480)],'unexpected_device_position_mode')

    def test_failure_is_latched_and_no_frames_are_filled(self):
        validator=self.assert_rejected([packet(),packet(2)],'qpc_gap_or_overlap')
        with self.assertRaises(ProcessContinuityError):validator.accept(packet(1))
        self.assertEqual(validator.frames,480)

    def test_delayed_receipt_does_not_destroy_contiguous_delivered_pcm(self):
        validator=ProcessQpcContinuity(source())
        validator.accept(packet())
        validator.accept(packet(1,receipt_perf_s=100002.))
        self.assertEqual(validator.frames,960)

    def test_reset_must_start_a_new_take(self):
        self.assert_rejected([packet(),packet(1,qpc_100ns=1)],'repeated_or_backward_qpc')

    def test_undetectable_retimestamped_content_loss_is_not_certified(self):
        validator=ProcessQpcContinuity(source())
        validator.accept(packet())
        # Deliberately replace content while keeping plausible native metadata.
        # Metadata-only continuity cannot detect this and must not claim it can.
        validator.accept(packet(1,samples=array('f',[.7])*480))
        report=validator.evidence()
        self.assertEqual(report['state'],'qpc-consistent-delivery')
        self.assertFalse(report['complete_song_certified'])
        self.assertFalse(report['automatic_acquisition_approved'])

    def test_missing_unobserved_tail_is_not_a_completeness_certificate(self):
        validator=ProcessQpcContinuity(source());validator.accept(packet())
        self.assertFalse(validator.evidence()['complete_song_certified'])
        self.assertEqual(ProcessQpcContinuity(source()).evidence()['state'],'empty')

    def test_original_endpoint_validator_still_uses_genuine_device_positions(self):
        profile=SongFeatureProfile(duration_s=.02)
        bins=[];mapper=SampleTimeline(profile,1.,lambda i,s:bins.append((i,len(s))))
        mapper.ingest(AudioPacket([.1]*480,1000,1.))
        mapper.ingest(AudioPacket([.1]*480,1480,1.01))
        self.assertEqual(bins,[(0,960)])
        self.assertFalse(profile.integrity.get('errors'))


class NativeDecoderSimulationTests(unittest.TestCase):
    """Fake COM functions only. SILENT+NULL is separate from native observations."""
    def capture(self,flags=2,write_device=True,write_qpc=True,data_values=None):
        capture=ProcessQpcCapture(Process(10,1,'fake','not-a-native-session'))
        capture._started=True;capture.source=source();capture._p_capture_client=C.c_void_p(1)
        capture._check_target=lambda:None
        capture._get_packet_size_fn=lambda this,output:(C.cast(output,C.POINTER(C.c_uint)).__setitem__(0,2) or 0)
        self.released=[]
        def get_buffer(this,data,frames,flag_output,device,qpc):
            C.cast(frames,C.POINTER(C.c_uint))[0]=2
            C.cast(flag_output,C.POINTER(C.c_ulong))[0]=flags
            if write_device:C.cast(device,C.POINTER(C.c_uint64))[0]=0
            if write_qpc:C.cast(qpc,C.POINTER(C.c_uint64))[0]=1_000_000_000_000
            if data_values is not None:
                self.native_data=(C.c_float*4)(*data_values)
                C.cast(data,C.POINTER(C.POINTER(C.c_float)))[0]=C.cast(self.native_data,C.POINTER(C.c_float))
            return 0
        capture._get_buffer_fn=get_buffer
        capture._release_buffer_fn=lambda this,frames:(self.released.append(frames) or 0)
        return capture

    def test_silent_null_buffer_yields_only_native_acquired_frame_count(self):
        capture=self.capture();p=capture.read_timed_packet()
        self.assertEqual(list(p.samples),[0.,0.]);self.assertEqual(p.flags,2)
        self.assertEqual(p.device_position_raw,0);self.assertEqual(self.released,[2])

    def test_stereo_decoder_and_raw_integer_timestamp_are_preserved(self):
        p=self.capture(flags=0,data_values=[.2,.4,.6,.8]).read_timed_packet()
        self.assertAlmostEqual(p.samples[0],.3,places=6)
        self.assertAlmostEqual(p.samples[1],.7,places=6)
        self.assertEqual(p.qpc_100ns,1_000_000_000_000)

    def test_native_buffer_is_released_before_python_decoding(self):
        capture=self.capture(flags=0,data_values=[.2,.4,.6,.8])
        def release(this,frames):
            self.released.append(frames)
            # The engine may reuse this memory as soon as ReleaseBuffer returns.
            for i in range(4):self.native_data[i]=99.
            return 0
        capture._release_buffer_fn=release
        def decode(*args,**kwargs):
            self.assertEqual(self.released,[2])
            return array(*args,**kwargs)
        with patch('roomsync.process_continuity.array',side_effect=decode):
            packet=capture.read_timed_packet()
        self.assertAlmostEqual(packet.samples[0],.3,places=6)
        self.assertAlmostEqual(packet.samples[1],.7,places=6)

    def test_null_without_silent_is_rejected_and_buffer_released(self):
        capture=self.capture(flags=0)
        with self.assertRaises(ProcessContinuityError):capture.read_timed_packet()
        self.assertEqual(self.released,[2])

    def test_unwritten_timestamp_output_is_rejected_and_latched(self):
        for values in (dict(write_device=False),dict(write_qpc=False)):
            capture=self.capture(**values)
            with self.assertRaises(ProcessContinuityError):capture.read_timed_packet()
            with self.assertRaises(ProcessContinuityError):capture.read_timed_packet()
            self.assertEqual(self.released,[2])

    def test_legacy_untimed_read_is_explicitly_refused(self):
        with self.assertRaises(ProcessContinuityError):self.capture().read_packet()

    def test_native_failure_is_latched_even_if_caller_retries(self):
        capture=self.capture()
        capture._get_packet_size_fn=lambda *args:-1
        with self.assertRaises(ProcessContinuityError):capture.read_timed_packet()
        capture._get_packet_size_fn=lambda *args:0
        with self.assertRaises(ProcessContinuityError) as error:capture.read_timed_packet()
        self.assertEqual(error.exception.code,'get_packet_size_failed')

    def test_thread_affinity_is_required_for_native_packet_access(self):
        capture=self.capture()
        capture._owner_thread=-1
        capture._check_target=lambda:ProcessQpcCapture._check_target(capture)
        with self.assertRaises(ProcessContinuityError) as error:capture.read_timed_packet()
        self.assertEqual(error.exception.code,'capture_thread_changed')


if __name__=='__main__':unittest.main()
