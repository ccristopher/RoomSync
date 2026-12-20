import { Atmosphere } from './components/Atmosphere';
import { ArtworkThumb } from './components/ArtworkThumb';
import { Channels } from './components/Channels';
import { WindowControls } from './components/WindowControls';
import { Dial } from './components/Dial';
import { ThemeIcon } from './components/Icons';
import { DashboardSignals } from './components/DashboardSignals';
import { Score } from './components/Score';
import { formatTime, hexColor } from './simulation/model';
import type { FixtureConfig } from './simulation/model';
import type { PresentationModel } from './presentation/model';
import { useRef } from 'react';
import type { ReactNode } from 'react';

const noop = () => {};

type Props = {
  model: PresentationModel;
  dark: boolean;
  selected: string | null;
  onPause?: () => void;
  onSeek?: (time: number) => void;
  onPower?: () => void;
  onAutopilot?: () => void;
  onChill?: () => void;
  onAtmosphereTap?: () => void;
  onSecretSimulator?: () => void;
  studio?: boolean;
  settings?: { trigger: ReactNode; panel: ReactNode };
  onTheme?: () => void;
  onSelect: (id: string | null) => void;
  setMaster: (value: number) => void;
  setFixture: (id: string, patch: Partial<FixtureConfig>) => void;
};

