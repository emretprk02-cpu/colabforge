import {
  computeS256CodeChallenge,
  isValidPkceChallenge,
  isValidPkceVerifier,
  timingSafeEqualStrings,
} from "./crypto.js";
import {
  RedirectValidationError,
  buildCallbackRedirectUrl,
  normalizeExactCallbackUri,
  validateRedirectUri,
} from "./redirect.js";
import {
  type AuthKVStore,
  type ExchangeCodeRecord,
  type ProxyStateRecord,
  type StoreEnvConfig,
  detectStoreBackendKind,
  issueExchangeCodeToken,
  issueProxyStateToken,
  redeemExchangeCodeToken,
  redeemProxyStateToken,
} from "./store.js";

export const GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth";
export const GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token";

export const REQUIRED_GOOGLE_SCOPES: readonly string[] = [
  "openid",
  "https://www.googleapis.com/auth/userinfo.email",
  "https://www.googleapis.com/auth/userinfo.profile",
  "https://www.googleapis.com/auth/drive.file",
  "https://www.googleapis.com/auth/drive.readonly",
  "https://www.googleapis.com/auth/colaboratory",
];

const CLIENT_STATE_MAX_LEN = 256;
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const RATE_LIMIT_WINDOW_MS = 60_000;
export const RATE_LIMIT_MAX_REQUESTS = 60;
export const MAX_RATE_LIMIT_KEYS = 5_000;
const rateLimitBuckets = new Map<string, number[]>();

export function resetRateLimitCache(): void {
  rateLimitBuckets.clear();
}

function resolveForwardedIp(request: Request, headerName: string): string | undefined {
  const val = request.headers.get(headerName)?.split(",")[0]?.trim();
  return val || undefined;
}

function resolveRateLimitClientKey(request: Request, env: Env): string {
  const hasVercelHeader = Boolean(
    request.headers.get("x-vercel-forwarded-for")?.trim() ||
      request.headers.get("x-vercel-id")?.trim()
  );
  const isCloudflareBinding = Boolean(env.AUTH_STORE);
  const isVercel = Boolean(env.VERCEL) || (!isCloudflareBinding && hasVercelHeader);

  if (isVercel) {
    return (
      resolveForwardedIp(request, "x-vercel-forwarded-for") ||
      request.headers.get("x-real-ip")?.trim() ||
      resolveForwardedIp(request, "x-forwarded-for") ||
      "unknown"
    );
  }

  const isCloudflare = isCloudflareBinding || Boolean(request.headers.get("cf-ray")?.trim());
  if (isCloudflare) {
    const cfIp = request.headers.get("cf-connecting-ip")?.trim();
    if (cfIp) return cfIp;
  }

  return (
    request.headers.get("x-real-ip")?.trim() ||
    resolveForwardedIp(request, "x-forwarded-for") ||
    "unknown"
  );
}

function isRateLimited(
  request: Request,
  env: Env,
  routeKey: string,
  nowMs: number
): boolean {
  const bucketKey = `${routeKey}:${resolveRateLimitClientKey(request, env)}`;
  const windowStart = nowMs - RATE_LIMIT_WINDOW_MS;
  const existing = rateLimitBuckets.get(bucketKey);
  const recent = existing
    ? existing.filter((ts) => ts > windowStart && ts <= nowMs)
    : [];

  if (existing !== undefined) {
    // Refresh Map insertion order so active entries act as LRU
    rateLimitBuckets.delete(bucketKey);
  } else if (rateLimitBuckets.size >= MAX_RATE_LIMIT_KEYS) {
    const oldestKey = rateLimitBuckets.keys().next().value;
    if (oldestKey !== undefined) {
      rateLimitBuckets.delete(oldestKey);
    }
  }

  if (recent.length >= RATE_LIMIT_MAX_REQUESTS) {
    rateLimitBuckets.set(bucketKey, recent);
    return true;
  }

  recent.push(nowMs);
  rateLimitBuckets.set(bucketKey, recent);
  return false;
}

