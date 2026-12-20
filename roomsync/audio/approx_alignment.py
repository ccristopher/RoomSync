"""Lossy sign fingerprints and repeated-listen comparisons; no audio retention."""

from __future__ import annotations

import numpy as np

from roomsync.audio.acquisition import MAX_SONG_DURATION_S

HOP = 480
RATE = 48000
SCHEMA = "spectral-order-signs-10ms-v1"
MAX_FINGERPRINT_WORDS = MAX_SONG_DURATION_S * (RATE // HOP)


def fingerprint(samples):
    """31 spectral-order bits / 10ms, no amplitudes, phase, or invertible STFT.

    This many-to-one descriptor is used only to compare exact catalog versions.
    It is not a reference waveform, origin certificate or a music-analysis model.
    """
    signal = np.asarray(samples, dtype=np.float32)
    if signal.ndim != 1 or len(signal) > RATE * MAX_SONG_DURATION_S or not np.all(np.isfinite(signal)):
        raise ValueError("fingerprint_input_bound_or_format")
    size = 4096
    edges = np.unique(np.round(np.geomspace(5, 1700, 33)).astype(int))
    if len(edges) != 33:
        raise RuntimeError("fingerprint_band_definition")
    window = np.hanning(size)
    words = []
    # Bounded batches keep the same windows, band means and bit ordering while
    # moving the per-window Python work out of the audio capture process's GIL.
    # At most 64 FFT windows are materialized, even for a five-minute recording.
    weights = np.left_shift(np.uint32(1), np.arange(31, dtype=np.uint32))
    for start in range(0, len(signal) - size + 1, 64 * HOP):
        chunk = signal[start : min(len(signal), start + 63 * HOP + size)]
        windows = np.lib.stride_tricks.sliding_window_view(chunk, size)[::HOP]
        spectrum = np.abs(np.fft.rfft(windows * window, axis=1)) ** 2
        bands = np.stack([np.mean(spectrum[:, a:b], axis=1) for a, b in zip(edges, edges[1:])], axis=1)
        signs = bands[:, 1:] > bands[:, :-1]
        words.extend(np.sum(signs * weights, axis=1, dtype=np.uint32).tolist())
    return dict(
        schema=SCHEMA,
        hop_s=HOP / RATE,
        window_s=size / RATE,
        bits=31,
        words=words,
        scope="irreversible spectral order only; no audio samples or magnitudes",
    )


def compare(reference, query, *, anchors=None, radius_s=1.5, window_s=6):
    if reference.get("schema") != SCHEMA or query.get("schema") != SCHEMA:
        raise ValueError("fingerprint_schema")
    if not (0 < radius_s <= 2 and 2 <= window_s <= 10):
        raise ValueError("comparison_bound")
    r = np.asarray(reference["words"], dtype=np.uint32)
    q = np.asarray(query["words"], dtype=np.uint32)
    if len(r) > MAX_FINGERPRINT_WORDS or len(q) > MAX_FINGERPRINT_WORDS or np.any(r >= 2**31) or np.any(q >= 2**31):
        raise ValueError("fingerprint_size_or_word")
    hop = HOP / RATE
    span, radius = round(window_s / hop), round(radius_s / hop)
    total_s = min(len(r), len(q)) * hop
    anchors = (
        anchors
        if anchors is not None
        else sorted(set([2.0] + np.arange(10, total_s - 10, 20).tolist() + [round(total_s - window_s - 2, 2)]))
    )
    if len(anchors) > 50:
        raise ValueError("anchor_bound")
    # Fixed byte-popcount table; no dependence on private/native audio state.
    pop = np.array([i.bit_count() for i in range(256)], dtype=np.uint8)
    results = []
    for anchor in anchors:
        start = round(anchor / hop)
        if start - radius < 0 or start + span + radius > min(len(r), len(q)):
            continue
        scores = []
        for lag in range(-radius, radius + 1):
            xor = np.bitwise_xor(q[start : start + span], r[start + lag : start + lag + span])
            scores.append(float(pop[xor.view(np.uint8)].sum()) / (31 * span))
        index = int(np.argmin(scores))
        lag = index - radius
        distant = [score for i, score in enumerate(scores) if abs(i - index) > 5]
        margin = min(distant) - scores[index] if distant else 0
        unique = scores[index] < 0.15 and margin > 0.015 and abs(lag) < radius
        results.append(
            dict(
                query_window_start_s=anchor,
                window_s=window_s,
                reference_minus_query_s=lag * hop,
                bit_mismatch_fraction=scores[index],
                distant_candidate_margin=margin,
                accepted=unique,
                resolution_s=hop,
                sample_level_certified=False,
            )
        )
    accepted = [x for x in results if x["accepted"]]
    lags = [x["reference_minus_query_s"] for x in accepted]
    return dict(
        schema=SCHEMA,
        windows=results,
        accepted_windows=len(accepted),
        relative_offset_range_s=[min(lags), max(lags)] if lags else None,
        relative_drift_range_s=max(lags) - min(lags) if lags else None,
        absolute_song_boundaries_known=False,
        warning="Content-relative comparison; 10ms search resolution is not a proven error bound.",
    )
