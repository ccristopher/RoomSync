import { test } from 'node:test';

import assert from 'node:assert/strict';

import { createElement } from 'react';

import { renderToStaticMarkup } from 'react-dom/server';

import { Channels } from '../src/components/Channels';

import { normalizeSnapshot } from '../src/live/adapter';

import { setFixtureConnection, setFixtureTrim } from '../src/live/api';

import { MasterCommands } from '../src/live/masterCommands';

import type { ApiSnapshot } from '../src/live/api';

import type { MasterCommandState } from '../src/live/masterCommands';

const sleep = () => new Promise((resolve) => setTimeout(resolve, 10));

function snapshot(trim: unknown) {
  return normalizeSnapshot({
    schema_version: 1,
    session: { id: 's', revision: 1, observed_unix_s: Date.now() / 1000 },

    lighting: {
      fixtures: [
        { id: 'h6076', name: 'Bar', connected: true, brightness: 23, color: [1, 2, 3], trim },
      ],
    },
  } as ApiSnapshot);
}

test('trim normalizes independently of reported output and unknown trim stays unavailable', () => {
  const state = snapshot(60);

  assert.equal(state.fixtures[0].trim, 60);
  assert.equal(state.outputs[0].level, 23);

  for (const invalid of [null, undefined, true, '60', 60.5, -1, 101])
    assert.equal(snapshot(invalid).fixtures[0].trim, null);
});

test('Live slider shows pending input, Auto is available, colors stay disabled and no expiry is promised', () => {
  const state = snapshot(60);
  state.fixtures[0].trimInput = 40;
  state.fixtures[0].trimPending = true;

  const render = (canSetTrim: boolean) =>
    renderToStaticMarkup(
      createElement(Channels, {
        fixtures: state.fixtures,
        outputs: state.outputs,
        selected: 'h6076',
        mode: 'show',
        enabled: true,

        readOnly: true,
        canSetTrim,
        onChange: () => {},
        onSelect: () => {},
      })
    );

  const html = render(true);

  assert.match(html, /Trim <output class="mono">40%/);

  assert.match(html, /aria-label="Bar brightness trim" aria-busy="true"/);

  assert.doesNotMatch(html, /disabled="" aria-label="Return Bar to Auto"/);

  assert.match(html, /class="channel-color" disabled=""/);

  assert.match(html, /Persistent maximum brightness after Master/);

  assert.doesNotMatch(html, /20 seconds/);

  assert.match(render(false), /value="40"/);

  assert.match(render(false), /disabled="" aria-label="Bar brightness trim"/);
});

test('trim uses authenticated scoped API with fixture identity', async () => {
  const calls: { path: string; init: RequestInit }[] = [];

  const fetcher = (async (path, init) => {
    calls.push({ path: String(path), init: init! });

    return new Response(
      JSON.stringify(
        calls.length === 1
          ? { session_id: 's', token: 'cap' }
          : { request_id: 'r', status: 'acknowledged' }
      )
    );
  }) as typeof fetch;

  await setFixtureTrim('h6076', 60, 's', 'r', new AbortController().signal, fetcher);

  assert.deepEqual(
    calls.map((c) => c.path),
    ['/api/v1/control-session', '/api/v1/fixture-trim']
  );

  assert.deepEqual(JSON.parse(calls[1].init.body as string), {
    session_id: 's',
    request_id: 'r',
    intent: 'set-fixture-trim',
    fixture: 'h6076',
    trim: 60,
  });

  assert.equal((calls[1].init.headers as Record<string, string>).Authorization, 'Bearer cap');

  await assert.rejects(
    setFixtureTrim('h6076', 60.5, 's', 'r', new AbortController().signal, fetcher)
  );
});

test('independent fixture queues coalesce rapid edits and Auto wins over older receipts', async () => {
  const calls: { fixture: string; value: number; id: string; signal: AbortSignal }[] = [];

  const states: Record<string, MasterCommandState> = {};

  const queue = (fixture: string) =>
    new MasterCommands(
      (state) => {
        states[fixture] = state;
      },

      async (value, _session, id, signal) => {
        calls.push({ fixture, value, id, signal });
        return { request_id: id, status: 'acknowledged' };
      },
      1,
      1000,
      fixture
    );

  const a = queue('h6076'),
    b = queue('zengge');

  try {
    a.observe('s', 100);
    b.observe('s', 100);

    for (let n = 99; n >= 60; n--) a.request(n);

    b.request(20);
    await sleep();

    assert.equal(calls.length, 2);

    const first = calls.find((c) => c.fixture === 'h6076')!;

    assert.equal(first.value, 60);

    a.request(40);
    a.request(100);

    a.observe('s', 60, [{ request_id: first.id, status: 'acknowledged' }]);

    assert.equal(states.h6076.desired, 100);

    await sleep();
    assert.equal(calls.at(-1)!.value, 100);

    assert.equal(states.zengge.desired, 20);

    a.observe(null, 60);
    b.observe('new-session', 100);

    assert.equal(states.h6076.desired, null);
    assert.equal(states.zengge.desired, null);

    assert.equal(calls.at(-1)!.signal.aborted, true);
  } finally {
    a.dispose();
    b.dispose();
  }
});

test('development and preview proxies forward the trim endpoint to the engine', async () => {
  const { default: config } = await import('../vite.config');

  for (const proxy of [config.server?.proxy, config.preview?.proxy]) {
    const route = Object.entries(proxy ?? {}).find(([pattern]) =>
      new RegExp(pattern).test('/api/v1/fixture-trim')
    );

    assert.ok(route, 'trim POST must reach Python through both frontend servers');

    assert.equal((route[1] as { target: string }).target, 'http://127.0.0.1:8765');
  }
});

