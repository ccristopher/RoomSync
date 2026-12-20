import { useEffect, useId, useRef, useState } from 'react';

import type { CSSProperties, ReactNode } from 'react';

import { hexColor } from '../simulation/model';

import type { FixtureConfig, Output, Mode } from '../simulation/model';

const colors = [
  { value: '#f28c78', name: 'coral' },
  { value: '#e9b567', name: 'amber' },
  { value: '#a18cce', name: 'lavender' },
  { value: '#739acd', name: 'blue' },
  { value: '#a7bfa2', name: 'sage' },
  { value: '#f4e6cf', name: 'warm white' },
];

function FixtureSignal({
  kind,
  enabled,
  ready,
  live,
  connected,
  segmentColors,
}: {
  segmentColors?: Output['segmentColors'];
  kind: FixtureConfig['kind'];
  enabled: boolean;
  ready: boolean;
  live: boolean;
  connected: boolean;
}) {
  // Arm on power off or connection loss, never on ordinary brightness changes.

  // ON policy can precede restored output by longer than the original animation.

  const gradientId = useId();
  const segmented =
    (kind === 'bar' && segmentColors?.length === 7) ||
    (kind === 'strip' && segmentColors?.length === 15);
  const armed = useRef(live || !enabled);

  const signal = useRef<SVGSVGElement>(null);

  useEffect(() => {
    if (!enabled || (live && !connected)) {
      armed.current = true;

      signal.current?.removeAttribute('data-powering-on');
    } else if (live && ready && armed.current) {
      armed.current = false;

      signal.current?.setAttribute('data-powering-on', 'true');
    }
  }, [enabled, ready, live, connected]);

  const shape =
    kind === 'bar' ? (
      <path d="M49 13v42" />
    ) : kind === 'strip' ? (
      <path d="M15 24h61q8 0 8 8v15q0 8-8 8H38" />
    ) : kind === 'projector' ? (
      <circle cx="50" cy="32" r="20" />
    ) : (
      <rect x="34" y="17" width="32" height="31" rx="4" />
    );

  const stripSegments =
    segmented && kind === 'strip'
      ? segmentColors!.map((color, index) => (
          <path
            key={index}
            className="signal-segment"
            data-segment-index={index}
            d="M15 24h61q8 0 8 8v15q0 8-8 8H38"
            pathLength={15}
            strokeDasharray="1 14"
            strokeDashoffset={-index}
            strokeLinecap="round"
            style={{ '--segment-color': color ? hexColor(color) : '#090c12' } as CSSProperties}
          />
        ))
      : null;
  const isLitSegment = (color: NonNullable<Output['segmentColors']>[number]) =>
    !!color && (color[0] > 0 || color[1] > 0 || color[2] > 0);
  const hasLitSegment = segmented && segmentColors!.some(isLitSegment);
  const hasUnlitSegment = segmented && segmentColors!.some((color) => !isLitSegment(color));
  const coreMask =
    hasLitSegment && hasUnlitSegment ? (
      <mask
        id={`${gradientId}-core-mask`}
        maskUnits="userSpaceOnUse"
        x="0"
        y="0"
        width="100"
        height="72"
      >
        {kind === 'bar' ? (
          segmentColors!.map((color, index) =>
            isLitSegment(color) ? (
              <line
                key={index}
                x1="49"
                y1={58 - index * (48 / 7)}
                x2="49"
                y2={58 - (index + 1) * (48 / 7)}
                stroke="white"
                strokeWidth="6"
                strokeLinecap="butt"
              />
            ) : null
          )
        ) : (
          <>
            {segmentColors!.map((color, index) =>
              isLitSegment(color) ? (
                <path
                  key={index}
                  d="M15 24h61q8 0 8 8v15q0 8-8 8H38"
                  pathLength={15}
                  stroke="white"
                  strokeWidth="6"
                  strokeDasharray="1 14"
                  strokeDashoffset={-index}
                  strokeLinecap="butt"
                />
              ) : null
            )}
            {isLitSegment(segmentColors![0]) && <circle cx="15" cy="24" r="2" fill="white" />}
            {isLitSegment(segmentColors![14]) && <circle cx="38" cy="55" r="2" fill="white" />}
          </>
        )}
      </mask>
    ) : null;
  const emission = stripSegments ? (
    <g mask={`url(#${gradientId}-strip-mask)`}>
      <g filter={`url(#${gradientId}-strip-blend)`}>{stripSegments}</g>
    </g>
  ) : (
    shape
  );

  return (
    <svg
      ref={signal}
      className="channel-signal"
      viewBox="0 0 100 72"
      fill="none"
      aria-hidden="true"
      data-segmented={segmented || undefined}
      data-segment-kind={segmented ? kind : undefined}
      style={
        segmented && kind === 'bar'
          ? ({ '--segment-paint': `url(#${gradientId})` } as CSSProperties)
          : undefined
      }

      onAnimationEnd={(e) => {
        if (e.animationName === 'channel-power-on')
          signal.current?.removeAttribute('data-powering-on');
      }}
    >
      {stripSegments && (
        <defs>
          <filter
            id={`${gradientId}-strip-blend`}
            x="-20%"
            y="-30%"
            width="140%"
            height="160%"
            colorInterpolationFilters="sRGB"
          >
            <feGaussianBlur stdDeviation="1.1" />
          </filter>
          <mask
            id={`${gradientId}-strip-mask`}
            maskUnits="userSpaceOnUse"
            x="0"
            y="0"
            width="100"
            height="72"
          >
            <path
              d="M15 24h61q8 0 8 8v15q0 8-8 8H38"
              stroke="white"
              strokeWidth="8"
              strokeLinecap="round"
            />
          </mask>
          {coreMask}
        </defs>
      )}
      {segmented && kind === 'bar' && (
        <defs>
          <linearGradient
            id={gradientId}
            gradientUnits="userSpaceOnUse"
            x1="49"
            y1="58"
            x2="49"
            y2="10"
          >
            {segmentColors.map((color, index) => (
              <stop
                key={index}
                offset={`${((index + 0.5) / 7) * 100}%`}
                stopColor={color ? hexColor(color) : '#090c12'}
              />
            ))}
          </linearGradient>
          {coreMask}
        </defs>
      )}
      <g className="signal-housing">
        {kind === 'bar' ? (
          <>
            <rect x="42" y="6" width="14" height="56" rx="7" />
            <path d="M49 62v5M35 68h28" />
          </>
        ) : kind === 'strip' ? (
          <path d="M12 16h65q15 0 15 16v15q0 15-15 15H35" />
        ) : kind === 'projector' ? (
          <>
            <circle cx="50" cy="32" r="28" />
            <path d="M50 60v7M35 68h30" />
          </>
        ) : (
          <rect x="27" y="10" width="46" height="48" rx="7" />
        )}
      </g>

      <g className="signal-receiver">{shape}</g>
      <g className="signal-halo">{emission}</g>
      <g className="signal-emission">{emission}</g>
      <g className="signal-core" mask={coreMask ? `url(#${gradientId}-core-mask)` : undefined}>
        {!segmented || hasLitSegment ? shape : null}
      </g>
    </svg>
  );
}

