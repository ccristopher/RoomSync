import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { fetchState, selectMode, STATE_ENDPOINT } from '../src/live/api';
import type { ApiSnapshot } from '../src/live/api';
import {
  acceptSnapshot,
  interpolatePosition,
  needsClockReset,
  normalizeSnapshot,
} from '../src/live/adapter';
import { atmosphereMapping } from '../src/components/atmosphereMapping';
import { liveAtmosphereMotion } from '../src/components/atmosphereMotion';
import { Channels } from '../src/components/Channels';
import { ArtworkThumb } from '../src/components/ArtworkThumb';
import { DashboardSignals } from '../src/components/DashboardSignals';
import { Dial } from '../src/components/Dial';
import { Score } from '../src/components/Score';
import { demoPresentation, livePresentation } from '../src/presentation/model';
import { initial } from '../src/simulation/state';

const raw = (patch: Partial<ApiSnapshot> = {}): ApiSnapshot => ({
  schema_version: 1,
  session: { id: 'proc-a', revision: 4, observed_unix_s: Date.now() / 1000, epoch: 2 },
  playback: {
    identity: { track_id: 'track-a', title: 'North', artist: 'Artist' },
    title: 'North',
    artist: 'Artist',
    artwork_url: null,
    state: 'playing',
    duration_s: 180,
    position_s: 20,
    position_anchor_monotonic_s: 300,
    clock_source: 'cider',
  },
  show: {
    selected: 'verified',
    identity: { track_id: 'track-a' },
    revision: 8,
    active: true,
    sections: [
      { label: 'Verse', time_s: 0 },
      { label: 'Chorus', time_s: 60 },
    ],
    events: [{ label: 'Hit', time_s: 62, section: 'Chorus', cue_type: 'accent' }],
  },
  lighting: {
    mode: 'cached-concert',
    failures: 0,
    fixtures: [
      {
        id: 'h6076',
        name: 'Bar',
        connected: true,
        color: [255, 20, 40],
        brightness: 62,
        color_scope: 'partial_or_representative',
        physically_measured: false,
        last_command: { status: 'success' },
      },
    ],
  },
  generation: null,
  synchronization: { content_active: false, physical_alignment: 'unverified' },
  error: null,
  ...patch,
});

test('normalizes reported track, clock, show, fixture command and missing values', () => {
  const value = normalizeSnapshot(raw());
  assert.equal(value.title, 'North');
  assert.equal(value.artist, 'Artist');
  assert.equal(value.duration, 180);
  assert.equal(value.clockValid, true);
  assert.equal(value.showSelected, 'verified');
  assert.equal(value.events[0].name, 'Hit');
  assert.equal(value.fixtures[0].id, 'h6076');
  assert.equal(value.outputs[0].level, 62);
  assert.equal(value.outputs[0].commanded, true);
  const missing = normalizeSnapshot(
    raw({
      playback: { state: 'unavailable' },
      lighting: { fixtures: [{ id: 'lamp', connected: null, color: null, brightness: null }] },
    })
  );
  assert.equal(missing.title, null);
  assert.equal(missing.position, null);
  assert.equal(missing.clockValid, false);
  assert.equal(missing.outputs[0].level, null);
  assert.equal(missing.outputs[0].color, null);
  assert.equal(missing.fixtures[0].connectionKnown, false);
});

test('clock interpolation respects pause, seek, track, clock handoff, show revision and process restart', () => {
  const playing = normalizeSnapshot(raw());
  assert.equal(interpolatePosition(playing, 2.5), 22.5);
  const paused = normalizeSnapshot(
    raw({
      session: { ...raw().session!, revision: 5 },
      playback: { ...raw().playback!, state: 'paused', position_s: 22 },
    })
  );
  assert.equal(interpolatePosition(paused, 10), 22);
  assert.equal(needsClockReset(playing, paused), true);
  const seek = normalizeSnapshot(
    raw({
      session: { ...raw().session!, revision: 6 },
      playback: { ...raw().playback!, position_s: 70 },
    })
  );
  assert.equal(needsClockReset(playing, seek), true);
  const handoff = normalizeSnapshot(
    raw({
      session: { ...raw().session!, revision: 7 },
      playback: { ...raw().playback!, clock_source: 'content' },
    })
  );
  assert.equal(needsClockReset(playing, handoff), true);
  const changedTrack = normalizeSnapshot(
    raw({
      session: { ...raw().session!, revision: 8 },
      playback: { ...raw().playback!, identity: { track_id: 'track-b' } },
    })
  );
  assert.equal(needsClockReset(playing, changedTrack), true);
  const changedShow = normalizeSnapshot(
    raw({ session: { ...raw().session!, revision: 9 }, show: { ...raw().show!, revision: 9 } })
  );
  assert.equal(needsClockReset(playing, changedShow), true);
  const restarted = normalizeSnapshot(
    raw({
      session: { id: 'proc-b', revision: 1, observed_unix_s: Date.now() / 1000 + 0.2, epoch: 0 },
    })
  );
  assert.equal(needsClockReset(playing, restarted), true);
});

