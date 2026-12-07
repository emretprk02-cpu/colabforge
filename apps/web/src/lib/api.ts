import {
  API_ROUTES,
  type CompatibleModelsResponse,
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

function alignLoopbackUrl(rawUrl: string): string {
  if (typeof window === "undefined") {
    return rawUrl;
  }
  try {
    const parsed = new URL(rawUrl);
    const pageHost = window.location.hostname;
    const targetHost = parsed.hostname;
    if (
      (pageHost === "localhost" || pageHost === "127.0.0.1") &&
      (targetHost === "localhost" || targetHost === "127.0.0.1") &&
      pageHost !== targetHost
    ) {
      parsed.hostname = pageHost;
      return parsed.toString();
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

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function parseErrorDetail(response: Response): Promise<string> {
  try {
    const data = (await response.json()) as {
      detail?: unknown;
      message?: unknown;
    };
    if (typeof data.detail === "string" && data.detail.trim().length > 0) {
      return data.detail;
    }
    if (typeof data.message === "string" && data.message.trim().length > 0) {
      return data.message;
    }
    if (Array.isArray(data.detail)) {
      const first = data.detail[0] as { msg?: string } | undefined;
      if (first?.msg) {
        return first.msg;
      }
    }
  } catch {
    // Non-JSON error body
  }
  return response.statusText || `HTTP ${response.status}`;
}

let refreshInFlightPromise: Promise<TokenRefreshResponse> | null = null;

function ensureTokenRefreshed(): Promise<TokenRefreshResponse> {
  if (!refreshInFlightPromise) {
    refreshInFlightPromise = refreshAuthToken().finally(() => {
      refreshInFlightPromise = null;
    });
  }
  return refreshInFlightPromise;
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

  if (
    response.status === 401 &&
    !hasRetriedAfterRefresh &&
    !path.startsWith("/auth/")
  ) {
    const originalDetail = await parseErrorDetail(response);
    try {
      const refreshed = await ensureTokenRefreshed();
      if (refreshed.ok) {
        return apiFetch<T>(path, init, true);
      }
    } catch {
      // Refresh failed; propagate original 401 so caller redirects to /login
    }
    throw new ApiError(401, originalDetail);
  }

  if (!response.ok) {
    const detail = await parseErrorDetail(response);
    throw new ApiError(response.status, detail);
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
    const detail = await parseErrorDetail(response);
    throw new ApiError(response.status, detail);
  }

  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("application/json")) {
    const payload = (await response.json()) as OAuthLoginUrlResponse;
    if (payload.authorization_url) {
      return payload.authorization_url;
    }
  }

  return baseEndpoint;
}

export async function fetchMe(): Promise<UserProfile> {
  return apiFetch<UserProfile>(API_ROUTES.AUTH_ME, { method: "GET" });
}

export async function refreshAuthToken(): Promise<TokenRefreshResponse> {
  return apiFetch<TokenRefreshResponse>(API_ROUTES.AUTH_REFRESH, {
    method: "POST",
  });
}

export async function logout(): Promise<LogoutResponse> {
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
