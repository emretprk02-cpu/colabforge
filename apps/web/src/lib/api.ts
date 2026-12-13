import {
  API_ROUTES,
  type ColabSubscriptionResponse,
  type CompatibleModelsResponse,
  type ExternalRuntimeInfo,
  type ExternalRuntimesResponse,
  type HeartbeatRequest,
  type HeartbeatResponse,
  type HeartbeatSource,
  type LogoutResponse,
  type ModelDeployRequest,
  type ModelDeployResponse,
  type NotebookContentResponse,
  type NotebookListResponse,
  type OAuthLoginUrlResponse,
  type RuntimeSpecsResponse,
  type RuntimeStartRequest,
  type RuntimeStatusResponse,
  type RuntimeStopResponse,
  type TokenRefreshResponse,
  type UserProfile,
} from "@/types/agent";

const DEFAULT_API_URL = "http://localhost:8000";
const DEFAULT_WS_URL = "ws://localhost:8000/ws/agent";
const REFRESH_COOLDOWN_MS = 2000;

const NO_REFRESH_AUTH_PATHS = new Set<string>([
  API_ROUTES.AUTH_REFRESH,
  API_ROUTES.AUTH_LOGIN,
  API_ROUTES.AUTH_LOGOUT,
  API_ROUTES.AUTH_CALLBACK,
]);

function isLoopbackHost(hostname: string): boolean {
  const normalized = hostname.toLowerCase();
  return (
    normalized === "localhost" ||
    normalized === "127.0.0.1" ||
    normalized === "[::1]" ||
    normalized === "::1"
  );
}

function alignLoopbackUrl(rawUrl: string): string {
  if (typeof window === "undefined") {
    return rawUrl;
  }
  try {
    const parsed = new URL(rawUrl);
    const pageHost = window.location.hostname;
    const targetHost = parsed.hostname;
    if (isLoopbackHost(pageHost) && isLoopbackHost(targetHost)) {
      const formattedPageHost = pageHost === "::1" ? "[::1]" : pageHost;
      if (formattedPageHost.toLowerCase() !== targetHost.toLowerCase()) {
        parsed.hostname = formattedPageHost;
        return parsed.toString();
      }
    }
    return rawUrl;
  } catch {
    return rawUrl;
  }
}

export function getApiBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL?.trim();
  const base = configured && configured.length > 0 ? configured : DEFAULT_API_URL;
  return alignLoopbackUrl(base).replace(/\/+$/, "");
}

export function getWsAgentUrl(): string {
  const configuredWs = process.env.NEXT_PUBLIC_WS_URL?.trim();
  if (configuredWs && configuredWs.length > 0) {
    return alignLoopbackUrl(configuredWs);
  }

  const configuredApi = process.env.NEXT_PUBLIC_API_URL?.trim();
  if (configuredApi && configuredApi.length > 0) {
    const cleanApi = configuredApi.replace(/\/+$/, "");
    if (cleanApi.startsWith("https://")) {
      return alignLoopbackUrl(
        `wss://${cleanApi.slice("https://".length)}${API_ROUTES.WS_AGENT}`
      );
    }
    if (cleanApi.startsWith("http://")) {
      return alignLoopbackUrl(
        `ws://${cleanApi.slice("http://".length)}${API_ROUTES.WS_AGENT}`
      );
    }
  }

  return alignLoopbackUrl(DEFAULT_WS_URL);
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly code?: string;
  readonly externalRuntimes?: ExternalRuntimeInfo[];

  constructor(
    status: number,
    detail: string,
    options?: {
      code?: string;
      externalRuntimes?: ExternalRuntimeInfo[];
    }
  ) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.code = options?.code;
    this.externalRuntimes = options?.externalRuntimes;
  }
}

interface ParsedErrorDetail {
  detail: string;
  code?: string;
  externalRuntimes?: ExternalRuntimeInfo[];
}