export interface Env extends StoreEnvConfig {
  AUTH_STORE?: AuthKVStore;
  KV_REST_API_URL?: string;
  KV_REST_API_TOKEN?: string;
  AUTH_PROXY_ENCRYPTION_KEY?: string;
  GOOGLE_CLIENT_ID: string;
  GOOGLE_CLIENT_SECRET: string;
  PUBLIC_CALLBACK_URL?: string;
  ALLOWED_REDIRECT_URIS?: string;
  VERCEL?: string;
}

export interface HandlerDeps {
  fetchFn?: typeof fetch;
  now?: () => number;
  replayCache?: Map<string, number>;
}

interface GoogleTokenResponse {
  access_token?: string;
  refresh_token?: string;
  expires_in?: number;
  token_type?: string;
  scope?: string;
  error?: string;
  error_description?: string;
}

function securityHeaders(extra?: Record<string, string>): Headers {
  const headers = new Headers({
    "Cache-Control": "no-store",
    Pragma: "no-cache",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
  });
  if (extra) {
    for (const [k, v] of Object.entries(extra)) {
      headers.set(k, v);
    }
  }
  return headers;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: securityHeaders({ "Content-Type": "application/json; charset=utf-8" }),
  });
}

function errorResponse(
  code: string,
  message: string,
  status: number,
  extraHeaders?: Record<string, string>
): Response {
  return new Response(JSON.stringify({ error: code, message }), {
    status,
    headers: securityHeaders({
      "Content-Type": "application/json; charset=utf-8",
      ...(extraHeaders ?? {}),
    }),
  });
}

function optionsResponse(allowedMethods: string): Response {
  return new Response(null, {
    status: 204,
    headers: securityHeaders({
      Allow: allowedMethods,
    }),
  });
}

function methodNotAllowedResponse(allowedMethods: string, endpoint: string): Response {
  return errorResponse(
    "method_not_allowed",
    `Use ${allowedMethods} for ${endpoint}.`,
    405,
    { Allow: allowedMethods }
  );
}

function redirectResponse(location: string): Response {
  return new Response(null, {
    status: 302,
    headers: securityHeaders({ Location: location }),
  });
}

function resolveProxyCallbackUrl(requestUrl: URL, env: Env): string {
  const configured = env.PUBLIC_CALLBACK_URL?.trim();
  if (configured && configured.length > 0) {
    return configured;
  }
  return `${requestUrl.origin}/auth/google/callback`;
}

function validateStatelessSecretConfig(env: Env): Response | null {
  if (detectStoreBackendKind(env) !== "stateless_aes_gcm") {
    return null;
  }
  const explicitKey = env.AUTH_PROXY_ENCRYPTION_KEY?.trim();
  if (explicitKey) {
    if (new TextEncoder().encode(explicitKey).length < 16) {
      return errorResponse(
        "server_misconfigured",
        "AUTH_PROXY_ENCRYPTION_KEY must be at least 16 bytes for stateless AES-256-GCM.",
        503
      );
    }
    return null;
  }
  const clientSecret = env.GOOGLE_CLIENT_SECRET?.trim();
  if (!clientSecret) {
    return errorResponse(
      "server_misconfigured",
      "GOOGLE_CLIENT_SECRET (or AUTH_PROXY_ENCRYPTION_KEY) is required on the Auth Proxy.",
      503
    );
  }
  if (new TextEncoder().encode(clientSecret).length < 16) {
    return errorResponse(
      "server_misconfigured",
      "GOOGLE_CLIENT_SECRET must be at least 16 bytes for stateless AES-256-GCM.",
      503
    );
  }
  return null;
}

