import { useLayoutEffect, useRef, useState } from 'react';
import { formatTime } from '../simulation/model';
import type { ScoreModel } from '../presentation/model';
import { scoreEventGroups, scoreLabels, scoreSectionLabel } from './scoreLayout';

export function Score({
  studio,
  model,
  onSeek,
  readOnly = false,
}: {
  studio?: boolean;
  model: ScoreModel;
  onSeek: (value: number) => void;
  readOnly?: boolean;
}) {
  const { duration, position, section, sections, events, envelope } = model;
  const usable = duration !== null && duration > 0;
  const body = useRef<HTMLDivElement>(null);
  const [layout, setLayout] = useState<{ width: number; labels: ReturnType<typeof scoreLabels> }>({
    width: 0,
    labels: [],
  });
  const shownSections = sections.filter((s) => usable && s.at >= 0 && s.at <= duration);
  const current =
    position === null
      ? shownSections.findIndex((s) => s.name === section)
      : shownSections.reduce((found, s, i) => (s.at <= position ? i : found), -1);
  const label = (name: string) => (readOnly ? scoreSectionLabel(name) : name);
  useLayoutEffect(() => {
    const element = body.current;
    if (!element || !usable) return;
    let mounted = true;
    const measure = () => {
      if (!mounted) return;
      const width = element.getBoundingClientRect().width;
      if (!width) return;
      const labels = [...element.querySelectorAll<HTMLElement>('.score-sections > span')].map(
        (span, i) => ({
          ...shownSections[i],
          width: span.getBoundingClientRect().width,
        })
      );
      const next = { width, labels: scoreLabels(labels, duration, width, current) };
      setLayout((previous) =>
        JSON.stringify(previous) === JSON.stringify(next) ? previous : next
      );
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    void document.fonts.ready.then(measure);
    return () => {
      mounted = false;
      observer.disconnect();
    };
  }, [sections, duration, current, usable, readOnly]);
  const groups = usable
    ? scoreEventGroups(
        events.filter((e) => e.at >= 0 && e.at <= duration),
        duration,
        layout.width || 960,
        readOnly
      )
    : [];
  return (
    <section
      className="score score-refined"
      aria-label={
        current >= 0 ? `Song timeline, ${label(shownSections[current].name)}` : 'Song timeline'
      }
    >
      <div className="score-body" ref={body}>
        <div className="score-sections" aria-hidden="true">
          {usable &&
            shownSections.map((s, i) => (
              <span
                key={i}
                title={s.name}
                data-current={i === current}
                style={{
                  left: `${(s.at / duration) * 100}%`,
                  whiteSpace: 'nowrap',
                  visibility: layout.labels[i]?.visible ? 'visible' : 'hidden',
                }}
              >
                <span
                  style={{
                    display: 'inline-block',
                    transform: `translateX(${layout.labels[i]?.offset ?? 0}px)`,
                  }}
                >
                  {label(s.name)}
                </span>
              </span>
            ))}
        </div>
        <svg
          className="score-graphic"
          viewBox="0 0 960 37"
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          {envelope?.map((c, i) => {
            const activity = c.activity;
            const level =
              studio && typeof activity === 'number' && activity >= 0 && activity <= 100
                ? 0.7 * c.level + 0.3 * activity
                : c.level;
            return (
              <rect
                key={i}
                x={i * 8 + 1}
                y={studio ? 18.5 - level * 0.18 : 35 - level * 0.23}
                width="6"
                height={level * (studio ? 0.36 : 0.23)}
                rx="1.2"
                fill={c.color}
              />
            );
          })}
          <line x1="0" y1="36" x2="960" y2="36" className="score-baseline" />
        </svg>
        {groups.map((group, i) => {
          const e = group[0];
          // Inset only the glyph at the edges; retain the cue's actual timeline anchor.
          const x = (e.at / duration!) * layout.width;
          const inset = layout.width ? Math.max(6 - x, Math.min(0, layout.width - 6 - x)) : 0;
          const details = [...group]
            .sort((a, b) => a.at - b.at)
            .map((cue) => `${readOnly ? '' : 'Preview '}${cue.name} · ${formatTime(cue.previewAt)}`)
            .join('\n');
          const title = group.length > 1 ? `${e.name} (${group.length} cues)\n${details}` : details;
          return (
            <button
              key={i}
              className="score-event"
              disabled={readOnly}
              style={{ left: `${(e.at / duration!) * 100}%` }}
              aria-label={title}
              title={title}
              onClick={() => {
                if (!readOnly) onSeek(e.previewAt);
              }}
            >
              <svg
                viewBox="0 0 12 12"
                aria-hidden="true"
                style={{ transform: `translateX(${inset}px)` }}
              >
                <path d="M6 1.5 10.5 6 6 10.5 1.5 6Z" />
              </svg>
            </button>
          );
        })}
        {usable && position !== null && (
          <div
            className="score-cursor"
            style={{ left: `${Math.min(100, (position / duration) * 100)}%` }}
            aria-hidden="true"
          >
            <i />
          </div>
        )}
        <input
          className="score-seek"
          type="range"
          min="0"
          max={duration ?? 1}
          step=".1"
          value={position ?? 0}
          disabled={readOnly || !usable || position === null}
          aria-label="Song progress"
          aria-valuetext={
            usable && position !== null
              ? `${formatTime(position)} of ${formatTime(duration)}`
              : 'Unavailable'
          }
          onInput={(e) => {
            if (!readOnly) onSeek(Number(e.currentTarget.value));
          }}
        />
        {!envelope && (
          <span className="score-unavailable">
            {model.available ? 'Lighting preview unavailable' : 'Score unavailable'}
          </span>
        )}
      </div>
    </section>
  );
}
