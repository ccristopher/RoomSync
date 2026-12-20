import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MasterCommands } from '../src/live/masterCommands';
import type { MasterCommandState } from '../src/live/masterCommands';
import { setMasterBrightness } from '../src/live/api';
import type { ApiSnapshot } from '../src/live/api';
import { normalizeSnapshot } from '../src/live/adapter';
import { livePresentation } from '../src/presentation/model';

const sleep = (ms = 8) => new Promise((resolve) => setTimeout(resolve, ms));
function harness(timeout = 1000) {
  const states: MasterCommandState[] = [];
  const calls: {
    value: number;
    session: string;
    id: string;
    signal: AbortSignal;
    resolve: () => void;
    reject: (error: Error) => void;
  }[] = [];
  const send = ((value: number, session: string, id: string, signal: AbortSignal) =>
    new Promise((resolve, reject) => {
      calls.push({
        value,
        session,
        id,
        signal,
        resolve: () => resolve({ status: 'acknowledged', request_id: id }),
        reject,
      });
    })) as typeof setMasterBrightness;
  const queue = new MasterCommands((state) => states.push(state), send, 1, timeout);
  queue.observe('engine-a', 100);
  return { queue, calls, states, last: () => states.at(-1)! };
}

test('rapid input coalesces into one flight plus latest value; older ack cannot replace newer intent', async () => {
  const h = harness();
  try {
    for (let value = 99; value >= 50; value--) h.queue.request(value);
    await sleep();
    assert.equal(h.calls.length, 1);
    assert.equal(h.calls[0].value, 50);
    for (let value = 49; value >= 20; value--) h.queue.request(value);
    h.calls[0].resolve();
    await sleep();
    assert.equal(h.calls.length, 1, 'HTTP success alone does not retire a flight');
    assert.equal(h.last().desired, 20);
    assert.equal(h.last().pending, true);
    h.queue.observe('engine-a', 50, [{ request_id: h.calls[0].id, status: 'acknowledged' }]);
    assert.equal(h.last().desired, 20);
    await sleep();
    assert.equal(h.calls.length, 2);
    assert.equal(h.calls[1].value, 20);
    h.queue.observe('engine-a', 50, [{ request_id: h.calls[0].id, status: 'acknowledged' }]);
    assert.equal(h.last().desired, 20);
    assert.equal(h.last().pending, true);
    h.queue.observe('engine-a', 20, [{ request_id: h.calls[1].id, status: 'acknowledged' }]);
    assert.equal(h.last().pending, false);
    assert.equal(h.last().desired, null);
  } finally {
    h.queue.dispose();
  }
});

test('late HTTP failure for an acknowledged older command cannot cancel a newer command', async () => {
  const h = harness();
  try {
    h.queue.request(50);
    await sleep();
    h.queue.request(10);
    h.queue.observe('engine-a', 50, [{ request_id: h.calls[0].id, status: 'acknowledged' }]);
    await sleep();
    assert.equal(h.calls.length, 2);
    h.calls[0].reject(new Error('late network error'));
    await sleep();
    assert.equal(h.last().pending, true);
    assert.equal(h.last().desired, 10);
    assert.equal(h.last().error, null);
  } finally {
    h.queue.dispose();
  }
});

test('rejection, receipt timeout, disconnect and process restart discard unsent input without optimistic state', async () => {
  const h = harness(25);
  try {
    h.queue.request(30);
    await sleep();
    h.calls[0].reject(new Error('rejected'));
    await sleep();
    assert.equal(h.last().pending, false);
    assert.match(h.last().error!, /rejected/);
    h.queue.request(40);
    for (let i = 0; i < 100 && h.last().pending; i++) await sleep(5);
    assert.equal(h.last().pending, false);
    assert.match(h.last().error!, /timed out/);
    h.queue.request(20);
    await sleep();
    h.queue.request(10);
    h.queue.observe(null, 100);
    assert.equal(h.calls[2].signal.aborted, true);
    assert.equal(h.last().desired, null);
    h.queue.observe('engine-b', 100);
    h.queue.request(60);
    await sleep();
    assert.equal(h.calls.at(-1)!.session, 'engine-b');
    h.queue.observe('engine-b', 60, [{ request_id: h.calls.at(-1)!.id, status: 'rejected' }]);
    assert.equal(h.last().pending, false);
    assert.match(h.last().error!, /rejected/);
  } finally {
    h.queue.dispose();
  }
});

test('input clamps/rounds; returning to authoritative value and disposal suppress unnecessary delivery', async () => {
  const h = harness();
  h.queue.request(100);
  await sleep();
  assert.equal(h.calls.length, 0);
  h.queue.request(42.6);
  await sleep();
  assert.equal(h.calls[0].value, 43);
  h.queue.request(-20);
  assert.equal(h.last().desired, 0);
  h.queue.dispose();
  await sleep();
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].signal.aborted, true);
});

test('master client uses the authenticated scoped contract and rejects invalid integers', async () => {
  const calls: { input: RequestInfo | URL; init?: RequestInit }[] = [];
  const fetcher = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ input, init });
    return new Response(
      JSON.stringify(
        calls.length === 1
          ? { session_id: 'engine', token: 'runtime-capability' }
          : { request_id: 'request', status: 'acknowledged' }
      )
    );
  }) as typeof fetch;
  await setMasterBrightness(50, 'engine', 'request', new AbortController().signal, fetcher);
  assert.equal(calls[1].input, '/api/v1/master');
  assert.equal(
    (calls[1].init?.headers as Record<string, string>)['X-RoomSync-Intent'],
    'set-master'
  );
  assert.equal(
    (calls[1].init?.headers as Record<string, string>).Authorization,
    'Bearer runtime-capability'
  );
  assert.deepEqual(JSON.parse(calls[1].init?.body as string), {
    session_id: 'engine',
    request_id: 'request',
    intent: 'set-master',
    master_brightness: 50,
  });
  for (const value of [-1, 101, 50.1, NaN])
    await assert.rejects(
      setMasterBrightness(value, 'engine', 'request', new AbortController().signal, fetcher),
      /integer/
    );
  assert.equal(calls.length, 2);
});

test('dial presentation uses only the authoritative valid snapshot and disables writes while disconnected', () => {
  const raw: ApiSnapshot = {
    schema_version: 1,
    session: { id: 'engine', revision: 1, observed_unix_s: Date.now() / 1000 },
    control: { master_brightness: 50 },
  };
  const snap = normalizeSnapshot(raw);
  const model = livePresentation(snap, null, 'connected');
  assert.equal(model.master, 50);
  assert.equal(model.canSetMaster, true);
  assert.equal(model.power, null);
  assert.equal(livePresentation(snap, null, 'disconnected').canSetMaster, false);
  assert.equal(livePresentation(snap, null, 'disconnected').master, 50);
  for (const value of [-1, 101, 50.5])
    assert.equal(
      normalizeSnapshot({ ...raw, control: { master_brightness: value } }).masterBrightness,
      null
    );
});
