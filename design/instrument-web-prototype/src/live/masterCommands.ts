import { setMasterBrightness } from './api';
import { CommandQueue } from './commandQueue';
import type { CommandState } from './commandQueue';

export type MasterCommandState = CommandState<number>;

const normalizeMaster = (value: number): number | null =>
  Number.isFinite(value) ? Math.max(0, Math.min(100, Math.round(value))) : null;

/** One in-flight intent plus the latest unsent value. Snapshots alone own displayed brightness. */
export class MasterCommands extends CommandQueue<number> {
  constructor(
    changed: (state: MasterCommandState) => void,
    send = setMasterBrightness,
    delayMs = 40,
    timeoutMs = 4000,
    label = 'Master',
  ) {
    super(changed, send, normalizeMaster, delayMs, timeoutMs, label);
  }
}
