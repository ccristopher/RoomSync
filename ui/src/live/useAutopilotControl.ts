import { useEffect, useRef, useState } from 'react';
import { MasterCommands } from './masterCommands';
import type { MasterCommandState } from './masterCommands';
import { setAutopilot } from './api';
import type { LiveSnapshot } from './adapter';

export function useAutopilotControl(
  enabled: boolean,
  snapshot: LiveSnapshot | null,
  connected: boolean
) {
  const [state, setState] = useState<MasterCommandState>({
    pending: false,
    desired: null,
    error: null,
  });
  const latest = useRef<number | null>(null);
  const [commands] = useState(
    () =>
      new MasterCommands(
        (next) => {
          latest.current = next.desired;
          setState(next);
        },
        (value, session, id, signal) => setAutopilot(value === 1, session, id, signal),
        0,
        4000,
        'Autopilot'
      )
  );
  const value =
    snapshot?.generationEnabled === true ? 1 : snapshot?.generationEnabled === false ? 0 : null;
  useEffect(() => {
    commands.observe(
      enabled && connected ? (snapshot?.sessionId ?? null) : null,
      value,
      snapshot?.modeCommands
    );
  }, [commands, enabled, connected, snapshot, value]);
  useEffect(() => () => commands.dispose(), [commands]);
  return {
    ...state,
    toggle: () => {
      commands.observe(
        enabled && connected ? (snapshot?.sessionId ?? null) : null,
        value,
        snapshot?.modeCommands
      );
      if (value !== null) commands.request((latest.current ?? value) === 1 ? 0 : 1);
    },
  };
}
