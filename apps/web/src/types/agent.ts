/**
 * Colab Agent IDE (v2.0) — Shared REST & WebSocket Type Contract
 * 1:1 Mirror of backend/app/schemas/*.py (OrchestratorLead Owned)
 */

// =============================================================================
// Auth Schemas (backend/app/schemas/auth.py)
// =============================================================================

export interface UserProfile {
  id: string;
  email: string;
  name: string;
  picture: string | null;
  verified_email: boolean;
}

export interface OAuthLoginUrlResponse {
  authorization_url: string;
  state: string;
}

export interface TokenRefreshResponse {
  ok: boolean;
  expires_in: number;
  refreshed_at: number;
  message: string;
}

export interface LogoutResponse {
  ok: boolean;
  message: string;
}

// =============================================================================
// Drive Schemas (backend/app/schemas/drive.py)
// =============================================================================

export interface NotebookSummary {
  id: string;
  name: string;
  modified_time: string;
  mime_type: string;
}

export interface NotebookListResponse {
  notebooks: NotebookSummary[];
  total: number;
}

export type NotebookCellType = "code" | "markdown" | "raw";

export interface NotebookCell {
  id: string;
  cell_type: NotebookCellType;
  source: string;
  execution_count: number | null;
  outputs: Record<string, unknown>[];
}

export interface NotebookContentResponse {
  id: string;
  name: string;
  modified_time: string;
  cells: NotebookCell[];
  metadata: Record<string, unknown>;
  raw_json: Record<string, unknown>;
}

// =============================================================================
// Runtime Schemas (backend/app/schemas/runtime.py)
// =============================================================================

export type RuntimeState =
  | "disconnected"
  | "starting"
  | "running"
  | "warning_25m"
  | "stopping"
  | "auto_closed"
  | "error";

export type VramTier =
  | "16GB_CLASS"
  | "24GB_CLASS"
  | "40GB_CLASS"
  | "80GB_CLASS"
  | "OTHER";

export type RuntimeVariant =
  | "VARIANT_GPU"
  | "VARIANT_CPU"
  | "VARIANT_TPU"
  | "VARIANT_UNSPECIFIED";

export type RuntimeShape =
  | "SHAPE_STANDARD"
  | "SHAPE_HIGHMEM"
  | "SHAPE_UNSPECIFIED";

export type SubscriptionTier = "FREE" | "PRO" | "PRO_PLUS" | "UNKNOWN";

export interface ColabSubscriptionResponse {
  tier: SubscriptionTier;
  label: string;
  raw_tier: string | null;
  paid_compute_units_balance: number | null;
}

export interface ExternalRuntimeInfo {
  name: string;
  variant: RuntimeVariant;
  accelerator: string;
  shape: RuntimeShape;
  label: string;
  managed_by_app: boolean;
}

export interface ExternalRuntimesResponse {
  runtimes: ExternalRuntimeInfo[];
  external_count: number;
}

export interface GpuInfo {
  name: string;
  vram_total_mb: number;
  vram_free_mb: number;
  vram_total_gb: number;
  vram_free_gb: number;
  vram_used_gb: number;
  vram_tier: VramTier;
}

export interface RuntimeSpecOption {
  variant: RuntimeVariant;
  accelerator: string;
  shape: RuntimeShape;
  eligible: boolean;
  expected_vram_gb: number | null;
  expected_ram_gb: number | null;
  label: string;
}

export interface RuntimeSpecsResponse {
  specs: RuntimeSpecOption[];
  default_accelerator: string | null;
  default_shape: RuntimeShape | null;
}

export interface RuntimeStartRequest {
  notebook_id?: string | null;
  runtime_endpoint?: string | null;
  accelerator?: string | null;
  shape?: RuntimeShape | null;
  variant?: RuntimeVariant | null;
  terminate_external_runtimes?: boolean;
}

export interface RuntimeStatusResponse {
  session_id: string | null;
  state: RuntimeState;
  gpu: GpuInfo | null;
  system_ram_total_gb: number | null;
  active_model_id: string | null;
  llama_server_healthy: boolean;
  llama_server_url: string;
  idle_seconds: number;
  remaining_seconds: number;
  warning_active: boolean;
  last_activity_ts: number;
  message: string | null;
}

export interface RuntimeStopResponse {
  ok: boolean;
  state: RuntimeState;
  message: string;
}

export type HeartbeatSource = "user" | "ai" | "extend_button";

export interface HeartbeatRequest {
  source: HeartbeatSource;
}

export interface HeartbeatResponse {
  ok: boolean;
  last_activity_ts: number;
  idle_seconds: number;
  remaining_seconds: number;
}

export interface IdleSignalRequest {
  event: "idle_warning_25m" | "runtime_auto_closed";
  idle_seconds: number;
  remaining_seconds: number;
  saved_notebook_path?: string | null;
  saved_log_path?: string | null;
  reason?: string | null;
  session_id?: string | null;
  runtime_session_id?: string | null;
}

export interface IdleSignalAck {
  ok: boolean;
  broadcasted_clients: number;
}

// =============================================================================
// Model Catalog & Deploy Schemas (backend/app/schemas/models.py)
// =============================================================================

export interface ModelCatalogEntry {
  id: string;
  name: string;
  family: string;
  parameters_b: number;
  quantization: string;
  hf_repo_id: string;
  gguf_filename: string;
  model_weight_gb: number;
  kv_cache_q8_0_gb: number;
  cuda_overhead_gb: number;
  required_vram_gb: number;
  recommended_ctx: number;
  supports_thinking: boolean;
  tags: string[];
  compatible: boolean;
  locked_reason: string | null;
}