async function handleLogin(
  requestUrl: URL,
  env: Env,
  fetchFn: typeof fetch,
  nowMs: number,
  replayCache?: Map<string, number>
): Promise<Response> {
  const clientId = env.GOOGLE_CLIENT_ID?.trim();
  if (!clientId) {
    return errorResponse(
      "server_misconfigured",
      "GOOGLE_CLIENT_ID secret is not configured on the Auth Proxy.",
      503
    );
  }

  const secretConfigErr = validateStatelessSecretConfig(env);
  if (secretConfigErr) {
    return secretConfigErr;
  }

  let validatedRedirectUri: string;
  try {
    validatedRedirectUri = validateRedirectUri(
      requestUrl.searchParams.get("redirect_uri"),
      env.ALLOWED_REDIRECT_URIS
    );
  } catch (err) {
    const msg =
      err instanceof RedirectValidationError
        ? err.message
        : "Invalid redirect_uri parameter.";
    return errorResponse("invalid_redirect_uri", msg, 400);
  }

  const codeChallenge = requestUrl.searchParams.get("code_challenge")?.trim() ?? "";
  if (!isValidPkceChallenge(codeChallenge)) {
    return errorResponse(
      "invalid_pkce",
      "A valid PKCE S256 'code_challenge' (43 base64url characters) is required.",
      400
    );
  }

  const challengeMethod =
    requestUrl.searchParams.get("code_challenge_method")?.trim() || "S256";
  if (challengeMethod !== "S256") {
    return errorResponse(
      "invalid_pkce_method",
      "Only PKCE 'code_challenge_method=S256' is supported.",
      400
    );
  }

  const rawClientState = requestUrl.searchParams.get("state");
  let clientState: string | undefined;
  if (rawClientState !== null && rawClientState.length > 0) {
    if (
      rawClientState.length > CLIENT_STATE_MAX_LEN ||
      CONTROL_CHAR_RE.test(rawClientState)
    ) {
      return errorResponse(
        "invalid_state",
        "Client 'state' parameter is invalid or exceeds maximum length.",
        400
      );
    }
    clientState = rawClientState;
  }

  let proxyState: string;
  try {
    proxyState = await issueProxyStateToken(
      env,
      {
        redirect_uri: validatedRedirectUri,
        code_challenge: codeChallenge,
        client_state: clientState,
      },
      { fetchFn, nowMs, replayCache }
    );
  } catch {
    return errorResponse(
      "auth_state_store_error",
      "Failed to initialize authorization state.",
      503
    );
  }

  const googleAuthUrl = new URL(GOOGLE_AUTH_URL);
  googleAuthUrl.searchParams.set("client_id", clientId);
  googleAuthUrl.searchParams.set("redirect_uri", resolveProxyCallbackUrl(requestUrl, env));
  googleAuthUrl.searchParams.set("response_type", "code");
  googleAuthUrl.searchParams.set("scope", REQUIRED_GOOGLE_SCOPES.join(" "));
  googleAuthUrl.searchParams.set("access_type", "offline");
  googleAuthUrl.searchParams.set("include_granted_scopes", "true");
  googleAuthUrl.searchParams.set("prompt", "consent");
  googleAuthUrl.searchParams.set("state", proxyState);

  return redirectResponse(googleAuthUrl.toString());
}

