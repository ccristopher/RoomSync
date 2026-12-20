import { useEffect, useState } from 'react';
import { ColorCommands } from './colorCommands';
import type { ColorCommandState } from './colorCommands';
import { setFixtureColor } from './api';
import type { LiveSnapshot } from './adapter';

/** Independent queues keep rapid edits responsive without sharing fixture intent. */
export function useFixtureColor(
  enabled: boolean,
  snapshot: LiveSnapshot | null,
  connected: boolean
) {
  const [states, setStates] = useState<Record<string, ColorCommandState>>({});
  const [queues] = useState(() => new Map<string, ColorCommands>());
  const session = enabled && connected ? (snapshot?.sessionId ?? null) : null;
  const observe = () => {
    const fixtures = snapshot?.fixtures ?? [];
    for (const fixture of fixtures) {
      if (!queues.has(fixture.id)) {
        queues.set(
          fixture.id,
          new ColorCommands(
            (state) => setStates((previous) => ({ ...previous, [fixture.id]: state })),
            (value, sessionId, requestId, signal) =>
              setFixtureColor(fixture.id, value, sessionId, requestId, signal),
            40,
            4000,
            `${fixture.name} color lock`
          )
        );
      }
    }
    for (const [id, queue] of queues) {
      queue.observe(
        session,
        fixtures.find((f) => f.id === id)?.colorLockKnown
          ? (fixtures.find((f) => f.id === id)?.color ?? 'auto')
          : null,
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
    request: (id: string, value: string) => {
      observe();
      queues.get(id)?.request(value);
    },
  };
}
