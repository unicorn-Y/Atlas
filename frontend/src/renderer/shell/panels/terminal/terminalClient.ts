/**
 * HTTP client for `/api/terminal-pty` (long-poll transport, no WebSocket).
 *
 * `createSession` raises {@link TerminalPtyUnavailable} when the router is not
 * mounted (404/405) so the view can fall back to the legacy `/ws/terminal`
 * socket that older backends expose. Every other failure keeps its HTTP status
 * and server detail, which the UI shows verbatim.
 */

export class TerminalPtyUnavailable extends Error {
  constructor(message = 'terminal-pty router is not mounted') {
    super(message);
    this.name = 'TerminalPtyUnavailable';
  }
}

export class TerminalHttpError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'TerminalHttpError';
    this.status = status;
  }
}

export interface TerminalPtySummary {
  id: string;
  cwd: string;
  shell: string;
  argv: string[];
  pid: number | null;
  state: 'starting' | 'running' | 'exiting' | 'exited' | 'terminating' | 'closed' | 'failed' | string;
  exit_code: number | null;
  mode: 'pty' | 'pipe' | string;
  pty_backend: string;
  is_pty: boolean;
  limitation: string | null;
  cols: number;
  rows: number;
  started_at: number;
  uptime_seconds: number;
  output_offset: number;
  earliest_offset: number;
  dropped_chars: number;
  job_attached: boolean;
}

export interface TerminalPtyOutput {
  id: string;
  data: string;
  after: number;
  next: number;
  total: number;
  earliest: number;
  reset: boolean;
  state: string;
  exit_code: number | null;
  is_pty: boolean;
}

export interface AttachableJob {
  id: string;
  kind: string;
  label: string;
  title: string;
  state: string;
  submitted_at: number;
  started_at: number | null;
  finished_at: number | null;
  exit_code: number | null;
  pid: number | null;
  error: string | null;
  cancel_requested: boolean;
  attachable: boolean;
  [key: string]: unknown;
}

export interface AttachableJobs {
  available: boolean;
  jobs: AttachableJob[];
  reason?: string;
}

export interface JobOutputPayload {
  id: string;
  state: string;
  stdout: string;
  stderr: string;
  stdout_bytes: number;
  stderr_bytes: number;
  stdout_dropped_bytes: number;
  stderr_dropped_bytes: number;
  exit_code: number | null;
  error: string | null;
  truncated?: { stdout: boolean; stderr: boolean };
}

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export class TerminalPtyClient {
  private readonly base: string;

  constructor(baseUrl: string, private readonly fetchImpl: FetchLike = (...args) => fetch(...args)) {
    this.base = baseUrl.replace(/\/+$/, '');
  }

  private async request<T>(path: string, init?: RequestInit, timeoutMs = 8_000): Promise<T> {
    const timeoutSignal = AbortSignal.timeout(timeoutMs);
    const signal = init?.signal ? AbortSignal.any([init.signal, timeoutSignal]) : timeoutSignal;
    const response = await this.fetchImpl(`${this.base}${path}`, { ...init, signal });
    if (!response.ok) {
      let detail = response.statusText || `HTTP ${response.status}`;
      try {
        const body = await response.json() as { detail?: unknown };
        if (typeof body.detail === 'string') detail = body.detail;
      } catch { /* non-JSON error body */ }
      throw new TerminalHttpError(response.status, detail);
    }
    return await response.json() as T;
  }

  async createSession(input: { cwd: string; shell?: string; cols: number; rows: number }): Promise<TerminalPtySummary> {
    try {
      return await this.request<TerminalPtySummary>('/api/terminal-pty/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ shell: 'powershell', ...input }),
      });
    } catch (error) {
      if (error instanceof TerminalHttpError && (error.status === 404 || error.status === 405)) {
        throw new TerminalPtyUnavailable();
      }
      throw error;
    }
  }

  async listSessions(): Promise<{ sessions: TerminalPtySummary[]; capability: Record<string, unknown> }> {
    return this.request('/api/terminal-pty/sessions');
  }

  async input(sessionId: string, data: string): Promise<{ written: number }> {
    return this.request(`/api/terminal-pty/sessions/${encodeURIComponent(sessionId)}/input`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ data }),
    });
  }

  async resize(sessionId: string, cols: number, rows: number): Promise<Record<string, unknown>> {
    return this.request(`/api/terminal-pty/sessions/${encodeURIComponent(sessionId)}/resize`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cols, rows }),
    });
  }

  async output(sessionId: string, after: number, waitMs = 0): Promise<TerminalPtyOutput> {
    const query = new URLSearchParams({ after: String(Math.max(0, after)), wait_ms: String(Math.max(0, waitMs)) });
    return this.request(`/api/terminal-pty/sessions/${encodeURIComponent(sessionId)}/output?${query}`, undefined, Math.max(0, waitMs) + 8_000);
  }

  async terminate(sessionId: string): Promise<{
    closed: boolean; orphaned: number[]; killed: boolean; mode?: string; exit_code?: number | null;
  }> {
    return this.request(`/api/terminal-pty/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' });
  }

  async jobs(signal?: AbortSignal): Promise<AttachableJobs> {
    try {
      return await this.request<AttachableJobs>('/api/terminal-pty/jobs', { signal });
    } catch (error) {
      if (error instanceof TerminalHttpError && (error.status === 404 || error.status === 405 || error.status === 503)) {
        return { available: false, jobs: [], reason: error.message };
      }
      throw error;
    }
  }

  async jobOutput(jobId: string): Promise<JobOutputPayload> {
    return this.request(`/api/terminal-pty/jobs/${encodeURIComponent(jobId)}/output`);
  }

  async cancelJob(jobId: string): Promise<{ cancelled: boolean; job: AttachableJob | null }> {
    return this.request(`/api/terminal-pty/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' });
  }
}
