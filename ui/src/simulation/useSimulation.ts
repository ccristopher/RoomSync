import { useCallback, useEffect, useReducer } from 'react';
import type { FixtureConfig } from './model';
import { initial, reducer } from './state';
export function useSimulation(active = true) {
  const [state, dispatch] = useReducer(reducer, initial);
  const hasManual = state.fixtures.some((f) => !!f.manualSeconds);
  const preparing = state.preparationSeconds > 0;
  const playingShow =
    state.playing &&
    (state.mode === 'show' || (state.mode === 'chill' && state.previousMode === 'show'));
  useEffect(() => {
    if (!active || (!playingShow && !hasManual && !preparing)) return;
    let previous = performance.now();
    // 12 Hz readouts; the canvas interpolates visually without React frame updates.
    const timer = window.setInterval(() => {
      const now = performance.now();
      dispatch({ type: 'tick', delta: (now - previous) / 1000 });
      previous = now;
    }, 1000 / 12);
    const visibility = () => {
      previous = performance.now();
    };
    document.addEventListener('visibilitychange', visibility);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [active, playingShow, hasManual, preparing]);
  const setMaster = useCallback((value: number) => dispatch({ type: 'master', value }), []);
  const setFixture = useCallback(
    (id: string, patch: Partial<FixtureConfig>) => dispatch({ type: 'fixture', id, patch }),
    []
  );
  return { state, dispatch, setMaster, setFixture };
}
