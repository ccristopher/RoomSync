import type { ApiFixture, ApiSnapshot } from './api';
import { SUPPORTED_SCHEMA_VERSION, StateApiError } from './api';
import type { FixtureConfig, Output, RGB } from '../simulation/model';

export type LiveSection = { name: string; time: number | null };
export type LiveEvent = {
  name: string;
  time: number | null;
  section: string | null;
  kind: string | null;
};
export type LiveSnapshot = {
  chill: boolean | null;
  powerPolicy: boolean | null;
  powerDispatch: string | null;
  powerFixtures: NonNullable<ApiSnapshot['control']>['power'];
  masterBrightness: number | null;
  selectedMode: 'album-art' | 'concert' | null;
  modeCommands: NonNullable<ApiSnapshot['control']>['commands'];
  schemaVersion: number;
  sessionId: string;
  revision: number;
  observedUnix: number;
  epoch: number;
  trackId: string | null;
  title: string | null;
  artist: string | null;
  artworkUrl: string | null;
  animatedArtworkUrl: string | null;
  playbackState: string;
  duration: number | null;
  position: number | null;
  clockSource: string | null;
  clockValid: boolean;
  showSelected: string | null;
  showIdentity: string | null;
  showRevision: string | number | null;
  showActive: boolean;
  bpm?: number | null;
  sections: LiveSection[];
  events: LiveEvent[];
  showTruncated: boolean;
  scoreEnvelope: { color: string; level: number; activity?: number }[] | null;
  lightingMode: string | null;
  fixtures: FixtureConfig[];
  outputs: Output[];
  lightingFailures: number | null;
  lastOutputError: string | null;
  generationEnabled: boolean | null;
  generationControllable: boolean;
  generationStatus: unknown;
  synchronization: ApiSnapshot['synchronization'];
  error: string | null;
};

const finite = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);
const stringOrNull = (value: unknown): string | null =>
  typeof value === 'string' && value.trim() ? value : null;
