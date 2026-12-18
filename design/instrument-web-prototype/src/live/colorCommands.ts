import { CommandQueue } from './commandQueue';
import type { CommandState } from './commandQueue';

export type ColorCommandState = CommandState<string>;

const normalizeColor = (value: string): string | null =>
  value === 'auto' || /^#[0-9a-f]{6}$/i.test(value) ? value.toLowerCase() : null;

/** One in-flight intent plus the latest unsent value. Snapshots own accepted Color Lock state. */
export class ColorCommands extends CommandQueue<string> {
  constructor(
    changed: (state: ColorCommandState) => void,
    send: (value: string, session: string, id: string, signal: AbortSignal) => Promise<unknown>,
    delayMs = 40,
    timeoutMs = 4000,
    label = 'Color Lock',
  ) {
    super(changed, send, normalizeColor, delayMs, timeoutMs, label);
  }
}