function fixtureError(message?: string | null) {
  if (!message) return null;
  if (message.includes('engine_stopped'))
    return 'RoomSync is offline. Try again after it reconnects.';
  if (message.includes('not acknowledged') || message.includes('Failed to fetch'))
    return 'RoomSync could not confirm the change. Check the light and try again.';
  return message;
}

function FixturePanel({
  studio,
  open,
  options,
  children,
}: {
  studio: boolean;
  options: boolean;
  open: boolean;
  children: ReactNode;
}) {
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!studio || !open || !panel.current) return;
    const element = panel.current;
    // Wait for the card to settle before revealing controls below the fold.
    let cancelled = false;
    const frame = requestAnimationFrame(async () => {
      const panels = [element, ...element.querySelectorAll('.studio-disclosure')];
      await Promise.allSettled(
        panels.flatMap((node) => node.getAnimations().map((animation) => animation.finished))
      );
      if (cancelled || element.getBoundingClientRect().bottom <= window.innerHeight) return;
      const reduce =
        matchMedia('(prefers-reduced-motion: reduce)').matches ||
        element.closest('[data-reduced-motion=true]');
      element.scrollIntoView({ block: 'nearest', behavior: reduce ? 'instant' : 'smooth' });
    });
    return () => {
      cancelled = true;
      cancelAnimationFrame(frame);
    };
  }, [studio, open, options]);
  if (!studio) return open ? children : null;
  return (
    <div
      ref={panel}
      className="studio-disclosure fixture-disclosure"
      data-open={open}
      inert={!open}
    >
      <div className="disclosure-clip">{children}</div>
    </div>
  );
}

