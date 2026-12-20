// The Copilot API, as the console uses it. The token lives in sessionStorage: it is gone
// when the tab closes, and the API re-checks roles on every request anyway.

export type Staff = { id: number; email: string; name: string; roles: string[] };

export type QueueTicket = {
  id: number;
  ref: string;
  status: string;
  channel: string;
  tier: string;
  priority: string;
  queue: string | null;
  owner: string | null;
  subject: string | null;
  category: string | null;
  created_at: string;
  updated_at: string;
  sla_started_at: string;
  sla_due_at: string;
  sla_stage: number;
  sla_breached_at: string | null;
  escalation_reason: string | null;
  pending_approvals: number;
};

export type LiveQueue = { server_time: string; counts: Record<string, number>; tickets: QueueTicket[] };

export type ApprovalCard = {
  id: number;
  status: string;
  required_role: string;
  requested_by: string;
  decided_by: string | null;
  decided_at: string | null;
  comment: string | null;
  expires_at: string;
  created_at: string;
  can_decide: boolean;
  ticket_id: number;
  ticket_ref: string;
  subject: string | null;
  tier: string | null;
  priority: string | null;
  sla_due_at: string | null;
  action_type: string;
  params: Record<string, unknown>;
  rationale: string | null;
  evidence_ids: string[];
  policy_outcome: string | null;
  policy_reasons: string[] | null;
  draft: string | null;
  evidence: { id: string; title: string; content: string }[];
};

export type AuditEvent = {
  seq: number;
  created_at: string;
  actor_type: string;
  actor_id: string;
  event_type: string;
  payload: Record<string, unknown>;
  trace_id: string | null;
  hash: string;
};

export type TicketDetail = {
  id: number;
  ref: string;
  status: string;
  channel: string;
  subject: string | null;
  contact_email: string;
  contact_name: string | null;
  customer_id: string | null;
  tier: string;
  priority: string;
  language: string | null;
  queue: string | null;
  escalation_reason: string | null;
  sla_due_at: string;
  created_at: string;
  messages: { id: number; direction: string; channel: string; author: string; body: string;
              delivery_status: string | null; created_at: string }[];
  drafts: { id: number; reply: string; body: string; status: string; model: string; prompt_version: string;
            grounding: { passed?: boolean; reasons?: string[] }; citations: string[]; created_at: string }[];
  briefs: { id: number; queue: string; brief: Record<string, unknown>; model: string | null; created_at: string }[];
  approvals: { id: number; action_type: string; params: Record<string, unknown>; required_role: string;
               status: string; decided_by: string | null; decided_at: string | null; comment: string | null }[];
  runs: { id: number; run_no: number; graph_version: string; status: string; outcome: string | null;
          error: string | null; started_at: string; finished_at: string | null; trace_id: string | null;
          trace_url: string | null }[];
  issues: { id: number; run_id: number | null; position: number; category: string; product_area: string | null;
            urgency: string | null; summary: string | null; status: string; route: string | null;
            evidence: { chunk_id: string; rank: number; rerank_score: number | null; is_policy: boolean;
                        title: string | null }[] }[];
  proposals: { id: number; issue_id: number | null; action_type: string; params: Record<string, unknown>;
               rationale: string | null; policy_outcome: string | null; policy_reasons: string[] | null;
               required_role: string | null; action_status: string | null; action_error: string | null }[];
  cost: { model_calls: number; input_tokens: number; output_tokens: number; compute_seconds: number;
          gpu_cost_usd: number; api_cost_usd: number } | null;
};

export type AuditTrail = { ticket_ref: string; chain_intact: boolean; problems: unknown[]; events: AuditEvent[] };

export type Breakdown = {
  key: string;
  tickets: number;
  finished: number;
  auto_resolved: number;
  escalated: number;
  auto_resolution_rate: number | null;
  reopen_rate_7d: number | null;
  handling_p50_seconds: number | null;
  handling_p90_seconds: number | null;
  cost_per_resolved_gpu_usd: number | null;
  cost_per_resolved_api_equivalent_usd: number | null;
};

