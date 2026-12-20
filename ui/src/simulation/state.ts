import { DURATION, fixtures } from './model';
import type { FixtureConfig, Mode } from './model';
const resetManual = (items: FixtureConfig[]) =>
  items.map((f) => ({ ...f, brightness: 100, color: null, manualSeconds: 0 }));
export type State = {
  autoProcessing: boolean;
  recordingSeconds: number;
  preparationSeconds: number;
  mode: Mode;
  previousMode: Exclude<Mode, 'chill'>;
  time: number;
  playing: boolean;
  master: number;
  enabled: boolean;
  fixtures: FixtureConfig[];
};
export type Action =
  | { type: 'record' }
  | { type: 'autoProcessing' }
  | { type: 'prepare' }
  | { type: 'toggleChill' }
  | { type: 'mode'; mode: Mode }
  | { type: 'tick'; delta: number }
  | { type: 'pause' }
  | { type: 'seek'; time: number }
  | { type: 'master'; value: number }
  | { type: 'power' }
  | { type: 'fixture'; id: string; patch: Partial<FixtureConfig> };
export const initial: State = {
  autoProcessing: false,
  recordingSeconds: 0,
  preparationSeconds: 0,
  mode: 'show',
  previousMode: 'show',
  time: 12,
  playing: false,
  master: 72,
  enabled: true,
  fixtures,
};
export function reducer(state: State, action: Action): State {
  switch (action.type) {
    case 'autoProcessing':
      return { ...state, autoProcessing: !state.autoProcessing };
    case 'record':
      return {
        ...state,
        recordingSeconds: state.recordingSeconds > 0 ? 0 : 3,
        preparationSeconds: state.recordingSeconds > 0 ? 0 : 3,
      };
    case 'prepare':
      return { ...state, preparationSeconds: state.preparationSeconds > 0 ? 0 : 3 };
    case 'mode': {
      if (action.mode === 'chill') {
        return state.mode === 'chill'
          ? state
          : {
              ...state,
              mode: 'chill',
              previousMode: state.mode,
              preparationSeconds: 0,
              fixtures: resetManual(state.fixtures),
            };
      }
      if (state.mode === 'chill') {
        return action.mode === state.previousMode
          ? state
          : {
              ...state,
              previousMode: action.mode,
              preparationSeconds: 0,
              fixtures: resetManual(state.fixtures),
            };
      }
      return action.mode === state.mode
        ? state
        : {
            ...state,
            mode: action.mode,
            preparationSeconds: 0,
            fixtures: resetManual(state.fixtures),
          };
    }
    case 'toggleChill':
      return state.mode === 'chill'
        ? {
            ...state,
            mode: state.previousMode,
            preparationSeconds: 0,
            fixtures: resetManual(state.fixtures),
          }
        : reducer(state, { type: 'mode', mode: 'chill' });
    case 'tick': {
      const time =
        state.playing &&
        (state.mode === 'show' || (state.mode === 'chill' && state.previousMode === 'show'))
          ? Math.min(DURATION, state.time + action.delta)
          : state.time;
      const nextFixtures = state.fixtures.map((f) => {
        if (!f.manualSeconds) return f;
        const remaining = Math.max(0, f.manualSeconds - action.delta);
        return remaining
          ? { ...f, manualSeconds: remaining }
          : { ...f, brightness: 100, color: null, manualSeconds: 0 };
      });
      return {
        ...state,
        recordingSeconds: Math.max(0, state.recordingSeconds - action.delta),
        preparationSeconds: Math.max(
          0,
          state.preparationSeconds - Math.max(0, action.delta - state.recordingSeconds)
        ),
        time,
        fixtures: nextFixtures,
        playing: time < DURATION && state.playing,
      };
    }
    case 'pause':
      return { ...state, playing: !state.playing, time: state.time >= DURATION ? 0 : state.time };
    case 'seek':
      return {
        ...state,
        time: Math.max(0, Math.min(DURATION, action.time)),
        fixtures: resetManual(state.fixtures),
      };
    case 'master':
      return { ...state, master: Math.max(0, Math.min(100, Math.round(action.value))) };
    case 'power':
      return { ...state, enabled: !state.enabled };
    case 'fixture':
      return {
        ...state,
        fixtures: state.fixtures.map((f) =>
          f.id === action.id
            ? {
                ...f,
                ...action.patch,
                manualSeconds:
                  action.patch.brightness === 100 && action.patch.color === null
                    ? 0
                    : 'brightness' in action.patch || 'color' in action.patch
                      ? 20
                      : f.manualSeconds,
              }
            : f
        ),
      };
  }
}
