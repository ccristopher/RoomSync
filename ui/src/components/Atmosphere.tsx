import type { ComponentRef } from 'react';
import { memo, useEffect, useId, useRef, useState } from 'react';
import { MeshGradient } from '@paper-design/shaders-react';
import type { Output } from '../simulation/model';
import { StaticAtmosphere } from './StaticAtmosphere';
import { atmosphereMapping } from './atmosphereMapping';
import { atmosphereSpeed } from './atmosphereMotion';
import type { AtmosphereActivity } from './atmosphereMotion';

type Props = {
  outputs: Output[];
  motion: number;
  bpm?: number | null;
  name: string;
  status: string;
  enabled: boolean;
  activity: AtmosphereActivity;
  onTap: () => void;
  onHold: () => void;
  interactive?: boolean;
  live?: boolean;
  connected?: boolean;
  canHold?: boolean;
  modeLabel?: string;
  chill?: boolean;
  pending?: boolean;
  message?: string;
};
const query = new URLSearchParams(location.search);
const PaperField = memo(function PaperField({
  signature,
  motion,
  bpm,
  enabled,
  reduced,
  activity,
  live,
}: {
  activity: AtmosphereActivity;
  signature: string;
  motion: number;
  bpm?: number | null;
  enabled: boolean;
  reduced: boolean;
  live: boolean;
}) {
  const outputs: Output[] = JSON.parse(signature);
  const target = atmosphereMapping(outputs, enabled, reduced ? 0.1 : motion);
  const initialFrame = useRef(target.frame);
  const mount = useRef<ComponentRef<typeof MeshGradient>>(null);
  const speed = useRef(0);
  const desiredSpeed = atmosphereSpeed(
    activity,
    enabled,
    reduced,
    outputs.some((o) => o.connected && o.level !== null && o.level > 0),
    motion,
    bpm
  );
  useEffect(() => {
    let request = 0,
      last = 0;
    const step = (now: number) => {
      const shader = mount.current?.paperShaderMount;
      // React wrapper initializes asynchronously. Wait only until its mount exists.
      if (!shader) {
        request = requestAnimationFrame(step);
        return;
      }
      if (reduced || !enabled) {
        speed.current = desiredSpeed;
        shader.setSpeed(desiredSpeed);
        return;
      }
      const dt = last ? Math.min(0.1, Math.max(0, (now - last) / 1000)) : 1 / 60;
      last = now;
      const tau = desiredSpeed >= speed.current ? 0.35 : 0.65;
      const alpha = 1 - Math.exp(-dt / tau);
      speed.current += (desiredSpeed - speed.current) * alpha;
      if (Math.abs(desiredSpeed - speed.current) < 0.0004) {
        speed.current = desiredSpeed;
        shader.setSpeed(speed.current);
        return;
      }
      shader.setSpeed(speed.current);
      request = requestAnimationFrame(step);
    };
    request = requestAnimationFrame(step);
    return () => cancelAnimationFrame(request);
  }, [desiredSpeed, reduced, enabled]);
  const [display, setDisplay] = useState(target);
  const current = useRef(target);
  useEffect(() => {
    // Live already samples engine output. Another fade delays it and can smooth
    // away short engine-authored changes; Demo retains its original transition.
    if (reduced || live) {
      current.current = target;
      setDisplay(target);
      return;
    }
    let request = 0,
      start = 0;
    const from = current.current;
    const rgb = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
    const animate = (now: number) => {
      if (!start) start = now;
      const t = Math.min(1, (now - start) / 220),
        ease = t * t * (3 - 2 * t);
      const next = {
        ...target,
        swirl: from.swirl + (target.swirl - from.swirl) * ease,
        colors: target.colors.map(
          (c, i) =>
            '#' +
            rgb(c)
              .map((v, j) =>
                Math.round(rgb(from.colors[i])[j] + (v - rgb(from.colors[i])[j]) * ease)
                  .toString(16)
                  .padStart(2, '0')
              )
              .join('')
        ),
      };
      current.current = next;
      setDisplay(next);
      if (t < 1) request = requestAnimationFrame(animate);
    };
    request = requestAnimationFrame(animate);
    return () => cancelAnimationFrame(request);
  }, [signature, motion, enabled, reduced, live]);
  return (
    <MeshGradient
      ref={mount}
      {...display}
      frame={initialFrame.current}
      speed={0}
      grainMixer={0.14}
      grainOverlay={0.035}
      scale={0.9}
      rotation={-12}
      width="100%"
      height="100%"
      minPixelRatio={1}
      maxPixelCount={600000}
      style={{ position: 'absolute', inset: 0, zIndex: -2 }}
    />
  );
});
export function Atmosphere(props: Props) {
  const helpId = useId();
  const latest = useRef(props);
  useEffect(() => {
    latest.current = props;
  });
  const host = useRef<HTMLDivElement>(null);
  const screen = useRef<HTMLDivElement>(null);
  const phosphor = useRef<HTMLSpanElement>(null);
  const wasEnabled = useRef(props.enabled);
  const connectionArmed = useRef(!!props.live);
  const outputReady = props.outputs.some(
    (output) =>
      output.connected && output.color !== null && output.level !== null && output.level > 0
  );
  const staticMode = query.get('atmosphere') === 'static';
  const [fallback, setFallback] = useState(query.get('atmosphere') === 'fallback');
  const [hidden, setHidden] = useState(document.hidden);
  const [reduced, setReduced] = useState(
    () => query.has('reduceMotion') || matchMedia('(prefers-reduced-motion: reduce)').matches
  );
  useEffect(() => {
    const turningOff = wasEnabled.current && !props.enabled;
    if (props.live && props.connected === false) connectionArmed.current = true;
    const connectionReady =
      !!props.live &&
      props.connected === true &&
      props.enabled &&
      outputReady &&
      connectionArmed.current;
    const turningOn = props.enabled && (!wasEnabled.current || connectionReady);
    if (connectionReady) connectionArmed.current = false;
    wasEnabled.current = props.enabled;
    if (reduced || hidden) return;
    if (turningOn) {
      // Pop the picture in like a CRT, with two tiny phosphor flickers.
      const picture = screen.current?.animate(
        [
          { transform: 'scale(1, .008)', opacity: 0.55, filter: 'brightness(2.2)', offset: 0 },
          { transform: 'scale(1, .008)', opacity: 1, filter: 'brightness(2.8)', offset: 0.12 },
          { transform: 'scale(1, 1.015)', opacity: 0.72, filter: 'brightness(1.35)', offset: 0.3 },
          { transform: 'scale(1, .97)', opacity: 0.92, filter: 'brightness(1.7)', offset: 0.43 },
          { transform: 'scale(1, 1)', opacity: 1, filter: 'brightness(1)', offset: 1 },
        ],
        { duration: 300, easing: 'ease-out', fill: 'none' }
      );
      return () => picture?.cancel();
    }
    if (!turningOff) return;
    // Collapse the picture vertically, then extinguish the remaining phosphor line.
    // When the animation ends, reveal Paper's original dark, grainy resting field.
    // Cancellation is safe on rapid toggles.
    const picture = screen.current?.animate(
      [
        { transform: 'scale(1, 1)', opacity: 1, offset: 0 },
        { transform: 'scale(1, .018)', opacity: 1, offset: 0.32 },
        { transform: 'scale(.8, .004)', opacity: 0, offset: 0.55 },
        { transform: 'scale(0, 0)', opacity: 0, offset: 1 },
      ],
      { duration: 320, easing: 'ease-in', fill: 'none' }
    );
    const line = phosphor.current?.animate(
      [
        { transform: 'scaleX(1)', opacity: 0, offset: 0 },
        { transform: 'scaleX(1)', opacity: 0, offset: 0.25 },
        { transform: 'scaleX(.95)', opacity: 0.9, offset: 0.36 },
        { transform: 'scaleX(.012)', opacity: 0.8, offset: 0.78 },
        { transform: 'scaleX(0)', opacity: 0, offset: 1 },
      ],
      { duration: 320, easing: 'ease-out', fill: 'none' }
    );
    return () => {
      picture?.cancel();
      line?.cancel();
    };
  }, [props.enabled, props.connected, props.live, outputReady, reduced, hidden]);
  useEffect(() => {
    const preference = matchMedia('(prefers-reduced-motion: reduce)');
    const change = () => setReduced(query.has('reduceMotion') || preference.matches);
    const visibility = () => setHidden(document.hidden);
    preference.addEventListener('change', change);
    document.addEventListener('visibilitychange', visibility);
    const lost = () => setFallback(true),
      element = host.current;
    const failure = (event: PromiseRejectionEvent) => {
      if (/Paper Shaders|WebGL|shader program/i.test(String(event.reason))) {
        event.preventDefault();
        setFallback(true);
      }
    };
    window.addEventListener('unhandledrejection', failure);
    element?.addEventListener('webglcontextlost', lost, true);
    const check = window.setTimeout(() => {
      if (!staticMode && !hidden && !element?.querySelector('[data-paper-shader]'))
        setFallback(true);
    }, 1500);
    return () => {
      clearTimeout(check);
      window.removeEventListener('unhandledrejection', failure);
      preference.removeEventListener('change', change);
      document.removeEventListener('visibilitychange', visibility);
      element?.removeEventListener('webglcontextlost', lost, true);
    };
  }, [hidden, staticMode]);
  const press = useRef<{
    id: number;
    x: number;
    y: number;
    timer: number;
    held: boolean;
    cancelled: boolean;
  } | null>(null);
  const cancelPress = () => {
    const p = press.current;
    if (p) clearTimeout(p.timer);
    press.current = null;
    const element = host.current;
    if (element) {
      delete element.dataset.pressing;
      delete element.dataset.keyPressing;
      if (p && element.hasPointerCapture(p.id)) element.releasePointerCapture(p.id);
    }
  };
  useEffect(() => {
    if (props.interactive === false || hidden) cancelPress();
  }, [props.interactive, hidden]);
  useEffect(() => {
    window.addEventListener('blur', cancelPress);
    return () => window.removeEventListener('blur', cancelPress);
  }, []);
  useEffect(
    () => () => {
      if (press.current) clearTimeout(press.current.timer);
    },
    []
  );
  const rebound = useRef<Animation | null>(null);
  useEffect(() => () => rebound.current?.cancel(), []);
  const release = () => {
    const element = host.current;
    if (!element || reduced) return;
    const from = getComputedStyle(element).transform;
    rebound.current?.cancel();
    // Finish a quick click's downstroke, then return with one small overshoot.
    rebound.current = element.animate(
      [
        { transform: from },
        { transform: 'scale(.994, .978)', offset: 0.14 },
        { transform: 'scale(1.001, 1.003)', offset: 0.68 },
        { transform: 'scale(1)' },
      ],
      { duration: 340, easing: 'cubic-bezier(.2,.75,.3,1)' }
    );
  };
  const signature = JSON.stringify(props.outputs);
  const modeName =
    props.modeLabel && props.modeLabel !== 'Unavailable'
      ? props.modeLabel
      : props.activity === 'artwork'
        ? 'Album Art'
        : 'Concert';
  const nextMode = modeName === 'Album Art' ? 'Concert' : 'Album Art';
  const holdHint =
    props.canHold === false ? '' : ` · Hold ${props.chill ? 'to end Chill' : 'for Chill'}`;
  const helpText = props.interactive === false ? '' : `Click for ${nextMode}${holdHint}`;
  return (
    <div
      ref={host}
      className="atmosphere"
      data-powered={props.enabled}
      data-reduced={reduced}
      role="button"
      tabIndex={0}
      aria-disabled={props.interactive === false || undefined}
      aria-busy={props.pending || undefined}
      aria-describedby={helpId}
      aria-label={`Atmosphere: ${props.modeLabel ?? props.status}. Chill ${props.chill ? 'on' : 'off'}.${!props.enabled ? ' Lights off.' : ''}`}
      onPointerDown={(e) => {
        if (props.interactive === false) return;
        if (e.button !== 0 || !e.isPrimary || press.current) return;
        const current = {
          id: e.pointerId,
          x: e.clientX,
          y: e.clientY,
          timer: 0,
          held: false,
          cancelled: false,
        };
        rebound.current?.cancel();
        delete e.currentTarget.dataset.holdComplete;
        press.current = current;
        e.currentTarget.focus({ preventScroll: true });
        e.currentTarget.setPointerCapture(e.pointerId);
        e.currentTarget.dataset.pressing = 'true';
        current.timer = window.setTimeout(() => {
          if (
            press.current !== current ||
            current.cancelled ||
            latest.current.interactive === false
          )
            return;
          current.held = true;
          if (host.current) delete host.current.dataset.pressing;
          if (latest.current.canHold !== false) {
            if (host.current && !reduced) host.current.dataset.holdComplete = 'true';
            release();
            latest.current.onHold();
            navigator.vibrate?.(18);
          }
        }, 500);
      }}
      onPointerMove={(e) => {
        const p = press.current;
        if (p && p.id === e.pointerId && Math.hypot(e.clientX - p.x, e.clientY - p.y) > 12) {
          p.cancelled = true;
          clearTimeout(p.timer);
          delete e.currentTarget.dataset.pressing;
        }
      }}
      onPointerUp={(e) => {
        const p = press.current;
        if (!p || p.id !== e.pointerId) return;
        cancelPress();
        const bounds = e.currentTarget.getBoundingClientRect();
        if (
          props.interactive !== false &&
          !p.held &&
          !p.cancelled &&
          e.clientX >= bounds.left &&
          e.clientX <= bounds.right &&
          e.clientY >= bounds.top &&
          e.clientY <= bounds.bottom
        ) {
          release();
          props.onTap();
        }
      }}
      onPointerCancel={(e) => {
        if (press.current?.id === e.pointerId) cancelPress();
      }}
      onLostPointerCapture={(e) => {
        if (press.current?.id === e.pointerId) cancelPress();
      }}
      onClick={(e) => {
        if (props.interactive !== false && e.detail === 0) props.onTap();
      }}
      onKeyDown={(e) => {
        if (props.interactive === false) return;
        if (e.key === 'Escape') {
          if (press.current) press.current.cancelled = true;
          if (press.current) clearTimeout(press.current.timer);
          delete e.currentTarget.dataset.pressing;
          delete e.currentTarget.dataset.keyPressing;
        }
        if (e.key === ' ' || e.key === 'Enter') {
          e.preventDefault();
          if (!e.repeat && !press.current) {
            if (e.shiftKey) {
              delete e.currentTarget.dataset.keyPressing;
              if (props.canHold !== false) {
                release();
                props.onHold();
              }
            } else if (e.key === 'Enter') {
              release();
              props.onTap();
            } else e.currentTarget.dataset.keyPressing = 'true';
          }
        }
      }}
      onKeyUp={(e) => {
        if (e.key === ' ') {
          e.preventDefault();
          if (e.currentTarget.dataset.keyPressing) {
            delete e.currentTarget.dataset.keyPressing;
            if (props.interactive !== false) {
              release();
              props.onTap();
            }
          }
        }
      }}
      onBlur={cancelPress}
      onAnimationEnd={(e) => {
        if (e.animationName === 'atmosphere-confirm') delete e.currentTarget.dataset.holdComplete;
      }}
      onContextMenu={(e) => e.preventDefault()}
    >
      <div ref={screen} className="atmosphere-screen" aria-hidden="true">
        {staticMode || fallback ? (
          <StaticAtmosphere {...props} />
        ) : (
          !hidden && (
            <PaperField
              signature={signature}
              enabled={props.enabled}
              motion={props.motion}
              bpm={props.bpm}
              reduced={reduced}
              activity={props.activity}
              live={props.live === true}
            />
          )
        )}
      </div>
      <span ref={phosphor} className="atmosphere-phosphor" aria-hidden="true" />
      <span className="atmosphere-hold-progress" aria-hidden="true" />
      {helpText && (
        <span className="atmosphere-help" aria-hidden="true">
          {helpText}
        </span>
      )}
      <span className="atmosphere-readout polish-sr" role="status" aria-atomic="true">
        {props.modeLabel ?? props.status} · Chill {props.chill ? 'on' : 'off'}
        {props.pending && ' · Updating…'}
      </span>
      {props.message && (
        <span className="atmosphere-error" role="status">
          {props.message}
        </span>
      )}
      <span id={helpId} className="polish-sr">
        {helpText || 'Controls unavailable'}
        {props.interactive !== false ? ' · Enter or Space to switch · Shift + Enter for Chill' : ''}
      </span>
    </div>
  );
}
