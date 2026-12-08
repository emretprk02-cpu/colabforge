import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import {
  computeS256CodeChallenge,
  encryptEnvelope,
  generateRandomToken,
} from "../dist/src/crypto.js";
import {
  GOOGLE_AUTH_URL,
  GOOGLE_TOKEN_URL,
  MAX_RATE_LIMIT_KEYS,
  RATE_LIMIT_MAX_REQUESTS,
  REQUIRED_GOOGLE_SCOPES,
  handleRequest,
  resetRateLimitCache,
} from "../dist/src/index.js";
import {
  MAX_WARM_CONSUMED_JTIS,
  detectStoreBackendKind,
  issueProxyStateToken,
  redeemExchangeCodeToken,
  redeemProxyStateToken,
  resetWarmReplayCache,
} from "../dist/src/store.js";
import { buildVercelEnv, forwardToAuthProxy } from "../dist/src/vercel-adapter.js";
import { GET as vercelHealthGet } from "../dist/api/health.js";

class InMemoryKVStore {
  constructor() {
    this.map = new Map();
    this.lastTtls = new Map();
  }

  async get(key) {
    return this.map.has(key) ? this.map.get(key) : null;
  }

  async put(key, value, options) {
    this.map.set(key, value);
    if (options && typeof options.expirationTtl === "number") {
      this.lastTtls.set(key, options.expirationTtl);
    }
  }

  async delete(key) {
    this.map.delete(key);
  }
}

function makeEnv(overrides = {}) {
  return {
    AUTH_STORE: new InMemoryKVStore(),
    GOOGLE_CLIENT_ID: "test-google-client-id.apps.googleusercontent.com",
    GOOGLE_CLIENT_SECRET: "test-google-client-secret-only-on-proxy",
    PUBLIC_CALLBACK_URL: "https://auth.colab-agent.workers.dev/auth/google/callback",
    ...overrides,
  };
}