test('same-session revisions reject out-of-order snapshots and restart accepts a fresh complete session', () => {
  const current = normalizeSnapshot(raw());
  const older = normalizeSnapshot(raw({ session: { ...raw().session!, revision: 3 } }));
  assert.equal(acceptSnapshot(current, older), false);
  const restarted = normalizeSnapshot(
    raw({ session: { id: 'proc-new', revision: 1, observed_unix_s: Date.now() / 1000 + 1 } })
  );
  assert.equal(acceptSnapshot(current, restarted), true);
});

test('rejects unsupported and stale snapshots', () => {
  assert.throws(() => normalizeSnapshot(raw({ schema_version: 2 })), /Unsupported state schema/);
  assert.throws(
    () =>
      normalizeSnapshot(
        raw({ session: { id: 'old', revision: 1, observed_unix_s: Date.now() / 1000 - 30 } })
      ),
    /stale/
  );
});

test('client sends only a read-only GET to the state path and handles API disconnection', async () => {
  const calls: Array<{ input: RequestInfo | URL; init?: RequestInit }> = [];
  const mock = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ input, init });
    return new Response(JSON.stringify(raw()), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as typeof fetch;
  await fetchState(mock);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].input, STATE_ENDPOINT);
  assert.equal(calls[0].init?.method, 'GET');
  await assert.rejects(
    fetchState((async () => {
      throw new TypeError('offline');
    }) as typeof fetch),
    /unavailable/
  );
  await assert.rejects(
    fetchState(
      (async () =>
        new Response(
          JSON.stringify(raw({ session: { ...raw().session, shutdown: true } }))
        )) as typeof fetch
    ),
    /stopped/
  );
  let attempts = 0;
  const reconnecting = (async () => {
    if (attempts++ === 0) throw new TypeError('offline');
    return new Response(
      JSON.stringify(
        raw({
          session: { id: 'proc-reconnected', revision: 1, observed_unix_s: Date.now() / 1000 },
        })
      ),
      { status: 200 }
    );
  }) as typeof fetch;
  await assert.rejects(fetchState(reconnecting), /unavailable/);
  const restored = normalizeSnapshot(await fetchState(reconnecting));
  assert.equal(restored.sessionId, 'proc-reconnected');
});

test('Live-only controls are disabled and Score does not fake an envelope', () => {
  const snap = normalizeSnapshot(raw());
  const controls = renderToStaticMarkup(
    createElement(DashboardSignals, {
      chill: false,
      playing: true,
      preparing: false,
      recording: false,
      auto: false,
      onAuto() {},
      onChill() {},
      readOnly: true,
    })
  );
  assert.equal((controls.match(/disabled=""/g) ?? []).length, 3);
  const dial = renderToStaticMarkup(
    createElement(Dial, { value: null, onChange() {}, readOnly: true })
  );
  assert.match(dial, /Master brightness unavailable/);
  assert.match(dial, /—/);
  const channels = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: snap.fixtures,
      outputs: snap.outputs,
      selected: 'h6076',
      onSelect() {},
      onChange() {},
      mode: 'idle',
      enabled: true,
      readOnly: true,
    })
  );
  assert.match(channels, /Active/);
  assert.match(channels, /Trim/);
  assert.match(channels, /type="range"[^>]*disabled=""/);
  assert.match(channels, /channel-color/);
  assert.match(channels, /channel-connection[^>]*disabled/);
  const score = renderToStaticMarkup(
    createElement(Score, {
      model: livePresentation(snap, 20, 'connected').score,
      readOnly: true,
      onSeek() {},
    })
  );
  assert.match(score, /Verse/);
  assert.match(score, /Hit/);
  assert.match(score, /score-graphic/);
  assert.doesNotMatch(score, /<rect/);
  assert.match(score, /Lighting preview unavailable/);
  const unavailable = renderToStaticMarkup(
    createElement(Score, {
      model: livePresentation(null, null, 'disconnected').score,
      readOnly: true,
      onSeek() {},
    })
  );
  assert.match(unavailable, /Score unavailable/);
  assert.match(unavailable, /score-body/);
});