async function parseErrorDetail(response: Response): Promise<ParsedErrorDetail> {
  const fallback = response.statusText || `HTTP ${response.status}`;
  try {
    const data = (await response.json()) as {
      detail?: unknown;
      message?: unknown;
    };
    if (typeof data.detail === "string" && data.detail.trim().length > 0) {
      return { detail: data.detail };
    }
    if (
      data.detail !== null &&
      typeof data.detail === "object" &&
      !Array.isArray(data.detail)
    ) {
      const obj = data.detail as Record<string, unknown>;
      const code =
        typeof obj.code === "string" && obj.code.trim().length > 0
          ? obj.code
          : undefined;
      const msg =
        typeof obj.message === "string" && obj.message.trim().length > 0
          ? obj.message
          : typeof data.message === "string" && data.message.trim().length > 0
            ? data.message
            : fallback;
      const externalRuntimes = Array.isArray(obj.external_runtimes)
        ? (obj.external_runtimes as ExternalRuntimeInfo[])
        : undefined;
      return {
        detail: msg,
        code,
        externalRuntimes,
      };
    }
    if (typeof data.message === "string" && data.message.trim().length > 0) {
      return { detail: data.message };
    }
    if (Array.isArray(data.detail)) {
      const first = data.detail[0] as { msg?: string } | undefined;
      if (first?.msg) {
        return { detail: first.msg };
      }
    }
  } catch {
    // Non-JSON error body
  }
  return { detail: fallback };
}

let refreshInFlightPromise: Promise<TokenRefreshResponse> | null = null;
let lastRefreshSuccess: { response: TokenRefreshResponse; at: number } | null =
  null;

function ensureTokenRefreshed(): Promise<TokenRefreshResponse> {
  const now = Date.now();
  if (
    lastRefreshSuccess &&
    lastRefreshSuccess.response.ok &&
    now - lastRefreshSuccess.at < REFRESH_COOLDOWN_MS
  ) {
    return Promise.resolve(lastRefreshSuccess.response);
  }
  if (!refreshInFlightPromise) {
    refreshInFlightPromise = apiFetch<TokenRefreshResponse>(
      API_ROUTES.AUTH_REFRESH,
      { method: "POST" }
    )
      .then((res) => {
        if (res.ok) {
          lastRefreshSuccess = { response: res, at: Date.now() };
        }
        return res;
      })
      .finally(() => {
        refreshInFlightPromise = null;
      });
  }
  return refreshInFlightPromise;
}

function hasAuthorityAtSign(rawUrl: string): boolean {
  const schemeEnd = rawUrl.indexOf("://");
  if (schemeEnd < 0) return false;
  const afterScheme = rawUrl.slice(schemeEnd + 3);
  const authorityEnd = afterScheme.search(/[/?#]/);
  const authority =
    authorityEnd < 0 ? afterScheme : afterScheme.slice(0, authorityEnd);
  return authority.includes("@");
}

function validateAuthorizationUrl(rawUrl: string): string {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new ApiError(400, "Geçersiz OAuth yönlendirme URL'si.");
  }

  if (parsed.username || parsed.password || hasAuthorityAtSign(rawUrl)) {
    throw new ApiError(400, "Güvenli olmayan OAuth yönlendirme kimlik bilgisi.");
  }

  if (!parsed.hostname) {
    throw new ApiError(400, "Geçersiz OAuth yönlendirme URL'si.");
  }

  if (parsed.protocol === "https:") {
    return parsed.toString();
  }

  if (parsed.protocol === "http:" && isLoopbackHost(parsed.hostname)) {
    return parsed.toString();
  }

  throw new ApiError(
    400,
    `İzin verilmeyen OAuth yönlendirme protokolü: ${parsed.protocol}`
  );
}

async function apiFetch<T>(
  path: string,
  init?: RequestInit,
  hasRetriedAfterRefresh = false
): Promise<T> {
  const url = `${getApiBaseUrl()}${path}`;
  const headers = new Headers(init?.headers);
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const response = await fetch(url, {
    ...init,
    headers,
    credentials: "include",
    cache: "no-store",
  });

  const pathname = path.split("?")[0];
  if (
    response.status === 401 &&
    !hasRetriedAfterRefresh &&
    !NO_REFRESH_AUTH_PATHS.has(pathname)
  ) {
    const originalParsed = await parseErrorDetail(response);
    try {
      const refreshed = await ensureTokenRefreshed();
      if (refreshed.ok) {
        return apiFetch<T>(path, init, true);
      }
    } catch {
      // Refresh failed; propagate original 401 so caller redirects to /login
    }
    throw new ApiError(401, originalParsed.detail, {
      code: originalParsed.code,
      externalRuntimes: originalParsed.externalRuntimes,
    });
  }

  if (!response.ok) {
    const parsed = await parseErrorDetail(response);
    throw new ApiError(response.status, parsed.detail, {
      code: parsed.code,
      externalRuntimes: parsed.externalRuntimes,
    });
  }

  return (await response.json()) as T;
}

export function getGoogleLoginUrl(): string {
  return `${getApiBaseUrl()}${API_ROUTES.AUTH_LOGIN}`;
}

export async function startGoogleLogin(): Promise<string> {
  const baseEndpoint = getGoogleLoginUrl();
  const jsonEndpoint = `${baseEndpoint}?mode=json`;
  const response = await fetch(jsonEndpoint, {
    method: "GET",
    credentials: "include",
    redirect: "manual",
    cache: "no-store",
  });

  // Fallback if backend returned 302 redirect instead of JSON
  if (
    response.type === "opaqueredirect" ||
    (response.status >= 300 && response.status < 400)
  ) {
    return baseEndpoint;
  }

  if (!response.ok) {
    const parsed = await parseErrorDetail(response);
    throw new ApiError(response.status, parsed.detail, {
      code: parsed.code,
      externalRuntimes: parsed.externalRuntimes,
    });
  }

  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    const payload = (await response.json()) as OAuthLoginUrlResponse;
    if (payload.authorization_url) {
      return validateAuthorizationUrl(payload.authorization_url);
    }
  }

  return baseEndpoint;
}

