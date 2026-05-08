type JsonRecord = Record<string, unknown>;

export interface Env {
  DB: D1Database;
  CONFIG_KV: KVNamespace;
  NOTIFICATION_QUEUE: Queue;
  ATI_APP_URL: string;
  ATI_LOCAL_BRIDGE_URL: string;
  ATI_EULA_VERSION: string;
  ATI_STRIPE_MODE: string;
  ATI_WAITLIST_EMAIL_FROM: string;
  ATI_OFFLINE_GRACE_HOURS: string;
  STRIPE_SECRET_KEY?: string;
  STRIPE_WEBHOOK_SECRET?: string;
  TELEGRAM_BOT_TOKEN?: string;
  TELEGRAM_CHAT_ID?: string;
}

const json = (data: JsonRecord, init: ResponseInit = {}): Response =>
  new Response(JSON.stringify(data, null, 2), {
    ...init,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      ...(init.headers ?? {}),
    },
  });

const nowIso = (): string => new Date().toISOString();

const uuid = (): string => crypto.randomUUID();

const sha256Hex = async (value: string): Promise<string> => {
  const input = new TextEncoder().encode(value);
  const digest = await crypto.subtle.digest("SHA-256", input);
  return [...new Uint8Array(digest)].map((item) => item.toString(16).padStart(2, "0")).join("");
};

const readBody = async (request: Request): Promise<JsonRecord> => {
  const text = await request.text();
  if (!text) {
    return {};
  }
  return JSON.parse(text) as JsonRecord;
};

const badRequest = (detail: string): Response => json({ detail }, { status: 400 });

const notFound = (): Response => json({ detail: "not_found" }, { status: 404 });

const fetchPlans = async (env: Env): Promise<JsonRecord[]> => {
  const result = await env.DB.prepare(
    "SELECT code, name, monthly_price_id, yearly_price_id, default_trial_days, annual_discount_percent, allowed_services_json FROM plans ORDER BY code"
  ).all<Record<string, unknown>>();
  return (result.results ?? []).map((row) => ({
    ...row,
    allowed_services: JSON.parse(String(row.allowed_services_json ?? "[]")),
  }));
};

const fetchStripeSettings = async (env: Env): Promise<JsonRecord> => {
  const row = await env.DB.prepare(
    "SELECT mode, test_publishable_key, live_publishable_key, test_secret_configured, live_secret_configured, webhook_configured, updated_at FROM stripe_settings WHERE id = 'default'"
  ).first<Record<string, unknown>>();
  return {
    mode: row?.mode ?? env.ATI_STRIPE_MODE,
    test_publishable_key: row?.test_publishable_key ?? "",
    live_publishable_key: row?.live_publishable_key ?? "",
    test_secret_configured: Boolean(row?.test_secret_configured),
    live_secret_configured: Boolean(row?.live_secret_configured),
    webhook_configured: Boolean(row?.webhook_configured),
    updated_at: row?.updated_at ?? nowIso(),
  };
};

const handleHealth = async (env: Env): Promise<Response> => {
  const planCount = await env.DB.prepare("SELECT COUNT(*) AS count FROM plans").first<{ count: number }>();
  return json({
    ok: true,
    service: "ati-cloud-backend",
    timestamp: nowIso(),
    stripe_mode: env.ATI_STRIPE_MODE,
    plan_count: Number(planCount?.count ?? 0),
  });
};

const handlePublicPlans = async (env: Env): Promise<Response> => {
  return json({
    plans: await fetchPlans(env),
    trial_defaults: {
      auto_starts_monthly_subscription_after_trial: true,
    },
  });
};

const handleCurrentEula = async (env: Env): Promise<Response> => {
  return json({
    version: env.ATI_EULA_VERSION,
    url: "/docs/eula",
    summary: [
      "ATI 仅允许运行在 IB Paper 账号下。",
      "严禁连接或使用 IB Live 账号。",
      "系统中的策略、信号与交易流程仅用于教育和研究，不构成投资建议。",
    ],
  });
};

const handleWaitingList = async (request: Request, env: Env): Promise<Response> => {
  const body = await readBody(request);
  const email = String(body.email ?? "").trim().toLowerCase();
  if (!email || !email.includes("@")) {
    return badRequest("valid_email_required");
  }
  const requestedPlanCode = String(body.requested_plan_code ?? "pro").trim().toLowerCase() || "pro";
  const note = String(body.note ?? "").trim();
  const id = `wait_${uuid()}`;
  await env.DB.prepare(
    `INSERT INTO waiting_list_entries (id, email, requested_plan_code, note, status, created_at, notified_at)
     VALUES (?1, ?2, ?3, ?4, 'pending', ?5, NULL)
     ON CONFLICT(email) DO UPDATE SET requested_plan_code=excluded.requested_plan_code, note=excluded.note`
  ).bind(id, email, requestedPlanCode, note, nowIso()).run();
  const queuePayload = {
    type: "waiting_list_joined",
    channel: "cloudflare_email",
    recipient: email,
    requested_plan_code: requestedPlanCode,
    note,
  };
  await env.NOTIFICATION_QUEUE.send(queuePayload);
  await env.DB.prepare(
    `INSERT INTO notification_events (id, event_type, channel, recipient, status, payload_json, created_at)
     VALUES (?1, 'waiting_list_joined', 'cloudflare_email', ?2, 'queued', ?3, ?4)`
  ).bind(`notif_${uuid()}`, email, JSON.stringify(queuePayload), nowIso()).run();
  return json({
    ok: true,
    waiting_list_id: id,
    notification_channel: "cloudflare_email",
    status: "queued",
  });
};