test('Paper atmosphere follows reported commands and uses an inactive field for unknown output', () => {
  const snap = normalizeSnapshot(raw());
  const lit = atmosphereMapping(snap.outputs, true, 0);
  assert.notEqual(lit.colors[0], '#090c12');
  const unknown = atmosphereMapping([{ ...snap.outputs[0], color: null, level: null }], true, 0);
  assert.ok(unknown.colors.every((color) => color === '#090c12'));
});

test('Demo presentation preserves the approved scene, Score envelope and independent header demo', () => {
  const before = demoPresentation(initial);
  const preparing = demoPresentation({ ...initial, preparationSeconds: 3, recordingSeconds: 3 });
  assert.deepEqual(before.signals, preparing.signals);
  assert.equal(before.score.envelope?.length, 120);
  assert.equal(before.master, 72);
  assert.equal(before.title, 'Glue Song');
  assert.equal(demoPresentation({ ...initial, mode: 'chill' }).scoreOpen, true);
});

test('Live unknowns retain fixtures, dial and Score without inventing observations', () => {
  const model = livePresentation(null, null, 'disconnected');
  assert.equal(model.master, null);
  assert.equal(model.power, null);
  assert.equal(model.fixtures.length, 3);
  assert.ok(model.fixtures.every((f) => f.connectionKnown === false));
  assert.ok(model.outputs.every((o) => o.color === null && o.level === null));
  assert.equal(model.score.envelope, null);
  assert.equal(model.scoreOpen, false);
  assert.equal(
    livePresentation(normalizeSnapshot(raw({ lighting: { mode: 'artwork' } })), 20, 'connected')
      .scoreOpen,
    false
  );
});

test('disconnected Demo fixture retains the original offline reading', () => {
  const model = demoPresentation({
    ...initial,
    fixtures: initial.fixtures.map((f, i) => (i === 0 ? { ...f, connected: false } : f)),
  });
  const html = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: model.fixtures,
      outputs: model.outputs,
      selected: null,
      onSelect() {},
      onChange() {},
      mode: 'show',
      enabled: true,
    })
  );
  assert.match(html, /is-offline/);
  assert.match(html, /id="output-bar" class="channel-reading mono">—<\/span>/);
});

test('Concert intent stays selected during artwork fallback; only active choreography opens Score', () => {
  const fallback = normalizeSnapshot(
    raw({
      control: { selected_mode: 'concert' },
      lighting: { mode: 'album-art-ambient' },
      show: { selected: null, active: false },
    })
  );
  const model = livePresentation(fallback, 20, 'connected');
  assert.equal(model.baseMode, 'show');
  assert.equal(model.mode, 'artwork');
  assert.equal(model.scoreOpen, false);
  assert.equal(model.status, 'Ready');
  assert.equal(model.atmosphere.status, 'Album art · Concert waiting');
  assert.equal(model.canSelectMode, true);
  const active = livePresentation(
    normalizeSnapshot(raw({ control: { selected_mode: 'concert' } })),
    20,
    'connected'
  );
  assert.equal(active.scoreOpen, true);
  assert.equal(active.score.envelope, null);
  const artwork = livePresentation(
    normalizeSnapshot(raw({ control: { selected_mode: 'album-art' } })),
    20,
    'connected'
  );
  assert.equal(artwork.baseMode, 'artwork');
  assert.equal(artwork.scoreOpen, false);
  assert.equal(livePresentation(fallback, null, 'disconnected').canSelectMode, false);
  assert.equal(
    livePresentation(normalizeSnapshot(raw()), 20, 'connected').canSelectMode,
    false,
    'older observation-only engines cannot receive commands'
  );
});

