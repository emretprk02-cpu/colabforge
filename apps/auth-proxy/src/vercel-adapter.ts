import { type Env, type HandlerDeps, handleRequest } from "./index.js";

type ProcessEnvMap = Record<string, string | undefined>;

function readProcessEnv(): ProcessEnvMap {
  const proc = (globalThis as { process?: { env?: ProcessEnvMap } }).process;
  return proc?.env ?? {};
}

function normalizeVercelHost(rawHost: string): string {
  return rawHost
    .trim()
    .replace(/^https?:\/\//i, "")
    .replace(/\/+$/, "");
}

/**
 * Build Auth Proxy Env from Vercel Serverless `process.env`.
 * If PUBLIC_CALLBACK_URL is omitted, derives:
 *   - Production (`VERCEL_ENV === "production"`): `VERCEL_PROJECT_PRODUCTION_URL || VERCEL_URL`
 *   - Preview / non-production: `VERCEL_URL`
 * (falling back to the incoming request origin when running locally).
 */
export function buildVercelEnv(rawEnv: ProcessEnvMap = readProcessEnv()): Env {
  let publicCallbackUrl = rawEnv.PUBLIC_CALLBACK_URL?.trim();
  if (!publicCallbackUrl) {
    const vercelEnv = rawEnv.VERCEL_ENV?.trim();
    const isProduction = vercelEnv === "production";
    const vercelHost = isProduction
      ? rawEnv.VERCEL_PROJECT_PRODUCTION_URL?.trim() || rawEnv.VERCEL_URL?.trim()
      : rawEnv.VERCEL_URL?.trim() ||
        (vercelEnv === undefined ? rawEnv.VERCEL_PROJECT_PRODUCTION_URL?.trim() : undefined);
    if (vercelHost) {
      publicCallbackUrl = `https://${normalizeVercelHost(vercelHost)}/auth/google/callback`;
    }
  }

  return {
    GOOGLE_CLIENT_ID: rawEnv.GOOGLE_CLIENT_ID?.trim() ?? "",
    GOOGLE_CLIENT_SECRET: rawEnv.GOOGLE_CLIENT_SECRET?.trim() ?? "",
    PUBLIC_CALLBACK_URL: publicCallbackUrl || undefined,
    ALLOWED_REDIRECT_URIS: rawEnv.ALLOWED_REDIRECT_URIS?.trim() || undefined,
    KV_REST_API_URL: rawEnv.KV_REST_API_URL?.trim() || undefined,
    KV_REST_API_TOKEN: rawEnv.KV_REST_API_TOKEN?.trim() || undefined,
    AUTH_PROXY_ENCRYPTION_KEY: rawEnv.AUTH_PROXY_ENCRYPTION_KEY?.trim() || undefined,
    VERCEL: rawEnv.VERCEL?.trim() || "1",
  };
}

/**
 * Forward a Vercel Web Fetch API Request to the unified Auth Proxy handler,
 * normalizing rewritten `/api/...` paths to their canonical public route path.
 */
export async function forwardToAuthProxy(
  request: Request,
  canonicalPath: string,
  deps: HandlerDeps = {},
  rawEnv?: ProcessEnvMap
): Promise<Response> {
  const env = buildVercelEnv(rawEnv);
  const incomingUrl = new URL(request.url);
  if (incomingUrl.pathname === canonicalPath) {
    return handleRequest(request, env, deps);
  }

  const rewrittenUrl = new URL(incomingUrl.toString());
  rewrittenUrl.pathname = canonicalPath;
  const method = request.method.toUpperCase();
  const hasBody = method !== "GET" && method !== "HEAD" && method !== "OPTIONS";

  const forwardedRequest = new Request(rewrittenUrl.toString(), {
    method,
    headers: request.headers,
    body: hasBody ? request.body : undefined,
    ...(hasBody ? { duplex: "half" as const } : {}),
  });

  return handleRequest(forwardedRequest, env, deps);
}
