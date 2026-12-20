export function Mark() {
  return (
    <svg className="brand-mark" viewBox="0 0 40 40" fill="none" aria-hidden="true">
      <path d="M7 6v28M16 6h19M16 13h10" />
      <circle cx="25" cy="27" r="9" />
      <circle className="mark-dot" cx="32" cy="21" r="3.3" />
    </svg>
  );
}
export function FixtureIcon({ kind }: { kind: string }) {
  return (
    <svg viewBox="0 0 32 46" className="fixture-icon" fill="none" aria-hidden="true">
      {kind === 'bar' ? (
        <>
          <rect x="13" y="4" width="6" height="32" rx="3" />
          <path d="M16 36v6M8 42h16M15 11h2m-2 6h2m-2 6h2m-2 6h2" />
        </>
      ) : kind === 'strip' ? (
        <>
          <path d="M6 9h16a4 4 0 0 1 4 4v20a4 4 0 0 1-4 4H6" />
          <path d="M7 13h14v20H7" strokeDasharray="1 4" />
        </>
      ) : (
        <>
          <circle cx="16" cy="18" r="10" />
          <circle cx="16" cy="18" r="5" />
          <path d="M16 28v14M8 42h16" />
        </>
      )}
    </svg>
  );
}
export function ThemeIcon({ dark }: { dark: boolean }) {
  return (
    <svg
      width="19"
      height="19"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      aria-hidden="true"
    >
      {dark ? (
        <>
          <circle cx="12" cy="12" r="4" />
          <path d="M12 1v3m0 16v3M1 12h3m16 0h3M4 4l2 2m12 12 2 2M4 20l2-2M18 6l2-2" />
        </>
      ) : (
        <path d="M20.8 14A9 9 0 0 1 10 3.2 9 9 0 1 0 20.8 14Z" />
      )}
    </svg>
  );
}