test('glyph uses actual current-song acquisition, preparation, waiting, readiness and failure', () => {
  const model = (status: unknown, active = false, enabled = true) =>
    livePresentation(
      normalizeSnapshot(
        raw({
          control: { selected_mode: 'concert' },
          show: { active, selected: active ? 'verified' : null },
          lighting: { mode: active ? 'cached-concert' : 'album-art-ambient' },
          generation: { enabled_at_startup: enabled, status },
        })
      ),
      20,
      'connected'
    );
  assert.equal(
    model({ state: 'capturing', active_identity: { track_id: 'track-a' } }).signals.phase,
    'recording'
  );
  assert.equal(
    model({ state: 'capturing', active_identity: { track_id: 'other' } }).signals.phase,
    'idle'
  );
  for (const state of ['starting', 'analyzing'])
    assert.equal(model({ state }).signals.phase, 'processing');
  for (const state of ['prearmed', 'stopped']) assert.equal(model({ state }).signals.phase, 'idle');
  assert.equal(model({ state: 'capturing', failure: 'gap' }).signals.phase, 'failed');
  assert.equal(model({ state: 'capturing' }, true).signals.phase, 'ready');
  assert.equal(model({ state: 'capturing' }, false, false).signals.recording, false);
});

test('mode delivery obtains a per-process capability and validates acknowledgement without modifying snapshots', async () => {
  const calls: { input: RequestInfo | URL; init?: RequestInit }[] = [];
  const fake = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ input, init });
    return new Response(
      JSON.stringify(
        calls.length === 1
          ? { session_id: 'proc-a', token: 'runtime-token' }
          : { request_id: 'one', status: 'acknowledged' }
      ),
      { status: 200 }
    );
  }) as typeof fetch;
  await selectMode('album-art', 'proc-a', 'one', new AbortController().signal, fake);
  assert.equal(calls[0].input, '/api/v1/control-session');
  assert.equal(calls[1].input, '/api/v1/mode');
  assert.equal(
    (calls[1].init?.headers as Record<string, string>).Authorization,
    'Bearer runtime-token'
  );
  assert.deepEqual(JSON.parse(calls[1].init?.body as string), {
    session_id: 'proc-a',
    request_id: 'one',
    intent: 'select-mode',
    mode: 'album-art',
  });
  const restarted = (async () =>
    new Response(JSON.stringify({ session_id: 'proc-b', token: 'new' }))) as typeof fetch;
  await assert.rejects(
    selectMode('concert', 'proc-a', 'two', new AbortController().signal, restarted),
    /restarted/
  );
  await assert.rejects(
    selectMode('concert', 'proc-a', 'two', new AbortController().signal, (async () => {
      throw new Error('offline');
    }) as typeof fetch),
    /offline/
  );
});

test('segment observations preserve fixed slots, validate RGB, and paint the lamp bottom to top', () => {
  const colors = [
    [255, 0, 0],
    null,
    [0, 0, 0],
    [0, 255, 0],
    [0, 0, 255],
    [256, 0, 0],
    [80, 20, 90],
  ];
  const snapshot = normalizeSnapshot(
    raw({
      lighting: {
        fixtures: [
          { id: 'h6076', connected: true, color: null, brightness: 70, segment_colors: colors },
        ],
      },
    })
  );
  assert.deepEqual(snapshot.outputs[0].segmentColors, [
    [255, 0, 0],
    null,
    [0, 0, 0],
    [0, 255, 0],
    [0, 0, 255],
    null,
    [80, 20, 90],
  ]);
  const markup = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: snapshot.fixtures,
      outputs: snapshot.outputs,
      selected: null,
      onSelect: () => {},
      onChange: () => {},
      enabled: true,
      mode: 'show',
      readOnly: true,
    })
  );
  assert.match(markup, /data-segmented="true"/);
  assert.match(markup, /y1="58"[^>]*y2="10"/);
  assert.equal((markup.match(/<stop /g) ?? []).length, 7);
  assert.match(markup, /Last commanded segment colors, bottom to top: #ff0000, unknown, #000000/);
  assert.doesNotMatch(markup, /is-unknown/);
  assert.equal(normalizeSnapshot(raw()).outputs[0].segmentColors, null);
  assert.equal(
    normalizeSnapshot(
      raw({ lighting: { fixtures: [{ id: 'h6076', segment_colors: [[1, 2, 3]] }] } })
    ).outputs[0].segmentColors,
    null
  );
  const legacy = normalizeSnapshot(raw());
  const fallback = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: legacy.fixtures,
      outputs: legacy.outputs,
      selected: null,
      onSelect: () => {},
      onChange: () => {},
      enabled: true,
      mode: 'show',
    })
  );
  assert.doesNotMatch(fallback, /<linearGradient/);
});