async function handleGoogleCallback(
  requestUrl: URL,
  env: Env,
  fetchFn: typeof fetch,
  nowMs: number,
  replayCache?: Map<string, number>
): Promise<Response> {
  const oauthError = requestUrl.searchParams.get("error")?.trim();
  const proxyState = requestUrl.searchParams.get("state")?.trim();
  if (oauthError) {
    if (proxyState) {
      try {
        const storedState = await redeemProxyStateToken(env, proxyState, {
          fetchFn,
          nowMs,
          replayCache,
        });
        if (storedState) {
          const errorRedirect = new URL(storedState.redirect_uri);
          errorRedirect.searchParams.set("error", oauthError);
          if (storedState.client_state && storedState.client_state.length > 0) {
            errorRedirect.searchParams.set("state", storedState.client_state);
          }
          return redirectResponse(errorRedirect.toString());
        }
      } catch {
        // Fall through to safe JSON error response if state store/encryption is unavailable
      }
    }
    return errorResponse(
      "google_oauth_error",
      `Google OAuth authorization failed: ${oauthError}`,
      400
    );
  }

  const code = requestUrl.searchParams.get("code")?.trim();
  if (!code || !proxyState) {
    return errorResponse(
      "invalid_callback",
      "Missing required 'code' or 'state' query parameters.",
      400
    );
  }

  const clientId = env.GOOGLE_CLIENT_ID?.trim();
  const clientSecret = env.GOOGLE_CLIENT_SECRET?.trim();
  if (!clientId || !clientSecret) {
    return errorResponse(
      "server_misconfigured",
      "Google OAuth credentials are not configured on the Auth Proxy.",
      503
    );
  }
  const secretConfigErr = validateStatelessSecretConfig(env);
  if (secretConfigErr) {
    return secretConfigErr;
  }

  let storedState: ProxyStateRecord | null;
  try {
    storedState = await redeemProxyStateToken(env, proxyState, {
      fetchFn,
      nowMs,
      replayCache,
    });
  } catch {
    return errorResponse(
      "auth_state_store_error",
      "Failed to verify authorization state.",
      503
    );
  }
  if (!storedState) {
    return errorResponse(
      "invalid_state",
      "Invalid, expired, or already-used OAuth state token.",
      400
    );
  }

  const tokenForm = new URLSearchParams({
    code,
    client_id: clientId,
    client_secret: clientSecret,
    redirect_uri: resolveProxyCallbackUrl(requestUrl, env),
    grant_type: "authorization_code",
  });

  let tokenResp: Response;
  try {
    tokenResp = await fetchFn(GOOGLE_TOKEN_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        Accept: "application/json",
      },
      body: tokenForm.toString(),
    });
  } catch {
    return errorResponse(
      "google_token_upstream_error",
      "Failed to reach Google OAuth token endpoint.",
      502
    );
  }

  if (!tokenResp.ok) {
    return errorResponse(
      "google_token_exchange_failed",
      `Google token endpoint rejected authorization code (HTTP ${tokenResp.status}).`,
      502
    );
  }

  let tokenData: GoogleTokenResponse;
  try {
    tokenData = (await tokenResp.json()) as GoogleTokenResponse;
  } catch {
    return errorResponse(
      "invalid_google_token_response",
      "Google token endpoint returned malformed JSON.",
      502
    );
  }
  if (!tokenData.access_token) {
    return errorResponse(
      "invalid_google_token_response",
      "Google token response did not include an access_token.",
      502
    );
  }

  let exchangeCode: string;
  try {
    exchangeCode = await issueExchangeCodeToken(
      env,
      {
        access_token: tokenData.access_token,
        refresh_token: tokenData.refresh_token,
        expires_in: typeof tokenData.expires_in === "number" ? tokenData.expires_in : 3600,
        token_type: tokenData.token_type || "Bearer",
        scope: tokenData.scope ?? "",
        code_challenge: storedState.code_challenge,
        redirect_uri: storedState.redirect_uri,
      },
      { fetchFn, nowMs, replayCache }
    );
  } catch {
    return errorResponse(
      "auth_state_store_error",
      "Failed to issue authorization exchange code.",
      503
    );
  }

  // Redirect back to allowlisted local/desktop callback with ONLY short-lived exchange_code
  const redirectTarget = buildCallbackRedirectUrl(
    storedState.redirect_uri,
    exchangeCode,
    storedState.client_state
  );
  return redirectResponse(redirectTarget);
}

