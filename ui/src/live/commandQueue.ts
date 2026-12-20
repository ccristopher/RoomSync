export type CommandState<T> = { pending: boolean; desired: T | null; error: string | null };
export type CommandReceipt = { request_id: string; status: string };
type Flight<T> = {
  id: string;
  session: string;
  value: T;
  controller: AbortController;
  timer: ReturnType<typeof setTimeout>;
};

/**
 * Shared typed command scheduler: one in-flight intent plus the latest unsent value.
 * Authoritative engine snapshots alone own displayed state.
 */
export class CommandQueue<T> {
  private session: string | null = null;
  private authoritative: T | null = null;
  private queued: T | null = null;
  private flight: Flight<T> | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private error: string | null = null;

  constructor(
    private changed: (state: CommandState<T>) => void,
    private send: (value: T, session: string, id: string, signal: AbortSignal) => Promise<unknown>,
    private normalize: (value: T) => T | null,
    private delayMs = 40,
    private timeoutMs = 4000,
    private label = 'Command'
  ) {}

  observe(session: string | null, value: T | null, receipts: CommandReceipt[] = []) {
    if (session !== this.session || value === null) {
      this.reset(
        this.queued !== null || !!this.flight
          ? `${this.label} request interrupted. Showing engine observations.`
          : null
      );
      this.session = value === null ? null : session;
    }
    this.authoritative = value;
    const flight = this.flight;
    const receipt = flight && receipts.find((r) => r.request_id === flight.id);
    if (flight && receipt) {
      if (receipt.status !== 'acknowledged') {
        this.fail(flight, `${this.label} request rejected.`);
        return;
      }
      clearTimeout(flight.timer);
      this.flight = null;
      // Preserve a newer requested value; an older receipt only retires its own flight.
      if (this.queued === value) this.queued = null;
      this.error = null;
      this.notify();
      this.schedule();
    }
  }

  request(value: T) {
    if (!this.session) return;
    const normalized = this.normalize(value);
    if (normalized === null) return;
    this.queued = normalized;
    if (this.queued === (this.flight?.value ?? this.authoritative)) this.queued = null;
    this.error = null;
    this.notify();
    this.schedule();
  }

  dispose() {
    this.reset(null, false);
    this.session = null;
  }

  private notify() {
    this.changed({
      pending: !!this.flight || this.queued !== null,
      desired: this.queued ?? this.flight?.value ?? null,
      error: this.error,
    });
  }

  private reset(error: string | null, notify = true) {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    const flight = this.flight;
    this.flight = null;
    if (flight) {
      clearTimeout(flight.timer);
      flight.controller.abort();
    }
    this.queued = null;
    this.error = error;
    if (notify) this.notify();
  }

  private fail(flight: Flight<T>, error: string) {
    if (this.flight !== flight) return;
    this.reset(error);
  }

  private schedule() {
    if (this.timer || this.flight || this.queued === null || !this.session) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      if (!this.session || this.queued === null || this.flight) return;
      const controller = new AbortController();
      const flight: Flight<T> = {
        id: crypto.randomUUID(),
        session: this.session,
        value: this.queued,
        controller,
        timer: setTimeout(
          () =>
            this.fail(
              flight,
              `${this.label} acknowledgement timed out. Showing engine observations.`
            ),
          this.timeoutMs
        ),
      };
      this.queued = null;
      this.flight = flight;
      this.notify();
      void this.send(flight.value, flight.session, flight.id, controller.signal).catch((error) => {
        this.fail(flight, error instanceof Error ? error.message : `${this.label} request failed.`);
      });
    }, this.delayMs);
  }
}