test('Color Lock uses authenticated fixture scope, preserves trim on selection and resets both only on Auto', async () => {
  const { setFixtureColor } = await import('../src/live/api');

  const { ColorCommands } = await import('../src/live/colorCommands');

  const calls: Record<string, unknown>[] = [];

  const fetcher = (async (path, init) => {
    if (String(path).endsWith('control-session'))
      return new Response(JSON.stringify({ session_id: 's', token: 'cap' }));

    calls.push(JSON.parse(init!.body as string));

    return new Response(JSON.stringify({ request_id: 'r', status: 'acknowledged' }));
  }) as typeof fetch;

  await setFixtureColor('h6076', '#ff0000', 's', 'r', new AbortController().signal, fetcher);

  assert.deepEqual(calls[0].color_lock, [255, 0, 0]);
  assert.equal(calls[0].reset_trim, undefined);

  await setFixtureColor('h6076', 'auto', 's', 'r', new AbortController().signal, fetcher);

  assert.equal(calls[1].color_lock, null);
  assert.equal(calls[1].reset_trim, true);

  const sent: { value: string; id: string }[] = [];

  let desired: string | null = null;

  const queue = new ColorCommands(
    (s) => {
      desired = s.desired;
    },
    async (value, _session, id) => {
      sent.push({ value, id });
    }
  );

  try {
    queue.observe('s', 'auto');
    queue.request('#ff0000');
    queue.request('#00ff00');

    await new Promise((r) => setTimeout(r, 60));

    assert.equal(sent.length, 1);
    assert.equal(sent[0].value, '#00ff00');

    queue.request('auto');
    queue.observe('s', '#00ff00', [{ request_id: sent[0].id, status: 'acknowledged' }]);

    assert.equal(desired, 'auto');

    queue.observe(null, 'auto');
    assert.equal(desired, null);
  } finally {
    queue.dispose();
  }

  const { default: config } = await import('../vite.config');

  for (const proxy of [config.server?.proxy, config.preview?.proxy])
    assert.ok(Object.keys(proxy ?? {}).some((p) => new RegExp(p).test('/api/v1/fixture-color')));
});

test('connection controls require engine support and display pending and failures', () => {
  const state = snapshot(100);

  const fixture = state.fixtures[0];

  const render = () =>
    renderToStaticMarkup(
      createElement(Channels, {
        fixtures: state.fixtures,
        outputs: state.outputs,
        selected: 'h6076',
        mode: 'show',
        enabled: true,

        readOnly: true,
        canSetTrim: true,
        onChange: () => {},
        onSelect: () => {},
      })
    );

  assert.match(render(), /class="channel-connection" disabled=""/);

  fixture.connectionSupported = true;

  assert.doesNotMatch(render(), /class="channel-connection" disabled/);

  fixture.connectionPending = true;
  fixture.connectionDesired = 0;

  assert.match(render(), /aria-busy="true"[^>]*>Disconnecting.../);

  fixture.connectionPending = false;
  fixture.connected = false;

  fixture.connectionError = 'Radio unavailable';

  assert.match(render(), />Connect<\/button>/);

  assert.match(render(), /role="status">Radio unavailable/);
});

test('connection intent authenticates and preserves explicit fixture and boolean target', async () => {
  const calls: { url: string; init?: RequestInit }[] = [];

  const fetcher = (async (url: string, init?: RequestInit) => {
    calls.push({ url, init });

    return new Response(
      JSON.stringify(
        calls.length === 1
          ? { session_id: 's', token: 'token' }
          : { request_id: 'r', status: 'pending' }
      ),
      { status: calls.length === 1 ? 200 : 202 }
    );
  }) as typeof fetch;

  await setFixtureConnection('h6076', false, 's', 'r', new AbortController().signal, fetcher);

  assert.equal(calls[1].url, '/api/v1/fixture-connection');

  assert.deepEqual(JSON.parse(calls[1].init!.body as string), {
    session_id: 's',
    request_id: 'r',
    intent: 'set-fixture-connection',
    fixture: 'h6076',
    connected: false,
  });

  assert.equal((calls[1].init!.headers as Record<string, string>).Authorization, 'Bearer token');
});

test('fixture controls contain valid UTF-8 symbols without encoding corruption', async () => {
  const { readFile } = await import('node:fs/promises');
  const source = await readFile(new URL('../src/components/Channels.tsx', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /[\u00c2\u00c3\ufffd]|\u00e2[\u20ac\u02c6\u2020]/);
  for (const code of [0x00b7, 0x2014, 0x2212, 0x21a9, 0x2022])
    assert.ok(source.includes(String.fromCharCode(code)));
});

test('Studio keeps connection controls inline and explains engine failures', () => {
  const state = snapshot(100);
  const fixture = state.fixtures[0];
  fixture.connectionSupported = true;
  fixture.connectionError = 'Connection request was not acknowledged: engine_stopped.';
  const html = renderToStaticMarkup(
    createElement(Channels, {
      fixtures: state.fixtures,
      outputs: state.outputs,
      selected: fixture.id,
      mode: 'show',
      enabled: true,
      readOnly: true,
      studioPanels: true,
      canSetTrim: true,
      onChange: () => {},
      onSelect: () => {},
    })
  );
  assert.match(html, /class="connection-toggle" aria-expanded="false"/);
  assert.match(html, /Brightness limit/);
  assert.match(html, /aria-label="Mute Bar" data-muted="false"/);
  assert.match(html, /class="light-strip".*class="channel-fader".*class="connection-toggle"/);
  assert.doesNotMatch(html, /channel-colors|channel-touchplate/);
  assert.match(html, /id="connection-h6076" class="studio-disclosure" data-open="false" inert=""/);
  assert.match(html, /RoomSync is offline/);
  assert.doesNotMatch(html, /engine_stopped|class="connection-panel"/);
});