test('H617A normalizes fifteen slots and paints them along the curved strip path', () => {
  const colors = Array.from({ length: 15 }, (_, i) => [i * 16, 100, 240 - i * 16]);
  const allLitSnapshot = normalizeSnapshot(
    raw({
      lighting: {
        fixtures: [
          { id: 'h617a', connected: true, color: null, brightness: 60, segment_colors: colors },
        ],
      },
    })
  );
  const allLitMarkup = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: allLitSnapshot.fixtures,
      outputs: allLitSnapshot.outputs,
      selected: null,
      onSelect: () => {},
      onChange: () => {},
      enabled: true,
      mode: 'show',
      readOnly: true,
    })
  );
  assert.equal((allLitMarkup.match(/pathLength="15"/g) ?? []).length, 30);
  assert.match(
    allLitMarkup,
    /<g class="signal-core"><path d="M15 24h61q8 0 8 8v15q0 8-8 8H38"><\/path><\/g>/
  );

  colors[7] = [0, 0, 0];
  const snapshot = normalizeSnapshot(
    raw({
      lighting: {
        fixtures: [
          { id: 'h617a', connected: true, color: null, brightness: 60, segment_colors: colors },
        ],
      },
    })
  );
  assert.deepEqual(snapshot.outputs[0].segmentColors, colors);
  const markup = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: snapshot.fixtures,
      outputs: snapshot.outputs,
      selected: null,
      onSelect: () => {},
      onChange: () => {},
      enabled: true,
      mode: 'show',
      readOnly: true,
    })
  );
  assert.match(markup, /data-segment-kind="strip"/);
  assert.equal((markup.match(/pathLength="15"/g) ?? []).length, 44);
  assert.match(
    markup,
    /<g class="signal-core" mask="url\(#[^"]*-core-mask\)"><path d="M15 24h61q8 0 8 8v15q0 8-8 8H38"><\/path><\/g>/
  );
  assert.match(markup, /stroke-dashoffset="-14"/);
  assert.match(markup, /Last commanded segment colors, strip start to end:/);
  assert.match(markup, /--segment-color:#000000/);
  assert.doesNotMatch(markup, /is-unknown/);
  assert.equal(
    normalizeSnapshot(
      raw({ lighting: { fixtures: [{ id: 'h617a', segment_colors: colors.slice(0, 7) }] } })
    ).outputs[0].segmentColors,
    null
  );
  const darkStrip = normalizeSnapshot(
    raw({
      lighting: {
        fixtures: [
          {
            id: 'h617a',
            connected: true,
            color: null,
            brightness: 60,
            segment_colors: Array.from({ length: 15 }, () => [0, 0, 0]),
          },
        ],
      },
    })
  );
  const darkStripMarkup = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: darkStrip.fixtures,
      outputs: darkStrip.outputs,
      selected: null,
      onSelect: () => {},
      onChange: () => {},
      enabled: true,
      mode: 'show',
      readOnly: true,
    })
  );
  assert.match(darkStripMarkup, /<g class="signal-core"><\/g>/);
  const litBar = normalizeSnapshot(
    raw({
      lighting: {
        fixtures: [
          {
            id: 'h6076',
            connected: true,
            color: null,
            brightness: 70,
            segment_colors: Array.from({ length: 7 }, () => [255, 80, 40]),
          },
        ],
      },
    })
  );
  const litBarMarkup = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: litBar.fixtures,
      outputs: litBar.outputs,
      selected: null,
      onSelect: () => {},
      onChange: () => {},
      enabled: true,
      mode: 'show',
      readOnly: true,
    })
  );
  assert.match(litBarMarkup, /<g class="signal-core"><path d="M49 13v42"><\/path><\/g>/);
});

