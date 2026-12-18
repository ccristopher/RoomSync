"""Regression coverage for capture ownership, fingerprints and failure evidence."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np

from roomsync.approximate_alignment import fingerprint, HOP
from roomsync.automatic_generation import AutomaticGeneration, ReadyAcquisition
from roomsync.autopilot_console import ConsoleReporter
from roomsync.provisional_playback import ProvisionalCache
from roomsync.process_continuity import ProcessQpcContinuity, ProcessContinuityError
from tests.test_process_continuity import packet, source
from tests.test_autopilot_cache import track
from roomsync.autopilot_cache import TrackIdentity


def scalar_words(signal):
    """Original cached descriptor definition, independent of batch boundaries."""
    size=4096
    edges=np.unique(np.round(np.geomspace(5,1700,33)).astype(int))
    window=np.hanning(size)
    words=[]
    for start in range(0,len(signal)-size+1,HOP):
        spectrum=np.abs(np.fft.rfft(signal[start:start+size]*window))**2
        bands=np.array([np.mean(spectrum[a:b]) for a,b in zip(edges,edges[1:])])
        words.append(sum(int(bit)<<i for i,bit in enumerate(bands[1:]>bands[:-1])))
    return words


class FingerprintCompatibility(unittest.TestCase):
    def test_cached_words_are_identical_across_partial_and_full_batches(self):
        random=np.random.default_rng(20261104)
        for frames in (0,4095,4096,4096+63*HOP,4096+64*HOP,48000*3+7):
            signal=random.normal(size=frames).astype(np.float32)
            with self.subTest(frames=frames):
                self.assertEqual(fingerprint(signal)['words'],scalar_words(signal))

    def test_silence_tones_and_extreme_finite_values_keep_the_same_bits(self):
        t=np.arange(48000,dtype=np.float64)/48000
        for signal in (np.zeros(48000,dtype=np.float32),
                       np.sin(2*np.pi*997*t).astype(np.float32),
                       np.tile(np.array([1e30,-1e30,1e-30],dtype=np.float32),16000)):
            self.assertEqual(fingerprint(signal)['words'],scalar_words(signal))


class FailureEvidence(unittest.TestCase):
    def test_broker_failure_survives_even_without_a_selected_song(self):
        for selected in (False,True):
            with self.subTest(selected=selected),tempfile.TemporaryDirectory() as directory:
                root=Path(directory);lines=[]
                service=AutomaticGeneration(ProvisionalCache(root/'approximate-v1'),evidence_dir=root/'evidence',
                    reporter=ConsoleReporter(write=lines.append))
                experiment=ReadyAcquisition()
                if selected:experiment.identity=TrackIdentity.from_track(track())
                # The broker rejects before the song validator sees this packet.
                experiment.ingest(packet())
                broker=ProcessQpcContinuity(source());broker.accept(packet())
                with self.assertRaises(ProcessContinuityError):broker.accept(packet(2))
                self.assertIsNone(experiment.validator.failure)
                service.failure=broker.failure;service.generation_stage='native-evidence'
                capture=SimpleNamespace(evidence=lambda:dict(native_buffer_frames=480,max_read_s=.02))
                service._record_capture_failure(experiment,broker,capture)
                record=json.loads(next((root/'evidence').glob('*.json')).read_text())
                diagnostic=record['capture_continuity']['qpc_failure_diagnostic']
                self.assertEqual(diagnostic['signed_residual_100ns'],100000)
                self.assertAlmostEqual(diagnostic['receipt_interval_s'],.02)
                self.assertEqual(record['generation_stage'],'native-evidence')
                self.assertEqual(record['native_capture']['native_buffer_frames'],480)
                self.assertEqual(service.last_outcome['timestamp_diagnostic'],diagnostic)
                self.assertTrue(Path(service.last_outcome['evidence_path']).is_file())
                self.assertTrue(record['recorded_at_utc'].endswith('+00:00'))
                self.assertEqual(bool(lines),selected)
                if selected:
                    service._record({'identity': None, 'failure': 'native_packets_stale'})
                    self.assertEqual(service.status()['last_track_outcome']['timestamp_diagnostic'], diagnostic)
                    self.assertIsNone(service.last_outcome['identity'])

    def test_console_explains_gap_size_and_need_for_a_fresh_listen(self):
        lines=[];reporter=ConsoleReporter(write=lines.append)
        reporter.status(dict(generation=dict(failure='qpc_gap_or_overlap',last_outcome=dict(
            identity=None,reason='qpc_gap_or_overlap',timestamp_diagnostic=dict(signed_residual_100ns=200000)))))
        self.assertTrue(any('+20.000 ms' in line for line in lines))
        self.assertTrue(any('fresh complete listen' in line for line in lines))


if __name__=='__main__':unittest.main()
