import type { LiveSnapshot } from '../live/adapter';
import type { Mode } from '../simulation/model';

export type AtmosphereActivity = 'playing' | 'artwork' | 'static';

// Fold half-time/double-time outliers into the perceptual groove octave [64, 164] BPM.
export function foldTempoBpm(bpm?: number | null): number | null {
  if (typeof bpm !== 'number' || !Number.isFinite(bpm) || bpm <= 0) return null;
  let folded = Math.max(40, Math.min(240, bpm));
  while (folded < 64) folded *= 2;
  while (folded > 164) folded /= 2;
  return folded;
}

export function tempoScale(bpm?: number | null): number {
  const folded = foldTempoBpm(bpm);
  if (folded === null) return 1;
  return 1 + 0.32 * Math.tanh(Math.log2(folded / 108) * 1.4);
}

// Visual displacement only: these rates never alter commanded fixture output.
export function atmosphereSpeed(
  activity: AtmosphereActivity,
  enabled: boolean,
  reduced: boolean,
  hasOutput: boolean,
  energy: number,
  bpm?: number | null
) {
  if (!enabled || reduced || !hasOutput || activity === 'static') return 0;
  const e = Math.max(0, Math.min(1, Number.isFinite(energy) ? energy : 0));
  const tempo = tempoScale(bpm);
  if (activity === 'artwork') return Math.min(0.032, (0.016 + 0.008 * e) * tempo);
  return Math.min(0.19, (0.035 + 0.13 * e * e) * tempo);
}

const MAJOR_CUE_RE = /drop|impact|climax|bloom|burst|strobe|flash/i;

// Derive quantized (0.02-step) musical energy from discrete snapshot observations,
// keeping 60fps Score playhead ticks isolated from shader uniform updates.
export function liveAtmosphereMotion(
  snapshot: LiveSnapshot | null,
  playing: boolean,
  activeShow: boolean,
  mode: Mode | null
): number {
  if (!playing || !snapshot || !mode || mode === 'idle') return 0;
  if (snapshot.chill === true) return 0.05;
  const levels = snapshot.outputs
    .filter((o) => o.connected && o.level !== null && o.level > 0)
    .map((o) => (o.authored > 0 ? o.authored : (o.level ?? 0)));
  if (!levels.length) return 0;
  const mean = levels.reduce((a, b) => a + b, 0) / levels.length;
  if (mode === 'artwork' || !activeShow) {
    const art = Math.max(0.1, Math.min(0.65, 0.1 + 0.55 * Math.max(0, (mean - 16) / 28)));
    return Math.round(art * 50) / 50;
  }
  const peak = Math.max(...levels);
  const levelSignal = 0.65 * mean + 0.35 * peak;
  const outputEnergy = Math.max(0, Math.min(1, (levelSignal - 20) / 75));
  let eventBoost = 0;
  if (snapshot.position !== null) {
    for (const event of snapshot.events) {
      if (event.time === null) continue;
      const dt = snapshot.position - event.time;
      if (dt < 0 || dt > 2.4) continue;
      const text = `${event.kind ?? ''} ${event.name}`;
      if (MAJOR_CUE_RE.test(text)) {
        eventBoost = Math.max(eventBoost, Math.pow(1 - dt / 2.4, 2));
      } else if (dt <= 1.8) {
        eventBoost = Math.max(eventBoost, 0.55 * Math.pow(1 - dt / 1.8, 2));
      }
    }
  }
  const raw = Math.min(1, outputEnergy * 0.78 + eventBoost * 0.38);
  return Math.round(raw * 50) / 50;
}