const appleMotionUrlOrNull = (value: unknown): string | null => {
  const raw = stringOrNull(value);
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    const host = parsed.hostname.toLowerCase();
    if (parsed.protocol !== 'https:' || parsed.username || parsed.password) return null;
    return host === 'apple.com' || host.endsWith('.apple.com') || host.endsWith('.mzstatic.com')
      ? parsed.toString()
      : null;
  } catch {
    return null;
  }
};
function pointOf(item: unknown, keys: string[]): number | null {
  if (!item || typeof item !== 'object') return null;
  const row = item as Record<string, unknown>;
  for (const key of keys) if (finite(row[key]) && row[key] >= 0) return row[key];
  return null;
}
function textOf(item: unknown, keys: string[]): string | null {
  if (!item || typeof item !== 'object') return null;
  const row = item as Record<string, unknown>;
  for (const key of keys) {
    const text = stringOrNull(row[key]);
    if (text) return text;
  }
  return null;
}
function normalizeFixture(item: ApiFixture): { fixture: FixtureConfig; output: Output } | null {
  const id = stringOrNull(item.id);
  if (!id) return null;
  const knownKind =
    (
      { h6076: 'bar', h617a: 'strip', zengge: 'projector' } as Record<string, FixtureConfig['kind']>
    )[id.toLowerCase()] ?? 'unknown';
  const rgb =
    Array.isArray(item.color) &&
    item.color.length === 3 &&
    item.color.every((n) => finite(n) && n >= 0 && n <= 255)
      ? (item.color as unknown as RGB)
      : null;
  // Logical segment order: lamp bottom-to-top, strip start-to-end.
  const segmentCount = knownKind === 'bar' ? 7 : knownKind === 'strip' ? 15 : 0;
  const segmentColors =
    segmentCount > 0 &&
    Array.isArray(item.segment_colors) &&
    item.segment_colors.length === segmentCount
      ? item.segment_colors.map((value) =>
          Array.isArray(value) &&
          value.length === 3 &&
          value.every((n) => Number.isInteger(n) && n >= 0 && n <= 255)
            ? (value as unknown as RGB)
            : null
        )
      : null;
  const brightness =
    finite(item.brightness) && item.brightness >= 0 && item.brightness <= 100
      ? item.brightness
      : null;
  const trim =
    Number.isInteger(item.trim) && item.trim! >= 0 && item.trim! <= 100 ? item.trim! : null;
  const connected = typeof item.connected === 'boolean' ? item.connected : null;
  const name = stringOrNull(item.name) ?? id;
  const lock = item.color_lock;
  const colorLockKnown =
    item.color_lock_supported !== false &&
    (lock === null ||
      (Array.isArray(lock) &&
        lock.length === 3 &&
        lock.every((v) => Number.isInteger(v) && v >= 0 && v <= 255)));
  const lockedColor =
    Array.isArray(lock) && colorLockKnown
      ? '#' + lock.map((v) => v.toString(16).padStart(2, '0')).join('')
      : null;
  const fixture: FixtureConfig = {
    connectionSupported: item.connection_supported === true,
    colorLockKnown,
    trim,
    id,
    name,
    model: id,
    kind: knownKind,
    connected: connected ?? false,
    connectionKnown: connected !== null,
    brightness: brightness ?? 0,
    brightnessKnown: brightness !== null,
    color: lockedColor,
    colorScope: stringOrNull(item.color_scope),
    lastCommand: item.last_command ?? null,
  };
  const output: Output = {
    id,
    connected: connected ?? false,
    color: rgb,
    segmentColors,
    authored: brightness ?? 0,
    trim: trim ?? 100,
    level: brightness,
    commanded: true,
  };
  return { fixture, output };
}
export function normalizeSnapshot(raw: ApiSnapshot): LiveSnapshot {
  if (raw.schema_version !== SUPPORTED_SCHEMA_VERSION)
    throw new StateApiError(
      `Unsupported state schema version ${String(raw.schema_version)}. This frontend supports version ${SUPPORTED_SCHEMA_VERSION}.`,
      'schema'
    );
  const session = raw.session;
  if (
    !session ||
    !stringOrNull(session.id) ||
    !finite(session.revision) ||
    !finite(session.observed_unix_s)
  )
    throw new StateApiError(
      'State snapshot is missing session identity or revision metadata.',
      'invalid'
    );
  const age = Date.now() / 1000 - session.observed_unix_s;
  if (age > 5 || age < -5)
    throw new StateApiError('State snapshot is stale or has an invalid observation time.', 'stale');
  const playback = raw.playback ?? {};
  const identity = playback.identity;
  const position =
    finite(playback.position_s) && playback.position_s >= 0 ? playback.position_s : null;
  const duration =
    finite(playback.duration_s) && playback.duration_s >= 0 ? playback.duration_s : null;
  const clockValid =
    position !== null &&
    finite(playback.position_anchor_monotonic_s) &&
    (playback.clock_source === 'cider' || playback.clock_source === 'content');
  const rows = (raw.lighting?.fixtures ?? [])
    .map(normalizeFixture)
    .filter((v): v is NonNullable<typeof v> => v !== null);
  const sections = (raw.show?.sections ?? []).map((item) => ({
    name: textOf(item, ['name', 'label', 'title', 'section']) ?? '',
    time: pointOf(item, ['time_s', 'start_s', 'at_s']),
  }));
  const events = (raw.show?.events ?? []).map((item) => ({
    name: textOf(item, ['label', 'name', 'cue_type']) ?? '',
    time: pointOf(item, ['time_s', 'target_hit_time_s']),
    section: textOf(item, ['section']),
    kind: textOf(item, ['cue_type']),
  }));
  const showIdentity = raw.show?.identity;
  const preview = raw.show?.score_preview;
  const scoreEnvelope =
    preview?.semantics === 'authored_base_scene_fixture_mean' &&
    preview.duration_s === duration &&
    Array.isArray(preview.samples) &&
    preview.samples.length === 120 &&
    preview.samples.every(
      (s) =>
        s &&
        typeof s.color === 'string' &&
        /^#[0-9a-f]{6}$/i.test(s.color) &&
        finite(s.level) &&
        s.level >= 0 &&
        s.level <= 100
    )
      ? preview.samples
      : null;
  const bpm =
    finite(raw.show?.bpm) && raw.show!.bpm! >= 40 && raw.show!.bpm! <= 240 ? raw.show!.bpm! : null;
  return {
    chill: typeof raw.control?.chill === 'boolean' ? raw.control.chill : null,
    powerPolicy:
      raw.control?.power?.policy === 'on'
        ? true
        : raw.control?.power?.policy === 'off'
          ? false
          : null,
    powerDispatch: stringOrNull(raw.control?.power?.dispatch),
    powerFixtures: raw.control?.power,
    masterBrightness:
      Number.isInteger(raw.control?.master_brightness) &&
      raw.control!.master_brightness! >= 0 &&
      raw.control!.master_brightness! <= 100
        ? raw.control!.master_brightness!
        : null,
    selectedMode:
      raw.control?.selected_mode === 'concert' || raw.control?.selected_mode === 'album-art'
        ? raw.control.selected_mode
        : null,
    modeCommands: raw.control?.commands ?? [],
    schemaVersion: raw.schema_version,
    sessionId: session.id!,
    revision: session.revision,
    observedUnix: session.observed_unix_s,
    epoch: finite(session.epoch) ? session.epoch : 0,
    trackId: stringOrNull(identity?.track_id) ?? (identity ? JSON.stringify(identity) : null),
    title: stringOrNull(playback.title) ?? stringOrNull(identity?.title),
    artist: stringOrNull(playback.artist) ?? stringOrNull(identity?.artist),
    artworkUrl: stringOrNull(playback.artwork_url),
    animatedArtworkUrl: appleMotionUrlOrNull(playback.animated_artwork_url),
    playbackState: stringOrNull(playback.state) ?? 'unavailable',
    duration,
    position,
    clockSource: stringOrNull(playback.clock_source),
    clockValid,
    showSelected: stringOrNull(raw.show?.selected),
    showIdentity: stringOrNull(showIdentity?.track_id),
    showRevision: raw.show?.revision ?? null,
    showActive: raw.show?.active === true,
    bpm,
    sections,
    events,
    scoreEnvelope,
    showTruncated: raw.show?.truncated === true,
    lightingMode: stringOrNull(raw.lighting?.mode),
    fixtures: rows.map((v) => v.fixture),
    outputs: rows.map((v) => v.output),
    lightingFailures: finite(raw.lighting?.failures) ? raw.lighting!.failures! : null,
    lastOutputError: stringOrNull(raw.lighting?.last_output_error),
    generationEnabled:
      typeof raw.generation?.enabled === 'boolean'
        ? raw.generation.enabled
        : typeof raw.generation?.enabled_at_startup === 'boolean'
          ? raw.generation.enabled_at_startup
          : null,
    generationControllable: raw.generation?.controllable === true,
    generationStatus: raw.generation?.status ?? null,
    synchronization: raw.synchronization,
    error: stringOrNull(raw.error),
  };
}

export function acceptSnapshot(current: LiveSnapshot | null, next: LiveSnapshot): boolean {
  if (!current) return true;
  if (next.sessionId === current.sessionId) return next.revision > current.revision;
  return next.observedUnix >= current.observedUnix;
}

export function needsClockReset(previous: LiveSnapshot | null, next: LiveSnapshot): boolean {
  return (
    !previous ||
    previous.sessionId !== next.sessionId ||
    previous.epoch !== next.epoch ||
    previous.trackId !== next.trackId ||
    previous.clockSource !== next.clockSource ||
    previous.playbackState !== next.playbackState ||
    previous.showRevision !== next.showRevision ||
    (previous.position !== null &&
      next.position !== null &&
      Math.abs(next.position - previous.position) > 2)
  );
}

export function interpolatePosition(snapshot: LiveSnapshot, elapsedSeconds: number): number | null {
  if (
    !snapshot.clockValid ||
    snapshot.position === null ||
    snapshot.playbackState !== 'playing' ||
    !finite(elapsedSeconds) ||
    elapsedSeconds < 0
  )
    return snapshot.position;
  const value = snapshot.position + elapsedSeconds;
  return snapshot.duration === null ? value : Math.min(snapshot.duration, value);
}