export async function fetchMe(): Promise<UserProfile> {
  return apiFetch<UserProfile>(API_ROUTES.AUTH_ME, { method: "GET" });
}

export async function refreshAuthToken(): Promise<TokenRefreshResponse> {
  return ensureTokenRefreshed();
}

export async function logout(): Promise<LogoutResponse> {
  lastRefreshSuccess = null;
  return apiFetch<LogoutResponse>(API_ROUTES.AUTH_LOGOUT, { method: "POST" });
}

export async function fetchNotebooks(): Promise<NotebookListResponse> {
  return apiFetch<NotebookListResponse>(API_ROUTES.DRIVE_NOTEBOOKS, {
    method: "GET",
  });
}

export async function fetchNotebookContent(
  fileId: string
): Promise<NotebookContentResponse> {
  return apiFetch<NotebookContentResponse>(
    API_ROUTES.DRIVE_NOTEBOOK_CONTENT(fileId),
    { method: "GET" }
  );
}

export async function fetchRuntimeSpecs(): Promise<RuntimeSpecsResponse> {
  return apiFetch<RuntimeSpecsResponse>(API_ROUTES.RUNTIME_SPECS, {
    method: "GET",
  });
}

export async function fetchSubscription(): Promise<ColabSubscriptionResponse> {
  return apiFetch<ColabSubscriptionResponse>(API_ROUTES.RUNTIME_SUBSCRIPTION, {
    method: "GET",
  });
}

export async function fetchExternalRuntimes(): Promise<ExternalRuntimesResponse> {
  return apiFetch<ExternalRuntimesResponse>(API_ROUTES.RUNTIME_EXTERNAL, {
    method: "GET",
  });
}

export async function startRuntime(
  payload: RuntimeStartRequest = {}
): Promise<RuntimeStatusResponse> {
  return apiFetch<RuntimeStatusResponse>(API_ROUTES.RUNTIME_START, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function stopRuntime(): Promise<RuntimeStopResponse> {
  return apiFetch<RuntimeStopResponse>(API_ROUTES.RUNTIME_STOP, {
    method: "POST",
  });
}

export async function fetchRuntimeStatus(): Promise<RuntimeStatusResponse> {
  return apiFetch<RuntimeStatusResponse>(API_ROUTES.RUNTIME_STATUS, {
    method: "GET",
  });
}

export async function sendRestHeartbeat(
  source: HeartbeatSource
): Promise<HeartbeatResponse> {
  const body: HeartbeatRequest = { source };
  return apiFetch<HeartbeatResponse>(API_ROUTES.RUNTIME_HEARTBEAT, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function fetchCompatibleModels(
  vramGb?: number
): Promise<CompatibleModelsResponse> {
  const query =
    typeof vramGb === "number" && Number.isFinite(vramGb) && vramGb > 0
      ? `?vram_gb=${encodeURIComponent(vramGb.toFixed(2))}`
      : "";
  return apiFetch<CompatibleModelsResponse>(
    `${API_ROUTES.MODELS_COMPATIBLE}${query}`,
    { method: "GET" }
  );
}

export async function deployModel(
  payload: ModelDeployRequest
): Promise<ModelDeployResponse> {
  return apiFetch<ModelDeployResponse>(API_ROUTES.MODELS_DEPLOY, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}