const handleCheckout = async (request: Request, env: Env): Promise<Response> => {
  const body = await readBody(request);
  const selectedPlanCode = String(body.plan_code ?? "pro").trim().toLowerCase() || "pro";
  const billingInterval =
    String(body.billing_interval ?? "monthly").trim().toLowerCase() === "yearly" ? "yearly" : "monthly";
  const useTrial = Boolean(body.use_trial ?? true);
  const priceColumn = billingInterval === "yearly" ? "yearly_price_id" : "monthly_price_id";
  const plan = await env.DB.prepare(
    `SELECT code, name, ${priceColumn} AS price_id, default_trial_days FROM plans WHERE code = ?1`
  ).bind(selectedPlanCode).first<Record<string, unknown>>();
  if (!plan) {
    return badRequest("unknown_plan_code");
  }
  return json({
    checkout_mode: "subscription",
    provider: "stripe",
    selected_plan_code: plan.code,
    selected_billing_interval: billingInterval,
    use_trial: useTrial,
    trial_days: Number(plan.default_trial_days ?? 7),
    stripe_mode: env.ATI_STRIPE_MODE,
    stripe_price_id: plan.price_id,
    next_step: "create_checkout_session_in_worker_using_stripe_sdk_or_fetch_api",
  });
};

const handlePortal = async (env: Env): Promise<Response> => {
  return json({
    provider: "stripe",
    next_step: "create_customer_portal_session",
    stripe_mode: env.ATI_STRIPE_MODE,
  });
};

const handleIssueLease = async (request: Request, env: Env): Promise<Response> => {
  const body = await readBody(request);
  const machineFingerprintHash = String(body.machine_fingerprint_hash ?? "").trim();
  const installId = String(body.install_id ?? "").trim();
  if (!machineFingerprintHash || !installId) {
    return badRequest("machine_fingerprint_hash_and_install_id_required");
  }
  const issuedAt = nowIso();
  const expiresAt = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString();
  const offlineHardDeadlineAt = new Date(
    Date.now() + (24 + Number(env.ATI_OFFLINE_GRACE_HOURS || "24")) * 60 * 60 * 1000
  ).toISOString();
  return json({
    iss: "ati-cloud",
    aud: "ati-local-runtime",
    jti: `lease_${uuid()}`,
    issued_at: issuedAt,
    expires_at: expiresAt,
    offline_hard_deadline_at: offlineHardDeadlineAt,
    machine_fingerprint_hash: machineFingerprintHash,
    install_id: installId,
    note: "production flow should sign and persist this lease before returning",
  });
};

const handleAdminOverview = async (env: Env): Promise<Response> => {
  const [plans, stripeSettings] = await Promise.all([fetchPlans(env), fetchStripeSettings(env)]);
  const waiting = await env.DB.prepare(
    "SELECT id, email, requested_plan_code, note, status, created_at, notified_at FROM waiting_list_entries ORDER BY created_at DESC LIMIT 50"
  ).all<Record<string, unknown>>();
  const notifications = await env.DB.prepare(
    "SELECT id, event_type, channel, recipient, status, created_at FROM notification_events ORDER BY created_at DESC LIMIT 50"
  ).all<Record<string, unknown>>();
  const eulaRows = await env.DB.prepare(
    "SELECT id, email, eula_version, agreed_at FROM eula_records ORDER BY agreed_at DESC LIMIT 50"
  ).all<Record<string, unknown>>();
  const subscriptions = await env.DB.prepare(
    "SELECT id, user_id, plan_code, billing_interval, status, current_period_end, trial_ends_at FROM subscriptions ORDER BY created_at DESC LIMIT 50"
  ).all<Record<string, unknown>>();
  return json({
    plans,
    stripe_settings: stripeSettings,
    waiting_list: waiting.results ?? [],
    notification_events: notifications.results ?? [],
    eula_records: eulaRows.results ?? [],
    subscriptions: subscriptions.results ?? [],
  });
};

