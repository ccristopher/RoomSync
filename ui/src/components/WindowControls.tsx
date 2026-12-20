import { useEffect, useState } from 'react';

type Command = 'dark' | 'light' | 'state' | 'minimize' | 'maximize';
type WindowAPI = { window_control?: (command: Command) => Promise<boolean | null> };
const bridge = () =>
  (window as Window & { pywebview?: { api?: WindowAPI } }).pywebview?.api?.window_control;

export function WindowControls({ dark }: { dark: boolean }) {
  const [maximized, setMaximized] = useState<boolean | null>(null);
  useEffect(() => {
    let disposed = false;
    let timer = 0;
    const sync = async (command: 'dark' | 'light' | 'state') => {
      const state = await bridge()?.(command);
      if (!disposed && typeof state === 'boolean') setMaximized(state);
    };
    const attach = () => void sync(dark ? 'dark' : 'light');
    const resize = () => {
      clearTimeout(timer);
      timer = window.setTimeout(() => void sync('state'), 80);
    };
    window.addEventListener('pywebviewready', attach);
    window.addEventListener('resize', resize);
    attach();
    return () => {
      disposed = true;
      clearTimeout(timer);
      window.removeEventListener('pywebviewready', attach);
      window.removeEventListener('resize', resize);
    };
  }, [dark]);

  if (maximized === null) return null;
  return (
    <div className="window-controls" role="group" aria-label="Window controls">
      <button aria-label="Minimize" onClick={() => bridge()?.('minimize')}>
        <svg viewBox="0 0 12 12" aria-hidden="true">
          <path d="M1 6.5h10" />
        </svg>
      </button>
      <button
        aria-label={maximized ? 'Restore' : 'Maximize'}
        onClick={() => bridge()?.('maximize')}
      >
        <svg viewBox="0 0 12 12" aria-hidden="true">
          <path d={maximized ? 'M1.5 3.5h7v7h-7z M3.5 3.5v-2h7v7h-2' : 'M1.5 1.5h9v9h-9z'} />
        </svg>
      </button>
      <button aria-label="Close" onClick={() => window.close()}>
        <svg viewBox="0 0 12 12" aria-hidden="true">
          <path d="m1 1 10 10M11 1 1 11" />
        </svg>
      </button>
    </div>
  );
}
