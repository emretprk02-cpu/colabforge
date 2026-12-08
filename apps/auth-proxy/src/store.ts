import { decryptEnvelope, encryptEnvelope, generateRandomToken } from "./crypto.js";

export const PROXY_STATE_TTL_SECONDS = 600;
export const EXCHANGE_CODE_TTL_SECONDS = 60;

const PROXY_STATE_PREFIX = "proxy_state:";
const EXCHANGE_CODE_PREFIX = "exchange_code:";
const AAD_PROXY_STATE = "proxy_state";
const AAD_EXCHANGE_CODE = "exchange_code";

export interface KVPutOptions {
  expirationTtl?: number;
}

export interface AuthKVStore {
  get(key: string): Promise<string | null>;
  put(key: string, value: string, options?: KVPutOptions): Promise<void>;
  delete(key: string): Promise<void>;
  getAndDelete?(key: string): Promise<string | null>;
}

export interface ProxyStateRecord {
  redirect_uri: string;
  code_challenge: string;
  client_state?: string;
  created_at: number;
  expires_at: number;
  jti?: string;
}

export interface ExchangeCodeRecord {
  access_token: string;
  refresh_token?: string;
  expires_in: number;
  token_type: string;
  scope: string;
  code_challenge: string;
  redirect_uri: string;
  created_at: number;
  expires_at: number;
  jti?: string;
}

export interface StoreEnvConfig {
  AUTH_STORE?: AuthKVStore;
  KV_REST_API_URL?: string;
  KV_REST_API_TOKEN?: string;
  AUTH_PROXY_ENCRYPTION_KEY?: string;
  GOOGLE_CLIENT_SECRET?: string;
}

export type StoreBackendKind = "cloudflare_kv" | "upstash_rest_kv" | "stateless_aes_gcm";

export const MAX_WARM_CONSUMED_JTIS = 10_000;

/**
 * Warm-instance JTI replay guard used in Zero-DB Stateless AES-256-GCM mode.
 * Maps consumed JTI -> expiration timestamp (ms) so warm serverless instances reject replays immediately.
 */
const defaultWarmConsumedJtis = new Map<string, number>();

function pruneExpiredJtis(cache: Map<string, number>, nowMs: number): void {
  for (const [jti, exp] of cache.entries()) {
    if (nowMs > exp) {
      cache.delete(jti);
    }
  }
}

function recordConsumedJti(
  cache: Map<string, number>,
  jti: string,
  expiresAt: number,
  nowMs: number
): boolean {
  pruneExpiredJtis(cache, nowMs);
  if (cache.has(jti)) {
    return false;
  }
  while (cache.size >= MAX_WARM_CONSUMED_JTIS) {
    const oldestKey = cache.keys().next().value;
    if (oldestKey === undefined) {
      break;
    }
    cache.delete(oldestKey);
  }
  cache.set(jti, expiresAt);
  return true;
}

export function resetWarmReplayCache(): void {
  defaultWarmConsumedJtis.clear();
}

/**
 * Distributed Upstash / Vercel KV REST API store supporting SET EX and atomic GETDEL.
 */
export class UpstashRestKVStore implements AuthKVStore {
  private readonly baseUrl: string;
  private readonly token: string;
  private readonly fetchFn: typeof fetch;

  constructor(baseUrl: string, token: string, fetchFn: typeof fetch = fetch) {
    this.baseUrl = baseUrl.trim().replace(/\/+$/, "");
    this.token = token.trim();
    this.fetchFn = fetchFn;
  }

  private async runCommand<T>(command: string[]): Promise<T | null> {
    const resp = await this.fetchFn(this.baseUrl, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${this.token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(command),
    });
    if (!resp.ok) {
      throw new Error(`Upstash/Vercel KV REST error (HTTP ${resp.status})`);
    }
    const data = (await resp.json()) as { result?: T | null; error?: string };
    if (data.error) {
      throw new Error(`Upstash/Vercel KV command error: ${data.error}`);
    }
    return data.result ?? null;
  }

  async get(key: string): Promise<string | null> {
    const result = await this.runCommand<string>(["GET", key]);
    return typeof result === "string" ? result : null;
  }

  async put(key: string, value: string, options?: KVPutOptions): Promise<void> {
    const ttl = options?.expirationTtl;
    if (typeof ttl === "number" && ttl > 0) {
      await this.runCommand(["SET", key, value, "EX", String(Math.ceil(ttl))]);
    } else {
      await this.runCommand(["SET", key, value]);
    }
  }

  async delete(key: string): Promise<void> {
    await this.runCommand(["DEL", key]);
  }