describe("Centralized Auth Proxy (/apps/auth-proxy — Cloudflare Workers KV)", () => {
  it("GET /health returns ok status", async () => {
    const env = makeEnv();
    const resp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/health"),
      env
    );
    assert.equal(resp.status, 200);
    assert.equal(resp.headers.get("cache-control"), "no-store");
    assert.equal(
      resp.headers.get("strict-transport-security"),
      "max-age=63072000; includeSubDomains"
    );
    const body = await resp.json();
    assert.deepEqual(body, { ok: true, service: "colab-agent-auth-proxy" });
  });

  it("blocks Open Redirect attacks and wildcards in redirect_uri / ALLOWED_REDIRECT_URIS", async () => {
    const env = makeEnv();
    const verifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);

    const maliciousRedirects = [
      "https://evil.example.com/auth/callback",
      "http://evil.example.com/auth/callback",
      "http://localhost:8000/auth/callback?next=https://evil.example",
      "http://localhost:8000/auth/callback#fragment",
      "http://localhost:8000@evil.example/auth/callback",
      "http://localhost:9999/auth/callback",
      "javascript:alert(1)",
      "colabagent://evil/callback",
    ];

    for (const badRedirect of maliciousRedirects) {
      const loginUrl = new URL("https://auth.colab-agent.workers.dev/auth/login");
      loginUrl.searchParams.set("redirect_uri", badRedirect);
      loginUrl.searchParams.set("code_challenge", challenge);
      loginUrl.searchParams.set("code_challenge_method", "S256");

      const resp = await handleRequest(new Request(loginUrl.toString()), env);
      assert.equal(
        resp.status,
        400,
        `Expected 400 for disallowed redirect_uri: ${badRedirect}`
      );
    }

    // Wildcard in ALLOWED_REDIRECT_URIS MUST also be rejected
    const wildcardEnv = makeEnv({ ALLOWED_REDIRECT_URIS: "https://*.example.com/cb" });
    const reqUrl = new URL("https://auth.colab-agent.workers.dev/auth/login");
    reqUrl.searchParams.set("redirect_uri", "http://localhost:8000/auth/callback");
    reqUrl.searchParams.set("code_challenge", challenge);
    const wildcardResp = await handleRequest(new Request(reqUrl.toString()), wildcardEnv);
    assert.equal(wildcardResp.status, 400);
  });

  it("accepts all 3 default local/desktop redirect URIs and requires valid S256 PKCE", async () => {
    const env = makeEnv();
    const verifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);

    const missingPkce = await handleRequest(
      new Request(
        "https://auth.colab-agent.workers.dev/auth/login?redirect_uri=http%3A%2F%2Flocalhost%3A8000%2Fauth%2Fcallback"
      ),
      env
    );
    assert.equal(missingPkce.status, 400);

    const plainPkce = await handleRequest(
      new Request(
        `https://auth.colab-agent.workers.dev/auth/login?redirect_uri=http%3A%2F%2Flocalhost%3A8000%2Fauth%2Fcallback&code_challenge=${challenge}&code_challenge_method=plain`
      ),
      env
    );
    assert.equal(plainPkce.status, 400);

    for (const allowedUri of [
      "http://localhost:8000/auth/callback",
      "http://127.0.0.1:8000/auth/callback",
      "colabagent://auth/callback",
    ]) {
      const loginUrl = new URL("https://auth.colab-agent.workers.dev/auth/login");
      loginUrl.searchParams.set("redirect_uri", allowedUri);
      loginUrl.searchParams.set("code_challenge", challenge);
      loginUrl.searchParams.set("code_challenge_method", "S256");

      const resp = await handleRequest(new Request(loginUrl.toString()), env);
      assert.equal(resp.status, 302, `Expected 302 for ${allowedUri}`);
      const location = new URL(resp.headers.get("location"));
      assert.equal(`${location.origin}${location.pathname}`, GOOGLE_AUTH_URL);
      assert.equal(location.searchParams.get("client_id"), env.GOOGLE_CLIENT_ID);
      assert.equal(location.searchParams.get("access_type"), "offline");
      assert.equal(location.searchParams.get("prompt"), "consent");
      const scopes = (location.searchParams.get("scope") || "").split(" ");
      assert.ok(
        scopes.includes("https://www.googleapis.com/auth/colaboratory"),
        "Missing required Google Colab MCP scope: https://www.googleapis.com/auth/colaboratory"
      );
      for (const reqScope of REQUIRED_GOOGLE_SCOPES) {
        assert.ok(scopes.includes(reqScope), `Missing required scope: ${reqScope}`);
      }
    }
  });

  it("completes full PKCE flow without leaking Google tokens in callback URL and enforces single-use exchange_code", async () => {
    const env = makeEnv();
    const verifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);
    const clientState = "local-csrf-state-123";
    const localCallback = "http://localhost:8000/auth/callback";

    const loginUrl = new URL("https://auth.colab-agent.workers.dev/auth/login");
    loginUrl.searchParams.set("redirect_uri", localCallback);
    loginUrl.searchParams.set("code_challenge", challenge);
    loginUrl.searchParams.set("code_challenge_method", "S256");
    loginUrl.searchParams.set("state", clientState);

    const nowMs = 1_700_000_000_000;
    const loginResp = await handleRequest(new Request(loginUrl.toString()), env, {
      now: () => nowMs,
    });
    assert.equal(loginResp.status, 302);
    const googleRedirect = new URL(loginResp.headers.get("location"));
    const proxyState = googleRedirect.searchParams.get("state");
    assert.ok(proxyState && proxyState.length >= 32);

    const stubFetch = async (url, init) => {
      assert.equal(String(url), GOOGLE_TOKEN_URL);
      assert.equal(init.method, "POST");
      const form = new URLSearchParams(String(init.body));
      assert.equal(form.get("client_id"), env.GOOGLE_CLIENT_ID);
      assert.equal(form.get("client_secret"), env.GOOGLE_CLIENT_SECRET);
      assert.equal(form.get("code"), "google-auth-code-xyz");
      assert.equal(form.get("grant_type"), "authorization_code");
      return new Response(
        JSON.stringify({
          access_token: "ya29.real-proxy-access-token",
          refresh_token: "1//real-proxy-refresh-token",
          expires_in: 3600,
          token_type: "Bearer",
          scope: REQUIRED_GOOGLE_SCOPES.join(" "),
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    };

    const callbackResp = await handleRequest(
      new Request(
        `https://auth.colab-agent.workers.dev/auth/google/callback?code=google-auth-code-xyz&state=${encodeURIComponent(proxyState)}`
      ),
      env,
      { fetchFn: stubFetch, now: () => nowMs }
    );
    assert.equal(callbackResp.status, 302);
    assert.equal(callbackResp.headers.get("cache-control"), "no-store");
    assert.equal(callbackResp.headers.get("referrer-policy"), "no-referrer");

    const localRedirectRaw = callbackResp.headers.get("location");
    assert.ok(localRedirectRaw);
    assert.ok(!localRedirectRaw.includes("ya29."));
    assert.ok(!localRedirectRaw.includes("access_token"));
    assert.ok(!localRedirectRaw.includes("refresh_token"));

    const localRedirect = new URL(localRedirectRaw);
    assert.equal(`${localRedirect.origin}${localRedirect.pathname}`, localCallback);
    assert.equal(localRedirect.searchParams.get("state"), clientState);
    const exchangeCode = localRedirect.searchParams.get("exchange_code");
    assert.ok(exchangeCode && exchangeCode.length >= 32);
    assert.equal(env.AUTH_STORE.lastTtls.get(`exchange_code:${exchangeCode}`), 60);

    const exchangeResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: exchangeCode,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      env,
      { now: () => nowMs + 5_000 }
    );
    assert.equal(exchangeResp.status, 200);
    assert.equal(exchangeResp.headers.get("cache-control"), "no-store");
    const tokens = await exchangeResp.json();
    assert.equal(tokens.access_token, "ya29.real-proxy-access-token");
    assert.equal(tokens.refresh_token, "1//real-proxy-refresh-token");
    assert.equal(tokens.expires_in, 3600);
    assert.equal(tokens.token_type, "Bearer");

    const replayResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: exchangeCode,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      env,
      { now: () => nowMs + 6_000 }
    );
    assert.equal(replayResp.status, 400);
  });

  it("rejects wrong PKCE code_verifier and expires exchange_code after 60 seconds", async () => {
    const env = makeEnv();
    const verifier = generateRandomToken(48);
    const wrongVerifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);
    const localCallback = "http://127.0.0.1:8000/auth/callback";

    const stubGoogleFetch = async () =>
      new Response(
        JSON.stringify({
          access_token: "ya29.secret-token",
          refresh_token: "1//secret-refresh",
          expires_in: 3600,
          token_type: "Bearer",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );

    async function mintExchangeCode(nowMs) {
      const loginUrl = new URL("https://auth.colab-agent.workers.dev/auth/login");
      loginUrl.searchParams.set("redirect_uri", localCallback);
      loginUrl.searchParams.set("code_challenge", challenge);
      const loginResp = await handleRequest(new Request(loginUrl.toString()), env, {
        now: () => nowMs,
      });
      const pState = new URL(loginResp.headers.get("location")).searchParams.get("state");
      const cbResp = await handleRequest(
        new Request(
          `https://auth.colab-agent.workers.dev/auth/google/callback?code=c1&state=${encodeURIComponent(pState)}`
        ),
        env,
        { fetchFn: stubGoogleFetch, now: () => nowMs }
      );
      return new URL(cbResp.headers.get("location")).searchParams.get("exchange_code");
    }

    const t0 = 1_700_000_000_000;
    const codeA = await mintExchangeCode(t0);
    const badVerifierResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: codeA,
          code_verifier: wrongVerifier,
          redirect_uri: localCallback,
        }),
      }),
      env,
      { now: () => t0 + 10_000 }
    );
    assert.equal(badVerifierResp.status, 400);

    const retryAfterFail = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: codeA,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      env,
      { now: () => t0 + 11_000 }
    );
    assert.equal(retryAfterFail.status, 400);

    const codeB = await mintExchangeCode(t0);
    const expiredResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: codeB,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      env,
      { now: () => t0 + 61_000 }
    );
    assert.equal(expiredResp.status, 400);
  });

  it("POST /auth/refresh renews access_token server-side using GOOGLE_CLIENT_SECRET", async () => {
    const env = makeEnv();

    const emptyResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: "" }),
      }),
      env
    );
    assert.equal(emptyResp.status, 400);

    const stubRefreshFetch = async (url, init) => {
      assert.equal(String(url), GOOGLE_TOKEN_URL);
      const form = new URLSearchParams(String(init.body));
      assert.equal(form.get("grant_type"), "refresh_token");
      assert.equal(form.get("refresh_token"), "1//stored-refresh-token");
      assert.equal(form.get("client_id"), env.GOOGLE_CLIENT_ID);
      assert.equal(form.get("client_secret"), env.GOOGLE_CLIENT_SECRET);
      return new Response(
        JSON.stringify({
          access_token: "ya29.fresh-renewed-token",
          expires_in: 3599,
          token_type: "Bearer",
          scope: REQUIRED_GOOGLE_SCOPES.join(" "),
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    };

    const okResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: "1//stored-refresh-token" }),
      }),
      env,
      { fetchFn: stubRefreshFetch }
    );
    assert.equal(okResp.status, 200);
    assert.equal(okResp.headers.get("cache-control"), "no-store");
    const data = await okResp.json();
    assert.equal(data.access_token, "ya29.fresh-renewed-token");
    assert.equal(data.expires_in, 3599);
  });

  it("handles OPTIONS preflight without wildcard CORS, enforces 405 Allow header, and returns 502 on upstream network errors", async () => {
    const env = makeEnv();

    const optResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "OPTIONS",
      }),
      env
    );
    assert.equal(optResp.status, 204);
    assert.equal(optResp.headers.get("allow"), "POST, OPTIONS");
    assert.equal(optResp.headers.get("access-control-allow-origin"), null);
    assert.equal(optResp.headers.get("cache-control"), "no-store");

    const badMethodResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "GET",
      }),
      env
    );
    assert.equal(badMethodResp.status, 405);
    assert.equal(badMethodResp.headers.get("allow"), "POST, OPTIONS");

    const failingFetch = async () => {
      throw new Error("Simulated upstream timeout");
    };
    const refreshErrResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: "1//valid-refresh" }),
      }),
      env,
      { fetchFn: failingFetch }
    );
    assert.equal(refreshErrResp.status, 502);
    const errBody = await refreshErrResp.json();
    assert.equal(errBody.error, "google_refresh_upstream_error");
  });
});

