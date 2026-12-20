export type Mode = 'idle' | 'artwork' | 'show' | 'chill';
export type RGB = readonly [number, number, number];
export type FixtureConfig = {
  id: string;
  name: string;
  model: string;
  kind: 'bar' | 'strip' | 'projector' | 'unknown';
  colorLockKnown?: boolean;
  colorPending?: boolean;
  colorError?: string | null;
  trim?: number | null;
  trimInput?: number;
  trimPending?: boolean;
  trimError?: string | null;
  manualSeconds?: number;
  connected: boolean;
  brightness: number;
  color: string | null;
  connectionSupported?: boolean;
  connectionPending?: boolean;
  connectionDesired?: number | null;
  connectionError?: string | null;
  connectionKnown?: boolean;
  brightnessKnown?: boolean;
  colorScope?: string | null;
  lastCommand?: Record<string, unknown> | null;
};
export type Voice = { color: RGB; level: number };
export type Output = {
  id: string;
  connected: boolean;
  color: RGB | null;
  level: number | null;
  authored: number;
  trim: number;
  commanded?: boolean;
  segmentColors?: readonly (RGB | null)[] | null;
};
export type Scene = { name: string; section: string; motion: number; voices: Voice[] };
export const DURATION = 48;
export const fixtures: FixtureConfig[] = [
  {
    id: 'bar',
    name: 'Govee light bar',
    model: 'H6076 · Vertical',
    kind: 'bar',
    connected: true,
    brightness: 100,
    color: null,
  },
  {
    id: 'strip',
    name: 'LED strip',
    model: 'H617A · Indirect',
    kind: 'strip',
    connected: true,
    brightness: 100,
    color: null,
  },
  {
    id: 'projector',
    name: 'Sunset projector',
    model: 'ZENGGE · Wash',
    kind: 'projector',
    connected: true,
    brightness: 100,
    color: null,
  },
];
const rgb = (hex: string): RGB =>
  [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)) as unknown as RGB;
export const hexColor = (c: RGB) =>
  '#' + c.map((n) => Math.round(n).toString(16).padStart(2, '0')).join('');
const palette = (colors: string[], levels: number[]): Voice[] =>
  colors.map((c, i) => ({ color: rgb(c), level: levels[i] }));
type Cue = Scene & { at: number; transition: number };
// An illustrative 48-second excerpt, not an analysis of the named track.
export const cues: Cue[] = [
  {
    at: 0,
    name: 'First light',
    section: 'Opening',
    transition: 0,
    motion: 0,
    voices: palette(['#d68263', '#7a73c9', '#d7a653'], [42, 30, 38]),
  },
  {
    at: 8,
    name: 'Velvet bloom',
    section: 'Bloom',
    transition: 2.8,
    motion: 0.16,
    voices: palette(['#f28c78', '#9c7ee8', '#f0b95d'], [75, 58, 67]),
  },
  {
    at: 19,
    name: 'Gathering light',
    section: 'Buildup',
    transition: 5,
    motion: 0.48,
    voices: palette(['#fc8b78', '#b797f3', '#f6c183'], [93, 85, 80]),
  },
  {
    at: 25,
    name: 'All at once',
    section: 'Impact',
    transition: 0.15,
    motion: 1,
    voices: palette(['#ffcab1', '#d1c0ff', '#ffe1a8'], [100, 100, 95]),
  },
  {
    at: 26.2,
    name: 'Afterglow',
    section: 'Afterglow',
    transition: 2.3,
    motion: 0.28,
    voices: palette(['#db6b69', '#7960c4', '#e2a759'], [70, 52, 60]),
  },
  {
    at: 36,
    name: 'Blue hour',
    section: 'Coda',
    transition: 4,
    motion: 0.08,
    voices: palette(['#a17dab', '#6d8cda', '#ce8c68'], [48, 55, 32]),
  },
  {
    at: 44,
    name: 'Last light',
    section: 'Coda',
    transition: 3,
    motion: 0,
    voices: palette(['#b98083', '#776eae', '#c19468'], [28, 24, 20]),
  },
];
export const sections = [
  { name: 'Opening', at: 0 },
  { name: 'Bloom', at: 8 },
  { name: 'Buildup', at: 19 },
  { name: 'Afterglow', at: 25 },
  { name: 'Coda', at: 36 },
];
// Mark the event's onset; preview just after its transition so paused previews are useful.
export const events = [
  { at: 8, previewAt: 11, name: 'Bloom' },
  { at: 25, previewAt: 25.2, name: 'Impact' },
  { at: 36, previewAt: 40, name: 'Blue hour' },
];
export function sampleScene(time: number): Scene {
  const t = Math.min(DURATION, Math.max(0, time));
  let index = 0;
  for (let i = 1; i < cues.length; i++) if (t >= cues[i].at) index = i;
  const cue = cues[index],
    prev = cues[Math.max(0, index - 1)];
  const fraction = cue.transition ? Math.min(1, (t - cue.at) / cue.transition) : 1;
  const mix = fraction * fraction * (3 - 2 * fraction);
  return {
    name: cue.name,
    section: cue.section,
    motion: prev.motion + (cue.motion - prev.motion) * mix,
    voices: cue.voices.map((v, i) => ({
      level: prev.voices[i].level + (v.level - prev.voices[i].level) * mix,
      color: v.color.map(
        (n, j) => prev.voices[i].color[j] + (n - prev.voices[i].color[j]) * mix
      ) as unknown as RGB,
    })),
  };
}
export function sceneFor(mode: Mode, time: number): Scene {
  if (mode === 'show') return sampleScene(time);
  if (mode === 'chill')
    return {
      name: 'Soft glow',
      section: 'Chill',
      motion: 0,
      voices: palette(['#e99b7d', '#a18cce', '#e5af66'], [24, 19, 21]),
    };
  if (mode === 'artwork')
    return {
      name: 'Peach / lavender',
      section: 'Artwork ambience',
      motion: 0.1,
      voices: palette(['#e99b7d', '#a18cce', '#e5af66'], [56, 44, 48]),
    };
  return {
    name: 'A little quiet.',
    section: 'Idle',
    motion: 0,
    voices: palette(['#e99b7d', '#a18cce', '#e5af66'], [0, 0, 0]),
  };
}
export function commandOutputs(
  scene: Scene,
  config: FixtureConfig[],
  master: number,
  enabled: boolean
): Output[] {
  return config.map((f, i) => {
    const voice = scene.voices[i];
    return {
      id: f.id,
      connected: f.connected,
      color: f.color ? rgb(f.color) : voice.color,
      authored: voice.level,
      trim: f.brightness,
      level: enabled && f.connected ? (((voice.level * f.brightness) / 100) * master) / 100 : 0,
    };
  });
}
export const formatTime = (time: number) =>
  `${Math.floor(time / 60)
    .toString()
    .padStart(2, '0')}:${Math.floor(time % 60)
    .toString()
    .padStart(2, '0')}`;
