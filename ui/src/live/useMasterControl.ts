import { useEffect, useState } from 'react';
import { MasterCommands } from './masterCommands';
import type { MasterCommandState } from './masterCommands';
import type { LiveSnapshot } from './adapter';

export function useMasterControl(
  enabled: boolean,
  snapshot: LiveSnapshot | null,
  connected: boolean
) {
  const [state, setState] = useState<MasterCommandState>({
    pending: false,
    desired: null,
    error: null,
  });
  const [commands] = useState(() => new MasterCommands(setState));
  useEffect(() => {
    commands.observe(
      enabled && connected ? (snapshot?.sessionId ?? null) : null,
      snapshot?.masterBrightness ?? null,
      snapshot?.modeCommands
    );
  }, [commands, enabled, connected, snapshot]);
  useEffect(() => () => commands.dispose(), [commands]);
  return {
    ...state,
    request: (value: number) => {
      // An input event can arrive before passive effects from a fresh connection.
      commands.observe(
        enabled && connected ? (snapshot?.sessionId ?? null) : null,
        snapshot?.masterBrightness ?? null,
        snapshot?.modeCommands
      );
      commands.request(value);
    },
  };
}
