import { useEffect, useRef, useState, type CSSProperties } from 'react';

// Swatches follow teenage.engineering's --te-* colors. Adjust the applied tones
// where small labels would lose contrast against the Studio surfaces.
const palette = [
  { name: 'Orange', swatch: '#f05a24', dark: '#f05a24', light: '#a13c18' },
  { name: 'Blue', swatch: '#0071bb', dark: '#419bd7', light: '#005f9d' },
  { name: 'Green', swatch: '#006837', dark: '#50a078', light: '#006837' },
  { name: 'Red', swatch: '#b81d13', dark: '#df7067', light: '#b81d13' },
  { name: 'Yellow', swatch: '#fab413', dark: '#fab413', light: '#735309' },
  { name: 'Neutral', swatch: '#f5f5f5', dark: '#f5f5f5', light: '#0f0e12' },
];
const modes = ['Light', 'Dark', 'System'] as const;
type Mode = (typeof modes)[number];

function read(key: string) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}
function save(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* Keep the current session usable. */
  }
}

export function useStudioSettings(active: boolean, onOpen?: () => void) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!active) setOpen(false);
    if (!active || !open) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false);
        trigger.current?.focus();
      }
    };
    document.addEventListener('keydown', escape);
    return () => document.removeEventListener('keydown', escape);
  }, [active, open]);
  const [mode, setMode] = useState<Mode>(() => {
    const saved = read('roomsync.studioAppearance');
    return (
      modes.find((m) => m === saved) ?? (read('roomsync.studioDark') === 'false' ? 'Light' : 'Dark')
    );
  });
  const [accent, setAccent] = useState(() => {
    const saved = read('roomsync.studioAccent');
    return palette.find((color) => color.name === saved) ?? palette[0];
  });
  const [systemDark, setSystemDark] = useState(false);
  useEffect(() => {
    if (mode !== 'System') return;
    const query = window.matchMedia('(prefers-color-scheme: dark)');
    const sync = () => setSystemDark(query.matches);
    sync();
    query.addEventListener('change', sync);
    return () => query.removeEventListener('change', sync);
  }, [mode]);
  const dark = mode === 'System' ? systemDark : mode === 'Dark';
  return {
    dark,
    close: () => setOpen(false),
    style: { '--studio-dark': accent.dark, '--studio-light': accent.light } as CSSProperties,
    menu: {
      trigger: (
        <button
          type="button"
          ref={trigger}
          className="theme-button"
          aria-label="Settings"
          aria-expanded={open}
          aria-controls={'studio-panel'}
          onClick={() => {
            if (!open) onOpen?.();
            setOpen(!open);
          }}
        >
          <svg
            aria-hidden="true"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeLinecap="round"
          >
            <path d="M3 5h3m4 0h11M3 12h11m4 0h3M3 19h5m4 0h9" />
            <circle cx="8" cy="5" r="2" />
            <circle cx="16" cy="12" r="2" />
            <circle cx="10" cy="19" r="2" />
          </svg>
        </button>
      ),
      panel: (
        <section
          id="studio-panel"
          className="studio-disclosure"
          aria-label="Settings"
          inert={!open}
          data-open={open}
        >
          <div className="disclosure-clip">
            <div className="settings-strip">
              <div className="settings-group">
                <span>Appearance</span>
                <div className="appearance-options" role="group" aria-label="Appearance">
                  {modes.map((m) => (
                    <button
                      key={m}
                      type="button"
                      aria-pressed={mode === m}
                      onClick={() => {
                        setMode(m);
                        save('roomsync.studioAppearance', m);
                      }}
                    >
                      {m}
                    </button>
                  ))}
                </div>
              </div>
              <div className="settings-group">
                <span>Accent color</span>
                <div className="color-options" role="group" aria-label="Accent color">
                  {palette.map((color) => (
                    <button
                      key={color.name}
                      type="button"
                      aria-label={color.name}
                      aria-pressed={accent === color}
                      onClick={() => {
                        setAccent(color);
                        save('roomsync.studioAccent', color.name);
                      }}
                    >
                      <span style={{ backgroundColor: color.swatch }} />
                    </button>
                  ))}
                </div>
                <span className="accent-name">{accent.name}</span>
              </div>
            </div>
          </div>
        </section>
      ),
    },
  };
}
