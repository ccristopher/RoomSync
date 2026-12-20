import { useEffect, useRef } from 'react';
import type { Output } from '../simulation/model';
import { soloPalette } from './atmosphereMapping';
type Field = { r: number; g: number; b: number; level: number };
type Target = { fields: Field[]; motion: number };
const linear = (v: number) => Math.pow(v / 255, 2.2);
export function StaticAtmosphere({
  outputs,
  motion,
  enabled,
}: {
  outputs: Output[];
  motion: number;
  name: string;
  status: string;
  enabled: boolean;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const target = useRef<Target>({ fields: [], motion: 0 });
  const wake = useRef<() => void>(() => {});
  useEffect(() => {
    const solo = soloPalette(outputs, enabled);
    // Keep all three centers stable as fixtures disconnect and return.
    const fields = [0, 1, 2].map((i) => {
      const output = outputs[i];
      const color = solo?.[[0, 2, 3][i]] ?? output?.color;
      const level = solo ? 1 : enabled && output?.connected ? (output.level ?? 0) / 100 : 0;
      const [r, g, b] = color ?? [0, 0, 0];
      return { r: linear(r), g: linear(g), b: linear(b), level };
    });
    target.current = { fields, motion };
    wake.current();
  }, [outputs, motion, enabled]);
  useEffect(() => {
    const context = canvas.current?.getContext('2d', { alpha: false });
    if (!context) return;
    // Low-resolution light field, smoothly upscaled by the browser. No WebGL dependency.
    const width = 300,
      height = 140;
    const frame = context.createImageData(width, height);
    const current: Target = {
      fields: target.current.fields.map((v) => ({ ...v })),
      motion: target.current.motion,
    };
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    let request = 0,
      previous = 0,
      disposed = false;
    const tone = new Uint8Array(4096);
    for (let i = 0; i < tone.length; i++)
      tone[i] = Math.round(255 * Math.pow(1 - Math.exp(-i / 900), 1 / 2.2));
    const draw = (now: number) => {
      request = 0;
      if (disposed) return;
      const dt = previous ? Math.min(80, now - previous) : 32;
      previous = now;
      const speed = reduced.matches
        ? 1
        : 1 - Math.exp(-dt / (target.current.motion > 0.8 ? 40 : 120));
      let difference = Math.abs(current.motion - target.current.motion);
      current.motion += (target.current.motion - current.motion) * speed;
      current.fields.forEach((field, i) => {
        const dest = target.current.fields[i];
        for (const key of ['r', 'g', 'b', 'level'] as const) {
          difference = Math.max(difference, Math.abs(dest[key] - field[key]));
          field[key] += (dest[key] - field[key]) * speed;
        }
      });
      const travel = reduced.matches ? 0.1 : current.motion;
      // The fields move only when commanded scene intensity/spread changes; holds settle.
      const centers = [
        [0.19 + travel * 0.08, 0.79 - travel * 0.19],
        [0.56, 0.37 + travel * 0.06],
        [0.88 - travel * 0.12, 0.6 - travel * 0.07],
      ];
      for (let y = 0; y < height; y++) {
        for (let x = 0; x < width; x++) {
          const nx = x / width,
            ny = y / height;
          let r = 0.0028,
            g = 0.0031,
            b = 0.006;
          const edge = Math.pow(Math.max(0, Math.sin(ny * Math.PI)), 0.7);
          current.fields.forEach((f, i) => {
            const dx = (nx - centers[i][0]) * (2.1 - travel * 0.35);
            const bend = 0.19 * Math.sin(nx * 5.2 + i * 1.8) + 0.08 * Math.cos(nx * 9 - i);
            const dy = (ny - centers[i][1] + bend) * (i === 1 ? 2.8 : 1.9);
            const spread = Math.exp(-(dx * dx + dy * dy) * (5.5 - travel * 1.7));
            const veil = 0.64 + 0.36 * Math.sin(nx * 3.5 + ny * 2 + i);
            const intensity = spread * f.level * 2.4 * edge * veil;
            r += f.r * intensity;
            g += f.g * intensity;
            b += f.b * intensity;
          });
          const at = (y * width + x) * 4;
          frame.data[at] = tone[Math.min(4095, Math.round(r * 900))];
          frame.data[at + 1] = tone[Math.min(4095, Math.round(g * 900))];
          frame.data[at + 2] = tone[Math.min(4095, Math.round(b * 900))];
          frame.data[at + 3] = 255;
        }
      }
      context.putImageData(frame, 0, 0);
      if (difference > 0.001) request = requestAnimationFrame(draw);
      else previous = 0;
    };
    const start = () => {
      if (!request) request = requestAnimationFrame(draw);
    };
    wake.current = start;
    reduced.addEventListener('change', start);
    start();
    return () => {
      disposed = true;
      cancelAnimationFrame(request);
      reduced.removeEventListener('change', start);
      wake.current = () => {};
    };
  }, []);
  return <canvas width="300" height="140" ref={canvas} aria-hidden="true" />;
}
