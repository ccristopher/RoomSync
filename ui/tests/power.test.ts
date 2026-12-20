import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MasterCommands } from '../src/live/masterCommands';
import type { MasterCommandState } from '../src/live/masterCommands';
import { setLightingPower, setMasterBrightness } from '../src/live/api';
import type { ApiSnapshot } from '../src/live/api';
import { normalizeSnapshot } from '../src/live/adapter';
import { livePresentation, demoPresentation } from '../src/presentation/model';
import { initial } from '../src/simulation/state';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { Channels } from '../src/components/Channels';
import { atmosphereMapping } from '../src/components/atmosphereMapping';

const sleep = () => new Promise((resolve) => setTimeout(resolve, 20));
test('live power gates fixture and atmosphere output until the engine reports on', () => {
  const raw: ApiSnapshot = {
    schema_version: 1,
    session: { id: 'engine', revision: 1, observed_unix_s: Date.now() / 1000 },
    control: { power: { policy: 'on', dispatch: 'unchanged' } },
    lighting: { fixtures: [{ id: 'h617a', color: [10, 20, 30], brightness: 60, connected: true }] },
  };
  const snapshot = normalizeSnapshot(raw);
  const pendingOff = livePresentation(snapshot, null, 'connected', 0);
  const offSnapshot = normalizeSnapshot({
    ...raw,
    control: { power: { policy: 'off', dispatch: 'completed' } },
  });
  for (const model of [
    pendingOff,
    livePresentation(offSnapshot, null, 'connected'),
    livePresentation(offSnapshot, null, 'connected', 1),
  ]) {
    assert.equal(model.enabled, false);
    assert.equal(model.outputs[0].level, 0);
    assert.equal(model.atmosphereOutputs![0].level, 0);
    assert.deepEqual(
      atmosphereMapping(model.atmosphereOutputs!, model.enabled, 0),
      atmosphereMapping([], false, 0)
    );
    const html = renderToStaticMarkup(
      createElement(Channels, {
        fixtures: model.fixtures,
        outputs: model.outputs,
        enabled: model.enabled,
        mode: 'idle',
        selected: null,
        readOnly: true,
        onSelect: () => {},
        onChange: () => {},
      })
    );
    assert.match(html, /--radiance:0;--glow:0/);
  }
  assert.deepEqual(snapshot.outputs[0].color, [10, 20, 30]);
  assert.equal(snapshot.outputs[0].level, 60);
  assert.equal(livePresentation(snapshot, null, 'connected').outputs[0].level, 60); // rejected request or authoritative on
  assert.equal(livePresentation(snapshot, null, 'disconnected', 0).outputs[0].level, 60);
});
test('power uses the existing authorization boundary and only explicit on/off values', async () => {
  const calls: { input: RequestInfo | URL; init?: RequestInit }[] = [];
  const fetcher = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ input, init });
    return new Response(
      JSON.stringify(
        calls.length === 1
          ? { session_id: 'engine', token: 'session-capability' }
          : { request_id: 'off', status: 'acknowledged' }
      )
    );
  }) as typeof fetch;
  await setLightingPower('off', 'engine', 'off', new AbortController().signal, fetcher);
  assert.equal(calls[1].input, '/api/v1/power');
  assert.equal(
    (calls[1].init?.headers as Record<string, string>)['X-RoomSync-Intent'],
    'set-power'
  );
  assert.equal(
    (calls[1].init?.headers as Record<string, string>).Authorization,
    'Bearer session-capability'
  );
  assert.deepEqual(JSON.parse(calls[1].init?.body as string), {
    session_id: 'engine',
    request_id: 'off',
    intent: 'set-power',
    power: 'off',
  });
  await assert.rejects(
    setLightingPower('invalid' as 'on', 'engine', 'bad', new AbortController().signal, fetcher),
    /on or off/
  );
  assert.equal(calls.length, 2);
});