const handleAdminStripeSettingsUpdate = async (request: Request, env: Env): Promise<Response> => {
  const body = await readBody(request);
  const mode = String(body.mode ?? "test").trim().toLowerCase() === "live" ? "live" : "test";
  const testPublishableKey = String(body.test_publishable_key ?? "");
  const livePublishableKey = String(body.live_publishable_key ?? "");
  const testSecretConfigured = Number(Boolean(body.test_secret_configured));
  const liveSecretConfigured = Number(Boolean(body.live_secret_configured));
  const webhookConfigured = Number(Boolean(body.webhook_configured));
  await env.DB.prepare(
    `UPDATE stripe_settings
     SET mode = ?1,
         test_publishable_key = ?2,
         live_publishable_key = ?3,
         test_secret_configured = ?4,
         live_secret_configured = ?5,
         webhook_configured = ?6,
         updated_at = ?7
     WHERE id = 'default'`
  ).bind(
    mode,
    testPublishableKey,
    livePublishableKey,
    testSecretConfigured,
    liveSecretConfigured,
    webhookConfigured,
    nowIso(),
  ).run();
  return json(await fetchStripeSettings(env));
};

const handleAdminNotifyWaiting = async (entryId: string, env: Env): Promise<Response> => {
  const row = await env.DB.prepare(
    "SELECT id, email, requested_plan_code FROM waiting_list_entries WHERE id = ?1"
  ).bind(entryId).first<Record<string, unknown>>();
  if (!row) {
    return notFound();
  }
  await env.DB.prepare(
    "UPDATE waiting_list_entries SET status = 'notified', notified_at = ?2 WHERE id = ?1"
  ).bind(entryId, nowIso()).run();
  const payload = {
    type: "waiting_list_notified",
    channel: "cloudflare_email",
    recipient: row.email,
    requested_plan_code: row.requested_plan_code,
  };
  await env.NOTIFICATION_QUEUE.send(payload);
  await env.DB.prepare(
    `INSERT INTO notification_events (id, event_type, channel, recipient, status, payload_json, created_at)
     VALUES (?1, 'waiting_list_notified', 'cloudflare_email', ?2, 'queued', ?3, ?4)`
  ).bind(`notif_${uuid()}`, String(row.email ?? ""), JSON.stringify(payload), nowIso()).run();
  return json({
    ok: true,
    id: row.id,
    status: "notified",
  });
};

export class EnvironmentBinder {
  readonly state: DurableObjectState;

  constructor(state: DurableObjectState) {
    this.state = state;
  }

  async fetch(request: Request): Promise<Response> {
    if (request.method !== "POST") {
      return json({ detail: "method_not_allowed" }, { status: 405 });
    }
    const body = await readBody(request);
    const machineFingerprintHash = String(body.machine_fingerprint_hash ?? "");
    const lockKey = await sha256Hex(machineFingerprintHash);
    await this.state.storage.put("last_lock_key", lockKey);
    await this.state.storage.put("last_request", body);
    return json({
      ok: true,
      lock_key: lockKey,
      note: "use this Durable Object to serialize environment binding and lease issuance",
    });
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const pathname = url.pathname.replace(/\/+$/, "") || "/";

    if (request.method === "GET" && pathname === "/healthz") {
      return handleHealth(env);
    }
    if (request.method === "GET" && pathname === "/api/public/plans") {
      return handlePublicPlans(env);
    }
    if (request.method === "GET" && pathname === "/api/license/eula/current") {
      return handleCurrentEula(env);
    }
    if (request.method === "POST" && pathname === "/api/license/waiting-list") {
      return handleWaitingList(request, env);
    }
    if (request.method === "POST" && pathname === "/api/app/subscription/checkout") {
      return handleCheckout(request, env);
    }
    if (request.method === "POST" && pathname === "/api/app/subscription/portal") {
      return handlePortal(env);
    }
    if (request.method === "POST" && pathname === "/api/license/runtime/lease") {
      return handleIssueLease(request, env);
    }
    if (request.method === "GET" && pathname === "/api/admin/overview") {
      return handleAdminOverview(env);
    }
    if (request.method === "GET" && pathname === "/api/admin/stripe/settings") {
      return json(await fetchStripeSettings(env));
    }
    if (request.method === "PUT" && pathname === "/api/admin/stripe/settings") {
      return handleAdminStripeSettingsUpdate(request, env);
    }
    if (request.method === "POST" && pathname.startsWith("/api/admin/waiting-list/") && pathname.endsWith("/notify")) {
      const entryId = pathname.split("/")[4] ?? "";
      return handleAdminNotifyWaiting(entryId, env);
    }
    return notFound();
  },

  async queue(batch: MessageBatch<unknown>, env: Env): Promise<void> {
    for (const message of batch.messages) {
      const payload = message.body as JsonRecord;
      await env.DB.prepare(
        `INSERT INTO notification_events (id, event_type, channel, recipient, status, payload_json, created_at)
         VALUES (?1, ?2, ?3, ?4, 'delivered', ?5, ?6)`
      ).bind(
        `notif_${uuid()}`,
        String(payload.type ?? "unknown"),
        String(payload.channel ?? "cloudflare_email"),
        String(payload.recipient ?? ""),
        JSON.stringify(payload),
        nowIso(),
      ).run();
      message.ack();
    }
  },
};