export function Channels({
  studioPanels = false,
  fixtures,
  outputs,
  selected,
  onSelect,
  onChange,
  enabled,
  connected = true,
  readOnly = false,
  canSetTrim = false,
}: {
  studioPanels?: boolean;
  fixtures: FixtureConfig[];
  outputs: Output[];
  selected: string | null;
  mode: Mode;

  enabled: boolean;
  connected?: boolean;

  readOnly?: boolean;
  canSetTrim?: boolean;

  onSelect: (id: string | null) => void;
  onChange: (id: string, patch: Partial<FixtureConfig>) => void;
}) {
  const [names, setNames] = useState<Record<string, string>>(() => {
    try {
      const stored = JSON.parse(localStorage.getItem('roomsync.lightNames') ?? '{}');
      return stored && typeof stored === 'object' ? stored : {};
    } catch {
      return {};
    }
  });
  const limits = useRef(new Map<string, number>());
  const rename = (id: string, name: string) => {
    const next = { ...names, [id]: name.trim() };
    setNames(next);
    try {
      localStorage.setItem('roomsync.lightNames', JSON.stringify(next));
    } catch {
      /* Session-only when storage is unavailable. */
    }
  };
  const [connectionId, setConnectionId] = useState<string | null>(null);
  useEffect(() => {
    setConnectionId(null);
  }, [selected, studioPanels]);
  const root = useRef<HTMLElement>(null);

  const wasEnabled = useRef(enabled);

  const [poweringOn, setPoweringOn] = useState(false);

  useEffect(() => {
    if (!enabled) {
      wasEnabled.current = false;
      setPoweringOn(false);
      return;
    }

    const justEnabled = !wasEnabled.current;

    wasEnabled.current = true;

    if (!justEnabled) return;

    setPoweringOn(true);

    const timer = window.setTimeout(() => setPoweringOn(false), 400);

    return () => window.clearTimeout(timer);
  }, [enabled]);

  useEffect(() => {
    const dismiss = (event: PointerEvent) => {
      root.current?.querySelectorAll('details[open]').forEach((details) => {
        if (event.target instanceof Node && !details.contains(event.target))
          details.removeAttribute('open');
      });
    };

    document.addEventListener('pointerdown', dismiss);

    return () => document.removeEventListener('pointerdown', dismiss);
  }, []);

  const triggers = useRef<Record<string, HTMLButtonElement | null>>({});

  return (
    <section
      ref={root}
      className="channels channels-v4"
      data-powering-on={(!readOnly && poweringOn) || undefined}
      aria-label="Lighting fixtures"
    >
      <div className="channel-rail">
        {fixtures.map((device, i) => {
          const alias =
            studioPanels && typeof names[device.id] === 'string' ? names[device.id] : '';
          const f = alias ? { ...device, name: alias } : device;

          const o = outputs.find((output) => output.id === f.id)!,
            open = selected === f.id,
            manual = !!f.manualSeconds,
            outputKnown =
              (o.color !== null || !!o.segmentColors?.some((color) => color !== null)) &&
              o.level !== null;

          const showConnection = open && connectionId === f.id;
          const trimKnown = f.trim !== null && f.trim !== undefined;

          const colorEnabled = readOnly && canSetTrim && f.colorLockKnown === true;

          const trimEnabled = readOnly && canSetTrim && trimKnown;

          const trimValue = readOnly ? (f.trimInput ?? f.trim ?? 100) : f.brightness;

          const connectionControls = (
            <>
              {!studioPanels && (
                <span className="connection-state">
                  <i data-connected={f.connectionKnown === false ? undefined : f.connected} />
                  {f.connectionKnown === false ? 'No data' : f.connected ? 'Connected' : 'Offline'}
                </span>
              )}
              <button
                type="button"
                className="channel-connection"
                disabled={
                  readOnly &&
                  (!canSetTrim ||
                    !f.connectionSupported ||
                    !f.connectionKnown ||
                    f.connectionPending)
                }
                aria-busy={f.connectionPending || undefined}
                aria-describedby={`connection-help-${f.id}`}
                onClick={(event) => {
                  // Keep keyboard focus in the editor when the pending command disables this button.
                  if (studioPanels)
                    event.currentTarget
                      .closest('article')
                      ?.querySelector<HTMLButtonElement>('.connection-toggle')
                      ?.focus({ preventScroll: true });
                  onChange(f.id, { connected: !f.connected });
                }}
              >
                {f.connectionPending
                  ? f.connectionDesired === 1
                    ? 'Connecting...'
                    : 'Disconnecting...'
                  : f.connected
                    ? 'Disconnect'
                    : 'Connect'}
              </button>
            </>
          );
          const connectionError = (
            <span id={`connection-help-${f.id}`} role="status">
              {fixtureError(f.connectionError) ??
                (studioPanels && readOnly && !f.connectionSupported
                  ? 'Connection control unavailable for this light'
                  : null)}
            </span>
          );
          return (
            <article
              key={f.id}
              className={`channel-unit ${open ? 'is-selected' : ''} ${f.connectionKnown !== false && !f.connected ? 'is-offline' : ''} ${manual ? 'is-manual' : ''} ${!outputKnown ? 'is-unknown' : ''}`}

              style={
                {
                  '--fixture-color': o.color ? hexColor(o.color) : '#090c12',
                  '--radiance':
                    f.connected && o.level !== null ? Math.max(0, Math.min(1, o.level / 100)) : 0,
                  '--glow':
                    f.connected && o.level !== null
                      ? Math.pow(Math.max(0, Math.min(1, o.level / 100)), 2)
                      : 0,
                } as CSSProperties
              }

              onKeyDown={(e) => {
                if (!open || e.key !== 'Escape') return;
                e.stopPropagation();
                if (showConnection) {
                  setConnectionId(null);
                  e.currentTarget.querySelector<HTMLButtonElement>('.connection-toggle')?.focus();
                  return;
                }
                const details = e.currentTarget.querySelector('details[open]');
                if (details) {
                  details.removeAttribute('open');
                  details.querySelector('summary')?.focus();
                  return;
                }
                onSelect(null);
                triggers.current[f.id]?.focus();
              }}
            >
              <button
                ref={(el) => {
                  triggers.current[f.id] = el;
                }}
                className="channel-select"
                aria-describedby={`state-${f.id} output-${f.id}${(f.kind === 'bar' || f.kind === 'strip') && o.segmentColors?.some((color) => color !== null) ? ` segments-${f.id}` : ''}`}
                aria-expanded={open}
                aria-controls={open ? `edit-${f.id}` : undefined}
                aria-label={`Adjust ${f.name}`}
                onClick={() => onSelect(open ? null : f.id)}
              >
                {!studioPanels && <span className="channel-port mono">0{i + 1}</span>}

                <FixtureSignal
                  segmentColors={o.segmentColors}
                  kind={f.kind}
                  enabled={enabled}
                  ready={f.connected && outputKnown && o.level! > 0}
                  live={readOnly}
                  connected={connected}
                />

                <span className="channel-identity">
                  {f.name}
                  <span id={`state-${f.id}`} className="channel-status">
                    {readOnly
                      ? !f.connectionKnown
                        ? 'No data'
                        : !f.connected
                          ? 'Offline'
                          : studioPanels && trimValue === 0
                            ? 'Muted'
                            : !outputKnown
                              ? 'No data'
                              : o.level === 0
                                ? 'No output'
                                : f.color
                                  ? 'Color lock'
                                  : 'Active'
                      : !f.connected
                        ? 'Offline'
                        : manual
                          ? `Preview · ${Math.ceil(f.manualSeconds!)}s`
                          : o.level === 0
                            ? 'No output'
                            : 'Auto'}
                  </span>
                </span>

                <span id={`output-${f.id}`} className="channel-reading mono">
                  {f.connectionKnown !== false && !f.connected
                    ? '—'
                    : o.level === null
                      ? '—'
                      : Math.round(o.level)}
                  {f.connectionKnown !== false && f.connected && o.level !== null && (
                    <small>%</small>
                  )}
                </span>

                {(f.kind === 'bar' || f.kind === 'strip') &&
                  o.segmentColors?.some((color) => color !== null) && (
                    <span id={`segments-${f.id}`} className="channel-sr">
                      Last commanded segment colors,{' '}
                      {f.kind === 'strip' ? 'strip start to end' : 'bottom to top'}:{' '}
                      {o.segmentColors
                        .map((color) => (color ? hexColor(color) : 'unknown'))
                        .join(', ')}
                      .
                    </span>
                  )}
                {studioPanels ? (
                  <svg
                    className="fixture-chevron"
                    aria-hidden="true"
                    width="16"
                    height="16"
                    viewBox="0 0 16 16"
                  >
                    <path
                      d={open ? 'M3 10.5 8 5.5 13 10.5' : 'M3 5.5 8 10.5 13 5.5'}
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.5"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                ) : (
                  <span className="channel-latch" aria-hidden="true">
                    {open ? '−' : '+'}
                  </span>
                )}
              </button>

              <FixturePanel studio={studioPanels} open={open} options={showConnection}>
                {studioPanels ? (
                  <div
                    id={`edit-${f.id}`}
                    className="light-calibration"
                    role="group"
                    aria-label={`${f.name} controls`}
                  >
                    <div className="light-strip">
                      {showConnection ? (
                        <label className="light-name">
                          <span className="channel-sr">Display name</span>
                          <input
                            type="text"
                            autoComplete="off"
                            maxLength={40}
                            defaultValue={alias}
                            placeholder={device.name}
                            onBlur={(e) => {
                              e.currentTarget.value = e.currentTarget.value.trim();
                              rename(f.id, e.currentTarget.value);
                            }}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter') e.currentTarget.blur();
                              if (e.key === 'Escape') e.currentTarget.value = alias;
                            }}
                          />
                        </label>
                      ) : (
                        <>
                          <button
                            type="button"
                            className="channel-auto"
                            disabled={!trimEnabled || !f.connected}
                            aria-label={`${trimValue === 0 ? 'Unmute' : 'Mute'} ${f.name}`}
                            data-muted={trimValue === 0}
                            onClick={() => {
                              if (trimValue > 0) limits.current.set(f.id, trimValue);
                              onChange(f.id, {
                                brightness: trimValue ? 0 : (limits.current.get(f.id) ?? 100),
                              });
                            }}
                          >
                            <svg
                              width="18"
                              height="18"
                              viewBox="0 0 24 24"
                              fill="none"
                              stroke="currentColor"
                              strokeWidth="1.5"
                              strokeLinecap="round"
                              aria-hidden="true"
                            >
                              <path d="M12 3v9M6.3 6.3a8 8 0 1 0 11.4 0" />
                            </svg>
                          </button>
                          <label className="channel-fader">
                            <span>
                              Brightness limit{' '}
                              <output className="mono">{trimKnown ? `${trimValue}%` : '—'}</output>
                            </span>
                            <input
                              type="range"
                              min="0"
                              max="100"
                              value={trimValue}
                              disabled={!trimEnabled}
                              style={{ '--trim': `${trimValue}%` } as CSSProperties}
                              aria-label={`${f.name} brightness limit`}
                              aria-valuetext={`${trimValue}% maximum after master brightness`}
                              onChange={(e) => {
                                const brightness = Number(e.currentTarget.value);
                                if (!brightness && trimValue) limits.current.set(f.id, trimValue);
                                onChange(f.id, { brightness });
                              }}
                            />
                          </label>
                        </>
                      )}
                      <button
                        type="button"
                        className="connection-toggle"
                        aria-expanded={showConnection}
                        aria-controls={`connection-${f.id}`}
                        aria-label={showConnection ? 'Close device settings' : `${f.name} settings`}
                        onClick={() => setConnectionId(showConnection ? null : f.id)}
                      >
                        <svg
                          viewBox="0 0 20 20"
                          width="20"
                          height="20"
                          fill="currentColor"
                          aria-hidden="true"
                        >
                          {showConnection ? (
                            <path
                              d="M5 5l10 10M15 5L5 15"
                              stroke="currentColor"
                              strokeWidth="1.6"
                              strokeLinecap="round"
                            />
                          ) : (
                            [4, 10, 16].map((x) => <circle key={x} cx={x} cy="10" r="1.5" />)
                          )}
                        </svg>
                      </button>
                    </div>
                    <div
                      id={`connection-${f.id}`}
                      className="studio-disclosure"
                      data-open={showConnection}
                      inert={!showConnection}
                    >
                      <div className="disclosure-clip">
                        <div className="fixture-connection">
                          <div className="light-actions">
                            <button
                              className="channel-auto"
                              disabled={!trimEnabled || f.trimPending || f.colorPending}
                              onClick={() => {
                                limits.current.delete(f.id);
                                onChange(f.id, { brightness: 100, color: null });
                              }}
                            >
                              Reset light
                            </button>
                            {connectionControls}
                          </div>
                          {connectionError}
                        </div>
                      </div>
                    </div>
                    {(f.trimError || f.colorError) && (
                      <span className="fixture-error" role="status">
                        {fixtureError(f.colorError ?? f.trimError)}
                      </span>
                    )}
                  </div>
                ) : (
                  <div
                    id={`edit-${f.id}`}
                    className="channel-touchplate"
                    role="group"
                    aria-label={`${f.name} ${readOnly ? 'reported state' : 'controls'}`}
                  >
                    <div className="touchplate-heading">
                      <span>{f.name}</span>
                      {
                        <button
                          className="channel-auto"
                          disabled={
                            readOnly
                              ? !(trimEnabled || colorEnabled) ||
                                (trimValue === 100 && !f.trimPending && !f.color && !f.colorPending)
                              : !manual
                          }
                          aria-label={`Return ${f.name} to Auto`}
                          onClick={() => onChange(f.id, { brightness: 100, color: null })}
                        >
                          Auto <span aria-hidden="true">↩</span>
                        </button>
                      }
                    </div>

                    <label className="channel-fader">
                      <span>
                        Trim{' '}
                        <output className="mono">
                          {readOnly && !trimKnown ? '—' : `${trimValue}%`}
                        </output>
                      </span>
                      <input
                        type="range"
                        min="0"
                        max="100"
                        step="1"
                        style={{ '--trim': `${trimValue}%` } as CSSProperties}
                        value={trimValue}
                        disabled={readOnly ? !trimEnabled : o.level === null}
                        aria-label={`${f.name} ${readOnly ? 'brightness trim' : 'audition level'}`}
                        aria-busy={f.trimPending || undefined}
                        aria-describedby={`channel-help-${f.id}`}
                        onChange={(e) =>
                          onChange(f.id, { brightness: Number(e.currentTarget.value) })
                        }
                      />
                    </label>

                    {
                      <div
                        className="channel-colors"
                        role="group"
                        aria-label={`${f.name} audition color`}
                      >
                        {colors.map((c) => (
                          <button
                            key={c.value}
                            className="channel-color"
                            disabled={readOnly && !colorEnabled}
                            aria-busy={f.colorPending || undefined}
                            aria-label={`Audition ${c.name} on ${f.name}`}
                            aria-pressed={f.color === c.value}
                            style={{ '--swatch': c.value } as CSSProperties}
                            onClick={() => onChange(f.id, { color: c.value })}
                          >
                            <i />
                            <span aria-hidden="true">{f.color === c.value ? '•' : ''}</span>
                          </button>
                        ))}
                      </div>
                    }

                    <details className="channel-service">
                      <summary aria-label={`${f.name} connection options`}>
                        <span aria-hidden="true">&#183;&#183;&#183;</span>
                      </summary>
                      <div className="connection-panel">{connectionControls}</div>
                      {connectionError}
                    </details>

                    <span id={`channel-help-${f.id}`} className="channel-sr">
                      {readOnly
                        ? (f.colorError ??
                          f.trimError ??
                          (trimKnown
                            ? 'Persistent maximum brightness after Master. Color Lock persists with musical intensity. Auto clears Color Lock and restores Trim to 100%. Escape closes controls.'
                            : 'Trim unavailable. Escape closes controls.'))
                        : 'Temporary preview. Returns to Auto after 20 seconds, on seek or mode change. Escape closes controls.'}
                    </span>
                  </div>
                )}
              </FixturePanel>
            </article>
          );
        })}
      </div>
    </section>
  );
}
