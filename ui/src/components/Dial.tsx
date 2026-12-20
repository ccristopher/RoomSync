import { memo, useEffect, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
const point = (angle: number, radius: number) => {
  const radians = ((angle - 90) * Math.PI) / 180;
  return [120 + Math.cos(radians) * radius, 120 + Math.sin(radians) * radius];
};
export const Dial = memo(function Dial({
  studio,
  value,
  onChange,
  readOnly = false,
  inputValue,
  pending,
  statusLabel,
  power,
  powerPending,
  onPower,
}: {
  power?: boolean | null;
  powerPending?: boolean;
  onPower?: () => void;
  studio?: boolean;
  value: number | null;
  onChange: (v: number) => void;
  readOnly?: boolean;
  inputValue?: number | null;
  pending?: boolean;
  statusLabel?: string;
}) {
  const element = useRef<HTMLDivElement>(null);
  const drag = useRef<{
    id: number;
    x: number;
    y: number;
    value: number;
    tap: boolean;
    radius: number;
  } | null>(null);
  const [pressed, setPressed] = useState(false);
  const powerEnabled = !!onPower && typeof power === 'boolean';
  const cancelTap = () => {
    if (drag.current) drag.current.tap = false;
    setPressed(false);
  };
  const endGesture = () => {
    drag.current = null;
    setPressed(false);
    setDragging(false);
    setDragValue(null);
  };
  const [dragging, setDragging] = useState(false);
  const [dragValue, setDragValue] = useState<number | null>(null);
  const [releasedValue, setReleasedValue] = useState<number | null>(null);
  const current = useRef(value);
  useEffect(() => {
    current.current = inputValue ?? value;
  }, [value, inputValue]);
  const shownValue =
    dragging && dragValue !== null
      ? dragValue
      : pending
        ? (inputValue ?? releasedValue ?? value)
        : value;
  const shown = shownValue ?? 0;
  const emit = (next: number) => {
    if (inputValue !== undefined) current.current = Math.max(0, Math.min(100, Math.round(next)));
    onChange(next);
  };
  useEffect(() => {
    const node = element.current;
    if (!node) return;
    const wheel = (event: WheelEvent) => {
      if (readOnly || current.current === null || event.deltaY === 0) return;
      cancelTap();
      event.preventDefault();
      if (current.current !== null) {
        const step = event.shiftKey ? 1 : 5;
        const next = Math.max(
          0,
          Math.min(100, current.current + (event.deltaY < 0 ? step : -step))
        );
        current.current = next;
        onChange(next);
      }
    };
    node.addEventListener('wheel', wheel, { passive: false });
    return () => node.removeEventListener('wheel', wheel);
  }, [onChange, readOnly, inputValue]);
  function keyDown(event: KeyboardEvent) {
    const changes: Record<string, number> = {
      ArrowUp: 1,
      ArrowRight: 1,
      ArrowDown: -1,
      ArrowLeft: -1,
      PageUp: 10,
      PageDown: -10,
    };
    if (event.key === 'Escape') {
      endGesture();
      return;
    }
    if (powerEnabled && (event.key === ' ' || event.key === 'Enter')) {
      event.preventDefault();
      if (!event.repeat && !drag.current) onPower?.();
      return;
    }
    if (readOnly) return;
    if (value === null) return;
    if (event.key in changes) {
      event.preventDefault();
      emit((inputValue === undefined ? value : (current.current ?? value)) + changes[event.key]);
    }
    if (event.key === 'Home' || event.key === 'End') {
      event.preventDefault();
      emit(event.key === 'Home' ? 0 : 100);
    }
  }
  const angle = -135 + shown * 2.7;
  return (
    <div className="dial-wrap">
      {power !== undefined && (
        <button
          className="dial-power polish-sr"
          type="button"
          aria-label="All lights"
          tabIndex={readOnly ? 0 : -1}
          disabled={!powerEnabled}
          aria-pressed={power ?? undefined}
          aria-busy={powerPending || undefined}
          onClick={onPower}
        />
      )}
      <div
        data-pressed={pressed || undefined}
        data-power={power ?? undefined}
        ref={element}
        className={`dial ${dragging ? 'dragging' : ''}`}
        role={readOnly ? 'img' : 'slider'}
        tabIndex={readOnly ? -1 : 0}
        aria-label={value === null ? 'Master brightness unavailable' : 'Master brightness'}
        aria-valuemin={value === null ? undefined : 0}
        aria-valuemax={value === null ? undefined : 100}
        aria-valuenow={shownValue === null ? undefined : shownValue}
        aria-disabled={readOnly || value === null || undefined}
        aria-busy={pending || undefined}
        aria-describedby="dial-help"
        aria-valuetext={
          shownValue === null
            ? 'Unavailable'
            : `${shownValue} percent brightness${pending ? ', request pending' : ''}`
        }
        onKeyDown={keyDown}
        onMouseDown={(e) => {
          if (e.button === 1) e.preventDefault();
        }}
        onPointerDown={(e) => {
          if (!e.isPrimary || e.button !== 0 || drag.current) return;
          const box = e.currentTarget.getBoundingClientRect();
          const x = ((e.clientX - box.left) / box.width) * 240 - 120;
          const y = ((e.clientY - box.top) / box.height) * 240 - 120;
          const radius = Math.hypot(x, y);
          const tap = powerEnabled && radius <= 83;
          if (!tap && (readOnly || value === null)) return;
          e.currentTarget.setPointerCapture(e.pointerId);
          let start = inputValue ?? value ?? 0;
          if (radius > 90) {
            const degrees = (Math.atan2(x, -y) * 180) / Math.PI;
            start = Math.round(Math.max(0, Math.min(100, (degrees + 135) / 2.7)));
            emit(start);
          }
          drag.current = {
            id: e.pointerId,
            x: e.clientX,
            y: e.clientY,
            value: start,
            tap,
            radius: e.pointerType === 'touch' ? 8 : 4,
          };
          setPressed(tap);
          setReleasedValue(null);
        }}
        onPointerMove={(e) => {
          const gesture = drag.current;
          if (!gesture || gesture.id !== e.pointerId) return;
          if (gesture.tap) {
            if (Math.hypot(e.clientX - gesture.x, e.clientY - gesture.y) < gesture.radius) return;
            cancelTap();
          }
          if (readOnly || value === null) return;
          const next = Math.max(
            0,
            Math.min(
              100,
              Math.round(gesture.value + (gesture.y - e.clientY) * (e.shiftKey ? 0.12 : 0.5))
            )
          );
          if (next === (dragValue ?? gesture.value)) return;
          setDragging(true);
          setDragValue(next);
          emit(next);
        }}
        onPointerUp={(e) => {
          const gesture = drag.current;
          if (!gesture || gesture.id !== e.pointerId) return;
          const box = e.currentTarget.getBoundingClientRect();
          const inside =
            Math.hypot(
              e.clientX - box.left - box.width / 2,
              e.clientY - box.top - box.height / 2
            ) <=
            (box.width * 83) / 240;
          setReleasedValue(dragValue);
          endGesture();
          if (
            gesture.tap &&
            powerEnabled &&
            inside &&
            Math.hypot(e.clientX - gesture.x, e.clientY - gesture.y) < gesture.radius
          )
            onPower?.();
        }}
        onPointerCancel={(e) => {
          if (drag.current?.id === e.pointerId) endGesture();
        }}
        onLostPointerCapture={(e) => {
          if (drag.current?.id === e.pointerId) endGesture();
        }}
      >
        <svg viewBox="0 0 240 240" aria-hidden="true">
          {Array.from({ length: 41 }, (_, i) => {
            const a = -135 + i * 6.75,
              p = point(a, i % 5 === 0 ? 94 : 98),
              q = point(a, 103);
            return (
              <line
                key={i}
                x1={p[0]}
                y1={p[1]}
                x2={q[0]}
                y2={q[1]}
                className={i % 5 === 0 ? 'tick major' : 'tick'}
              />
            );
          })}
          {studio && (
            <circle
              cx="120"
              cy="120"
              r="89"
              fill="none"
              stroke="var(--accent)"
              strokeWidth="3"
              strokeLinecap="round"
              transform="rotate(135 120 120)"
              pathLength="100"
              strokeDasharray={[shown * 0.75, 100].join(' ')}
            />
          )}
          <g className="dial-cap">
            <circle cx="120" cy="120" r="83" className="dial-face" />
            <circle cx="120" cy="120" r="79" className="dial-edge" />
            {value !== null && (
              <g transform={`rotate(${angle} 120 120)`}>
                <path d="M115 43 L125 43 L122 69 L118 69 Z" className="dial-pointer" />
              </g>
            )}
            <text x="120" y="137" className="dial-value" textAnchor="middle">
              {shownValue === null ? (
                '—'
              ) : (
                <>
                  {shownValue}
                  <tspan className="dial-percent" dx={studio ? 3 : undefined} dy="0">
                    %
                  </tspan>
                </>
              )}
            </text>
          </g>
          <text x="39" y="214" className="dial-limit">
            0
          </text>
          <text x="183" y="214" className="dial-limit">
            100
          </text>
        </svg>
      </div>
      <span id="dial-help" className="polish-sr">
        {powerEnabled && 'Click the dial or press Space to toggle all lights. '}Drag ↑↓ · Scroll to
        adjust by 5 percent · Shift-scroll for 1 percent · Click the scale. {statusLabel}
      </span>
    </div>
  );
});