test('Live atmosphere receives show BPM and musical energy across Concert, Album Art, Chill and paused playback', () => {
  const paused = normalizeSnapshot(
    raw({ playback: { ...raw().playback!, state: 'paused' }, show: { ...raw().show!, bpm: 138 } })
  );
  assert.equal(paused.bpm, 138);
  assert.equal(livePresentation(paused, 20, 'connected').atmosphere.motion, 0);

  const calmConcert = normalizeSnapshot(
    raw({
      playback: { ...raw().playback!, state: 'playing', position_s: 12 },
      show: {
        ...raw().show!,
        bpm: 138,
        events: [{ label: 'Drop', time_s: 20, section: 'Chorus', cue_type: 'drop' }],
      },
      lighting: {
        mode: 'cached-concert',
        fixtures: [{ id: 'h6076', connected: true, color: [100, 140, 220], brightness: 35 }],
      },
    })
  );
  const peakDrop = normalizeSnapshot(
    raw({
      playback: { ...raw().playback!, state: 'playing', position_s: 20.3 },
      show: {
        ...raw().show!,
        bpm: 138,
        events: [{ label: 'Drop', time_s: 20, section: 'Chorus', cue_type: 'drop' }],
      },
      lighting: {
        mode: 'cached-concert',
        fixtures: [{ id: 'h6076', connected: true, color: [255, 220, 180], brightness: 92 }],
      },
    })
  );
  const calmModel = livePresentation(calmConcert, 12, 'connected');
  const peakModel = livePresentation(peakDrop, 20.3, 'connected');
  assert.equal(peakModel.atmosphere.bpm, 138);
  assert.ok(peakModel.atmosphere.motion > calmModel.atmosphere.motion);

  const artSnap = normalizeSnapshot(
    raw({
      lighting: {
        mode: 'album-art-ambient',
        fixtures: [{ id: 'h6076', connected: true, color: [180, 120, 90], brightness: 36 }],
      },
      show: { selected: null, active: false, bpm: 124 },
    })
  );
  assert.ok(liveAtmosphereMotion(artSnap, true, false, 'artwork') >= 0.3);

  const chillSnap = normalizeSnapshot(raw({ control: { chill: true, selected_mode: 'concert' } }));
  assert.equal(livePresentation(chillSnap, 20, 'connected').atmosphere.motion, 0.05);
});

test('live playback waits for Cider when idle/empty and shows queued stopped/paused tracks immediately', () => {
  assert.equal(livePresentation(null, null, 'stale').waitingForPlayback, true);
  for (const state of ['unavailable', 'idle']) {
    const idleSnap = normalizeSnapshot(raw({ playback: { ...raw().playback!, state } }));
    assert.equal(livePresentation(idleSnap, null, 'connected').waitingForPlayback, true);
  }
  for (const state of ['stopped', 'unknown']) {
    const empty = normalizeSnapshot(raw({ playback: { state, title: '', artist: '' } }));
    assert.equal(livePresentation(empty, null, 'connected').waitingForPlayback, true);
  }
  for (const state of ['playing', 'paused', 'stopped']) {
    const track = normalizeSnapshot(raw({ playback: { ...raw().playback!, state } }));
    assert.equal(livePresentation(track, 20, 'connected').waitingForPlayback, false);
  }
});

test('animated artwork validates Apple HTTPS URLs, gates offline state, and keeps 42x42 static markup', () => {
  const validUrl = 'https://mvod.itunes.apple.com/itunes-assets/loop_360-.mp4';
  const validSnap = normalizeSnapshot(
    raw({
      playback: {
        ...raw().playback!,
        artwork_url: 'https://is1-ssl.mzstatic.com/cover.jpg',
        animated_artwork_url: validUrl,
      },
    })
  );
  assert.equal(validSnap.animatedArtworkUrl, validUrl);
  assert.equal(livePresentation(validSnap, 20, 'connected').animatedArtworkUrl, validUrl);
  assert.equal(livePresentation(validSnap, 20, 'stale').animatedArtworkUrl, null);

  for (const unsafeUrl of [
    'http://mvod.itunes.apple.com/a.mp4',
    'https://evil.example.com/a.mp4',
    'javascript:alert(1)',
  ]) {
    const rejected = normalizeSnapshot(
      raw({ playback: { ...raw().playback!, animated_artwork_url: unsafeUrl } })
    );
    assert.equal(rejected.animatedArtworkUrl, null);
  }

  const model = livePresentation(validSnap, 20, 'connected');
  const html = renderToStaticMarkup(
    createElement(ArtworkThumb, {
      artworkUrl: model.artworkUrl,
      animatedArtworkUrl: model.animatedArtworkUrl,
      idle: model.idle,
    })
  );
  assert.match(html, /class="artwork-thumb "/);
  assert.match(html, /<img src="https:\/\/is1-ssl\.mzstatic\.com\/cover\.jpg"/);
});

