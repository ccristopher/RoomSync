// Layout only: retain authored times and cue details in the presentation model.
export function scoreLabels(
  labels: { at: number; name: string; width: number }[],
  duration: number,
  width: number,
  current: number
) {
  const placed: { start: number; end: number }[] = [];
  const result = labels.map(() => ({ visible: false, offset: 0 }));
  const priority = (i: number) =>
    i === current
      ? 4
      : /chorus|drop|reprise|climax/i.test(labels[i].name)
        ? 3
        : i === 0 || i === labels.length - 1
          ? 2
          : 1;
  labels
    .map((_, i) => i)
    .sort((a, b) => priority(b) - priority(a) || a - b)
    .forEach((i) => {
      const label = labels[i];
      const x = (label.at / duration) * width;
      const start = Math.max(0, Math.min(x, width - label.width));
      const end = start + label.width;
      if (placed.some((p) => start < p.end + 12 && end + 12 > p.start)) return;
      result[i] = { visible: true, offset: start - x };
      placed.push({ start, end });
    });
  return result;
}

export function scoreSectionLabel(name: string) {
  const theme = name.match(/\[Theme ([^ ]+) Occ #(\d+)\]/);
  if (theme) return `Theme ${theme[1]} · ${theme[2]}`;
  return name
    .replace(/^\d+\.\s*/, '')
    .replace('Atmospheric Opening Wash', 'Opening')
    .replace('Dynamic Reprise of Musical Theme (Harmonic Continuity)', 'Reprise')
    .replace('Harmonic Texture Shift / Structural Boundary', 'Texture shift')
    .replace('The Drop / Chorus', 'Chorus')
    .replace('Tension Buildup', 'Buildup')
    .replace('Breakdown / Calmer', 'Breakdown');
}

export function scoreEventGroups<T extends { at: number; kind?: string | null }>(
  events: T[],
  duration: number,
  width: number,
  majorOnly = false
): T[][] {
  if (majorOnly && events.length) {
    const priority = (e: T) =>
      /^(scene_drop|climax_impact)$/.test(e.kind ?? '')
        ? 4
        : /^(concert_drop|impact)$/.test(e.kind ?? '')
          ? 3
          : e.kind?.startsWith('scene')
            ? 2
            : 0;
    // Structural scene changes and authored impacts carry the visible notation.
    // Secondary cues remain in the nearest marker's inspection, never averaged in time.
    const selected: T[] = [];
    events
      .filter((e, i) => i === 0 || priority(e) > 0)
      .sort((a, b) => priority(b) - priority(a) || a.at - b.at)
      .forEach((e) => {
        if (selected.every((other) => (Math.abs(e.at - other.at) / duration) * width >= 48))
          selected.push(e);
      });
    const groups = selected.sort((a, b) => a.at - b.at).map((e) => [e]);
    for (const e of events) {
      if (selected.includes(e)) continue;
      const nearest = groups.reduce((a, b) =>
        Math.abs(e.at - a[0].at) <= Math.abs(e.at - b[0].at) ? a : b
      );
      nearest.push(e);
    }
    return groups;
  }
  const groups: T[][] = [];
  for (const event of [...events].sort((a, b) => a.at - b.at)) {
    const group = groups[groups.length - 1];
    // Bound each group to its first cue; a dense run must not collapse the whole song.
    if (group && ((event.at - group[0].at) / duration) * width < 32) group.push(event);
    else groups.push([event]);
  }
  return groups;
}
