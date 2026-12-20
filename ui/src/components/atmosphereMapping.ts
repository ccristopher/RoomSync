import type { Output, RGB } from '../simulation/model';

// Spread a lone fixture across the mesh. Lift dim colors without lighting
// an intentional blackout, or borrowing stale colors from offline fixtures.
export function soloPalette(outputs: Output[], enabled: boolean): RGB[] | null {
  const connected = outputs.filter((o) => o.connected);
  if (!enabled || connected.length !== 1) return null;
  const { color: whole, segmentColors, level } = connected[0];
  // A partial write can leave the last whole-strip command at blackout.
  // Blend the actual segment commands in linear light when all are known.
  let color = whole;
  if (whole && segmentColors?.length && segmentColors.every((c) => c !== null)) {
    const mix = (i: number) =>
      Math.sqrt(segmentColors.reduce((sum, c) => sum + c[i] ** 2, 0) / segmentColors.length);
    color = [mix(0), mix(1), mix(2)];
  }
  if (!color || level === null || level <= 0) return null;
  const peak = Math.max(...color);
  if (!peak) return Array<RGB>(5).fill([0, 0, 0]);
  const exposure = 0.46 + 0.54 * Math.pow(level / 100, 0.55) * (peak / 255);
  const shade = (gain: number, tint: number): RGB => {
    const channel = (value: number) =>
      Math.round(255 * exposure * gain * (tint + ((1 - tint) * value) / peak));
    return [channel(color[0]), channel(color[1]), channel(color[2])];
  };
  return [
    shade(0.74, 0.09),
    shade(0.42, 0.16),
    shade(1, 0.22),
    shade(0.86, 0.04),
    shade(0.54, 0.12),
  ];
}

export function atmosphereMapping(outputs: Output[], enabled: boolean, motion: number) {
  const inactive = '#090c12';
  const field = { frame: 18000 + motion * 6500, distortion: 0.78, swirl: 0.24 + motion * 0.18 };
  const solo = soloPalette(outputs, enabled);
  if (solo)
    return {
      ...field,
      colors: solo.map((rgb) => '#' + rgb.map((c) => c.toString(16).padStart(2, '0')).join('')),
    };
  const usable = (o: Output) => enabled && o.connected && o.color !== null && o.level !== null;
  const spots = outputs.map((o) => {
    if (!usable(o)) return inactive;
    const intensity = Math.max(0, Math.min(1, o.level! / 100));
    return (
      '#' +
      o
        .color!.map((c, i) =>
          Math.round(
            Math.sqrt(
              Math.pow(intensity, 0.72) * (c / 255) ** 2 +
                (1 - intensity) * ([9, 12, 18][i] / 255) ** 2
            ) * 255
          )
            .toString(16)
            .padStart(2, '0')
        )
        .join('')
    );
  });
  // Low colored fill keeps the mesh's negative space from reading as a black cutout.
  // Display exposure only: fixture output and relative slot identities are unchanged.
  const weights = outputs.map((o) => (usable(o) ? Math.max(0, o.level!) : 0));
  const total = weights.reduce((a, b) => a + b, 0);
  const fill =
    '#' +
    [0, 1, 2]
      .map((j) => {
        const average = total
          ? outputs.reduce((sum, o, i) => sum + (o.color?.[j] ?? 0) * weights[i], 0) / total
          : 0;
        return Math.round([9, 12, 18][j] + average * 0.22 * Math.sqrt(total / 300))
          .toString(16)
          .padStart(2, '0');
      })
      .join('');
  const colors = [
    spots[0] ?? inactive,
    total ? fill : inactive,
    spots[1] ?? inactive,
    spots[2] ?? inactive,
    total ? fill : inactive,
  ];
  return { colors, ...field };
}