async function handleExchange(
  request: Request,
  env: Env,
  fetchFn: typeof fetch,
  nowMs: number,
  replayCache?: Map<string, number>
): Promise<Response> {
  const secretConfigErr = validateStatelessSecretConfig(env);
  if (secretConfigErr) {
    return secretConfigErr;
  }

  let payload: {
    exchange_code?: unknown;
    code_verifier?: unknown;
    redirect_uri?: unknown;
  };
  try {
    payload = (await request.json()) as typeof payload;
  } catch {
    return errorResponse("invalid_json", "Request body must be valid JSON.", 400);
  }

  const exchangeCode =
    typeof payload?.exchange_code === "string" ? payload.exchange_code.trim() : "";
  const codeVerifier =
    typeof payload?.code_verifier === "string" ? payload.code_verifier.trim() : "";
  const redirectUri =
    typeof payload?.redirect_uri === "string" ? payload.redirect_uri.trim() : "";

  if (!exchangeCode || !codeVerifier || !redirectUri) {
    return errorResponse(
      "missing_parameters",
      "'exchange_code', 'code_verifier', and 'redirect_uri' are required.",
      400
    );
  }

  if (!isValidPkceVerifier(codeVerifier)) {
    return errorResponse(
      "invalid_code_verifier",
      "Invalid PKCE 'code_verifier' format.",
      400
    );
  }

  let canonicalRedirectUri: string;
  try {
    canonicalRedirectUri = normalizeExactCallbackUri(redirectUri);
  } catch (err) {
    const msg =
      err instanceof RedirectValidationError
        ? err.message
        : "Invalid redirect_uri parameter.";
    return errorResponse("invalid_redirect_uri", msg, 400);
  }

  // Consume single-use exchange_code immediately (enforces 60s TTL and prevents replay/brute-force)
  let stored: ExchangeCodeRecord | null;
  try {
    stored = await redeemExchangeCodeToken(env, exchangeCode, {
      fetchFn,
      nowMs,
      replayCache,
    });
  } catch {
    return errorResponse(
      "auth_state_store_error",
      "Failed to redeem authorization exchange code.",
      503
    );
  }
  if (!stored) {
    return errorResponse(
      "invalid_exchange_code",
      "Exchange code is invalid, expired (60s TTL), or already consumed.",
      400
    );
  }

  if (!timingSafeEqualStrings(stored.redirect_uri, canonicalRedirectUri)) {
    return errorResponse(
      "redirect_uri_mismatch",
      "Provided 'redirect_uri' does not match the original authorization request.",
      400
    );
  }

  let computedChallenge: string;
  try {
    computedChallenge = await computeS256CodeChallenge(codeVerifier);
  } catch {
    return errorResponse(
      "crypto_error",
      "Failed to verify PKCE code_verifier.",
      500
    );
  }
  if (!timingSafeEqualStrings(computedChallenge, stored.code_challenge)) {
    return errorResponse(
      "pkce_verification_failed",
      "PKCE S256 'code_verifier' verification failed.",
      400
    );
  }

  return jsonResponse(
    {
      access_token: stored.access_token,
      refresh_token: stored.refresh_token ?? null,
      expires_in: stored.expires_in,
      token_type: stored.token_type,
      scope: stored.scope,
    },
    200
  );
}

async function handleRefresh(
  request: Request,
  env: Env,
  fetchFn: typeof fetch
): Promise<Response> {
  let payload: { refresh_token?: unknown };
  try {
    payload = (await request.json()) as typeof payload;
  } catch {
    return errorResponse("invalid_json", "Request body must be valid JSON.", 400);
  }

  const refreshToken =
    typeof payload?.refresh_token === "string" ? payload.refresh_token.trim() : "";
  if (!refreshToken) {
    return errorResponse(
      "missing_refresh_token",
      "A non-empty 'refresh_token' is required.",
      400
    );
  }

  const clientId = env.GOOGLE_CLIENT_ID?.trim();
  const clientSecret = env.GOOGLE_CLIENT_SECRET?.trim();
  if (!clientId || !clientSecret) {
    return errorResponse(
      "server_misconfigured",
      "Google OAuth credentials are not configured on the Auth Proxy.",
      503
    );
  }

  const refreshForm = new URLSearchParams({
    client_id: clientId,
    client_secret: clientSecret,
    refresh_token: refreshToken,
    grant_type: "refresh_token",
  });

  let tokenResp: Response;
  try {
    tokenResp = await fetchFn(GOOGLE_TOKEN_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        Accept: "application/json",
      },
      body: refreshForm.toString(),
    });
  } catch {
    return errorResponse(
      "google_refresh_upstream_error",
      "Failed to reach Google OAuth token endpoint during refresh.",
      502
    );
  }

  if (tokenResp.status === 400 || tokenResp.status === 401) {
    return errorResponse(
      "invalid_refresh_token",
      "Google rejected the refresh_token. Re-authentication required.",
      401
    );
  }

  if (!tokenResp.ok) {
    return errorResponse(
      "google_refresh_failed",
      `Google token refresh failed with HTTP ${tokenResp.status}.`,
      502
    );
  }

  let tokenData: GoogleTokenResponse;
  try {
    tokenData = (await tokenResp.json()) as GoogleTokenResponse;
  } catch {
    return errorResponse(
      "invalid_google_token_response",
      "Google refresh endpoint returned malformed JSON.",
      502
    );
  }
  if (!tokenData.access_token) {
    return errorResponse(
      "invalid_google_token_response",
      "Google refresh response did not include an access_token.",
      502
    );
  }

  return jsonResponse(
    {
      access_token: tokenData.access_token,
      refresh_token: tokenData.refresh_token ?? null,
      expires_in: typeof tokenData.expires_in === "number" ? tokenData.expires_in : 3600,
      token_type: tokenData.token_type || "Bearer",
      scope: tokenData.scope ?? "",
    },
    200
  );
}