describe("Vercel Serverless Zero-DB Stateless AES-256-GCM Cold-Start Flow", () => {
  it("completes /auth/login -> /auth/google/callback -> /auth/exchange across 3 isolated cold-start Vercel invocations with ZERO KV", async () => {
    resetWarmReplayCache();
    const vercelProcessEnv = {
      GOOGLE_CLIENT_ID: "vercel-client-id.apps.googleusercontent.com",
      GOOGLE_CLIENT_SECRET: "vercel-super-secret-client-key-only-in-vercel",
      VERCEL_PROJECT_PRODUCTION_URL: "colab-agent-auth.vercel.app",
    };

    const derivedEnv = buildVercelEnv(vercelProcessEnv);
    assert.equal(detectStoreBackendKind(derivedEnv), "stateless_aes_gcm");
    assert.equal(
      derivedEnv.PUBLIC_CALLBACK_URL,
      "https://colab-agent-auth.vercel.app/auth/google/callback"
    );

    const verifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);
    const clientState = "vercel-csrf-state-789";
    const localCallback = "http://localhost:8000/auth/callback";
    const t0 = 1_750_000_000_000;

    // Cold-Start Instance #1: /api/auth/login (rewritten from /auth/login)
    const loginUrl = new URL("https://colab-agent-auth.vercel.app/api/auth/login");
    loginUrl.searchParams.set("redirect_uri", localCallback);
    loginUrl.searchParams.set("code_challenge", challenge);
    loginUrl.searchParams.set("code_challenge_method", "S256");
    loginUrl.searchParams.set("state", clientState);

    const loginResp = await forwardToAuthProxy(
      new Request(loginUrl.toString()),
      "/auth/login",
      { now: () => t0, replayCache: new Map() },
      vercelProcessEnv
    );
    assert.equal(loginResp.status, 302);
    const googleUrl = new URL(loginResp.headers.get("location"));
    assert.equal(
      googleUrl.searchParams.get("redirect_uri"),
      "https://colab-agent-auth.vercel.app/auth/google/callback"
    );
    const encryptedProxyState = googleUrl.searchParams.get("state");
    assert.ok(encryptedProxyState && encryptedProxyState.startsWith("v1."));

    // Cold-Start Instance #2: /api/auth/google/callback (fresh empty replayCache!)
    const stubGoogleFetch = async (url, init) => {
      assert.equal(String(url), GOOGLE_TOKEN_URL);
      const form = new URLSearchParams(String(init.body));
      assert.equal(
        form.get("redirect_uri"),
        "https://colab-agent-auth.vercel.app/auth/google/callback"
      );
      return new Response(
        JSON.stringify({
          access_token: "ya29.vercel-confidential-access-token",
          refresh_token: "1//vercel-confidential-refresh-token",
          expires_in: 3600,
          token_type: "Bearer",
          scope: REQUIRED_GOOGLE_SCOPES.join(" "),
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    };

    const callbackResp = await forwardToAuthProxy(
      new Request(
        `https://colab-agent-auth.vercel.app/api/auth/google/callback?code=g-code-vercel&state=${encodeURIComponent(encryptedProxyState)}`
      ),
      "/auth/google/callback",
      { fetchFn: stubGoogleFetch, now: () => t0 + 4_000, replayCache: new Map() },
      vercelProcessEnv
    );
    assert.equal(callbackResp.status, 302);
    const localRedirectRaw = callbackResp.headers.get("location");
    assert.ok(localRedirectRaw);

    // CRITICAL: Plaintext Google access/refresh tokens MUST NEVER appear in URL or envelope!
    assert.ok(!localRedirectRaw.includes("ya29."));
    assert.ok(!localRedirectRaw.includes("vercel-confidential-access-token"));
    assert.ok(!localRedirectRaw.includes("vercel-confidential-refresh-token"));

    const localRedirect = new URL(localRedirectRaw);
    assert.equal(localRedirect.searchParams.get("state"), clientState);
    const encryptedExchangeCode = localRedirect.searchParams.get("exchange_code");
    assert.ok(encryptedExchangeCode && encryptedExchangeCode.startsWith("v1."));
    assert.ok(!encryptedExchangeCode.includes("ya29."));

    // Cold-Start Instance #3: /api/auth/exchange (fresh empty replayCache!)
    const instance3ReplayCache = new Map();
    const exchangeResp = await forwardToAuthProxy(
      new Request("https://colab-agent-auth.vercel.app/api/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: encryptedExchangeCode,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      "/auth/exchange",
      { now: () => t0 + 10_000, replayCache: instance3ReplayCache },
      vercelProcessEnv
    );
    assert.equal(exchangeResp.status, 200);
    const tokens = await exchangeResp.json();
    assert.equal(tokens.access_token, "ya29.vercel-confidential-access-token");
    assert.equal(tokens.refresh_token, "1//vercel-confidential-refresh-token");

    // Warm-instance replay on Instance #3 MUST be blocked via JTI cache
    const warmReplayResp = await forwardToAuthProxy(
      new Request("https://colab-agent-auth.vercel.app/api/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: encryptedExchangeCode,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      "/auth/exchange",
      { now: () => t0 + 11_000, replayCache: instance3ReplayCache },
      vercelProcessEnv
    );
    assert.equal(warmReplayResp.status, 400);

    // Direct Vercel /api/health handler sanity check
    const healthResp = await vercelHealthGet(
      new Request("https://colab-agent-auth.vercel.app/api/health")
    );
    assert.equal(healthResp.status, 200);
    assert.deepEqual(await healthResp.json(), {
      ok: true,
      service: "colab-agent-auth-proxy",
    });
  });

  it("rejects tampered AES-256-GCM envelope, expired 60s TTL, and wrong PKCE verifier in Stateless Vercel mode", async () => {
    const vercelProcessEnv = {
      GOOGLE_CLIENT_ID: "vercel-client-id.apps.googleusercontent.com",
      GOOGLE_CLIENT_SECRET: "vercel-super-secret-client-key-only-in-vercel",
      VERCEL_URL: "preview-colab-auth.vercel.app",
    };

    const verifier = generateRandomToken(48);
    const wrongVerifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);
    const localCallback = "http://localhost:8000/auth/callback";
    const t0 = 1_750_000_000_000;

    const stubGoogleFetch = async () =>
      new Response(
        JSON.stringify({
          access_token: "ya29.tamper-test-token",
          refresh_token: "1//tamper-test-refresh",
          expires_in: 3600,
          token_type: "Bearer",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );

    async function mintStatelessExchangeCode(nowMs) {
      const loginUrl = new URL("https://preview-colab-auth.vercel.app/auth/login");
      loginUrl.searchParams.set("redirect_uri", localCallback);
      loginUrl.searchParams.set("code_challenge", challenge);
      const loginResp = await forwardToAuthProxy(
        new Request(loginUrl.toString()),
        "/auth/login",
        { now: () => nowMs, replayCache: new Map() },
        vercelProcessEnv
      );
      const pState = new URL(loginResp.headers.get("location")).searchParams.get("state");
      const cbResp = await forwardToAuthProxy(
        new Request(
          `https://preview-colab-auth.vercel.app/auth/google/callback?code=c2&state=${encodeURIComponent(pState)}`
        ),
        "/auth/google/callback",
        { fetchFn: stubGoogleFetch, now: () => nowMs, replayCache: new Map() },
        vercelProcessEnv
      );
      return new URL(cbResp.headers.get("location")).searchParams.get("exchange_code");
    }

    // 1. Tampered ciphertext MUST return 400 (flip first ciphertext char to guarantee byte change)
    const code1 = await mintStatelessExchangeCode(t0);
    const parts = code1.split(".");
    const flippedFirstChar = parts[2].startsWith("A") ? "B" : "A";
    const tampered = `${parts[0]}.${parts[1]}.${flippedFirstChar}${parts[2].slice(1)}`;

    const tamperedResp = await forwardToAuthProxy(
      new Request("https://preview-colab-auth.vercel.app/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: tampered,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      "/auth/exchange",
      { now: () => t0 + 5_000, replayCache: new Map() },
      vercelProcessEnv
    );
    assert.equal(tamperedResp.status, 400);

    // 2. Expired after 61 seconds (> 60s TTL) MUST return 400
    const code2 = await mintStatelessExchangeCode(t0);
    const expiredResp = await forwardToAuthProxy(
      new Request("https://preview-colab-auth.vercel.app/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: code2,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      "/auth/exchange",
      { now: () => t0 + 61_000, replayCache: new Map() },
      vercelProcessEnv
    );
    assert.equal(expiredResp.status, 400);

    // 3. Wrong PKCE code_verifier MUST return 400
    const code3 = await mintStatelessExchangeCode(t0);
    const wrongPkceResp = await forwardToAuthProxy(
      new Request("https://preview-colab-auth.vercel.app/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: code3,
          code_verifier: wrongVerifier,
          redirect_uri: localCallback,
        }),
      }),
      "/auth/exchange",
      { now: () => t0 + 5_000, replayCache: new Map() },
      vercelProcessEnv
    );
    assert.equal(wrongPkceResp.status, 400);
  });

  it("supports Tier-2 Upstash / Vercel KV REST API with atomic SET EX + GETDEL", async () => {
    const kvBacking = new Map();
    const restUrl = "https://upstash-mock.vercel-storage.com";
    const restToken = "upstash-secret-bearer";

    const stubFetch = async (url, init) => {
      if (String(url) === restUrl) {
        assert.equal(init.headers.Authorization, `Bearer ${restToken}`);
        const cmd = JSON.parse(String(init.body));
        if (cmd[0] === "SET") {
          kvBacking.set(cmd[1], cmd[2]);
          return new Response(JSON.stringify({ result: "OK" }), { status: 200 });
        }
        if (cmd[0] === "GETDEL") {
          const val = kvBacking.has(cmd[1]) ? kvBacking.get(cmd[1]) : null;
          kvBacking.delete(cmd[1]);
          return new Response(JSON.stringify({ result: val }), { status: 200 });
        }
      }
      if (String(url) === GOOGLE_TOKEN_URL) {
        return new Response(
          JSON.stringify({
            access_token: "ya29.upstash-token",
            refresh_token: "1//upstash-refresh",
            expires_in: 3600,
            token_type: "Bearer",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response("Not Found", { status: 404 });
    };

    const upstashEnv = {
      GOOGLE_CLIENT_ID: "upstash-client-id.apps.googleusercontent.com",
      GOOGLE_CLIENT_SECRET: "upstash-client-secret",
      KV_REST_API_URL: restUrl,
      KV_REST_API_TOKEN: restToken,
      VERCEL_PROJECT_PRODUCTION_URL: "colab-upstash.vercel.app",
    };
    assert.equal(detectStoreBackendKind(buildVercelEnv(upstashEnv)), "upstash_rest_kv");

    const verifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);
    const localCallback = "http://localhost:8000/auth/callback";
    const t0 = 1_750_000_000_000;

    const loginUrl = new URL("https://colab-upstash.vercel.app/auth/login");
    loginUrl.searchParams.set("redirect_uri", localCallback);
    loginUrl.searchParams.set("code_challenge", challenge);
    const loginResp = await forwardToAuthProxy(
      new Request(loginUrl.toString()),
      "/auth/login",
      { fetchFn: stubFetch, now: () => t0 },
      upstashEnv
    );
    const pState = new URL(loginResp.headers.get("location")).searchParams.get("state");

    const cbResp = await forwardToAuthProxy(
      new Request(
        `https://colab-upstash.vercel.app/auth/google/callback?code=c3&state=${encodeURIComponent(pState)}`
      ),
      "/auth/google/callback",
      { fetchFn: stubFetch, now: () => t0 + 1_000 },
      upstashEnv
    );
    const exCode = new URL(cbResp.headers.get("location")).searchParams.get("exchange_code");

    const okResp = await forwardToAuthProxy(
      new Request("https://colab-upstash.vercel.app/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: exCode,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      "/auth/exchange",
      { fetchFn: stubFetch, now: () => t0 + 2_000 },
      upstashEnv
    );
    assert.equal(okResp.status, 200);
    assert.equal((await okResp.json()).access_token, "ya29.upstash-token");

    // Atomic GETDEL consumed the key -> replay MUST return 400
    const replayResp = await forwardToAuthProxy(
      new Request("https://colab-upstash.vercel.app/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: exCode,
          code_verifier: verifier,
          redirect_uri: localCallback,
        }),
      }),
      "/auth/exchange",
      { fetchFn: stubFetch, now: () => t0 + 3_000 },
      upstashEnv
    );
    assert.equal(replayResp.status, 400);
  });

  it("redirects ?error=access_denied back to validated redirect_uri, does not fabricate missing scope, and canonicalizes exchange redirect_uri", async () => {
    const env = makeEnv();
    const verifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);
    const clientState = "client-error-state-42";
    const localCallback = "http://localhost:8000/auth/callback";
    const t0 = 1_760_000_000_000;

    // 1. Start login and receive Google ?error=access_denied with valid state
    const loginUrl = new URL("https://auth.colab-agent.workers.dev/auth/login");
    loginUrl.searchParams.set("redirect_uri", localCallback);
    loginUrl.searchParams.set("code_challenge", challenge);
    loginUrl.searchParams.set("state", clientState);
    const loginResp = await handleRequest(new Request(loginUrl.toString()), env, {
      now: () => t0,
    });
    assert.equal(loginResp.status, 302);
    assert.equal(
      loginResp.headers.get("strict-transport-security"),
      "max-age=63072000; includeSubDomains"
    );
    const proxyState = new URL(loginResp.headers.get("location")).searchParams.get("state");

    const errorCallbackResp = await handleRequest(
      new Request(
        `https://auth.colab-agent.workers.dev/auth/google/callback?error=access_denied&state=${encodeURIComponent(proxyState)}`
      ),
      env,
      { now: () => t0 + 1_000 }
    );
    assert.equal(errorCallbackResp.status, 302);
    const errLoc = new URL(errorCallbackResp.headers.get("location"));
    assert.equal(`${errLoc.origin}${errLoc.pathname}`, localCallback);
    assert.equal(errLoc.searchParams.get("error"), "access_denied");
    assert.equal(errLoc.searchParams.get("state"), clientState);

    // proxyState was consumed on error redirect -> replay returns safe JSON 400
    const replayErrorResp = await handleRequest(
      new Request(
        `https://auth.colab-agent.workers.dev/auth/google/callback?error=access_denied&state=${encodeURIComponent(proxyState)}`
      ),
      env,
      { now: () => t0 + 2_000 }
    );
    assert.equal(replayErrorResp.status, 400);
    assert.equal((await replayErrorResp.json()).error, "google_oauth_error");

    // 2. Missing state on ?error=access_denied returns safe JSON 400
    const noStateErrResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/google/callback?error=access_denied"),
      env,
      { now: () => t0 + 2_000 }
    );
    assert.equal(noStateErrResp.status, 400);
    assert.equal((await noStateErrResp.json()).error, "google_oauth_error");

    // 3. Exchange canonicalizes uppercase hostname and preserves empty scope (no fabrication)
    const login2 = await handleRequest(new Request(loginUrl.toString()), env, {
      now: () => t0 + 3_000,
    });
    const proxyState2 = new URL(login2.headers.get("location")).searchParams.get("state");
    const stubNoScopeFetch = async () =>
      new Response(
        JSON.stringify({
          access_token: "ya29.no-scope-token",
          refresh_token: "1//no-scope-refresh",
          expires_in: 3600,
          token_type: "Bearer",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    const cb2 = await handleRequest(
      new Request(
        `https://auth.colab-agent.workers.dev/auth/google/callback?code=c-noscope&state=${encodeURIComponent(proxyState2)}`
      ),
      env,
      { fetchFn: stubNoScopeFetch, now: () => t0 + 4_000 }
    );
    const exCode2 = new URL(cb2.headers.get("location")).searchParams.get("exchange_code");

    const exchangeCanonicalResp = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: exCode2,
          code_verifier: verifier,
          redirect_uri: "HTTP://LOCALHOST:8000/auth/callback",
        }),
      }),
      env,
      { now: () => t0 + 5_000 }
    );
    assert.equal(exchangeCanonicalResp.status, 200);
    const exBody = await exchangeCanonicalResp.json();
    assert.equal(exBody.scope, "");
  });

  it("routes VERCEL_ENV=preview callbacks via VERCEL_URL and enforces strict 43-char PKCE & key length", async () => {
    const previewEnv = buildVercelEnv({
      VERCEL_ENV: "preview",
      VERCEL_PROJECT_PRODUCTION_URL: "prod-auth.vercel.app",
      VERCEL_URL: "preview-branch-123.vercel.app",
      GOOGLE_CLIENT_ID: "cid",
      GOOGLE_CLIENT_SECRET: "csecret-at-least-16-bytes",
    });
    assert.equal(
      previewEnv.PUBLIC_CALLBACK_URL,
      "https://preview-branch-123.vercel.app/auth/google/callback"
    );

    const prodEnv = buildVercelEnv({
      VERCEL_ENV: "production",
      VERCEL_PROJECT_PRODUCTION_URL: "prod-auth.vercel.app",
      VERCEL_URL: "preview-branch-123.vercel.app",
      GOOGLE_CLIENT_ID: "cid",
      GOOGLE_CLIENT_SECRET: "csecret-at-least-16-bytes",
    });
    assert.equal(
      prodEnv.PUBLIC_CALLBACK_URL,
      "https://prod-auth.vercel.app/auth/google/callback"
    );

    // Non-43-char PKCE challenge MUST be rejected
    const badChallengeResp = await handleRequest(
      new Request(
        `https://auth.colab-agent.workers.dev/auth/login?redirect_uri=http%3A%2F%2Flocalhost%3A8000%2Fauth%2Fcallback&code_challenge=${"A".repeat(44)}&code_challenge_method=S256`
      ),
      makeEnv()
    );
    assert.equal(badChallengeResp.status, 400);

    // Explicit AUTH_PROXY_ENCRYPTION_KEY shorter than 16 bytes MUST be rejected
    await assert.rejects(
      () =>
        issueProxyStateToken(
          { AUTH_PROXY_ENCRYPTION_KEY: "too-short" },
          { redirect_uri: "http://localhost:8000/auth/callback", code_challenge: "A".repeat(43) }
        ),
      /at least 16 bytes/
    );

    // Warm replay cache caps at MAX_WARM_CONSUMED_JTIS with oldest-entry eviction
    assert.equal(MAX_WARM_CONSUMED_JTIS, 10_000);
    const fullCache = new Map();
    const t0 = 1_760_000_000_000;
    for (let i = 0; i < MAX_WARM_CONSUMED_JTIS; i += 1) {
      fullCache.set(`old-jti-${i}`, t0 + 60_000);
    }
    const statelessEnv = { AUTH_PROXY_ENCRYPTION_KEY: "0123456789abcdef0123456789abcdef" };
    const tok = await issueProxyStateToken(
      statelessEnv,
      { redirect_uri: "http://localhost:8000/auth/callback", code_challenge: "A".repeat(43) },
      { nowMs: t0 }
    );
    const redeemed = await redeemProxyStateToken(statelessEnv, tok, {
      nowMs: t0 + 1_000,
      replayCache: fullCache,
    });
    assert.ok(redeemed);
    assert.equal(fullCache.size, MAX_WARM_CONSUMED_JTIS);
    assert.equal(fullCache.has("old-jti-0"), false);
  });

  it("hardens rate limiting (Vercel/Cloudflare client key, LRU recency, callback & exchange routes)", async () => {
    resetRateLimitCache();
    const t0 = 1_770_000_000_000;
    const vercelEnv = {
      GOOGLE_CLIENT_ID: "cid",
      GOOGLE_CLIENT_SECRET: "csecret-at-least-16-bytes",
      VERCEL_PROJECT_PRODUCTION_URL: "colab-agent-auth.vercel.app",
    };

    // 1. On Vercel, spoofed cf-connecting-ip + cf-ray are ignored in favor of x-vercel-forwarded-for / x-real-ip
    for (let i = 0; i < RATE_LIMIT_MAX_REQUESTS; i += 1) {
      const resp = await forwardToAuthProxy(
        new Request("https://colab-agent-auth.vercel.app/api/auth/google/callback", {
          headers: {
            "x-vercel-forwarded-for": "203.0.113.10",
            "cf-connecting-ip": `198.51.100.${i}`,
            "cf-ray": "spoofed-ray",
          },
        }),
        "/auth/google/callback",
        { now: () => t0 + i },
        vercelEnv
      );
      assert.equal(resp.status, 400);
    }
    const cbLimited = await forwardToAuthProxy(
      new Request("https://colab-agent-auth.vercel.app/api/auth/google/callback", {
        headers: {
          "x-vercel-forwarded-for": "203.0.113.10",
          "cf-connecting-ip": "198.51.100.250",
          "cf-ray": "spoofed-ray",
        },
      }),
      "/auth/google/callback",
      { now: () => t0 + 100 },
      vercelEnv
    );
    assert.equal(cbLimited.status, 429);
    assert.equal(cbLimited.headers.get("retry-after"), "60");

    // Different real Vercel IP is NOT rate-limited
    const otherIpCb = await forwardToAuthProxy(
      new Request("https://colab-agent-auth.vercel.app/api/auth/google/callback", {
        headers: {
          "x-real-ip": "203.0.113.11",
          "cf-connecting-ip": "198.51.100.250",
        },
      }),
      "/auth/google/callback",
      { now: () => t0 + 101 },
      vercelEnv
    );
    assert.equal(otherIpCb.status, 400);

    // 2. /auth/exchange is also rate-limited
    resetRateLimitCache();
    const cfEnv = makeEnv();
    for (let i = 0; i < RATE_LIMIT_MAX_REQUESTS; i += 1) {
      const exResp = await handleRequest(
        new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
          method: "POST",
          headers: {
            "cf-connecting-ip": "192.0.2.55",
            "Content-Type": "application/json",
          },
          body: "{}",
        }),
        cfEnv,
        { now: () => t0 + i }
      );
      assert.equal(exResp.status, 400);
    }
    const exLimited = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: {
          "cf-connecting-ip": "192.0.2.55",
          "Content-Type": "application/json",
        },
        body: "{}",
      }),
      cfEnv,
      { now: () => t0 + 100 }
    );
    assert.equal(exLimited.status, 429);

    // 3. Without CF-Ray or AUTH_STORE, cf-connecting-ip is NOT trusted
    resetRateLimitCache();
    const bareStatelessEnv = {
      GOOGLE_CLIENT_ID: "cid",
      GOOGLE_CLIENT_SECRET: "csecret-at-least-16-bytes",
    };
    for (let i = 0; i < RATE_LIMIT_MAX_REQUESTS; i += 1) {
      await handleRequest(
        new Request("https://auth.example.com/auth/exchange", {
          method: "POST",
          headers: {
            "cf-connecting-ip": `198.51.100.${i}`,
            "x-real-ip": "203.0.113.77",
            "Content-Type": "application/json",
          },
          body: "{}",
        }),
        bareStatelessEnv,
        { now: () => t0 + i }
      );
    }
    const genericLimited = await handleRequest(
      new Request("https://auth.example.com/auth/exchange", {
        method: "POST",
        headers: {
          "cf-connecting-ip": "198.51.100.254",
          "x-real-ip": "203.0.113.77",
          "Content-Type": "application/json",
        },
        body: "{}",
      }),
      bareStatelessEnv,
      { now: () => t0 + 100 }
    );
    assert.equal(genericLimited.status, 429);

    // 4. LRU recency refresh keeps active key from being evicted when capacity is full
    resetRateLimitCache();
    for (let i = 0; i < MAX_RATE_LIMIT_KEYS; i += 1) {
      await handleRequest(
        new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
          method: "POST",
          headers: { "cf-connecting-ip": `10.0.${Math.floor(i / 250)}.${i % 250}` },
          body: "{}",
        }),
        cfEnv,
        { now: () => t0 }
      );
    }
    // Hit ip-0 59 more times (total 60) -> moves ip-0 to MRU, while ip-1 stays LRU
    for (let j = 1; j < RATE_LIMIT_MAX_REQUESTS; j += 1) {
      const r = await handleRequest(
        new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
          method: "POST",
          headers: { "cf-connecting-ip": "10.0.0.0" },
          body: "{}",
        }),
        cfEnv,
        { now: () => t0 + j }
      );
      assert.equal(r.status, 400);
    }
    // Insert a brand-new key -> must evict 10.0.0.1 (LRU), NOT 10.0.0.0 (MRU)
    await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "cf-connecting-ip": "172.16.0.1" },
        body: "{}",
      }),
      cfEnv,
      { now: () => t0 + 100 }
    );
    // 10.0.0.0 must still have its 60-hit bucket and immediately return 429 on 61st hit
    const mruPreserved = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "cf-connecting-ip": "10.0.0.0" },
        body: "{}",
      }),
      cfEnv,
      { now: () => t0 + 101 }
    );
    assert.equal(mruPreserved.status, 429);
    resetRateLimitCache();
  });

  it("enforces >= 16-byte fallback secret, fail-closed !jti, sanitized store errors, and strict vercel.json CSP", async () => {
    resetRateLimitCache();
    // 1. Short fallback GOOGLE_CLIENT_SECRET (< 16 bytes) rejected in pre-check AND store.ts
    const shortSecretEnv = {
      GOOGLE_CLIENT_ID: "cid",
      GOOGLE_CLIENT_SECRET: "short-secret",
    };
    const verifier = generateRandomToken(48);
    const challenge = await computeS256CodeChallenge(verifier);
    const loginShortResp = await handleRequest(
      new Request(
        `https://auth.example.com/auth/login?redirect_uri=http%3A%2F%2Flocalhost%3A8000%2Fauth%2Fcallback&code_challenge=${challenge}`
      ),
      shortSecretEnv
    );
    assert.equal(loginShortResp.status, 503);
    assert.equal((await loginShortResp.json()).error, "server_misconfigured");

    const exchangeShortResp = await handleRequest(
      new Request("https://auth.example.com/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: "v1.abc.def",
          code_verifier: verifier,
          redirect_uri: "http://localhost:8000/auth/callback",
        }),
      }),
      shortSecretEnv
    );
    assert.equal(exchangeShortResp.status, 503);

    await assert.rejects(
      () =>
        issueProxyStateToken(shortSecretEnv, {
          redirect_uri: "http://localhost:8000/auth/callback",
          code_challenge: challenge,
        }),
      /at least 16 bytes/
    );

    // 2. Missing jti in AES-256-GCM envelope MUST fail closed
    const secret = "0123456789abcdef0123456789abcdef";
    const statelessEnv = { AUTH_PROXY_ENCRYPTION_KEY: secret };
    const t0 = 1_770_000_000_000;
    const noJtiState = await encryptEnvelope(
      {
        redirect_uri: "http://localhost:8000/auth/callback",
        code_challenge: challenge,
        created_at: t0,
        expires_at: t0 + 60_000,
      },
      secret,
      "proxy_state"
    );
    assert.equal(
      await redeemProxyStateToken(statelessEnv, noJtiState, {
        nowMs: t0 + 1_000,
        replayCache: new Map(),
      }),
      null
    );

    const noJtiExchange = await encryptEnvelope(
      {
        access_token: "ya29.tok",
        expires_in: 3600,
        token_type: "Bearer",
        scope: "",
        code_challenge: challenge,
        redirect_uri: "http://localhost:8000/auth/callback",
        created_at: t0,
        expires_at: t0 + 60_000,
      },
      secret,
      "exchange_code"
    );
    assert.equal(
      await redeemExchangeCodeToken(statelessEnv, noJtiExchange, {
        nowMs: t0 + 1_000,
        replayCache: new Map(),
      }),
      null
    );

    // 3. Failing KV store returns sanitized 503 errorResponse with securityHeaders
    const brokenStore = {
      async get() {
        throw new Error("SECRET_KV_INTERNAL_URL_LEAK");
      },
      async put() {
        throw new Error("SECRET_KV_INTERNAL_URL_LEAK");
      },
      async delete() {
        throw new Error("SECRET_KV_INTERNAL_URL_LEAK");
      },
    };
    const brokenEnv = makeEnv({ AUTH_STORE: brokenStore });
    const loginErr = await handleRequest(
      new Request(
        `https://auth.colab-agent.workers.dev/auth/login?redirect_uri=http%3A%2F%2Flocalhost%3A8000%2Fauth%2Fcallback&code_challenge=${challenge}`
      ),
      brokenEnv
    );
    assert.equal(loginErr.status, 503);
    assert.equal(loginErr.headers.get("cache-control"), "no-store");
    assert.equal(loginErr.headers.get("x-content-type-options"), "nosniff");
    const loginErrBody = await loginErr.json();
    assert.equal(loginErrBody.error, "auth_state_store_error");
    assert.ok(!JSON.stringify(loginErrBody).includes("SECRET_KV_INTERNAL_URL_LEAK"));

    const exErr = await handleRequest(
      new Request("https://auth.colab-agent.workers.dev/auth/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          exchange_code: "some-code",
          code_verifier: verifier,
          redirect_uri: "http://localhost:8000/auth/callback",
        }),
      }),
      brokenEnv
    );
    assert.equal(exErr.status, 503);
    assert.equal(exErr.headers.get("cache-control"), "no-store");
    assert.equal((await exErr.json()).error, "auth_state_store_error");

    // 4. Static CSP in vercel.json includes strict directives
    const vercelConfig = JSON.parse(
      readFileSync(new URL("../vercel.json", import.meta.url), "utf8")
    );
    const rootHeaders = vercelConfig.headers.find((h) => h.source === "/(.*)").headers;
    const csp = rootHeaders.find((h) => h.key === "Content-Security-Policy").value;
    for (const directive of [
      "script-src 'none'",
      "object-src 'none'",
      "base-uri 'none'",
      "form-action 'none'",
    ]) {
      assert.ok(csp.includes(directive), `CSP missing directive: ${directive}`);
    }
  });
});