export type Metrics = {
  window: { start: string; end: string };
  tickets: number;
  finished: number;
  auto_resolved: number;
  escalated: number;
  auto_resolution_rate: number | null;
  reopen_rate_7d: number | null;
  auto_resolutions: number;
  reopen_window_open: number;
  handling_time: { path: string; n: number; p50_seconds: number | null; p90_seconds: number | null }[];
  time_to_escalation: { p50_seconds: number | null; p90_seconds: number | null };
  approval_wait: { role: string; decided: number; pending: number; avg_seconds: number | null;
                   p50_seconds: number | null; p90_seconds: number | null; oldest_pending_seconds: number | null }[];
  stage_time: { node: string; n: number; avg_ms: number | null; p50_ms: number | null; p90_ms: number | null }[];
  exceptions: { code: string; n: number; tickets: number }[];
  unauthorised_actions: { in_window: number; all_time: number };
  first_grounding_pass_rate: number | null;
  first_drafts: number;
  cost: { per_resolved_gpu_usd: number | null; per_resolved_api_equivalent_usd: number | null;
          tokens_per_resolved: number | null; gpu_seconds_per_resolved: number | null; total_gpu_usd: number | null };
  by_day: Breakdown[];
  by_category: Breakdown[];
  by_tier: Breakdown[];
};

const TOKEN = "copilot.token";
const STAFF = "copilot.staff";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export const session = {
  token: () => sessionStorage.getItem(TOKEN),
  staff: (): Staff | null => {
    const raw = sessionStorage.getItem(STAFF);
    return raw ? (JSON.parse(raw) as Staff) : null;
  },
  save(token: string, staff: Staff) {
    sessionStorage.setItem(TOKEN, token);
    sessionStorage.setItem(STAFF, JSON.stringify(staff));
  },
  clear() {
    sessionStorage.removeItem(TOKEN);
    sessionStorage.removeItem(STAFF);
  },
};

let onUnauthorised: () => void = () => {};
export function whenSignedOut(fn: () => void) {
  onUnauthorised = fn;
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const token = session.token();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body) headers.set("Content-Type", "application/json");
  const r = await fetch(path, { ...init, headers });
  if (r.status === 401) {
    session.clear();
    onUnauthorised();
  }
  if (!r.ok) {
    let message = r.statusText;
    try {
      const body = await r.json();
      message = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* not JSON */
    }
    throw new ApiError(r.status, message);
  }
  return (await r.json()) as T;
}

export async function signIn(email: string, password: string): Promise<Staff> {
  const body = await api<{ access_token: string; staff: Staff }>("/v1/auth/token", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
  session.save(body.access_token, body.staff);
  return body.staff;
}

export type ConsoleEvent = { kind: "ticket" | "approval" | "reload" | "ready"; id?: number; ticket_id?: number };

/**
 * Server-sent events from /v1/events, read with fetch() so the bearer token can be sent
 * (EventSource cannot send headers). Reconnects with backoff; after a reconnect the caller
 * gets a "reload", since events may have been missed meanwhile.
 */
export function subscribe(onEvent: (e: ConsoleEvent) => void, onStatus?: (live: boolean) => void): () => void {
  let stopped = false;
  let controller: AbortController | null = null;
  let delay = 1000;

  async function run() {
    while (!stopped) {
      controller = new AbortController();
      try {
        const r = await fetch("/v1/events", {
          headers: { Authorization: `Bearer ${session.token() ?? ""}` },
          signal: controller.signal,
        });
        if (r.status === 401) {
          session.clear();
          onUnauthorised();
          return;
        }
        if (!r.ok || !r.body) throw new Error(`HTTP ${r.status}`);
        onStatus?.(true);
        delay = 1000;
        const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += value;
          let cut: number;
          while ((cut = buffer.indexOf("\n\n")) >= 0) {
            const frame = buffer.slice(0, cut);
            buffer = buffer.slice(cut + 2);
            const data = frame.split("\n").find((l) => l.startsWith("data: "));
            const event = frame.split("\n").find((l) => l.startsWith("event: "))?.slice(7);
            if (!data || !event) continue;
            const parsed = JSON.parse(data.slice(6));
            onEvent(event === "ready" ? { kind: "reload" } : { ...parsed, kind: event });
          }
        }
      } catch {
        if (stopped) return;
      }
      onStatus?.(false);
      await new Promise((ok) => setTimeout(ok, delay));
      delay = Math.min(delay * 2, 30000);
    }
  }
  void run();
  return () => {
    stopped = true;
    controller?.abort();
  };
}
