"""Deterministic one-track experiment tests; no live Cider or audio hardware."""
from array import array
from dataclasses import replace
import json
from pathlib import Path
import queue
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from roomsync.cider import CiderTrack
from roomsync.process_continuity import ProcessSource,ProcessAudioPacket
from roomsync.supervised_acquisition import AcquisitionExperiment,Observation,MetadataMonitor,analyze_evidence,run


def track(identity='A',position=0.,state='playing',duration_ms=2000,**changes):
    data=dict(title=identity,artist='Artist',album='Album',track_id=identity,duration_ms=duration_ms,
              current_time_s=position,state=state)
    return CiderTrack(**dict(data,**changes))


def observe(experiment,when,identity='A',position=0.,state='playing',**changes):
    value=Observation(when-.01,when,track(identity,position,state,**changes),position,1)
    experiment.observe(value);return value


def packet(index,source=None):
    return ProcessAudioPacket(array('f',[.1])*480,source or ProcessSource('capture',10,1000),
                              100_000_000+index*100000,0,0,10+index*.01+.012)


def fill(experiment,start,end):
    for i in range(start,end):experiment.ingest(packet(i))


class AcquisitionTests(unittest.TestCase):
    def armed(self):
        experiment=AcquisitionExperiment()
        fill(experiment,0,20)
        observe(experiment,10.1,'old',position=1.)
        observe(experiment,10.2,'A',position=0.)
        return experiment

    def test_initial_mid_song_is_not_selected(self):
        experiment=AcquisitionExperiment();fill(experiment,0,20)
        observe(experiment,10.1,position=1.)
        self.assertIsNone(experiment.identity)
        self.assertFalse(experiment.done)

    def test_natural_transition_selects_one_strong_identity(self):
        experiment=self.armed()
        self.assertEqual(experiment.identity.track_id,'A')
        self.assertEqual(experiment.events[0]['kind'],'candidate_selected')

    def test_paused_zero_then_play_is_an_observed_start(self):
        experiment=AcquisitionExperiment();fill(experiment,0,20)
        observe(experiment,10.1,state='paused');observe(experiment,10.2)
        self.assertEqual(experiment.events[0]['observed_start'],'armed-zero')

    def test_first_seen_midway_after_track_change_is_rejected(self):
        experiment=AcquisitionExperiment();fill(experiment,0,20)
        observe(experiment,10.1,'old',position=1.)
        observe(experiment,10.2,'new',position=2.)
        self.assertEqual(experiment.failure,'candidate_first_observed_midway')

    def test_complete_length_candidate_is_partial_never_certified(self):
        experiment=self.armed();fill(experiment,20,230)
        observe(experiment,11.2,position=1.)
        observe(experiment,12.2,position=2.)
        observe(experiment,12.3,'B',position=0.)
        fill(experiment,230,440)
        observe(experiment,13.3,'B',position=1.)
        observe(experiment,14.3,'B',position=2.)
        experiment.tick(14.4)
        report=experiment.report()
        self.assertEqual(report['decision'],'B_PARTIAL')
        self.assertTrue(report['levels']['continuous_packet_delivery'])
        self.assertFalse(report['levels']['independently_certified_complete_song'])
        self.assertFalse(report['automatic_generation_enabled'])
        self.assertIsNone(report['origin_evidence']['metadata_to_pcm_offset_bound_s'])
        self.assertIn('ambiguous neighboring audio',report['capture_window']['fingerprint_scope'])
        analysis=analyze_evidence(report)
        self.assertIsNone(analysis['actual_origin_confidence_interval'])
        self.assertFalse(analysis['metadata_to_pcm_offset_known'])

    def test_reported_endpoint_includes_postroll_instead_of_stopping_on_length(self):
        experiment=self.armed();fill(experiment,20,430)
        self.assertFalse(experiment.done)
        observe(experiment,12.2,position=2.,state='paused')
        experiment.tick(13.)
        self.assertFalse(experiment.done)
        observe(experiment,13.2,position=2.,state='paused')
        experiment.tick(14.3);self.assertTrue(experiment.done)
        self.assertIsNone(experiment.failure)

    def test_pause_is_disqualifying(self):
        experiment=self.armed();observe(experiment,10.4,position=.2,state='paused')
        self.assertEqual(experiment.failure,'pause_or_stop_before_end')

    def test_seek_or_replay_during_candidate_is_rejected(self):
        experiment=self.armed()
        observe(experiment,10.3,position=1.8)
        self.assertEqual(experiment.failure,'seek_or_replay')

    def test_early_skip_is_rejected(self):
        experiment=AcquisitionExperiment();fill(experiment,0,20)
        observe(experiment,10.1,'old',position=1.)
        observe(experiment,10.2,'A',duration_ms=10000)
        observe(experiment,10.4,'B')
        self.assertEqual(experiment.failure,'early_track_change_or_skip')

    def test_same_catalog_id_with_changed_version_metadata_is_rejected(self):
        experiment=self.armed();observe(experiment,10.3,album='Deluxe')
        self.assertEqual(experiment.failure,'recording_metadata_changed')

    def test_gap_and_source_restart_reject_without_padding(self):
        for value in (packet(22),packet(20,replace(packet(0).source,capture_epoch='other'))):
            experiment=self.armed();before=experiment.pcm_bytes;experiment.ingest(value)
            self.assertTrue(experiment.failure)
            self.assertEqual(experiment.pcm_bytes,before)
            self.assertFalse(experiment.report()['levels']['continuous_packet_delivery'])

    def test_preroll_is_time_bounded_before_candidate(self):
        experiment=AcquisitionExperiment(pre_roll_s=.1);fill(experiment,0,100)
        self.assertLessEqual(experiment.pcm_bytes,12*480*4)
        self.assertLessEqual(len(experiment.window),12)

    def test_pcm_and_packet_object_bounds_fail_closed(self):
        experiment=AcquisitionExperiment(pcm_limit_bytes=480*4)
        fill(experiment,0,2);self.assertEqual(experiment.failure,'pcm_memory_bound_exceeded')
        experiment=AcquisitionExperiment();experiment.packet_limit=1
        fill(experiment,0,2);self.assertEqual(experiment.failure,'packet_object_bound_exceeded')

    def test_metadata_missing_and_stale_fail_active_capture(self):
        experiment=self.armed();experiment.observe(Observation(10.3,10.31,None,error='OSError'))
        self.assertEqual(experiment.failure,'metadata_missing_or_invalid')
        experiment=self.armed();experiment.tick(12.)
        self.assertEqual(experiment.failure,'metadata_stale')

    def test_playback_rate_and_invalid_observation_times_are_rejected(self):
        experiment=self.armed()
        experiment.observe(Observation(10.3,10.31,track(),rate=float('nan')))
        self.assertEqual(experiment.failure,'playback_rate_not_one')
        json.dumps(experiment.report(),allow_nan=False)
        experiment=self.armed();experiment.observe(Observation(11.,10.,track()))
        self.assertEqual(experiment.failure,'invalid_metadata_receipt_times')

    def test_unknown_identity_never_produces_a_certificate(self):
        experiment=AcquisitionExperiment();fill(experiment,0,20)
        experiment.observe(Observation(10.1,10.11,track(track_id=None)))
        self.assertIsNone(experiment.identity)
        self.assertEqual(experiment.report()['decision'],'C_NO_GO')

    def test_invalid_transition_position_is_preserved_separately_from_validity(self):
        experiment=AcquisitionExperiment()
        observe(experiment,10.1,'next',position=269.,duration_ms=170280,state='paused')
        self.assertIsNone(experiment.observations[0]['position_s'])
        self.assertEqual(experiment.observations[0]['reported_position_raw_s'],269.)

    def test_candidate_duration_bound_is_checked(self):
        experiment=AcquisitionExperiment(max_song_s=1.);fill(experiment,0,20)
        observe(experiment,10.1,'old',position=1.)
        observe(experiment,10.2,'A')
        self.assertEqual(experiment.failure,'catalog_duration_exceeds_bound')

    def test_no_boundary_is_inferred_from_audible_pcm_or_total_length(self):
        experiment=self.armed();fill(experiment,20,500)
        report=experiment.report()
        self.assertGreater(report['capture_window']['duration_s'],2.)
        self.assertIsNone(report['end_observation_bracket'])
        self.assertFalse(report['levels']['plausible_complete_length_candidate'])

    def test_same_observations_allow_different_audio_origin_hypotheses(self):
        experiment=self.armed();fill(experiment,20,230)
        observe(experiment,11.2,position=1.)
        report=experiment.report()
        # Moving the unknown producer/PCM offset by 200 ms does not alter any
        # REST observation or native capture timestamp. Neither origin is proved.
        point=report['origin_evidence']['receipt_minus_position_min_s']
        hypotheses=(point,point-.2)
        self.assertNotEqual(*hypotheses)
        self.assertFalse(report['origin_evidence']['exact_origin_identifiable'])