test('redacted generation outcomes report Show ready via boolean published and disconnected virtual preview stays disconnected', () => {
  const snap = normalizeSnapshot(
    raw({
      show: { selected: null, active: false, sections: [], events: [] },
      lighting: {
        mode: 'album-art-ambient',
        failures: 0,
        fixtures: [
          {
            id: 'h6076',
            name: 'Bar',
            connected: false,
            virtual_preview: true,
            color: null,
            brightness: null,
          },
        ],
      },
      generation: {
        enabled: true,
        controllable: true,
        status: {
          state: 'prearmed',
          last_track_outcome: { identity: { track_id: 'track-a' }, reason: null, published: true },
        },
      },
    })
  );
  assert.equal(snap.fixtures[0].connected, false);
  assert.equal(snap.outputs[0].connected, false);
  assert.equal(livePresentation(snap, 20, 'connected').signals.statusLabel, 'Show ready');
});

test('Demo and Live modes render with interactive controls and reduced-motion attribute', async () => {
  const demo = demoPresentation(initial);
  assert.equal(demo.interactive, true);
  assert.equal(demo.canSetMaster, true);
  assert.equal(demo.canSetPower, true);
  assert.equal(demo.canSetTrim, true);
  assert.equal(demo.canSelectMode, true);
  assert.equal(demo.canSetChill, true);
  assert.equal(demo.canSetAutopilot, true);

  const origLocation = Object.getOwnPropertyDescriptor(globalThis, 'location');
  const origDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const origMatchMedia = Object.getOwnPropertyDescriptor(globalThis, 'matchMedia');
  try {
    Object.defineProperty(globalThis, 'location', {
      configurable: true,
      value: { search: '?demo&reduceMotion' },
    });
    Object.defineProperty(globalThis, 'document', { configurable: true, value: { hidden: false } });
    Object.defineProperty(globalThis, 'matchMedia', {
      configurable: true,
      value: () => ({ matches: true }),
    });
    const { Instrument } = await import('../src/Instrument');
    const demoHtml = renderToStaticMarkup(
      createElement(Instrument, {
        studio: true,
        settings: { trigger: null, panel: null },
        model: demo,
        dark: false,
        selected: null,
        onPause() {},
        onSeek() {},
        onSelect() {},
        setMaster() {},
        setFixture() {},
      })
    );
    assert.match(demoHtml, /aria-label="Demo playback"/);
    assert.match(demoHtml, />Play</);
    assert.match(demoHtml, />Return to live</);
    assert.match(demoHtml, /data-reduced-motion="true"/);

    const playingDemoHtml = renderToStaticMarkup(
      createElement(Instrument, {
        studio: true,
        settings: { trigger: null, panel: null },
        model: demoPresentation({ ...initial, playing: true }),
        dark: false,
        selected: null,
        onPause() {},
        onSeek() {},
        onSelect() {},
        setMaster() {},
        setFixture() {},
      })
    );
    assert.match(playingDemoHtml, />Pause</);

    Object.defineProperty(globalThis, 'location', { configurable: true, value: { search: '' } });
    const liveSnap = normalizeSnapshot(raw());
    const liveHtml = renderToStaticMarkup(
      createElement(Instrument, {
        studio: true,
        settings: { trigger: null, panel: null },
        model: livePresentation(liveSnap, 20, 'connected'),
        dark: false,
        selected: null,
        onSelect() {},
        setMaster() {},
        setFixture() {},
      })
    );
    assert.doesNotMatch(liveHtml, />Demo</);
    assert.doesNotMatch(liveHtml, />Games</);
    assert.doesNotMatch(liveHtml, /data-reduced-motion="true"/);
  } finally {
    if (origLocation) Object.defineProperty(globalThis, 'location', origLocation);
    else Reflect.deleteProperty(globalThis, 'location');
    if (origDocument) Object.defineProperty(globalThis, 'document', origDocument);
    else Reflect.deleteProperty(globalThis, 'document');
    if (origMatchMedia) Object.defineProperty(globalThis, 'matchMedia', origMatchMedia);
    else Reflect.deleteProperty(globalThis, 'matchMedia');
  }
});
