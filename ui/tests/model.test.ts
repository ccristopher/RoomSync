import { test } from 'node:test';
import assert from 'node:assert/strict';
import { commandOutputs, fixtures, sampleScene, sceneFor } from '../src/simulation/model';

test('master scales relative fixture contributions and zero mutes every command', () => {
  const scene = sampleScene(12);
  const full = commandOutputs(scene, fixtures, 100, true);
  const dim = commandOutputs(scene, fixtures, 37, true);
  full.forEach((v, i) => assert.ok(Math.abs(dim[i].level! - v.level! * 0.37) < 1e-9));
  assert.ok(commandOutputs(scene, fixtures, 0, true).every((v) => v.level === 0));
  assert.ok(commandOutputs(scene, fixtures, 100, false).every((v) => v.level === 0));
});
test('disconnection excludes only the unavailable fixture; manual color and trim are independent', () => {
  const scene = sampleScene(12);
  const config = fixtures.map((f) =>
    f.id === 'strip'
      ? { ...f, connected: false }
      : f.id === 'bar'
        ? { ...f, color: '#123456', brightness: 50 }
        : f
  );
  const outputs = commandOutputs(scene, config, 72, true);
  assert.equal(outputs[1].level, 0);
  assert.deepEqual(outputs[0].color, [18, 52, 86]);
  assert.ok(Math.abs(outputs[0].level! - scene.voices[0].level * 0.5 * 0.72) < 1e-9);
  assert.ok(Math.abs(outputs[2].level! - scene.voices[2].level * 0.72) < 1e-9);
});
test('sequence holds, builds, impacts, and settles deterministically', () => {
  assert.deepEqual(sampleScene(12), sampleScene(17));
  assert.ok(sampleScene(24.9).voices[0].level > sampleScene(19).voices[0].level);
  assert.equal(sampleScene(25.2).section, 'Impact');
  assert.equal(sampleScene(25.2).voices[0].level, 100);
  assert.ok(sampleScene(31).voices[0].level < sampleScene(25.2).voices[0].level);
  assert.deepEqual(sampleScene(100), sampleScene(48));
});
test('idle emits zero; artwork is a time-independent sustained palette', () => {
  assert.ok(commandOutputs(sceneFor('idle', 12), fixtures, 100, true).every((v) => v.level === 0));
  assert.deepEqual(sceneFor('artwork', 0), sceneFor('artwork', 45));
});

import { initial, reducer } from '../src/simulation/state';

test('simulated playback advances only while playing and pause preserves the current scene', () => {
  const playing = reducer(initial, { type: 'pause' });
  assert.equal(playing.playing, true);
  const advanced = reducer(playing, { type: 'tick', delta: 2 });
  assert.equal(advanced.time, initial.time + 2);
  const paused = reducer(advanced, { type: 'pause' });
  assert.equal(paused.playing, false);
  const held = reducer(paused, { type: 'tick', delta: 2 });
  assert.equal(held.time, paused.time);
  assert.deepEqual(sceneFor(held.mode, held.time), sceneFor(paused.mode, paused.time));
});

test('mode keys preserve show position and playback intent; active key is idempotent', () => {
  const playing = { ...initial, time: 23.5, playing: true };
  const artwork = reducer(playing, { type: 'mode', mode: 'artwork' });
  assert.equal(artwork.time, 23.5);
  assert.equal(artwork.playing, true);
  assert.equal(reducer(artwork, { type: 'tick', delta: 2 }).time, 23.5);
  const show = reducer(artwork, { type: 'mode', mode: 'show' });
  assert.equal(reducer(show, { type: 'tick', delta: 1 }).time, 24.5);
  assert.equal(reducer(show, { type: 'mode', mode: 'show' }), show);
});
test('manual auditions expire while paused and reset on seek or mode change', () => {
  const audition = reducer(initial, {
    type: 'fixture',
    id: 'strip',
    patch: { color: '#123456', brightness: 40 },
  });
  assert.equal(audition.fixtures[1].manualSeconds, 20);
  const nearEnd = reducer(audition, { type: 'tick', delta: 19 });
  assert.equal(nearEnd.fixtures[1].manualSeconds, 1);
  assert.equal(nearEnd.time, initial.time);
  const restored = reducer(nearEnd, { type: 'tick', delta: 1 });
  assert.equal(restored.fixtures[1].color, null);
  assert.equal(restored.fixtures[1].brightness, 100);
  for (const action of [
    { type: 'seek', time: 30 },
    { type: 'mode', mode: 'artwork' },
  ] as const) {
    const result = reducer(audition, action);
    assert.equal(result.fixtures[1].manualSeconds, 0);
    assert.equal(result.fixtures[1].color, null);
  }
});
test('power preserves playback position, master, and fixture settings', () => {
  const playing = { ...initial, playing: true };
  const off = reducer(playing, { type: 'power' });
  assert.equal(off.enabled, false);
  assert.equal(off.time, playing.time);
  assert.equal(off.playing, true);
  assert.equal(off.master, playing.master);
  assert.equal(off.fixtures, playing.fixtures);
});

import { atmosphereMapping } from '../src/components/atmosphereMapping';
test('Paper mapping gates disconnected and powered-off radiance, and preserves slot identity', () => {
  const outputs = commandOutputs(sampleScene(12), fixtures, 72, true);
  const normal = atmosphereMapping(outputs, true, 0.16);
  const disconnected = atmosphereMapping(
    outputs.map((o, i) => (i === 1 ? { ...o, connected: false } : o)),
    true,
    0.16
  );
  assert.equal(normal.colors[0], disconnected.colors[0]);
  assert.equal(disconnected.colors[2], '#090c12');
  assert.notEqual(normal.colors[2], disconnected.colors[2]);
  assert.ok(atmosphereMapping(outputs, false, 0).colors.every((c) => c === '#090c12'));
  const zero = commandOutputs(sampleScene(12), fixtures, 0, true);
  assert.ok(atmosphereMapping(zero, true, 0).colors.every((c) => c === '#090c12'));
  assert.notEqual(normal.frame, atmosphereMapping(outputs, true, 1).frame);
});

