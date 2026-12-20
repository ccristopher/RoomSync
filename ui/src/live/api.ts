export const STATE_ENDPOINT = '/api/v1/state';
export const SUPPORTED_SCHEMA_VERSION = 1;

export type ApiIdentity = {
  track_id?: string | null;
  title?: string | null;
  artist?: string | null;
  album?: string | null;
  duration_ms?: number | null;
} & Record<string, unknown>;
export type ApiFixture = {
  id?: string;
  name?: string | null;
  connected?: boolean | null;
  color?: number[] | null;
  segment_colors?: (number[] | null)[] | null;
  brightness?: number | null;
  trim?: number | null;
  color_scope?: string;
  physically_measured?: boolean;
  last_command?: Record<string, unknown> | null;
} & Record<string, unknown>;
export type ApiPower = {
  policy?: 'on' | 'off';
  revision?: number;
  dispatch?: string;
  physically_verified?: boolean | null;
  fixtures?: {
    id: string;
    name?: string;
    status: string;
    error?: string | null;
    native_dispatch_returned?: boolean;
    physically_verified?: boolean | null;
  }[];
};
export type ApiSnapshot = {
  control?: {
    chill?: boolean;
    power?: ApiPower;
    selected_mode?: 'album-art' | 'concert';
    master_brightness?: number;
    commands?: { request_id: string; status: string; reason?: string | null }[];
  };
  schema_version?: number;
  session?: {
    id?: string;
    pid?: number;
    revision?: number;
    observed_monotonic_s?: number;
    observed_unix_s?: number;
    epoch?: number;
    shutdown?: boolean;
  };
  playback?: {
    identity?: ApiIdentity | null;
    title?: string | null;
    artist?: string | null;
    artwork_url?: string | null;
    animated_artwork_url?: string | null;
    state?: string | null;
    duration_s?: number | null;
    position_s?: number | null;
    position_anchor_monotonic_s?: number | null;
    metadata_observed_monotonic_s?: number | null;
    clock_source?: string | null;
  };
  show?: {
    selected?: string | null;
    identity?: ApiIdentity | null;
    revision?: number | string | null;
    active?: boolean;
    bpm?: number | null;
    sections?: unknown[];
    events?: unknown[];
    truncated?: boolean;
    score_preview?: {
      duration_s?: number;
      semantics?: string;
      samples?: { color: string; level: number; activity?: number }[];
    } | null;
  };
  lighting?: {
    mode?: string | null;
    fixtures?: ApiFixture[];
    failures?: number | null;
    last_output_error?: string | null;
  };
  generation?: {
    enabled_at_startup?: boolean;
    enabled?: boolean;
    controllable?: boolean;
    status?: unknown;
  } | null;
  synchronization?: {
    content_active?: boolean;
    reason?: string | null;
    lock?: unknown;
    physical_alignment?: string | null;
  };
  error?: string | null;
};

export type UserMode = 'album-art' | 'concert';
async function sendIntent(
  path: string,
  intent: string,
  payload: Record<string, unknown>,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch
) {
  const label =
    intent === 'open-simulator'
      ? 'Simulator'
      : intent === 'set-fixture-connection'
        ? 'Connection'
        : intent === 'set-autopilot'
          ? 'Autopilot'
          : intent === 'set-chill'
            ? 'Chill'
            : intent === 'set-fixture-color'
              ? 'Color Lock'
              : intent === 'set-fixture-trim'
                ? 'Trim'
                : intent === 'set-power'
                  ? 'Power'
                  : intent === 'set-master'
                    ? 'Master'
                    : 'Mode';
  const headers = { 'Content-Type': 'application/json', 'X-RoomSync-Intent': intent };
  const bootstrap = await fetcher('/api/v1/control-session', {
    method: 'POST',
    headers,
    body: '{}',
    signal,
    cache: 'no-store',
  });
  if (!bootstrap.ok) throw new Error(`${label} control is unavailable.`);
  const capability = (await bootstrap.json()) as { session_id: string; token: string };
  if (capability.session_id !== sessionId)
    throw new Error('Autopilot restarted. Wait for its current state.');
  const response = await fetcher(path, {
    method: 'POST',
    headers: { ...headers, Authorization: `Bearer ${capability.token}` },
    body: JSON.stringify({ session_id: sessionId, request_id: requestId, intent, ...payload }),
    signal,
    cache: 'no-store',
  });
  const result = (await response.json()) as {
    request_id?: string;
    status?: string;
    reason?: string;
  };
  if (
    !response.ok ||
    result.request_id !== requestId ||
    (result.status !== 'acknowledged' && !(response.status === 202 && result.status === 'pending'))
  )
    throw new Error(`${label} request was not acknowledged: ${result.reason ?? 'unavailable'}.`);
  return result;
}
export function selectMode(
  mode: UserMode,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  return sendIntent('/api/v1/mode', 'select-mode', { mode }, sessionId, requestId, signal, fetcher);
}
export function setChill(
  chill: boolean,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  if (typeof chill !== 'boolean') return Promise.reject(new Error('Chill must be on or off.'));
  return sendIntent('/api/v1/chill', 'set-chill', { chill }, sessionId, requestId, signal, fetcher);
}
export function setMasterBrightness(
  value: number,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  if (!Number.isInteger(value) || value < 0 || value > 100)
    return Promise.reject(new Error('Master must be an integer from 0 to 100.'));
  return sendIntent(
    '/api/v1/master',
    'set-master',
    { master_brightness: value },
    sessionId,
    requestId,
    signal,
    fetcher
  );
}
export function setLightingPower(
  value: 'on' | 'off',
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  if (value !== 'on' && value !== 'off')
    return Promise.reject(new Error('Power must be on or off.'));
  return sendIntent(
    '/api/v1/power',
    'set-power',
    { power: value },
    sessionId,
    requestId,
    signal,
    fetcher
  );
}