  async getAndDelete(key: string): Promise<string | null> {
    const result = await this.runCommand<string>(["GETDEL", key]);
    return typeof result === "string" ? result : null;
  }
}

export function detectStoreBackendKind(env: StoreEnvConfig): StoreBackendKind {
  if (env.AUTH_STORE) {
    return "cloudflare_kv";
  }
  if (env.KV_REST_API_URL?.trim() && env.KV_REST_API_TOKEN?.trim()) {
    return "upstash_rest_kv";
  }
  return "stateless_aes_gcm";
}

function resolveKvStore(env: StoreEnvConfig, fetchFn: typeof fetch): AuthKVStore | null {
  if (env.AUTH_STORE) {
    return env.AUTH_STORE;
  }
  const restUrl = env.KV_REST_API_URL?.trim();
  const restToken = env.KV_REST_API_TOKEN?.trim();
  if (restUrl && restToken) {
    return new UpstashRestKVStore(restUrl, restToken, fetchFn);
  }
  return null;
}

function assertMinimumSecretBytes(secret: string, envName: string): string {
  if (new TextEncoder().encode(secret).length < 16) {
    throw new Error(
      `${envName} must be at least 16 bytes for stateless AES-256-GCM.`
    );
  }
  return secret;
}

function resolveEncryptionSecret(env: StoreEnvConfig): string {
  const explicitKey = env.AUTH_PROXY_ENCRYPTION_KEY?.trim();
  if (explicitKey) {
    return assertMinimumSecretBytes(explicitKey, "AUTH_PROXY_ENCRYPTION_KEY");
  }
  const secret = env.GOOGLE_CLIENT_SECRET?.trim() || "";
  if (!secret) {
    throw new Error(
      "Stateless AES-256-GCM store requires AUTH_PROXY_ENCRYPTION_KEY or GOOGLE_CLIENT_SECRET."
    );
  }
  return assertMinimumSecretBytes(secret, "GOOGLE_CLIENT_SECRET");
}

// -----------------------------------------------------------------------------
// Low-level KV helpers (preserved for direct Cloudflare KV unit compatibility)
// -----------------------------------------------------------------------------

export async function saveProxyState(
  store: AuthKVStore,
  proxyState: string,
  record: Omit<ProxyStateRecord, "created_at" | "expires_at">,
  nowMs: number = Date.now()
): Promise<ProxyStateRecord> {
  const fullRecord: ProxyStateRecord = {
    ...record,
    created_at: nowMs,
    expires_at: nowMs + PROXY_STATE_TTL_SECONDS * 1000,
  };
  await store.put(
    `${PROXY_STATE_PREFIX}${proxyState}`,
    JSON.stringify(fullRecord),
    { expirationTtl: PROXY_STATE_TTL_SECONDS }
  );
  return fullRecord;
}

export async function consumeProxyState(
  store: AuthKVStore,
  proxyState: string,
  nowMs: number = Date.now()
): Promise<ProxyStateRecord | null> {
  const key = `${PROXY_STATE_PREFIX}${proxyState}`;
  let raw: string | null;
  if (typeof store.getAndDelete === "function") {
    raw = await store.getAndDelete(key);
  } else {
    raw = await store.get(key);
    if (raw) {
      await store.delete(key);
    }
  }
  if (!raw) {
    return null;
  }

  let parsed: ProxyStateRecord;
  try {
    parsed = JSON.parse(raw) as ProxyStateRecord;
  } catch {
    return null;
  }

  if (typeof parsed.expires_at !== "number" || nowMs > parsed.expires_at) {
    return null;
  }
  return parsed;
}

export async function saveExchangeCode(
  store: AuthKVStore,
  exchangeCode: string,
  record: Omit<ExchangeCodeRecord, "created_at" | "expires_at">,
  nowMs: number = Date.now()
): Promise<ExchangeCodeRecord> {
  const fullRecord: ExchangeCodeRecord = {
    ...record,
    created_at: nowMs,
    expires_at: nowMs + EXCHANGE_CODE_TTL_SECONDS * 1000,
  };
  await store.put(
    `${EXCHANGE_CODE_PREFIX}${exchangeCode}`,
    JSON.stringify(fullRecord),
    { expirationTtl: EXCHANGE_CODE_TTL_SECONDS }
  );
  return fullRecord;
}

export async function consumeExchangeCode(
  store: AuthKVStore,
  exchangeCode: string,
  nowMs: number = Date.now()
): Promise<ExchangeCodeRecord | null> {
  const key = `${EXCHANGE_CODE_PREFIX}${exchangeCode}`;
  let raw: string | null;
  if (typeof store.getAndDelete === "function") {
    raw = await store.getAndDelete(key);
  } else {
    raw = await store.get(key);
    if (raw) {
      await store.delete(key);
    }
  }
  if (!raw) {
    return null;
  }

  let parsed: ExchangeCodeRecord;
  try {
    parsed = JSON.parse(raw) as ExchangeCodeRecord;
  } catch {
    return null;
  }

  if (typeof parsed.expires_at !== "number" || nowMs > parsed.expires_at) {
    return null;
  }
  return parsed;
}

