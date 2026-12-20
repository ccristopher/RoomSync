import {
  commandOutputs,
  DURATION,
  events,
  fixtures,
  hexColor,
  sampleScene,
  sceneFor,
  sections,
} from '../simulation/model';
import type { FixtureConfig, Mode, Output } from '../simulation/model';
import type { State } from '../simulation/state';
import type { LiveSnapshot } from '../live/adapter';
import type { ConnectionStatus } from '../live/useLiveState';
import { liveAtmosphereMotion } from '../components/atmosphereMotion';
import type { AtmosphereActivity } from '../components/atmosphereMotion';

export type ScoreModel = {
  duration: number | null;
  position: number | null;
  section: string;
  sections: { name: string; at: number }[];
  events: { name: string; at: number; previewAt: number; kind?: string | null }[];
  envelope: { color: string; level: number; activity?: number }[] | null;
  available: boolean;
};
export type PresentationModel = {
  modePending?: boolean;
  controlMessage?: string;
  canSelectMode?: boolean;
  canSetAutopilot?: boolean;
  canSetTrim?: boolean;
  canSetChill?: boolean;
  chillPending?: boolean;
  atmosphereMessage?: string;
  canSetMaster?: boolean;
  masterPending?: boolean;
  masterInput?: number | null;
  masterMessage?: string;
  canSetPower?: boolean;
  powerPending?: boolean;
  powerMessage?: string;
  atmosphereOutputs?: Output[];
  interactive: boolean;
  mode: Mode | null;
  baseMode: Mode | null;
  enabled: boolean;
  power: boolean | null;
  master: number | null;
  title: string;
  artist: string;
  artworkUrl: string | null;
  animatedArtworkUrl?: string | null;
  idle: boolean;
  waitingForPlayback?: boolean;
  outputs: Output[];
  fixtures: FixtureConfig[];
  atmosphere: {
    activity: AtmosphereActivity;
    motion: number;
    bpm?: number | null;
    name: string;
    status: string;
  };
  scoreOpen: boolean;
  score: ScoreModel;
  signals: {
    autoPending?: boolean;
    autoDesired?: boolean;
    playing: boolean;
    chill: boolean;
    preparing: boolean;
    recording: boolean;
    auto: boolean;
    phase?: 'recording' | 'processing' | 'idle' | 'ready' | 'failed';
    statusLabel?: string;
  };
  preparing: boolean;
  recording: boolean;
  status: string;
  connection?: ConnectionStatus;
};

const demoEnvelope = Array.from({ length: 120 }, (_, i) => {
  const scene = sampleScene((i / 119) * DURATION);
  const color = scene.voices.reduce((a, v) => a.map((n, j) => n + v.color[j] / 3), [0, 0, 0]);
  return {
    color: hexColor(color as [number, number, number]),
    level: scene.voices.reduce((a, v) => a + v.level / 3, 0),
  };
});

export function demoPresentation(state: State): PresentationModel {
  const baseMode = state.mode === 'chill' ? state.previousMode : state.mode;
  const scene = sceneFor(state.mode, state.time);
  return {
    canSetMaster: true,
    canSetPower: true,
    canSetTrim: true,
    canSelectMode: true,
    canSetChill: true,
    canSetAutopilot: true,
    interactive: true,
    mode: state.mode,
    baseMode,
    enabled: state.enabled,
    power: state.enabled,
    master: state.master,
    title: state.mode === 'idle' ? 'Ready when you are.' : 'Glue Song',
    artist: state.mode === 'idle' ? 'Choose Album Art or Concert to begin' : 'RoomSync',
    artworkUrl: null,
    animatedArtworkUrl: null,
    idle: state.mode === 'idle',
    fixtures: state.fixtures,
    outputs: commandOutputs(scene, state.fixtures, state.master, state.enabled),
    atmosphere: {
      activity:
        state.mode === 'artwork' || state.mode === 'chill'
          ? 'artwork'
          : state.mode === 'show' && state.playing
            ? 'playing'
            : 'static',
      motion: scene.motion,
      name: scene.name,
      status:
        state.mode === 'chill'
          ? 'Chill mode'
          : state.mode === 'show'
            ? state.playing
              ? 'Playing'
              : 'Paused'
            : state.mode === 'artwork'
              ? 'Album art ambience'
              : 'No active show',
    },
    scoreOpen: baseMode === 'show',
    score: {
      duration: DURATION,
      position: state.time,
      section: scene.section,
      sections,
      events,
      envelope: demoEnvelope,
      available: true,
    },
    // The preparation demonstration intentionally does not drive the dashboard glyph.
    signals: {
      playing: baseMode === 'show' && state.playing,
      chill: state.mode === 'chill',
      preparing: false,
      recording: false,
      auto: state.autoProcessing,
    },
    preparing: state.preparationSeconds > 0,
    recording: state.recordingSeconds > 0,
    status: state.preparationSeconds > 0 ? 'Preparing' : 'Demo',
  };
}