export async function handleRequest(
  request: Request,
  env: Env,
  deps: HandlerDeps = {}
): Promise<Response> {
  try {
    const fetchFn = deps.fetchFn ?? fetch;
    const nowMs = (deps.now ?? Date.now)();
    const replayCache = deps.replayCache;
    const url = new URL(request.url);
    const { pathname } = url;
    const method = request.method.toUpperCase();

    if (pathname === "/health") {
      if (method === "OPTIONS") return optionsResponse("GET, OPTIONS");
      if (method !== "GET") return methodNotAllowedResponse("GET, OPTIONS", "/health");
      return jsonResponse({ ok: true, service: "colab-agent-auth-proxy" }, 200);
    }

    if (pathname === "/auth/login") {
      if (method === "OPTIONS") return optionsResponse("GET, OPTIONS");
      if (method !== "GET") return methodNotAllowedResponse("GET, OPTIONS", "/auth/login");
      if (isRateLimited(request, env, "/auth/login", nowMs)) {
        return errorResponse(
          "rate_limit_exceeded",
          "Too many login requests. Please try again later.",
          429,
          { "Retry-After": "60" }
        );
      }
      return await handleLogin(url, env, fetchFn, nowMs, replayCache);
    }

    if (pathname === "/auth/google/callback") {
      if (method === "OPTIONS") return optionsResponse("GET, OPTIONS");
      if (method !== "GET") {
        return methodNotAllowedResponse("GET, OPTIONS", "/auth/google/callback");
      }
      if (isRateLimited(request, env, "/auth/google/callback", nowMs)) {
        return errorResponse(
          "rate_limit_exceeded",
          "Too many callback requests. Please try again later.",
          429,
          { "Retry-After": "60" }
        );
      }
      return await handleGoogleCallback(url, env, fetchFn, nowMs, replayCache);
    }

    if (pathname === "/auth/exchange") {
      if (method === "OPTIONS") return optionsResponse("POST, OPTIONS");
      if (method !== "POST") return methodNotAllowedResponse("POST, OPTIONS", "/auth/exchange");
      if (isRateLimited(request, env, "/auth/exchange", nowMs)) {
        return errorResponse(
          "rate_limit_exceeded",
          "Too many token exchange requests. Please try again later.",
          429,
          { "Retry-After": "60" }
        );
      }
      return await handleExchange(request, env, fetchFn, nowMs, replayCache);
    }

    if (pathname === "/auth/refresh") {
      if (method === "OPTIONS") return optionsResponse("POST, OPTIONS");
      if (method !== "POST") return methodNotAllowedResponse("POST, OPTIONS", "/auth/refresh");
      if (isRateLimited(request, env, "/auth/refresh", nowMs)) {
        return errorResponse(
          "rate_limit_exceeded",
          "Too many refresh requests. Please try again later.",
          429,
          { "Retry-After": "60" }
        );
      }
      return await handleRefresh(request, env, fetchFn);
    }

    return errorResponse("not_found", `Unknown endpoint: ${pathname}`, 404);
  } catch {
    return errorResponse("internal_error", "Internal auth proxy error.", 500);
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    return handleRequest(request, env);
  },
};