// -----------------------------------------------------------------------------
// 3-Tier Unified Issue / Redeem API (Cloudflare KV -> Upstash KV -> AES-256-GCM)
// -----------------------------------------------------------------------------

export interface StoreRuntimeOptions {
  fetchFn?: typeof fetch;
  nowMs?: number;
  replayCache?: Map<string, number>;
}

export async function issueProxyStateToken(
  env: StoreEnvConfig,
  record: Omit<ProxyStateRecord, "created_at" | "expires_at" | "jti">,
  opts: StoreRuntimeOptions = {}
): Promise<string> {
  const nowMs = opts.nowMs ?? Date.now();
  const kv = resolveKvStore(env, opts.fetchFn ?? fetch);
  if (kv) {
    const token = generateRandomToken(32);
    await saveProxyState(kv, token, record, nowMs);
    return token;
  }

  const secret = resolveEncryptionSecret(env);
  const fullRecord: ProxyStateRecord = {
    ...record,
    jti: generateRandomToken(16),
    created_at: nowMs,
    expires_at: nowMs + PROXY_STATE_TTL_SECONDS * 1000,
  };
  return encryptEnvelope(fullRecord, secret, AAD_PROXY_STATE);
}

export async function redeemProxyStateToken(
  env: StoreEnvConfig,
  proxyState: string,
  opts: StoreRuntimeOptions = {}
): Promise<ProxyStateRecord | null> {
  const nowMs = opts.nowMs ?? Date.now();
  const kv = resolveKvStore(env, opts.fetchFn ?? fetch);
  if (kv) {
    return consumeProxyState(kv, proxyState, nowMs);
  }

  const secret = resolveEncryptionSecret(env);
  const parsed = await decryptEnvelope<ProxyStateRecord>(proxyState, secret, AAD_PROXY_STATE);
  if (!parsed || typeof parsed.expires_at !== "number" || nowMs > parsed.expires_at) {
    return null;
  }

  if (typeof parsed.jti !== "string" || !parsed.jti.trim()) {
    return null;
  }

  const replayCache = opts.replayCache ?? defaultWarmConsumedJtis;
  if (!recordConsumedJti(replayCache, parsed.jti, parsed.expires_at, nowMs)) {
    return null;
  }
  return parsed;
}

export async function issueExchangeCodeToken(
  env: StoreEnvConfig,
  record: Omit<ExchangeCodeRecord, "created_at" | "expires_at" | "jti">,
  opts: StoreRuntimeOptions = {}
): Promise<string> {
  const nowMs = opts.nowMs ?? Date.now();
  const kv = resolveKvStore(env, opts.fetchFn ?? fetch);
  if (kv) {
    const token = generateRandomToken(32);
    await saveExchangeCode(kv, token, record, nowMs);
    return token;
  }

  const secret = resolveEncryptionSecret(env);
  const fullRecord: ExchangeCodeRecord = {
    ...record,
    jti: generateRandomToken(16),
    created_at: nowMs,
    expires_at: nowMs + EXCHANGE_CODE_TTL_SECONDS * 1000,
  };
  return encryptEnvelope(fullRecord, secret, AAD_EXCHANGE_CODE);
}

export async function redeemExchangeCodeToken(
  env: StoreEnvConfig,
  exchangeCode: string,
  opts: StoreRuntimeOptions = {}
): Promise<ExchangeCodeRecord | null> {
  const nowMs = opts.nowMs ?? Date.now();
  const kv = resolveKvStore(env, opts.fetchFn ?? fetch);
  if (kv) {
    return consumeExchangeCode(kv, exchangeCode, nowMs);
  }

  const secret = resolveEncryptionSecret(env);
  const parsed = await decryptEnvelope<ExchangeCodeRecord>(
    exchangeCode,
    secret,
    AAD_EXCHANGE_CODE
  );
  if (!parsed || typeof parsed.expires_at !== "number" || nowMs > parsed.expires_at) {
    return null;
  }

  if (typeof parsed.jti !== "string" || !parsed.jti.trim()) {
    return null;
  }

  const replayCache = opts.replayCache ?? defaultWarmConsumedJtis;
  if (!recordConsumedJti(replayCache, parsed.jti, parsed.expires_at, nowMs)) {
    return null;
  }
  return parsed;
}