export function Instrument({
  model,
  dark,
  selected,
  studio = false,
  settings,
  onTheme,
  onSelect,
  onPower,
  onPause,
  onSeek,
  onChill,
  onAutopilot,
  onAtmosphereTap,
  onSecretSimulator,
  setMaster: changeMaster,
  setFixture: changeFixture,
}: Props) {
  const readOnly = !model.interactive;
  const connected = model.connection === 'connected';
  const setMaster = (value: number) => {
    if (model.canSetMaster) changeMaster(value);
  };
  const setFixture = (id: string, patch: Partial<FixtureConfig>) => {
    if (model.canSetTrim) changeFixture(id, patch);
  };
  const baseMode = model.baseMode;
  const waiting = model.waitingForPlayback;
  const scoreOpen = model.scoreOpen;
  const songTime = scoreOpen && !settings && (
    <span className="master-time mono">
      <span className="polish-sr">Song time </span>
      <b>{model.score.position === null ? '—:—' : formatTime(model.score.position)}</b>
      <span> / {model.score.duration === null ? '—:—' : formatTime(model.score.duration)}</span>
    </span>
  );
  const powerButton = (
    <button
      disabled={!model.canSetPower}
      className="power-key"
      aria-label="Lighting power policy"
      aria-busy={model.powerPending || undefined}
      aria-pressed={model.power ?? undefined}
      aria-description={model.powerMessage}
      onClick={() => onPower?.()}
    >
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <path d="M12 3v9M6.3 6.3a8 8 0 1 0 11.4 0" />
      </svg>
      <span>Lights {model.power === null ? '—' : model.power ? 'on' : 'off'}</span>
      <i />
    </button>
  );
  const reducedMotionQuery =
    typeof location !== 'undefined' && new URLSearchParams(location.search).has('reduceMotion');
  const setDemoRoute = (enabled: boolean) => {
    const params = new URLSearchParams(location.search);
    if (enabled) params.set('demo', '');
    else params.delete('demo');
    const serialized = [...params.entries()]
      .map(([k, v]) =>
        v ? `${encodeURIComponent(k)}=${encodeURIComponent(v)}` : encodeURIComponent(k)
      )
      .join('&');
    location.search = serialized ? `?${serialized}` : '';
  };
  const wordmarkTaps = useRef<number[]>([]);
  const handleWordmarkTap = () => {
    if (!onSecretSimulator) return;
    const now = Date.now();
    const recent = wordmarkTaps.current.filter((t) => now - t <= 2500);
    recent.push(now);
    if (recent.length >= 7) {
      wordmarkTaps.current = [];
      onSecretSimulator();
    } else {
      wordmarkTaps.current = recent;
    }
  };
  return (
    <div
      className="app"
      data-connection={model.connection}
      data-reduced-motion={reducedMotionQuery || undefined}
      data-theme={dark ? 'dark' : 'light'}
    >
      <main className="instrument">
        <header className="header">
          <div className="identity">
            <span className="wordmark" onClick={handleWordmarkTap}>
              roomsync
            </span>
          </div>
          <div className="header-tools">
            {onPause && (
              <div className="mode-selector" role="group" aria-label="Demo playback">
                <button type="button" disabled={!scoreOpen} onClick={onPause}>
                  {model.signals.playing ? 'Pause' : 'Play'}
                </button>
                <button type="button" onClick={() => setDemoRoute(false)}>
                  Return to live
                </button>
              </div>
            )}
            {settings ? (
              model.status !== 'Ready' && (
                <span className="engine-notice">
                  {model.connection !== 'connecting' && model.connection !== 'stale' && (
                    <svg
                      width="16"
                      height="16"
                      viewBox="0 0 20 20"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.6"
                      strokeLinecap="round"
                      aria-hidden="true"
                    >
                      <circle cx="10" cy="10" r="8" />
                      <path d="M10 5.8v5M10 14v.2" />
                    </svg>
                  )}
                  {model.status}
                </span>
              )
            ) : (
              <button
                type="button"
                disabled
                className="system-status"
                data-connection={model.connection}
                aria-label={model.status}
              >
                <i className="hardware-led" aria-hidden="true" />
                <span>{model.status}</span>
              </button>
            )}
            <span className="polish-sr" role="status">
              {model.controlMessage ?? model.status}
            </span>
            {!settings && (
              <button
                className="theme-button"
                onClick={onTheme}
                aria-label={`Switch to ${dark ? 'light' : 'dark'} theme`}
              >
                <ThemeIcon dark={dark} />
              </button>
            )}
          </div>
          {settings && (
            <div className="caption-actions">
              {settings.trigger}
              <WindowControls dark={dark} />
            </div>
          )}
        </header>
        {settings?.panel}
        <div className="performance">
          <div className="display-column">
            <Atmosphere
              {...model.atmosphere}
              outputs={model.atmosphereOutputs ?? model.outputs}
              enabled={model.enabled}
              live={readOnly}
              connected={connected}
              interactive={model.canSelectMode}
              canHold={model.canSetChill}
              modeLabel={
                baseMode === 'show'
                  ? 'Concert'
                  : baseMode === 'artwork'
                    ? 'Album Art'
                    : 'Unavailable'
              }
              chill={model.signals.chill}
              pending={model.modePending || model.chillPending}
              message={model.atmosphereMessage}
              onTap={() => onAtmosphereTap?.()}
              onHold={() => onChill?.()}
            />
            <div className={`transport${waiting ? ' transport-standby' : ''}`}>
              {!waiting &&
                studio &&
                connected &&
                !model.idle &&
                (baseMode === 'show' || baseMode === 'artwork') && (
                  <span className="scene-mode">
                    {baseMode === 'show' ? 'Concert' : 'Album art'}
                    {model.signals.chill && ' · Chill'}
                  </span>
                )}
              {!waiting && (
                <ArtworkThumb
                  artworkUrl={model.artworkUrl}
                  animatedArtworkUrl={model.animatedArtworkUrl ?? null}
                  idle={model.idle}
                />
              )}
              <div className="track" aria-live="polite">
                <div className="track-line">
                  <h2>{waiting ? 'Waiting for Cider' : model.title}</h2>
                </div>
                {(waiting || model.artist) && (
                  <p>
                    {waiting ? 'Open Cider and play a song to sync your lights.' : model.artist}
                  </p>
                )}
              </div>
              {!waiting && (
                <DashboardSignals
                  {...model.signals}
                  artwork={baseMode === 'artwork'}
                  artworkColors={model.outputs
                    .flatMap((o) => (o.color ? [hexColor(o.color)] : []))
                    .slice(0, 3)}
                  readOnly={readOnly}
                  autoReadOnly={!model.canSetAutopilot}
                  onAuto={() => onAutopilot?.()}
                  chillReadOnly={!model.canSetChill}
                  artworkReadOnly={!model.canSelectMode}
                  onChill={() => onChill?.()}
                  onArtwork={() => onAtmosphereTap?.()}
                />
              )}
            </div>
          </div>
          <aside className="master" aria-labelledby="master-title">
            <div className={settings ? 'polish-sr' : 'master-heading'}>
              <h2 id="master-title">{studio ? 'Brightness' : 'Master'}</h2>
              {!settings && powerButton}
            </div>
            <div className="master-instrument">
              <Dial
                studio={studio}
                value={model.master}
                onChange={setMaster}
                readOnly={!model.canSetMaster}
                inputValue={model.masterInput}
                pending={model.masterPending}
                statusLabel={model.masterMessage}
                power={settings ? model.power : undefined}
                powerPending={model.powerPending}
                onPower={settings && model.canSetPower ? onPower : undefined}
              />
              {!studio && songTime}
            </div>
          </aside>
        </div>
        <div
          className="score-transition"
          data-open={scoreOpen}
          data-power={model.power ?? undefined}
          aria-hidden={!scoreOpen}
          inert={!scoreOpen}
        >
          <div>
            {studio && (
              <div className="score-title">
                <h2>Lighting score</h2>
                {songTime}
              </div>
            )}
            <Score
              model={model.score}
              readOnly={readOnly}
              onSeek={onSeek ?? noop}
              studio={studio}
            />
          </div>
        </div>
        {studio && <h2 className="fixtures-title">Lights</h2>}
        <Channels
          studioPanels={!!settings && readOnly}
          fixtures={model.fixtures}
          outputs={model.outputs}
          selected={selected}
          onSelect={onSelect}
          onChange={setFixture}
          mode={model.mode ?? 'idle'}
          enabled={model.enabled}
          connected={connected}
          readOnly={readOnly}
          canSetTrim={model.canSetTrim}
        />
      </main>
    </div>
  );
}
