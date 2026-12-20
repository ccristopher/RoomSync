import { useEffect, useRef, useState } from 'react';
import { fetchState, selectMode, StateApiError } from './api';
import type { UserMode } from './api';
import { acceptSnapshot, interpolatePosition, normalizeSnapshot } from './adapter';
import type { LiveSnapshot } from './adapter';
import { MasterCommands } from './masterCommands';
import type { MasterCommandState } from './masterCommands';

export type ConnectionStatus =
  'connecting' | 'connected' | 'disconnected' | 'stale' | 'unsupported';
export function useLiveState(enabled: boolean) {
  const [snapshot, setSnapshot] = useState<LiveSnapshot | null>(null);
  const [status, setStatus] = useState<ConnectionStatus>('connecting');
  const [message, setMessage] = useState('Connecting to local Autopilot…');
  const [position, setPosition] = useState<number | null>(null);
  const last = useRef<{ snapshot: LiveSnapshot; receivedAt: number } | null>(null);
  const [modeState, setModeState] = useState<MasterCommandState>({
    pending: false,
    desired: null,
    error: null,
  });
  const latestMode = useRef<number | null>(null);
  const [commands] = useState(
    () =>
      new MasterCommands(
        (next) => {
          latestMode.current = next.desired;
          setModeState(next);
        },
        (value, session, id, signal) =>
          selectMode(value === 1 ? 'concert' : 'album-art', session, id, signal),
        0,
        5000,
        'Mode'
      )
  );
  const modeValue =
    snapshot?.selectedMode === 'concert' ? 1 : snapshot?.selectedMode === 'album-art' ? 0 : null;
  useEffect(() => {
    commands.observe(
      enabled && status === 'connected' ? (snapshot?.sessionId ?? null) : null,
      modeValue,
      snapshot?.modeCommands
    );
  }, [commands, enabled, status, snapshot, modeValue]);
  useEffect(() => () => commands.dispose(), [commands]);
  const requestMode = (mode: UserMode) => {
    commands.observe(
      enabled && status === 'connected' ? (snapshot?.sessionId ?? null) : null,
      modeValue,
      snapshot?.modeCommands
    );
    if (modeValue !== null) commands.request(mode === 'concert' ? 1 : 0);
  };
  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let timeout = 0;
    let timer = 0;
    let requestId = 0;
    setStatus('connecting');
    setMessage('Connecting to local Autopilot…');
    const poll = async () => {
      const id = ++requestId;
      const controller = new AbortController();
      timeout = window.setTimeout(() => controller.abort(), 1600);
      try {
        const next = normalizeSnapshot(await fetchState(fetch, controller.signal));
        if (!alive || id !== requestId) return;
        const prior = last.current?.snapshot ?? null;
        if (acceptSnapshot(prior, next)) {
          last.current = { snapshot: next, receivedAt: performance.now() };
          setSnapshot(next);
          setPosition(next.clockValid ? next.position : null);
        }
        setStatus('connected');
        setMessage(
          next.error
            ? `Engine error: ${next.error}`
            : next.lastOutputError
              ? `Lighting output error: ${next.lastOutputError}`
              : next.lightingFailures
                ? `${next.lightingFailures} lighting failure${next.lightingFailures === 1 ? '' : 's'} reported`
                : 'Connected to local Autopilot'
        );
      } catch (error) {
        if (!alive || id !== requestId) return;
        if (error instanceof StateApiError && error.kind === 'schema') {
          setStatus('unsupported');
          setMessage(error.message);
        } else if (error instanceof StateApiError && error.kind === 'stale') {
          setStatus('stale');
          setMessage(error.message);
        } else {
          setStatus('disconnected');
          setMessage(
            error instanceof Error && error.name === 'AbortError'
              ? 'Local Autopilot request timed out.'
              : error instanceof Error
                ? error.message
                : 'Local Autopilot is unavailable.'
          );
        }
      } finally {
        clearTimeout(timeout);
        if (alive) timer = window.setTimeout(poll, 100);
      }
    };
    void poll();
    return () => {
      alive = false;
      requestId++;
      clearTimeout(timer);
      clearTimeout(timeout);
    };
  }, [enabled]);
  useEffect(() => {
    if (
      !enabled ||
      status !== 'connected' ||
      !snapshot?.clockValid ||
      snapshot.playbackState !== 'playing' ||
      !last.current
    )
      return;
    let frame = 0;
    const update = () => {
      const source = last.current;
      if (
        !source ||
        source.snapshot.sessionId !== snapshot.sessionId ||
        !source.snapshot.clockValid
      ) {
        setPosition(null);
        return;
      }
      const elapsed = Math.max(0, (performance.now() - source.receivedAt) / 1000);
      setPosition(interpolatePosition(source.snapshot, elapsed));
      frame = requestAnimationFrame(update);
    };
    // Paint the existing clock interpolation at display cadence, independently
    // of observation polling. Browsers suspend animation frames in hidden tabs.
    frame = requestAnimationFrame(update);
    return () => cancelAnimationFrame(frame);
  }, [enabled, snapshot?.sessionId, snapshot?.clockValid, snapshot?.playbackState, status]);
  const toggleMode = () => {
    commands.observe(
      enabled && status === 'connected' ? (snapshot?.sessionId ?? null) : null,
      modeValue,
      snapshot?.modeCommands
    );
    if (modeValue !== null) commands.request((latestMode.current ?? modeValue) === 1 ? 0 : 1);
  };
  return {
    snapshot,
    status,
    message,
    pending: modeState.pending,
    pendingMode:
      modeState.desired === null ? null : modeState.desired === 1 ? 'concert' : 'album-art',
    commandError: modeState.error,
    requestMode,
    toggleMode,
    position: status === 'connected' && snapshot?.clockValid ? position : null,
  };
}