test('rapid power toggles retain latest intent and old acknowledgement/error cannot overwrite it', async () => {
  const calls: {
    value: number;
    id: string;
    signal: AbortSignal;
    reject: (error: Error) => void;
  }[] = [];
  let latest: MasterCommandState = { pending: false, desired: null, error: null };
  const send = ((value: number, _session: string, id: string, signal: AbortSignal) =>
    new Promise((_resolve, reject) =>
      calls.push({ value, id, signal, reject })
    )) as typeof setMasterBrightness;
  const queue = new MasterCommands(
    (state) => {
      latest = state;
    },
    send,
    1,
    1000,
    'Power'
  );
  try {
    queue.observe('engine', 1);
    for (let i = 0; i < 21; i++) queue.request(i % 2 === 0 ? 0 : 1);
    await sleep();
    assert.equal(calls.length, 1);
    assert.equal(calls[0].value, 0);
    queue.request(1);
    queue.observe('engine', 0, [{ request_id: calls[0].id, status: 'acknowledged' }]);
    assert.equal(latest.desired, 1);
    await sleep();
    assert.equal(calls.length, 2);
    calls[0].reject(new Error('old HTTP rejection'));
    await sleep();
    assert.equal(latest.pending, true);
    assert.equal(latest.error, null);
    queue.observe('engine', 1, [{ request_id: calls[1].id, status: 'acknowledged' }]);
    assert.equal(latest.pending, false);
    queue.request(0);
    await sleep();
    queue.observe(null, 1);
    assert.equal(calls[2].signal.aborted, true);
    assert.match(latest.error!, /Power request interrupted/);
    queue.observe('new-engine', 1);
    assert.equal(latest.desired, null);
  } finally {
    queue.dispose();
  }
});

test('power policy is distinct from master zero and physical feedback; atmosphere gates incomplete output', () => {
  const raw: ApiSnapshot = {
    schema_version: 1,
    session: { id: 'engine', revision: 1, observed_unix_s: Date.now() / 1000 },
    control: {
      selected_mode: 'concert',
      master_brightness: 0,
      power: { policy: 'on', dispatch: 'unchanged' },
    },
    lighting: {
      mode: 'cached-concert',
      fixtures: [{ id: 'h617a', color: [10, 20, 30], brightness: 60, connected: true }],
    },
    show: { active: true, selected: 'verified' },
  };
  const on = livePresentation(normalizeSnapshot(raw), 10, 'connected');
  assert.equal(on.power, true);
  assert.equal(on.master, 0);
  assert.equal(on.canSetPower, true);
  assert.equal(on.enabled, true);
  const off = livePresentation(
    normalizeSnapshot({
      ...raw,
      control: { ...raw.control, power: { policy: 'off', dispatch: 'pending' } },
    }),
    10,
    'connected'
  );
  assert.equal(off.power, false);
  assert.equal(off.enabled, false);
  assert.equal(off.powerPending, true);
  assert.match(off.powerMessage!, /Physical power is unverified/);
  assert.equal(off.scoreOpen, true);
  const partial = livePresentation(
    normalizeSnapshot({
      ...raw,
      control: {
        ...raw.control,
        power: {
          policy: 'on',
          dispatch: 'partial_failure',
          fixtures: [{ id: 'h617a', status: 'failed', error: 'mock' }],
        },
      },
    }),
    10,
    'connected'
  );
  assert.equal(partial.atmosphereOutputs![0].level, null);
  assert.equal(partial.outputs[0].level, 60);
  assert.match(partial.powerMessage!, /h617a: power dispatch failed/);
  assert.equal(livePresentation(normalizeSnapshot(raw), 10, 'disconnected').canSetPower, false);
  assert.equal(
    livePresentation(normalizeSnapshot({ ...raw, control: {} }), 10, 'connected').power,
    null
  );
  assert.equal(demoPresentation(initial).power, true);
  assert.equal(demoPresentation({ ...initial, enabled: false }).power, false);
});