export interface CompatibleModelsResponse {
  available_vram_gb: number;
  gpu_name: string | null;
  formula: string;
  models: ModelCatalogEntry[];
}

export type StorageTarget = "nvme" | "nvme_and_gdrive";

export interface ModelDeployRequest {
  model_id: string;
  context_length?: number | null;
  storage_target: StorageTarget;
}

export interface ModelDeployResponse {
  ok: boolean;
  model_id: string;
  model_path: string;
  llama_server_url: string;
  context_length: number;
  healthy: boolean;
  message: string;
  storage_target: StorageTarget;
  loaded_from_drive_cache: boolean;
  drive_cached: boolean;
  drive_file_id: string | null;
}

// =============================================================================
// WebSocket Contract (backend/app/schemas/ws.py)
// =============================================================================

export type AutonomyMode = "approved" | "autonomous";
export type RiskLevel = "low" | "medium" | "high" | "critical";

// Client -> Server
export interface UserPromptEvent {
  type: "user_prompt";
  prompt: string;
  model_id: string;
  thinking_mode: boolean;
  autonomy_mode: AutonomyMode;
  notebook_id?: string | null;
  active_cell_id?: string | null;
}

export interface ToolApprovalResponseEvent {
  type: "tool_approval_response";
  request_id: string;
  approved: boolean;
  reason?: string | null;
}

export interface ClientHeartbeatEvent {
  type: "heartbeat";
  source: "user" | "extend_button";
}

export type ClientWsMessage =
  | UserPromptEvent
  | ToolApprovalResponseEvent
  | ClientHeartbeatEvent;

// Server -> Client
export interface ThinkingStartEvent {
  type: "thinking_start";
  turn_id: string;
  timestamp: number;
}

export interface ThinkingChunkEvent {
  type: "thinking_chunk";
  turn_id: string;
  delta: string;
}

export interface ThinkingEndEvent {
  type: "thinking_end";
  turn_id: string;
  duration_ms: number;
}

export interface ToolApprovalRequestEvent {
  type: "tool_approval_request";
  request_id: string;
  turn_id: string;
  tool_name: string;
  target_path: string;
  action_summary: string;
  diff_before: string | null;
  diff_after: string | null;
  requires_drive_protection: boolean;
  risk_level: RiskLevel;
}

export interface CellExecutionStartEvent {
  type: "cell_execution_start";
  execution_id: string;
  turn_id: string;
  cell_index: number;
  code: string;
  timeout_seconds: number;
}

export interface CellExecutionResultEvent {
  type: "cell_execution_result";
  execution_id: string;
  turn_id: string;
  cell_index: number;
  status: "ok" | "error" | "timeout" | "cancelled";
  stdout: string;
  stderr: string;
  exit_code: number;
  duration_ms: number;
  timed_out: boolean;
}

export interface AssistantMessageEvent {
  type: "assistant_message";
  turn_id: string;
  delta: string;
  done: boolean;
  full_text: string | null;
  turn_count: number;
  max_turns: number;
}

export interface IdleWarning25mEvent {
  type: "idle_warning_25m";
  idle_seconds: number;
  remaining_seconds: number;
  message: string;
}

export interface RuntimeAutoClosedEvent {
  type: "runtime_auto_closed";
  idle_seconds: number;
  saved_notebook_path: string | null;
  saved_log_path: string | null;
  reason: string;
}

export interface RuntimeMetricsEvent {
  type: "runtime_metrics";
  gpu_name: string | null;
  vram_total_gb: number;
  vram_used_gb: number;
  vram_free_gb: number;
  idle_seconds: number;
  remaining_seconds: number;
}

export interface WsErrorEvent {
  type: "error";
  code: string;
  message: string;
  recoverable: boolean;
}

export type ServerWsMessage =
  | ThinkingStartEvent
  | ThinkingChunkEvent
  | ThinkingEndEvent
  | ToolApprovalRequestEvent
  | CellExecutionStartEvent
  | CellExecutionResultEvent
  | AssistantMessageEvent
  | IdleWarning25mEvent
  | RuntimeAutoClosedEvent
  | RuntimeMetricsEvent
  | WsErrorEvent;

// =============================================================================
// REST Route Constants (Single Source of Truth)
// =============================================================================

export const API_ROUTES = {
  AUTH_LOGIN: "/auth/login",
  AUTH_CALLBACK: "/auth/callback",
  AUTH_ME: "/auth/me",
  AUTH_REFRESH: "/auth/refresh",
  AUTH_LOGOUT: "/auth/logout",
  DRIVE_NOTEBOOKS: "/drive/notebooks",
  DRIVE_NOTEBOOK_CONTENT: (fileId: string) =>
    `/drive/notebooks/${encodeURIComponent(fileId)}`,
  RUNTIME_SPECS: "/runtime/specs",
  RUNTIME_SUBSCRIPTION: "/runtime/subscription",
  RUNTIME_EXTERNAL: "/runtime/external",
  RUNTIME_START: "/runtime/start",
  RUNTIME_STOP: "/runtime/stop",
  RUNTIME_STATUS: "/runtime/status",
  RUNTIME_HEARTBEAT: "/runtime/heartbeat",
  RUNTIME_IDLE_SIGNAL: "/runtime/idle-signal",
  MODELS_COMPATIBLE: "/models/compatible",
  MODELS_DEPLOY: "/models/deploy",
  WS_AGENT: "/ws/agent",
} as const;
