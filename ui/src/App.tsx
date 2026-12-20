import { useCallback, useEffect, useRef, useState } from 'react';
import { useStudioSettings } from './components/StudioSettings';
import { Instrument } from './Instrument';
import './components/Channels.css';
import './styles/instrument.css';
import { openDevSimulator } from './live/api';
import { useLiveState } from './live/useLiveState';
import { useMasterControl } from './live/useMasterControl';
import { useFixtureColor } from './live/useFixtureColor';
import { useFixtureConnection } from './live/useFixtureConnection';
import { useFixtureTrim } from './live/useFixtureTrim';
import { usePowerControl } from './live/usePowerControl';
import { useAutopilotControl } from './live/useAutopilotControl';
import { useChillControl } from './live/useChillControl';
import { demoPresentation, livePresentation } from './presentation/model';
import { useSimulation } from './simulation/useSimulation';

export function App() {
  // Mount only one runtime. The offline instrument never starts the API hooks.
  return new URLSearchParams(location.search).has('demo') ? <DemoApp /> : <LiveApp />;
}

function DemoApp() {
  const [selected, setSelected] = useState<string | null>(null);
  const settings = useStudioSettings(true, () => setSelected(null));
  const { state, dispatch, setMaster, setFixture } = useSimulation();
  const model = demoPresentation(state);
  return (
    <div className="studio-view console-view" style={settings.style}>
      <Instrument
        studio
        settings={settings.menu}
        dark={settings.dark}
        model={model}
        selected={selected}
        onSelect={setSelected}
        setMaster={setMaster}
        setFixture={setFixture}
        onPower={() => dispatch({ type: 'power' })}
        onChill={() => dispatch({ type: 'toggleChill' })}
        onAutopilot={() => dispatch({ type: 'autoProcessing' })}
        onAtmosphereTap={() =>
          dispatch({ type: 'mode', mode: model.baseMode === 'show' ? 'artwork' : 'show' })
        }
        onPause={() => dispatch({ type: 'pause' })}
        onSeek={(time) => dispatch({ type: 'seek', time })}
      />
    </div>
  );
}

function LiveApp() {
  const [selected, setSelected] = useState<string | null>(null);
  const settings = useStudioSettings(true, () => setSelected(null));
  const live = useLiveState(true);
  const connected = live.status === 'connected';
  const simOpeningRef = useRef(false);
  const triggerSecretSimulator = useCallback(() => {
    const sid = live.snapshot?.sessionId;
    if (!connected || !sid || simOpeningRef.current) return;
    simOpeningRef.current = true;
    const ctrl = new AbortController();
    const timer = window.setTimeout(() => ctrl.abort(), 7000);
    void openDevSimulator(sid, `dev-sim-${Date.now()}`, ctrl.signal)
      .catch(() => {})
      .finally(() => {
        clearTimeout(timer);
        simOpeningRef.current = false;
      });
  }, [connected, live.snapshot?.sessionId]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (
        e.ctrlKey &&
        e.shiftKey &&
        e.altKey &&
        (e.key === 'S' || e.key === 's' || e.code === 'KeyS')
      ) {
        e.preventDefault();
        triggerSecretSimulator();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [triggerSecretSimulator]);
  const master = useMasterControl(true, live.snapshot, connected);
  const locks = useFixtureColor(true, live.snapshot, connected);
  const connections = useFixtureConnection(true, live.snapshot, connected);
  const trims = useFixtureTrim(true, live.snapshot, connected);
  const power = usePowerControl(true, live.snapshot, connected);
  const chill = useChillControl(true, live.snapshot, connected);
  const autopilot = useAutopilotControl(true, live.snapshot, connected);
  const model = livePresentation(live.snapshot, live.position, live.status, power.desired);
  model.canSetTrim = connected;
  model.fixtures = model.fixtures.map((f) => ({
    ...f,
    connectionPending: connections.states[f.id]?.pending,
    connectionDesired: connections.states[f.id]?.desired,
    connectionError: connections.states[f.id]?.error,
    color: locks.states[f.id]?.desired
      ? locks.states[f.id].desired === 'auto'
        ? null
        : locks.states[f.id].desired
      : f.color,
    colorPending: locks.states[f.id]?.pending,
    colorError: locks.states[f.id]?.error,
    trimInput: trims.states[f.id]?.desired ?? f.trim ?? undefined,
    trimPending: trims.states[f.id]?.pending,
    trimError: trims.states[f.id]?.error,
  }));
  model.canSetAutopilot = connected && live.snapshot?.generationControllable === true;
  model.signals.autoPending = autopilot.pending;
  model.signals.autoDesired = autopilot.desired === null ? undefined : autopilot.desired === 1;
  model.signals.statusLabel =
    autopilot.error ??
    (autopilot.pending ? 'Autopilot request pending' : model.signals.statusLabel);
  model.modePending = live.pending;
  model.chillPending = chill.pending;
  model.signals.chill = chill.desired === null ? model.signals.chill : chill.desired === 1;
  model.atmosphereMessage = live.commandError ?? chill.error ?? undefined;
  if (live.pendingMode) model.baseMode = live.pendingMode === 'concert' ? 'show' : 'artwork';
  model.controlMessage =
    live.commandError ?? (live.pending ? 'Selecting lighting mode…' : model.controlMessage);
  if (live.commandError) model.status = 'Try again';
  model.masterPending = master.pending;
  model.masterInput = master.desired ?? model.master;
  model.masterMessage =
    master.error ??
    (master.pending
      ? 'Updating brightness… Physical brightness is unverified.'
      : 'Master brightness · Physical brightness is unverified.');
  if (master.error) {
    model.status = 'Try again';
    model.controlMessage = master.error;
  }
  model.powerPending = power.pending || model.powerPending;
  if (power.desired !== null) model.power = power.desired === 1;
  model.powerMessage =
    power.error ??
    (power.pending
      ? `Turning lights ${power.desired === 1 ? 'on' : 'off'}… Physical power is unverified.`
      : model.powerMessage);
  if (power.error) {
    model.status = 'Try again';
    model.controlMessage = power.error;
  } else if (live.snapshot?.powerDispatch === 'partial_failure') {
    model.status = 'Power incomplete';
    model.controlMessage = model.powerMessage;
  } else if (live.snapshot?.powerDispatch === 'failed') {
    model.status = 'Power failed';
    model.controlMessage = model.powerMessage;
  }
  if (autopilot.error) {
    model.status = 'Try again';
    model.controlMessage = autopilot.error;
  }
  return (
    <div className="studio-view console-view" style={settings.style}>
      <Instrument
        studio
        settings={settings.menu}
        model={model}
        dark={settings.dark}
        selected={selected}
        onSelect={(id) => {
          if (id) settings.close();
          setSelected(id);
        }}
        onPower={power.toggle}
        onChill={chill.toggle}
        onAutopilot={autopilot.toggle}
        onAtmosphereTap={live.toggleMode}
        onSecretSimulator={triggerSecretSimulator}
        setMaster={master.request}
        setFixture={(id, patch) => {
          if ('connected' in patch) {
            connections.request(id, patch.connected === true);
          } else if ('color' in patch) {
            if (patch.color === null) {
              trims.request(id, 100);
              if (!model.fixtures.find((f) => f.id === id)?.colorLockKnown) return;
            }
            locks.request(id, patch.color ?? 'auto');
          } else if (patch.brightness !== undefined) {
            trims.request(id, patch.brightness);
          }
        }}
      />
    </div>
  );
}
