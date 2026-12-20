import { useEffect, useState } from 'react';
import { MasterCommands } from './masterCommands';
import type { MasterCommandState } from './masterCommands';
import { setFixtureConnection } from './api';
import type { LiveSnapshot } from './adapter';

/** Independent queues keep rapid edits responsive without sharing fixture intent. */
export function useFixtureConnection(
  enabled: boolean,
  snapshot: LiveSnapshot | null,
  connected: boolean
) {
  const [states, setStates] = useState<Record<string, MasterCommandState>>({});
  const [queues] = useState(() => new Map<string, MasterCommands>());
  const session = enabled && connected ? (snapshot?.sessionId ?? null) : null;
  const observe = () => {
    const fixtures = snapshot?.fixtures ?? [];
    for (const fixture of fixtures) {
      if (!queues.has(fixture.id)) {
        queues.set(
          fixture.id,
          new MasterCommands(
            (state) => setStates((previous) => ({ ...previous, [fixture.id]: state })),
            (value, sessionId, requestId, signal) =>
              setFixtureConnection(fixture.id, value === 1, sessionId, requestId, signal),
            0,
            25000,
            `${fixture.name} connection`
          )
        );
      }
    }
    for (const [id, queue] of queues) {
      queue.observe(
        session,
        (() => {
          const fixture = fixtures.find((f) => f.id === id);
          return fixture?.connectionSupported && fixture.connectionKnown
            ? Number(fixture.connected)
            : null;
        })(),
        snapshot?.modeCommands
      );
    }
  };
  useEffect(observe, [queues, session, snapshot]);
  useEffect(
    () => () => {
      for (const queue of queues.values()) queue.dispose();
      queues.clear();
    },
    [queues]
  );
  return {
    states,
    cancel: (id: string) => {
      queues.get(id)?.dispose();
      queues.delete(id);
      setStates((previous) => ({
        ...previous,
        [id]: { pending: false, desired: null, error: null },
      }));
    },
    request: (id: string, value: boolean) => {
      observe();
      queues.get(id)?.request(Number(value));
    },
  };
}