export class StateApiError extends Error {
  constructor(
    message: string,
    readonly kind: 'unavailable' | 'http' | 'schema' | 'stale' | 'invalid'
  ) {
    super(message);
  }
}

export async function fetchState(
  fetcher: typeof fetch = fetch,
  signal?: AbortSignal
): Promise<ApiSnapshot> {
  let response: Response;
  try {
    response = await fetcher(STATE_ENDPOINT, {
      method: 'GET',
      cache: 'no-store',
      signal,
      headers: { Accept: 'application/json' },
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new StateApiError('Autopilot is unavailable at 127.0.0.1:8765.', 'unavailable');
  }
  if (!response.ok)
    throw new StateApiError(
      response.status === 503
        ? 'Autopilot could not collect a fresh state snapshot.'
        : `State API returned HTTP ${response.status}.`,
      'http'
    );
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new StateApiError('State API returned invalid JSON.', 'invalid');
  }
  if (!body || typeof body !== 'object' || !('schema_version' in body))
    throw new StateApiError(
      'State API response does not match the supported snapshot schema.',
      'schema'
    );
  if ((body as ApiSnapshot).session?.shutdown)
    throw new StateApiError('Local Autopilot has stopped.', 'unavailable');
  return body as ApiSnapshot;
}

export function setFixtureTrim(
  fixture: string,
  value: number,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  if (!Number.isInteger(value) || value < 0 || value > 100)
    return Promise.reject(new Error('Trim must be an integer from 0 to 100.'));
  return sendIntent(
    '/api/v1/fixture-trim',
    'set-fixture-trim',
    { fixture, trim: value },
    sessionId,
    requestId,
    signal,
    fetcher
  );
}

export function setFixtureColor(
  fixture: string,
  value: string,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  if (value !== 'auto' && !/^#[0-9a-f]{6}$/i.test(value))
    return Promise.reject(new Error('Invalid color lock.'));
  const color_lock =
    value === 'auto' ? null : [1, 3, 5].map((i) => parseInt(value.slice(i, i + 2), 16));
  return sendIntent(
    '/api/v1/fixture-color',
    'set-fixture-color',
    { fixture, color_lock, ...(value === 'auto' ? { reset_trim: true } : {}) },
    sessionId,
    requestId,
    signal,
    fetcher
  );
}

export function setAutopilot(
  autopilot: boolean,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  if (typeof autopilot !== 'boolean')
    return Promise.reject(new Error('Autopilot must be on or off.'));
  return sendIntent(
    '/api/v1/autopilot',
    'set-autopilot',
    { autopilot },
    sessionId,
    requestId,
    signal,
    fetcher
  );
}

export function setFixtureConnection(
  fixture: string,
  connected: boolean,
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  return sendIntent(
    '/api/v1/fixture-connection',
    'set-fixture-connection',
    { fixture, connected },
    sessionId,
    requestId,
    signal,
    fetcher
  );
}

export function openDevSimulator(
  sessionId: string,
  requestId: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch
) {
  return sendIntent(
    '/api/v1/dev/simulator',
    'open-simulator',
    {},
    sessionId,
    requestId,
    signal,
    fetcher
  );
}
