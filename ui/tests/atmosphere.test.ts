import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setChill } from '../src/live/api';
import { normalizeSnapshot } from '../src/live/adapter';
import { livePresentation } from '../src/presentation/model';
import { atmosphereMapping } from '../src/components/atmosphereMapping';
import type { Output } from '../src/simulation/model';

test('one connected strip fills the mesh at low brightness and relinquishes it on reconnect', () => {
  const lamp: Output = {
    id: 'h6076',
    connected: false,
    level: 100,
    color: [255, 0, 0],
    authored: 100,
    trim: 100,
  };
  const strip: Output = { ...lamp, id: 'h617a', connected: true, color: [0, 8, 40], level: 2 };
  const palette = (change: Partial<Output>, connected = false, enabled = true) =>
    atmosphereMapping(
      [
        { ...lamp, connected },
        { ...strip, ...change },
        { ...lamp, id: 'zengge', connected },
      ],
      enabled,
      0
    ).colors;
  const dim = palette({});
  assert.equal(new Set(dim).size, 5);
  assert.ok(
    dim.every((hex) => parseInt(hex.slice(5), 16) > 30 && parseInt(hex.slice(1, 3), 16) < 30)
  );
  assert.notDeepEqual(dim, palette({ level: 100 }));
  assert.equal(palette({}, true)[0], '#ff0000');
  for (const change of [{ level: 0 }, { level: null }, { color: null }, { connected: false }])
    assert.ok(palette(change).every((hex) => hex === '#090c12'));
  assert.ok(palette({}, false, false).every((hex) => hex === '#090c12'));
  assert.ok(palette({ color: [0, 0, 0] }).every((hex) => hex === '#000000'));
  assert.deepEqual(palette({ color: [0, 0, 0], segmentColors: Array(15).fill([0, 8, 40]) }), dim);
});

test('Chill uses a scoped authenticated boolean intent and rejects errors', async () => {
  const calls: { path: string; init?: RequestInit }[] = [];
  let reject = false;
  const fetcher = (async (path, init) => {
    calls.push({ path: String(path), init });
    return new Response(
      JSON.stringify(
        String(path).endsWith('control-session')
          ? { session_id: 's', token: 'cap' }
          : {
              request_id: 'r',
              status: reject ? 'rejected' : 'acknowledged',
              reason: 'test rejection',
            }
      ),
      { status: reject && String(path).endsWith('/chill') ? 409 : 200 }
    );
  }) as typeof fetch;
  for (const chill of [true, false]) {
    await setChill(chill, 's', 'r', new AbortController().signal, fetcher);
    const call = calls.at(-1)!;
    assert.equal(call.path, '/api/v1/chill');
    assert.equal((call.init!.headers as Record<string, string>).Authorization, 'Bearer cap');
    assert.equal((call.init!.headers as Record<string, string>)['X-RoomSync-Intent'], 'set-chill');
    assert.deepEqual(JSON.parse(call.init!.body as string), {
      session_id: 's',
      request_id: 'r',
      intent: 'set-chill',
      chill,
    });
  }
  reject = true;
  await assert.rejects(
    setChill(true, 's', 'r', new AbortController().signal, fetcher),
    /Chill request was not acknowledged/
  );
  await assert.rejects(
    setChill(1 as unknown as boolean, 's', 'r', new AbortController().signal, fetcher),
    /Chill must/
  );
  await assert.rejects(
    setChill(true, 'new-session', 'r', new AbortController().signal, fetcher),
    /restarted/
  );
});

test('Chill policy is independent of selected mode, Score and connection availability', () => {
  const raw = {
    schema_version: 1,
    session: { id: 's', revision: 1, observed_unix_s: Date.now() / 1000 },
    control: { selected_mode: 'concert' as const, chill: true },
    lighting: { mode: 'cached-concert' },
    show: { active: true },
  };
  const snapshot = normalizeSnapshot(raw);
  const model = livePresentation(snapshot, 12, 'connected');
  assert.equal(snapshot.chill, true);
  assert.equal(model.signals.chill, true);
  assert.equal(model.baseMode, 'show');
  assert.equal(model.scoreOpen, true);
  assert.equal(model.canSetChill, true);
  assert.equal(livePresentation(snapshot, 12, 'disconnected').canSetChill, false);
  const unknown = normalizeSnapshot({ ...raw, control: { selected_mode: 'concert' } });
  assert.equal(unknown.chill, null);
  assert.equal(livePresentation(unknown, 12, 'connected').canSetChill, false);
});

test('development and preview servers proxy Chill through the existing API boundary', async () => {
  const { default: config } = await import('../vite.config');
  for (const proxy of [config.server?.proxy, config.preview?.proxy]) {
    const match = Object.entries(proxy ?? {}).find(([pattern]) =>
      new RegExp(pattern).test('/api/v1/chill')
    );
    assert.ok(match);
    assert.equal((match[1] as { target: string }).target, 'http://127.0.0.1:8765');
  }
});
