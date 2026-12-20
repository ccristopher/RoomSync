type Props = {
  artwork?: boolean;
  artworkColors?: string[];
  chill: boolean;
  playing: boolean;
  preparing: boolean;
  recording: boolean;
  auto: boolean;
  onAuto: () => void;
  onChill: () => void;
  onArtwork?: () => void;
  autoReadOnly?: boolean;
  chillReadOnly?: boolean;
  artworkReadOnly?: boolean;
  autoPending?: boolean;
  autoDesired?: boolean;
  readOnly?: boolean;
  statusLabel?: string;
  phase?: 'recording' | 'processing' | 'idle' | 'ready' | 'failed';
};

// Clockwise around the rounded matrix; the four center dots stay still.
const ORBIT_DOTS = [1, 2, 7, 11, 14, 13, 8, 4];
const TWINKLE_ORDER = [7, 2, 11, 5, 14, 9, 0, 12, 3, 15, 6, 10, 13, 1, 8, 4];

function dotDelay(activity: string, index: number) {
  if (activity === 'recording') return Math.max(0, ORBIT_DOTS.indexOf(index)) * 150;
  if (activity === 'processing') return TWINKLE_ORDER[index] * 75;
  if (activity === 'ready' || activity === 'playing') return (index % 4) * 120;
  return 0;
}

export function pulseMatrixGlyph(button: HTMLButtonElement) {
  if (
    matchMedia('(prefers-reduced-motion: reduce)').matches ||
    location.search.includes('reduceMotion')
  )
    return;
  // A second toggle changes engine policy immediately, but lets the tap finish.
  // Never cancel the independent recording/generation/playback animations.
  if (
    button
      .getAnimations({ subtree: true })
      .some(
        (animation) =>
          animation.id === 'autopilot-tap-pulse' &&
          (animation.playState === 'running' || animation.pending)
      )
  )
    return;
  button.querySelectorAll('.matrix-loader i:not(.matrix-gap)').forEach((dot) => {
    const index = Array.from(dot.parentElement!.children).indexOf(dot);
    const pulse = dot.animate(
      [
        { backgroundColor: 'var(--track)' },
        { backgroundColor: 'var(--signal-amber)', offset: 0.15 },
        { backgroundColor: 'var(--track)', offset: 0.45 },
        { backgroundColor: 'var(--track)' },
      ],
      { duration: 1200, delay: [5, 6, 9, 10].includes(index) ? 0 : 192, easing: 'ease-in-out' }
    );
    pulse.id = 'autopilot-tap-pulse';
  });
}

export function DashboardSignals({
  artwork = false,
  artworkColors = [],
  chill,
  playing,
  preparing,
  recording,
  auto,
  onAuto,
  onChill,
  onArtwork,
  readOnly = false,
  statusLabel,
  phase,
  autoReadOnly = readOnly,
  chillReadOnly = readOnly,
  artworkReadOnly = readOnly,
  autoPending,
  autoDesired,
}: Props) {
  const activity =
    phase ?? (preparing ? 'processing' : recording ? 'recording' : playing ? 'playing' : 'idle');
  const autoIsOn = autoDesired ?? auto;
  const isCommandError = Boolean(
    statusLabel && /not acknowledged|unavailable|restarted|interrupted/i.test(statusLabel)
  );
  const autoStateText =
    activity === 'recording'
      ? 'Recording song for show'
      : activity === 'processing'
        ? 'Building light show'
        : activity === 'ready' || activity === 'playing'
          ? 'Concert show playing'
          : activity === 'failed'
            ? (!isCommandError && statusLabel) || 'Couldn\u2019t build show'
            : (!isCommandError && !autoPending && statusLabel) ||
              (autoIsOn ? 'Waiting for song start' : 'Autopilot off');
  const autopilotCaption = isCommandError
    ? statusLabel!
    : autoPending
      ? (statusLabel ?? `Turning Autopilot ${autoIsOn ? 'on' : 'off'}\u2026`)
      : autoReadOnly
        ? autoStateText
        : autoStateText === 'Autopilot off'
          ? 'Autopilot off · Click to turn on'
          : `${autoStateText} · Click to turn Autopilot ${autoIsOn ? 'off' : 'on'}`;
  const artworkCaption = artworkReadOnly
    ? `Album Art${chill ? ' + Chill' : ''}`
    : `Album Art${chill ? ' + Chill' : ''} · Click for Concert`;
  const chillBaseMode = artwork ? 'Album Art' : 'Concert';
  const chillCaption = chillReadOnly
    ? `Chill · Softens ${chillBaseMode}`
    : `Chill · Softens ${chillBaseMode} · Click to turn off`;
  return (
    <div className="dashboard-signals" role="group" aria-label="Dashboard indicators">
      <div className="signal-slot artwork-signal-slot" data-visible={artwork}>
        <button
          type="button"
          className="dashboard-signal artwork-signal"
          aria-description={artworkCaption}
          data-active={artwork}
          aria-label="Album Art mode"
          aria-pressed={artwork}
          disabled={artworkReadOnly}
          onClick={onArtwork}
        >
          <svg viewBox="0 0 32 32" aria-hidden="true">
            {[
              [11, 11],
              [22, 14],
              [14, 23],
            ].map(([cx, cy], index) => (
              <circle
                key={index}
                cx={cx}
                cy={cy}
                r="5.5"
                style={{ fill: artworkColors[index] ?? 'var(--track)' }}
              />
            ))}
          </svg>
          <span className="signal-pip" aria-hidden="true" />
        </button>
      </div>
      <div className="signal-slot chill-signal-slot" data-visible={chill}>
        <button
          type="button"
          className="dashboard-signal snowflake-signal"
          aria-description={chillCaption}
          aria-label="Chill mode"
          aria-pressed={chill}
          disabled={chillReadOnly}
          onClick={onChill}
        >
          <svg viewBox="0 0 32 32" aria-hidden="true">
            <g className="chill-crystal">
              {[0, 60, 120].map((angle) => (
                <path
                  key={angle}
                  transform={`rotate(${angle} 16 16)`}
                  d="M16 4v24M12.8 6.8 16 10l3.2-3.2M12.8 25.2 16 22l3.2 3.2"
                />
              ))}
            </g>
          </svg>
          <span className="signal-pip" aria-hidden="true" />
        </button>
      </div>
      <div className="signal-slot">
        <button
          type="button"
          className="dashboard-signal matrix-signal"
          aria-description={autopilotCaption}
          data-live={!!phase}
          data-active={auto}
          data-phase={activity}
          aria-pressed={autoIsOn}
          aria-busy={autoPending}
          disabled={autoReadOnly}
          onClick={(e) => {
            pulseMatrixGlyph(e.currentTarget);
            onAuto();
          }}
          aria-label={`Autopilot ${autoIsOn ? 'on' : 'off'}`}
        >
          <span className="matrix-loader" aria-hidden="true">
            {Array.from({ length: 16 }, (_, index) => (
              <i
                key={index}
                className={[0, 3, 12, 15].includes(index) ? 'matrix-gap' : undefined}
                data-orbit={ORBIT_DOTS.includes(index)}
                style={{ animationDelay: `${dotDelay(activity, index)}ms` }}
              />
            ))}
          </span>
          <span className="signal-pip" aria-hidden="true" />
        </button>
      </div>
      <span className="polish-sr" role="status">
        {statusLabel ?? (chill ? 'Chill mode on. Soft glow.' : 'Chill mode off.')}
      </span>
    </div>
  );
}