import { atmosphereSpeed, foldTempoBpm, tempoScale } from '../src/components/atmosphereMotion';
test('living light has a quiet baseline, stronger event energy, and static gates', () => {
  const baseline = atmosphereSpeed('playing', true, false, true, 0);
  assert.ok(baseline > 0);
  assert.ok(atmosphereSpeed('artwork', true, false, true, 1) < baseline);
  assert.ok(atmosphereSpeed('playing', true, false, true, 0.5) > baseline);
  assert.ok(
    atmosphereSpeed('playing', true, false, true, 1) >
      atmosphereSpeed('playing', true, false, true, 0.5)
  );
  assert.equal(atmosphereSpeed('static', true, false, true, 1), 0);
  assert.equal(atmosphereSpeed('playing', false, false, true, 1), 0);
  assert.equal(atmosphereSpeed('playing', true, true, true, 1), 0);
  assert.equal(atmosphereSpeed('playing', true, false, false, 1), 0);
});

test('tempo scaling folds half/double time smoothly and stays restrained across genres', () => {
  assert.equal(foldTempoBpm(null), null);
  assert.equal(foldTempoBpm(54), 108);
  assert.ok(Math.abs((foldTempoBpm(217.6) ?? 0) - 108.8) < 1e-9);
  assert.equal(tempoScale(null), 1);
  assert.equal(tempoScale(54), tempoScale(108));
  assert.ok(tempoScale(78) < tempoScale(108));
  assert.ok(tempoScale(145) > tempoScale(108));
  assert.ok(tempoScale(145) < 1.35);
  assert.ok(
    atmosphereSpeed('playing', true, false, true, 0.5, 145) >
      atmosphereSpeed('playing', true, false, true, 0.5, 78)
  );
  assert.ok(
    atmosphereSpeed('artwork', true, false, true, 1, 152) <
      atmosphereSpeed('playing', true, false, true, 0)
  );
  assert.ok(
    atmosphereSpeed('artwork', true, false, true, 1, 152) <
      atmosphereSpeed('playing', true, false, true, 0, 152)
  );
  assert.equal(atmosphereSpeed('playing', true, true, true, 1, 145), 0);
});

test('display lift remains monotonic, fixture-derived, and black when off', () => {
  const scene = sampleScene(12);
  const dim = atmosphereMapping(commandOutputs(scene, fixtures, 20, true), true, 0.16);
  const bright = atmosphereMapping(commandOutputs(scene, fixtures, 80, true), true, 0.16);
  const lightness = (hex: string) =>
    [1, 3, 5].reduce((v, i) => v + parseInt(hex.slice(i, i + 2), 16), 0);
  assert.ok(bright.colors.every((c) => /^#[0-9a-f]{6}$/.test(c)));
  assert.ok(lightness(bright.colors[0]) > lightness(dim.colors[0]));
  assert.ok(lightness(bright.colors[1]) > lightness(dim.colors[1]));
  assert.ok(
    atmosphereMapping(commandOutputs(scene, fixtures, 100, true), false, 0.16).colors.every(
      (c) => c === '#090c12'
    )
  );
});

test('preparation LED demo completes deterministically and cancels without changing the music', () => {
  const starting = { ...initial, time: 17, playing: true };
  const pending = reducer(starting, { type: 'prepare' });
  assert.equal(pending.preparationSeconds, 3);
  assert.equal(pending.time, 17);
  assert.equal(pending.playing, true);
  const canceled = reducer(pending, { type: 'prepare' });
  assert.equal(canceled.preparationSeconds, 0);
  assert.equal(canceled.time, 17);
  assert.equal(reducer(pending, { type: 'mode', mode: 'artwork' }).preparationSeconds, 0);
  const paused = { ...pending, playing: false };
  const halfway = reducer(paused, { type: 'tick', delta: 1.5 });
  assert.equal(halfway.preparationSeconds, 1.5);
  const ready = reducer(halfway, { type: 'tick', delta: 1.5 });
  assert.equal(ready.preparationSeconds, 0);
  assert.equal(ready.time, 17);
  assert.equal(ready.fixtures[0].brightness, initial.fixtures[0].brightness);
});

test('Chill toggles back to the mode it interrupted', () => {
  for (const mode of ['show', 'artwork'] as const) {
    const before = reducer(initial, { type: 'mode', mode });
    const chill = reducer(before, { type: 'toggleChill' });
    assert.equal(chill.mode, 'chill');
    const restored = reducer(chill, { type: 'toggleChill' });
    assert.equal(restored.mode, mode);
    assert.equal(restored.time, before.time);
    assert.equal(restored.playing, before.playing);
  }
});

test('score labels retain the theme and occurrence when available', async () => {
  const { scoreSectionLabel } = await import('../src/components/scoreLayout');
  assert.equal(scoreSectionLabel('2. The Drop / Chorus [Theme B Occ #12]'), 'Theme B · 12');
  assert.equal(scoreSectionLabel('3. The Drop / Chorus'), 'Chorus');
  assert.equal(scoreSectionLabel('4. Tension Buildup'), 'Buildup');
});