const lightingMode = (mode: string | null | undefined): Mode | null => {
  if (mode === 'cached-concert' || mode === 'provisional-concert' || mode === 'provisional-startup')
    return 'show';
  if (
    mode === 'artwork' ||
    mode === 'album-art' ||
    mode === 'artwork-ambient' ||
    mode === 'album-art-ambient'
  )
    return 'artwork';
  if (mode === 'idle') return 'idle';
  return null;
};

type SignalPhase = 'recording' | 'processing' | 'idle' | 'ready' | 'failed';

// Routine Autopilot lifecycle and playback-boundary outcomes are not system or generation failures.
const BENIGN_OUTCOME_REASONS = new Set([
  'autopilot_disabled',
  'verified_show_available',
  'recording_already_published',
  'analysis_cancelled',
  'autopilot_shutdown',
]);

const SKIPPED_TAKE_REASONS = new Set([
  'requires_coherent_observed_zero_and_acquired_preroll',
  'requires_observed_paused_zero_to_playing_zero',
  'candidate_first_observed_midway',
  'incoming_zero_not_observed',
  'incoming_identity_or_rate_changed',
  'early_track_change_or_skip',
  'pause_or_stop_before_end',
  'seek_or_replay',
]);

export function livePresentation(
  snapshot: LiveSnapshot | null,
  position: number | null,
  connection: ConnectionStatus,
  desiredPower: number | null = null
): PresentationModel {
  const connected = connection === 'connected';
  const mode = lightingMode(snapshot?.lightingMode);
  const playing = connected && snapshot?.playbackState === 'playing';
  const hasTrack = Boolean(snapshot && (snapshot.title || snapshot.trackId || snapshot.artist));
  const waitingForPlayback =
    !snapshot || ['unavailable', 'idle'].includes(snapshot.playbackState) || !hasTrack;
  const activeShow =
    connected && !!snapshot?.showActive && mode === 'show' && snapshot.selectedMode !== 'album-art';
  type CaptureOutcome = {
    reason?: string;
    published?: boolean;
    published_path?: string;
    identity?: { track_id?: string };
  };
  const generation = snapshot?.generationStatus as {
    state?: string;
    failure?: string;
    last_outcome?: CaptureOutcome;
    last_track_outcome?: CaptureOutcome;
    active_identity?: { track_id?: string };
    generation_busy?: boolean;
  } | null;
  const generating = Boolean(
    snapshot?.generationEnabled &&
    (generation?.state === 'analyzing' || generation?.generation_busy)
  );
  const acquiring = Boolean(
    snapshot?.generationEnabled &&
    !generation?.failure &&
    generation?.state === 'capturing' &&
    generation.active_identity?.track_id === snapshot.trackId
  );
  const trackOutcome = generation?.last_track_outcome ?? generation?.last_outcome;
  const outcomeTrackId = trackOutcome?.identity?.track_id;
  const outcome = outcomeTrackId && outcomeTrackId === snapshot?.trackId ? trackOutcome : null;
  const outcomeReason = outcome?.reason ?? null;
  const beatThisMissing =
    outcomeReason === 'beat_this_dependencies_missing' ||
    outcomeReason === 'beat_this_model_missing';
  const isRoutineOutcome = Boolean(
    outcomeReason &&
    (BENIGN_OUTCOME_REASONS.has(outcomeReason) || SKIPPED_TAKE_REASONS.has(outcomeReason))
  );
  const failed = Boolean(
    snapshot?.generationEnabled &&
    !generating &&
    (generation?.failure ||
      generation?.state === 'cache-full' ||
      (outcomeReason && !isRoutineOutcome && generation?.state !== 'capturing'))
  );
  const phase: SignalPhase = !connected
    ? 'idle'
    : generating
      ? 'processing'
      : acquiring
        ? 'recording'
        : activeShow
          ? 'ready'
          : failed
            ? 'failed'
            : snapshot?.generationEnabled && generation?.state === 'starting'
              ? 'processing'
              : 'idle';
  const acquisitionLabel = !connected
    ? 'RoomSync offline'
    : generation?.state === 'waiting-for-cider'
      ? 'Waiting for Cider'
      : phase === 'recording'
        ? 'Recording song for show'
        : phase === 'processing'
          ? 'Building light show'
          : phase === 'failed'
            ? generation?.state === 'cache-full'
              ? 'Show library full'
              : outcomeReason === 'qpc_gap_or_overlap'
                ? 'Audio gap · Replay from start'
                : beatThisMissing
                  ? 'Finish Beat This! setup'
                  : 'Couldn\u2019t build show'
            : phase === 'ready'
              ? 'Concert show playing'
              : snapshot?.generationEnabled
                ? (outcome?.published ?? outcome?.published_path)
                  ? 'Show ready'
                  : outcomeReason && SKIPPED_TAKE_REASONS.has(outcomeReason)
                    ? 'Play from start to build show'
                    : 'Waiting for song start'
                : 'Autopilot off';
  const selected =
    snapshot?.selectedMode === 'concert'
      ? 'show'
      : snapshot?.selectedMode === 'album-art'
        ? 'artwork'
        : null;
  const at = connected ? position : null;
  const scoreSections = (snapshot?.sections ?? []).flatMap((s) =>
    s.time === null ? [] : [{ name: s.name, at: s.time }]
  );
  const section =
    [...scoreSections].sort((a, b) => b.at - a.at).find((s) => at !== null && s.at <= at)?.name ??
    '';
  // Retain the three approved modules before observations arrive; every value is unknown.
  const unknownFixtures = fixtures.map((f) => ({
    ...f,
    connected: false,
    connectionKnown: false,
    brightnessKnown: false,
  }));
  const shownFixtures = snapshot?.fixtures.length ? snapshot.fixtures : unknownFixtures;
  const enabled = snapshot?.powerPolicy !== false && !(connected && desiredPower === 0);
  const commandedOutputs = snapshot?.fixtures.length
    ? snapshot.outputs
    : shownFixtures.map((f) => ({
        id: f.id,
        connected: false,
        color: null,
        level: null,
        authored: 0,
        trim: 0,
      }));
  const outputs = enabled
    ? commandedOutputs
    : commandedOutputs.map((output) => ({ ...output, level: output.level === null ? null : 0 }));
  const knownFixtures = shownFixtures.filter((f) => f.connectionKnown !== false);
  const onlineFixtures = knownFixtures.filter((f) => f.connected);
  const fixtureSummary = knownFixtures.length
    ? ` · ${onlineFixtures.length}/${knownFixtures.length} fixtures online`
    : '';
  const powerIssues = (snapshot?.powerFixtures?.fixtures ?? [])
    .filter((f) => f.error)
    .map(
      (f) =>
        ` ${f.name ?? f.id}: ${f.status === 'unsupported' ? 'native power unavailable' : 'power dispatch failed'}.`
    )
    .join('');
  const powerStateText =
    snapshot?.powerPolicy === false
      ? 'Room lights off'
      : snapshot?.powerPolicy === true
        ? 'Room lights on'
        : 'Lighting power unavailable';
  const powerActionText =
    connected && snapshot?.powerPolicy !== null && snapshot?.powerPolicy !== undefined
      ? snapshot.powerDispatch === 'partial_failure' || snapshot.powerDispatch === 'failed'
        ? ' · Click to retry'
        : ` · Click to turn ${snapshot.powerPolicy ? 'off' : 'on'}`
      : '';
  const powerMessage = !connected
    ? 'Lighting power unavailable while offline.'
    : `${powerStateText}${powerActionText} · Physical power is unverified.${powerIssues}`;
  const waitingForCiderError = Boolean(
    snapshot?.lightingMode === 'disconnected' &&
    snapshot?.error &&
    ['URLError', 'CiderConnectionError', 'ConnectionRefusedError', 'TimeoutError'].includes(
      snapshot.error
    )
  );
  const systemStatus = !connected
    ? connection === 'connecting'
      ? 'Linking'
      : connection === 'stale'
        ? 'Engine reconnecting'
        : connection === 'unsupported'
          ? 'Update'
          : 'Offline'
    : snapshot?.powerDispatch === 'partial_failure'
      ? 'Power incomplete'
      : snapshot?.powerDispatch === 'failed'
        ? 'Power failed'
        : snapshot?.error && !waitingForCiderError
          ? 'Engine fault'
          : 'Ready';
  const controlMessage = !connected
    ? connection === 'connecting'
      ? 'Connecting to local RoomSync engine…'
      : connection === 'stale'
        ? 'Engine snapshot is stale · Waiting for live update'
        : connection === 'unsupported'
          ? 'Engine state version mismatch · Refresh or update'
          : 'Local RoomSync engine offline'
    : snapshot?.error && !waitingForCiderError
      ? snapshot.error
      : waitingForCiderError
        ? `Waiting for Cider${fixtureSummary}`
        : snapshot?.powerDispatch === 'partial_failure' || snapshot?.powerDispatch === 'failed'
          ? powerMessage
          : `System ready${fixtureSummary}`;
  const motion = liveAtmosphereMotion(snapshot, playing, activeShow, mode);
  return {
    interactive: false,
    mode,
    baseMode: selected,
    enabled,
    power: snapshot?.powerPolicy ?? null,
    master: snapshot?.masterBrightness ?? null,
    controlMessage,
    canSetPower: connected && snapshot?.powerPolicy !== null && snapshot?.powerPolicy !== undefined,
    powerPending: snapshot?.powerDispatch === 'pending',
    powerMessage,
    atmosphereOutputs:
      snapshot?.powerPolicy === null || snapshot?.powerPolicy === undefined
        ? outputs
        : outputs.map((output) => {
            const fixture = snapshot.powerFixtures?.fixtures?.find((f) => f.id === output.id);
            return fixture && fixture.status !== 'completed' && fixture.status !== 'unchanged'
              ? { ...output, color: null, level: null }
              : output;
          }),
    canSetMaster:
      connected && snapshot?.masterBrightness !== null && snapshot?.masterBrightness !== undefined,
    canSelectMode: connected && selected !== null,
    canSetChill: connected && typeof snapshot?.chill === 'boolean',
    title: snapshot?.title || 'Unknown track',
    artist: snapshot?.artist ?? '',
    artworkUrl: snapshot?.artworkUrl ?? null,
    animatedArtworkUrl: connected ? (snapshot?.animatedArtworkUrl ?? null) : null,
    idle: false,
    waitingForPlayback,
    fixtures: shownFixtures,
    outputs,
    atmosphere: {
      activity: mode === 'artwork' ? 'artwork' : playing && activeShow ? 'playing' : 'static',
      motion,
      ...(snapshot?.bpm !== null && snapshot?.bpm !== undefined ? { bpm: snapshot.bpm } : {}),
      name: 'Observed lighting',
      status: !connected
        ? 'Unavailable'
        : activeShow
          ? 'Concert choreography'
          : mode === 'artwork'
            ? selected === 'show'
              ? 'Album art · Concert waiting'
              : 'Album art ambience'
            : snapshot?.playbackState === 'paused'
              ? 'Paused'
              : hasTrack && snapshot?.playbackState === 'stopped'
                ? 'Ready to play'
                : 'Waiting',
    },
    scoreOpen: activeShow,
    score: {
      duration: snapshot?.duration ?? null,
      position: at,
      section,
      sections: scoreSections,
      events: (snapshot?.events ?? []).flatMap((e) =>
        e.time === null ? [] : [{ name: e.name, at: e.time, previewAt: e.time, kind: e.kind }]
      ),
      envelope: snapshot?.scoreEnvelope ?? null,
      available: activeShow,
    },
    signals: {
      playing: playing && activeShow,
      chill: snapshot?.chill === true,
      preparing: phase === 'processing',
      recording: phase === 'recording',
      auto: snapshot?.generationEnabled === true,
      phase,
      statusLabel: acquisitionLabel,
    },
    preparing: false,
    recording: false,
    status: systemStatus,
    connection,
  };
}