class WorkerAndCleanupTests(unittest.TestCase):
    def test_metadata_queue_is_bounded_and_worker_joins(self):
        from roomsync.cider import CiderClient
        payload=json.dumps(dict(data=dict(state='playing',rate=1,time=dict(currentTime=0),
            nowPlaying=dict(name='Song',artistName='Artist',albumName='Album',durationInMillis=2000,
                            playParams=dict(id='A'))))).encode()
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,size):return payload
        client=CiderClient(token='unit-test-only',urlopen=lambda req,timeout=None:Response())
        monitor=MetadataMonitor(client,interval=.001)
        monitor.start()
        deadline=time.perf_counter()+1
        while not monitor.overflow and time.perf_counter()<deadline:time.sleep(.002)
        self.assertTrue(monitor.stop())
        self.assertTrue(monitor.overflow)
        self.assertLessEqual(monitor.items.qsize(),16)

    def test_cancelled_run_stops_capture_and_worker_without_pcm_output(self):
        events=[]
        class Capture:
            def __init__(self,root):pass
            def start(self):events.append('capture-start')
            def read_timed_packet(self):raise KeyboardInterrupt
            def stop(self):events.append('capture-stop')
        class Monitor:
            def __init__(self):
                self.thread=SimpleNamespace(ident=1);self.items=queue.Queue();self.overflow=False
            def start(self):events.append('worker-start')
            def stop(self):events.append('worker-stop');return True
        with tempfile.TemporaryDirectory() as directory:
            output=Path(directory)/'evidence.json'
            with patch('roomsync.supervised_acquisition.process_snapshot',return_value=[]),\
                 patch('roomsync.supervised_acquisition.select_cider_tree',return_value=(object(),())),\
                 patch('roomsync.supervised_acquisition.ProcessQpcCapture',Capture),\
                 patch('roomsync.supervised_acquisition.MetadataMonitor',Monitor),patch('builtins.print'):
                result=run(output)
            self.assertEqual(result['failure'],'cancelled')
            self.assertTrue(result['metadata_worker_joined'])
            self.assertEqual(set(events),{'capture-start','capture-stop','worker-start','worker-stop'})
            self.assertEqual([p.name for p in Path(directory).iterdir()],['evidence.json'])

    def test_existing_output_is_refused_before_any_native_action(self):
        with tempfile.TemporaryDirectory() as directory:
            output=Path(directory)/'evidence.json';output.write_text('original')
            with patch('roomsync.supervised_acquisition.process_snapshot') as snapshot:
                with self.assertRaises(FileExistsError):run(output)
                snapshot.assert_not_called()
            self.assertEqual(output.read_text(),'original')


if __name__=='__main__':unittest.main()
