import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { normalizeSnapshot } from '../src/live/adapter';
import { setAutopilot } from '../src/live/api';
import { livePresentation } from '../src/presentation/model';
import { DashboardSignals, pulseMatrixGlyph } from '../src/components/DashboardSignals';
import { MasterCommands } from '../src/live/masterCommands';
import type { MasterCommandState } from '../src/live/masterCommands';

test('current engine policy overrides startup opt-in; controllability is explicit', () => {
  const raw = {
    schema_version: 1,
    session: { id: 's', revision: 1, observed_unix_s: Date.now() / 1000 },
    generation: { enabled_at_startup: true, enabled: false, controllable: true },
  };
  const snapshot = normalizeSnapshot(raw);
  assert.equal(snapshot.generationEnabled, false);
  assert.equal(snapshot.generationControllable, true);
  assert.equal(livePresentation(snapshot, null, 'connected').signals.auto, false);
  assert.equal(
    normalizeSnapshot({ ...raw, generation: { enabled_at_startup: true } }).generationControllable,
    false
  );
});

test('glyph is the only toggle, exposes accessible help without popups, and preserves pending intent', () => {
  const html = renderToStaticMarkup(
    createElement(DashboardSignals, {
      chill: false,
      playing: false,
      preparing: false,
      recording: false,
      auto: false,
      autoDesired: true,
      autoPending: true,
      readOnly: true,
      autoReadOnly: false,
      onAuto: () => {},
      onChill: () => {},
      statusLabel: 'Autopilot request pending',
    })
  );
  const glyph = html.match(/<button[^>]*matrix-signal[^>]*>/)![0];
  assert.match(glyph, /aria-pressed="true"/);
  assert.match(glyph, /aria-busy="true"/);
  assert.doesNotMatch(glyph, /disabled|title=/);
  assert.match(glyph, /aria-label="Autopilot on/);
  assert.doesNotMatch(html, /Experimental/);
  assert.doesNotMatch(html, /signal-caption|title=/);
  assert.match(glyph, /aria-description="Autopilot request pending/);
});

test('authenticated Autopilot 202 stays pending until its authoritative receipt', async () => {
  let state: MasterCommandState = { pending: false, desired: null, error: null };
  const requests: { input: RequestInfo | URL; init?: RequestInit }[] = [];
  const fetcher = (async (input: RequestInfo | URL, init?: RequestInit) => {
    requests.push({ input, init });
    return new Response(
      JSON.stringify(
        requests.length === 1
          ? { session_id: 's', token: 'cap' }
          : { request_id: JSON.parse(init!.body as string).request_id, status: 'pending' }
      ),
      { status: requests.length === 1 ? 200 : 202 }
    );
  }) as typeof fetch;
  let id = '';
  const commands = new MasterCommands(
    (next) => {
      state = next;
    },
    (value, session, requestId, signal) => {
      id = requestId;
      return setAutopilot(value === 1, session, requestId, signal, fetcher);
    },
    0,
    1000,
    'Autopilot'
  );
  try {
    commands.observe('s', 0);
    commands.request(1);
    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(state.pending, true);
    assert.equal(state.error, null);
    assert.equal(requests[1].input, '/api/v1/autopilot');
    assert.equal((requests[1].init!.headers as Record<string, string>).Authorization, 'Bearer cap');
    assert.equal(JSON.parse(requests[1].init!.body as string).autopilot, true);
    commands.request(0);
    commands.observe('s', 1, [{ request_id: id, status: 'acknowledged' }]);
    assert.equal(state.desired, 0);
    assert.equal(state.pending, true);
    commands.observe('new-engine', 0);
    assert.equal(state.pending, false);
  } finally {
    commands.dispose();
  }
});

test('both local frontend servers proxy the authenticated Autopilot route', async () => {
  const { default: viteConfig } = await import('../vite.config.ts');
  for (const section of [viteConfig.server, viteConfig.preview]) {
    const keys = Object.keys(section?.proxy ?? {});
    assert.ok(
      keys.some((k) => new RegExp(k).test('/api/v1/autopilot')),
      'expected proxy rule matching /api/v1/autopilot'
    );
  }
});

test('generation animation takes priority until the previous show finishes', () => {
  const snapshot = normalizeSnapshot({
    schema_version: 1,
    session: { id: 's', revision: 1, observed_unix_s: Date.now() / 1000 },
    playback: { identity: { track_id: 'a' }, state: 'playing' },
    control: { selected_mode: 'concert' },
    show: { active: true },
    lighting: { mode: 'cached-concert' },
    generation: {
      enabled: true,
      controllable: true,
      status: { generation_busy: true, state: 'capturing', active_identity: { track_id: 'a' } },
    },
  });
  assert.equal(livePresentation(snapshot, 0, 'connected').signals.phase, 'processing');
  snapshot.generationStatus = { state: 'capturing', active_identity: { track_id: 'a' } };
  assert.equal(livePresentation(snapshot, 0, 'connected').signals.phase, 'recording');
  snapshot.generationEnabled = false;
  assert.equal(livePresentation(snapshot, 0, 'connected').signals.phase, 'ready');
});

test('rapid on/off presses let the tap pulse finish without canceling status animations', () => {
  const media = Object.getOwnPropertyDescriptor(globalThis, 'matchMedia');
  const location = Object.getOwnPropertyDescriptor(globalThis, 'location');
  const animations: { id: string; playState: string; pending: boolean; cancel: () => void }[] = [
    {
      id: 'status-scan',
      playState: 'running',
      pending: false,
      cancel: () => assert.fail('Status scan canceled'),
    },
  ];
  let starts = 0;
  const dot = {
    parentElement: { children: [] as unknown[] },
    animate: () => {
      starts++;
      const animation = {
        id: '',
        playState: 'running',
        pending: false,
        cancel: () => assert.fail('Tap pulse canceled'),
      };
      animations.push(animation);
      return animation;
    },
  };
  dot.parentElement.children.push(dot);
  const button = {
    getAnimations: () => animations,
    querySelectorAll: () => [dot],
  } as unknown as HTMLButtonElement;
  try {
    Object.defineProperty(globalThis, 'matchMedia', {
      configurable: true,
      value: () => ({ matches: false }),
    });
    Object.defineProperty(globalThis, 'location', { configurable: true, value: { search: '' } });
    pulseMatrixGlyph(button);
    pulseMatrixGlyph(button);
    assert.equal(starts, 1, 'Off must not restart or truncate the first tap');
    animations[1].playState = 'finished';
    pulseMatrixGlyph(button);
    assert.equal(starts, 2, 'A later press can pulse again');
  } finally {
    if (media) Object.defineProperty(globalThis, 'matchMedia', media);
    else Reflect.deleteProperty(globalThis, 'matchMedia');
    if (location) Object.defineProperty(globalThis, 'location', location);
    else Reflect.deleteProperty(globalThis, 'location');
  }
});

test('rendered dot timing follows the documented twinkle, orbit, and scan sequences', () => {
  const delays = (phase: 'processing' | 'recording' | 'ready') => {
    const html = renderToStaticMarkup(
      createElement(DashboardSignals, {
        chill: false,
        playing: phase === 'ready',
        preparing: phase === 'processing',
        recording: phase === 'recording',
        auto: true,
        phase,
        onAuto: () => {},
        onChill: () => {},
      })
    );
    return Array.from(html.matchAll(/<i[^>]*style="animation-delay:(\d+)ms"/g), (match) =>
      Number(match[1])
    );
  };
  // Reference: 1200 ms cycle; documented sixteen-step twinkle permutation.
  assert.deepEqual(
    delays('processing'),
    [525, 150, 825, 375, 1050, 675, 0, 900, 225, 1125, 450, 750, 975, 75, 600, 300]
  );
  // Clockwise outer ring, 150 ms apart; center and hidden corners stay steady.
  assert.deepEqual(
    delays('recording'),
    [0, 0, 150, 0, 1050, 0, 0, 300, 900, 0, 0, 450, 0, 750, 600, 0]
  );
  // Scan advances a column every tenth of the cycle.
  assert.deepEqual(
    delays('ready'),
    [0, 120, 240, 360, 0, 120, 240, 360, 0, 120, 240, 360, 0, 120, 240, 360]
  );
});

test('routine skips and other-track outcomes do not mark header Not ready or Autopilot failed', () => {
  const mk = (reason: string, outcomeTrack = 'track-a') =>
    normalizeSnapshot({
      schema_version: 1,
      session: { id: 's', revision: 1, observed_unix_s: Date.now() / 1000 },
      playback: { identity: { track_id: 'track-a' }, state: 'playing' },
      control: { selected_mode: 'concert' },
      lighting: { mode: 'album-art-ambient' },
      show: { active: false, selected: null },
      generation: {
        enabled: true,
        controllable: true,
        status: {
          state: 'prearmed',
          last_outcome: { reason, identity: { track_id: outcomeTrack } },
        },
      },
    });
  for (const reason of [
    'early_track_change_or_skip',
    'candidate_first_observed_midway',
    'pause_or_stop_before_end',
    'verified_show_available',
  ]) {
    const model = livePresentation(mk(reason), 15, 'connected');
    assert.equal(model.status, 'Ready');
    assert.notEqual(model.signals.phase, 'failed');
  }
  const staleFailure = livePresentation(mk('generation_failed', 'other-track'), 15, 'connected');
  assert.equal(staleFailure.status, 'Ready');
  assert.equal(staleFailure.signals.phase, 'idle');

  const currentFailure = livePresentation(mk('generation_failed', 'track-a'), 15, 'connected');
  assert.equal(
    currentFailure.status,
    'Ready',
    'acquisition failure stays scoped to Autopilot, not system readiness'
  );
  assert.equal(currentFailure.signals.phase, 'failed');
  assert.equal(currentFailure.signals.statusLabel, 'Couldn\u2019t build show');
  assert.equal(
    livePresentation(mk('qpc_gap_or_overlap'), 15, 'connected').signals.statusLabel,
    'Audio gap · Replay from start'
  );
  for (const reason of ['beat_this_dependencies_missing', 'beat_this_model_missing']) {
    assert.equal(
      livePresentation(mk(reason), 15, 'connected').signals.statusLabel,
      'Finish Beat This! setup'
    );
  }
});

test('signal descriptions reflect active combinations and Autopilot animations', () => {
  const combined = renderToStaticMarkup(
    createElement(DashboardSignals, {
      artwork: true,
      chill: true,
      playing: false,
      preparing: false,
      recording: true,
      phase: 'recording',
      auto: true,
      statusLabel: 'Recording song for show',
      onAuto: () => {},
      onChill: () => {},
      onArtwork: () => {},
    })
  );
  assert.match(combined, /Album Art \+ Chill · Click for Concert/);
  assert.match(combined, /Chill · Softens Album Art · Click to turn off/);
  assert.match(combined, /Recording song for show · Click to turn Autopilot off/);

  const wave = renderToStaticMarkup(
    createElement(DashboardSignals, {
      artwork: false,
      chill: false,
      playing: true,
      preparing: false,
      recording: false,
      phase: 'ready',
      auto: false,
      onAuto: () => {},
      onChill: () => {},
    })
  );
  assert.match(wave, /Concert show playing · Click to turn Autopilot on/);
});
