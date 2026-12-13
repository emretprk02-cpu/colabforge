import { create } from "zustand";
import { detectInitialLocale, type UiLocale } from "@/lib/i18n";
import type {
  AssistantMessageEvent,
  AutonomyMode,
  CellExecutionResultEvent,
  CellExecutionStartEvent,
  ColabSubscriptionResponse,
  CompatibleModelsResponse,
  ExternalRuntimeInfo,
  IdleWarning25mEvent,
  NotebookContentResponse,
  NotebookSummary,
  RiskLevel,
  RuntimeAutoClosedEvent,
  RuntimeMetricsEvent,
  RuntimeShape,
  RuntimeSpecOption,
  RuntimeStatusResponse,
  RuntimeVariant,
  StorageTarget,
  ThinkingChunkEvent,
  ThinkingEndEvent,
  ThinkingStartEvent,
  ToolApprovalRequestEvent,
  UserProfile,
  WsErrorEvent,
} from "@/types/agent";

export type WsConnectionState =
  | "connecting"
  | "connected"
  | "disconnected"
  | "error";

export type CenterTab = "cells" | "diff" | "terminal";

export interface LiveCellExecution {
  execution_id: string;
  turn_id: string;
  cell_index: number;
  code: string;
  timeout_seconds: number;
  status: "running" | "ok" | "error" | "timeout" | "cancelled";
  stdout: string;
  stderr: string;
  exit_code: number | null;
  duration_ms: number | null;
  timed_out: boolean;
  started_at: number;
}

export interface TerminalEntry {
  id: string;
  timestamp: number;
  level: "info" | "stdout" | "stderr" | "error" | "success";
  source: string;
  text: string;
  exit_code?: number | null;
  duration_ms?: number | null;
  timed_out?: boolean;
}

export interface DiffRecord {
  id: string;
  request_id: string | null;
  tool_name: string;
  target_path: string;
  action_summary: string;
  diff_before: string;
  diff_after: string;
  requires_drive_protection: boolean;
  risk_level: RiskLevel;
  created_at: number;
}

export interface AgentChatMessage {
  id: string;
  role: "user" | "assistant";
  turn_id: string | null;
  content: string;
  thinking_text: string;
  is_thinking: boolean;
  thinking_duration_ms: number | null;
  done: boolean;
  turn_count: number | null;
  max_turns: number | null;
  timestamp: number;
  model_id?: string | null;
}

export interface ResolvedApproval {
  approved: boolean;
  reason?: string | null;
  resolved_at: number;
}

interface IdeState {
  // UI Locale (persists across resetSessionState)
  locale: UiLocale;
  localeInitialized: boolean;

  // Auth
  user: UserProfile | null;
  authLoading: boolean;
  authError: string | null;

  // Drive notebooks
  notebooks: NotebookSummary[];
  notebooksLoading: boolean;
  notebooksError: string | null;
  activeNotebook: NotebookContentResponse | null;
  notebookContentLoading: boolean;
  notebookContentError: string | null;
  activeCellId: string | null;

  // Runtime
  runtime: RuntimeStatusResponse | null;
  runtimeSyncedPerfMs: number | null;
  runtimeSpecs: RuntimeSpecOption[];
  runtimeSpecsLoading: boolean;
  selectedVariant: RuntimeVariant | null;
  selectedAccelerator: string | null;
  selectedShape: RuntimeShape | null;
  subscription: ColabSubscriptionResponse | null;
  subscriptionLoading: boolean;
  externalRuntimes: ExternalRuntimeInfo[];
  externalRuntimesLoading: boolean;
  pendingExternalRuntimes: ExternalRuntimeInfo[] | null;
  runtimeBusy: boolean;
  runtimeError: string | null;
  extendingTime: boolean;
  idleWarning: IdleWarning25mEvent | null;
  autoClosedNotice: RuntimeAutoClosedEvent | null;

  // Session generation (monotonically incremented on resetSessionState)
  sessionGeneration: number;

  // Models
  modelsCatalog: CompatibleModelsResponse | null;
  modelsLoading: boolean;
  modelsError: string | null;
  deployingModelId: string | null;
  deployingStorageTarget: StorageTarget | null;
  rememberedStorageTarget: StorageTarget | null;
  deployMessage: string | null;
  selectedModelId: string | null;

  // WebSocket
  wsStatus: WsConnectionState;
  wsLastError: WsErrorEvent | null;

  // Center Workspace
  activeCenterTab: CenterTab;
  splitTerminalOpen: boolean;
  liveExecutions: LiveCellExecution[];
  terminalEntries: TerminalEntry[];
  diffs: DiffRecord[];
  activeDiffId: string | null;

  // Right Agent Panel
  thinkingMode: boolean;
  autonomyMode: AutonomyMode;
  messages: AgentChatMessage[];
  pendingApprovals: ToolApprovalRequestEvent[];
  resolvedApprovals: Record<string, ResolvedApproval>;

  // Actions
  setLocale: (locale: UiLocale) => void;
  initLocaleFromBrowser: () => void;

  setUser: (user: UserProfile | null) => void;
  setAuthLoading: (loading: boolean) => void;
  setAuthError: (error: string | null) => void;

  setNotebooks: (notebooks: NotebookSummary[]) => void;
  setNotebooksLoading: (loading: boolean) => void;
  setNotebooksError: (error: string | null) => void;
  setActiveNotebook: (notebook: NotebookContentResponse | null) => void;
  setNotebookContentLoading: (loading: boolean) => void;
  setNotebookContentError: (error: string | null) => void;
  setActiveCellId: (cellId: string | null) => void;

  setRuntime: (runtime: RuntimeStatusResponse | null) => void;
  setRuntimeSpecs: (
    specs: RuntimeSpecOption[],
    defaultAccelerator?: string | null,
    defaultShape?: RuntimeShape | null
  ) => void;
  setRuntimeSpecsLoading: (loading: boolean) => void;
  setSelectedGpuSpec: (
    variant: RuntimeVariant | null,
    accelerator: string | null,
    shape: RuntimeShape | null
  ) => void;
  setSubscription: (subscription: ColabSubscriptionResponse | null) => void;
  setSubscriptionLoading: (loading: boolean) => void;
  setExternalRuntimes: (runtimes: ExternalRuntimeInfo[]) => void;
  setExternalRuntimesLoading: (loading: boolean) => void;
  setPendingExternalRuntimes: (runtimes: ExternalRuntimeInfo[] | null) => void;
  setRuntimeBusy: (busy: boolean) => void;
  setRuntimeError: (error: string | null) => void;
  setExtendingTime: (extending: boolean) => void;
  tickCountdown: (elapsedSeconds?: number) => void;
  applyHeartbeatReset: (
    lastActivityTs: number,
    idleSeconds: number,
    remainingSeconds: number
  ) => void;
  dismissAutoClosedNotice: () => void;

  setModelsCatalog: (catalog: CompatibleModelsResponse | null) => void;
  setModelsLoading: (loading: boolean) => void;
  setModelsError: (error: string | null) => void;
  setDeployingModelId: (modelId: string | null) => void;
  setDeployingStorageTarget: (target: StorageTarget | null) => void;
  setRememberedStorageTarget: (target: StorageTarget | null) => void;
  setDeployMessage: (message: string | null) => void;
  setSelectedModelId: (modelId: string | null) => void;

  setWsStatus: (status: WsConnectionState) => void;
  clearWsError: () => void;

  setActiveCenterTab: (tab: CenterTab) => void;
  toggleSplitTerminal: () => void;
  setActiveDiffId: (diffId: string | null) => void;
  clearTerminal: () => void;
  appendTerminalEntry: (entry: Omit<TerminalEntry, "id" | "timestamp">) => void;

  setThinkingMode: (enabled: boolean) => void;
  setAutonomyMode: (mode: AutonomyMode) => void;
  addUserMessage: (prompt: string, modelId: string) => void;
  markApprovalResolved: (
    requestId: string,
    approved: boolean,
    reason?: string | null
  ) => void;

  // WS Server Event Handlers
  handleThinkingStart: (ev: ThinkingStartEvent) => void;
  handleThinkingChunk: (ev: ThinkingChunkEvent) => void;
  handleThinkingEnd: (ev: ThinkingEndEvent) => void;
  handleToolApprovalRequest: (ev: ToolApprovalRequestEvent) => void;
  handleCellExecutionStart: (ev: CellExecutionStartEvent) => void;
  handleCellExecutionResult: (ev: CellExecutionResultEvent) => void;
  handleAssistantMessage: (ev: AssistantMessageEvent) => void;
  handleIdleWarning25m: (ev: IdleWarning25mEvent) => void;
  handleRuntimeAutoClosed: (ev: RuntimeAutoClosedEvent) => void;
  handleRuntimeMetrics: (ev: RuntimeMetricsEvent) => void;
  handleWsError: (ev: WsErrorEvent) => void;
  finalizeInterruptedStream: () => void;

  resetSessionState: () => void;
}

function makeId(prefix: string): string {
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
}

function nowPerfMs(): number {
  return typeof performance !== "undefined" ? performance.now() : Date.now();
}

function finalizeInterruptedState(state: IdeState): Pick<
  IdeState,
  "messages" | "liveExecutions" | "pendingApprovals"
> {
  const hasIncompleteMessages = state.messages.some(
    (m) => m.role === "assistant" && (!m.done || m.is_thinking)
  );
  const hasRunningExecutions = state.liveExecutions.some(
    (e) => e.status === "running"
  );

  const messages = hasIncompleteMessages
    ? state.messages.map((m) =>
        m.role === "assistant" && (!m.done || m.is_thinking)
          ? { ...m, done: true, is_thinking: false }
          : m
      )
    : state.messages;

  const liveExecutions = hasRunningExecutions
    ? state.liveExecutions.map((e) =>
        e.status === "running" ? { ...e, status: "error" as const } : e
      )
    : state.liveExecutions;

  const pendingApprovals =
    state.pendingApprovals.length > 0 ? [] : state.pendingApprovals;

  return { messages, liveExecutions, pendingApprovals };
}

/**
 * Mark earlier incomplete assistant turns done when a new turn_id arrives or
 * when a terminal done=true event finishes the multi-turn agent run.
 */
function finalizePriorAssistantTurns(
  messages: AgentChatMessage[],
  activeTurnId: string | null,
  finalizeAll = false
): AgentChatMessage[] {
  const hasIncompletePrior = messages.some(
    (m) =>
      m.role === "assistant" &&
      (finalizeAll || m.turn_id !== activeTurnId) &&
      (!m.done || m.is_thinking)
  );
  if (!hasIncompletePrior) return messages;
  return messages.map((m) =>
    m.role === "assistant" &&
    (finalizeAll || m.turn_id !== activeTurnId) &&
    (!m.done || m.is_thinking)
      ? { ...m, done: true, is_thinking: false }
      : m
  );
}

export const useIdeStore = create<IdeState>((set) => ({
  locale: "tr",
  localeInitialized: false,

  user: null,
  authLoading: true,
  authError: null,

  notebooks: [],
  notebooksLoading: false,
  notebooksError: null,
  activeNotebook: null,
  notebookContentLoading: false,
  notebookContentError: null,
  activeCellId: null,

  runtime: null,
  runtimeSyncedPerfMs: null,
  runtimeSpecs: [],
  runtimeSpecsLoading: false,
  selectedVariant: null,
  selectedAccelerator: null,
  selectedShape: null,
  subscription: null,
  subscriptionLoading: false,
  externalRuntimes: [],
  externalRuntimesLoading: false,
  pendingExternalRuntimes: null,
  runtimeBusy: false,
  runtimeError: null,
  extendingTime: false,
  idleWarning: null,
  autoClosedNotice: null,
  sessionGeneration: 0,

  modelsCatalog: null,
  modelsLoading: false,
  modelsError: null,
  deployingModelId: null,
  deployingStorageTarget: null,
  rememberedStorageTarget: null,
  deployMessage: null,
  selectedModelId: null,

  wsStatus: "disconnected",
  wsLastError: null,

  activeCenterTab: "cells",
  splitTerminalOpen: true,
  liveExecutions: [],
  terminalEntries: [],
  diffs: [],
  activeDiffId: null,

  thinkingMode: true,
  autonomyMode: "approved",
  messages: [],
  pendingApprovals: [],
  resolvedApprovals: {},

  setLocale: (locale) => set({ locale, localeInitialized: true }),
  initLocaleFromBrowser: () =>
    set((state) =>
      state.localeInitialized
        ? state
        : { locale: detectInitialLocale(), localeInitialized: true }
    ),

  setUser: (user) =>
    set((state) => ({
      user,
      wsLastError:
        state.user === null && user !== null ? null : state.wsLastError,
    })),
  setAuthLoading: (authLoading) => set({ authLoading }),
  setAuthError: (authError) => set({ authError }),

  setNotebooks: (notebooks) => set({ notebooks }),
  setNotebooksLoading: (notebooksLoading) => set({ notebooksLoading }),
  setNotebooksError: (notebooksError) => set({ notebooksError }),
  setActiveNotebook: (activeNotebook) =>
    set({
      activeNotebook,
      activeCellId: activeNotebook?.cells[0]
        ? activeNotebook.cells[0].id || "0"
        : null,
    }),
  setNotebookContentLoading: (notebookContentLoading) =>
    set({ notebookContentLoading }),
  setNotebookContentError: (notebookContentError) =>
    set({ notebookContentError }),
  setActiveCellId: (activeCellId) => set({ activeCellId }),

  setRuntime: (runtime) =>
    set((state) => {
      const isNextTerminalOrDetached =
        !runtime ||
        runtime.state === "auto_closed" ||
        runtime.state === "disconnected" ||
        runtime.state === "error" ||
        runtime.gpu === null;
      const wasActiveWithGpu =
        state.runtime !== null &&
        (state.runtime.gpu !== null ||
          state.runtime.state === "running" ||
          state.runtime.state === "warning_25m");
      const nextSelectedModel = isNextTerminalOrDetached
        ? runtime?.active_model_id ?? null
        : state.selectedModelId !== null
          ? state.selectedModelId
          : runtime?.active_model_id ?? null;
      const shouldShowWarning =
        Boolean(runtime?.warning_active) || runtime?.state === "warning_25m";
      const nextIdleWarning = shouldShowWarning
        ? state.idleWarning
          ? {
              ...state.idleWarning,
              idle_seconds:
                runtime?.idle_seconds ?? state.idleWarning.idle_seconds,
              remaining_seconds:
                runtime?.remaining_seconds ??
                state.idleWarning.remaining_seconds,
            }
          : {
              type: "idle_warning_25m" as const,
              idle_seconds: runtime?.idle_seconds ?? 1500,
              remaining_seconds: runtime?.remaining_seconds ?? 300,
              message:
                runtime?.message ??
                "Oturum 25 dakikadır boşta. GPU otomatik kapatılmadan önce süreyi uzatabilirsiniz.",
            }
        : null;

      return {
        ...(wasActiveWithGpu &&
        (runtime?.state === "auto_closed" ||
          runtime?.state === "disconnected")
          ? finalizeInterruptedState(state)
          : {}),
        runtime,
        runtimeSyncedPerfMs: runtime ? nowPerfMs() : null,
        selectedModelId: nextSelectedModel,
        ...(isNextTerminalOrDetached && wasActiveWithGpu
          ? { deployMessage: null }
          : {}),
        idleWarning: nextIdleWarning,
      };
    }),
  setRuntimeSpecs: (
    runtimeSpecs,
    defaultAccelerator = null,
    defaultShape = null
  ) =>
    set((state) => {
      const currentValid =
        state.selectedVariant !== null &&
        state.selectedAccelerator !== null &&
        state.selectedShape !== null &&
        runtimeSpecs.some(
          (spec) =>
            spec.eligible &&
            spec.variant === state.selectedVariant &&
            spec.accelerator === state.selectedAccelerator &&
            spec.shape === state.selectedShape
        );

      if (currentValid) {
        return { runtimeSpecs };
      }

      const defaultMatch =
        defaultAccelerator && defaultShape
          ? runtimeSpecs.find(
              (spec) =>
                spec.eligible &&
                spec.variant === "VARIANT_GPU" &&
                spec.accelerator === defaultAccelerator &&
                spec.shape === defaultShape
            )
          : undefined;
      const firstEligibleGpu = runtimeSpecs.find(
        (spec) => spec.eligible && spec.variant === "VARIANT_GPU"
      );
      const firstEligibleCpu = runtimeSpecs.find(
        (spec) => spec.eligible && spec.variant === "VARIANT_CPU"
      );
      const firstEligibleAny = runtimeSpecs.find((spec) => spec.eligible);
      const chosen =
        defaultMatch ??
        firstEligibleGpu ??
        firstEligibleCpu ??
        firstEligibleAny ??
        null;

      return {
        runtimeSpecs,
        selectedVariant: chosen ? chosen.variant : null,
        selectedAccelerator: chosen ? chosen.accelerator : null,
        selectedShape: chosen ? chosen.shape : null,
      };
    }),
  setRuntimeSpecsLoading: (runtimeSpecsLoading) => set({ runtimeSpecsLoading }),
  setSelectedGpuSpec: (selectedVariant, selectedAccelerator, selectedShape) =>
    set({ selectedVariant, selectedAccelerator, selectedShape }),
  setSubscription: (subscription) => set({ subscription }),
  setSubscriptionLoading: (subscriptionLoading) => set({ subscriptionLoading }),
  setExternalRuntimes: (externalRuntimes) => set({ externalRuntimes }),
  setExternalRuntimesLoading: (externalRuntimesLoading) =>
    set({ externalRuntimesLoading }),
  setPendingExternalRuntimes: (pendingExternalRuntimes) =>
    set({ pendingExternalRuntimes }),
  setRuntimeBusy: (runtimeBusy) => set({ runtimeBusy }),
  setRuntimeError: (runtimeError) => set({ runtimeError }),
  setExtendingTime: (extendingTime) => set({ extendingTime }),

  tickCountdown: (elapsedSeconds) =>
    set((state) => {
      if (!state.runtime) return state;
      if (
        state.runtime.state !== "running" &&
        state.runtime.state !== "warning_25m"
      ) {
        return state;
      }

      const nowPerf = nowPerfMs();
      let delta: number;
      let nextSyncedPerfMs: number;

      if (typeof elapsedSeconds === "number") {
        delta = Math.floor(elapsedSeconds);
        if (delta <= 0) return state;
        nextSyncedPerfMs = nowPerf;
      } else {
        if (state.runtimeSyncedPerfMs === null) {
          return { runtimeSyncedPerfMs: nowPerf };
        }
        delta = Math.floor((nowPerf - state.runtimeSyncedPerfMs) / 1000);
        if (delta <= 0) return state;
        nextSyncedPerfMs = state.runtimeSyncedPerfMs + delta * 1000;
      }

      const nextRemaining = Math.max(
        0,
        state.runtime.remaining_seconds - delta
      );
      const nextIdle = state.runtime.idle_seconds + delta;
      return {
        runtimeSyncedPerfMs: nextSyncedPerfMs,
        runtime: {
          ...state.runtime,
          remaining_seconds: nextRemaining,
          idle_seconds: nextIdle,
        },
        idleWarning: state.idleWarning
          ? {
              ...state.idleWarning,
              remaining_seconds: nextRemaining,
              idle_seconds: nextIdle,
            }
          : null,
      };
    }),

  applyHeartbeatReset: (lastActivityTs, idleSeconds, remainingSeconds) =>
    set((state) => ({
      idleWarning: null,
      runtimeSyncedPerfMs: state.runtime ? nowPerfMs() : null,
      runtime: state.runtime
        ? {
            ...state.runtime,
            state:
              state.runtime.state === "warning_25m"
                ? "running"
                : state.runtime.state,
            warning_active: false,
            last_activity_ts: lastActivityTs,
            idle_seconds: idleSeconds,
            remaining_seconds: remainingSeconds,
          }
        : state.runtime,
    })),

  dismissAutoClosedNotice: () => set({ autoClosedNotice: null }),

  setModelsCatalog: (modelsCatalog) =>
    set((state) => {
      const compatibleModels =
        modelsCatalog?.models.filter((m) => m.compatible) ?? [];
      const currentValid = compatibleModels.some(
        (m) => m.id === state.selectedModelId
      );
      const activeFromRuntime = compatibleModels.find(
        (m) => m.id === state.runtime?.active_model_id
      )?.id;
      const nextModelId = currentValid
        ? state.selectedModelId
        : activeFromRuntime ?? compatibleModels[0]?.id ?? null;

      return {
        modelsCatalog,
        selectedModelId: nextModelId,
      };
    }),
  setModelsLoading: (modelsLoading) => set({ modelsLoading }),
  setModelsError: (modelsError) => set({ modelsError }),
  setDeployingModelId: (deployingModelId) => set({ deployingModelId }),
  setDeployingStorageTarget: (deployingStorageTarget) =>
    set({ deployingStorageTarget }),
  setRememberedStorageTarget: (rememberedStorageTarget) =>
    set({ rememberedStorageTarget }),
  setDeployMessage: (deployMessage) => set({ deployMessage }),
  setSelectedModelId: (selectedModelId) => set({ selectedModelId }),

  setWsStatus: (wsStatus) => set({ wsStatus }),
  clearWsError: () => set({ wsLastError: null }),

  setActiveCenterTab: (activeCenterTab) => set({ activeCenterTab }),
  toggleSplitTerminal: () =>
    set((state) => ({ splitTerminalOpen: !state.splitTerminalOpen })),
  setActiveDiffId: (activeDiffId) => set({ activeDiffId }),
  clearTerminal: () => set({ terminalEntries: [] }),
  appendTerminalEntry: (entry) =>
    set((state) => ({
      terminalEntries: [
        ...state.terminalEntries.slice(-299),
        { ...entry, id: makeId("term"), timestamp: Date.now() },
      ],
    })),

  setThinkingMode: (thinkingMode) => set({ thinkingMode }),
  setAutonomyMode: (autonomyMode) => set({ autonomyMode }),

  addUserMessage: (prompt, modelId) =>
    set((state) => ({
      messages: [
        ...state.messages,
        {
          id: makeId("msg_user"),
          role: "user",
          turn_id: null,
          content: prompt,
          thinking_text: "",
          is_thinking: false,
          thinking_duration_ms: null,
          done: true,
          turn_count: null,
          max_turns: null,
          timestamp: Date.now(),
          model_id: modelId,
        },
      ],
    })),

  markApprovalResolved: (requestId, approved, reason) =>
    set((state) => ({
      pendingApprovals: state.pendingApprovals.filter(
        (req) => req.request_id !== requestId
      ),
      resolvedApprovals: {
        ...state.resolvedApprovals,
        [requestId]: {
          approved,
          reason: reason ?? null,
          resolved_at: Date.now(),
        },
      },
      terminalEntries: [
        ...state.terminalEntries.slice(-299),
        {
          id: makeId("term"),
          timestamp: Date.now(),
          level: approved ? "success" : "stderr",
          source: "approval",
          text: approved
            ? `İzin onaylandı (${requestId})`
            : `İzin reddedildi (${requestId})${reason ? `: ${reason}` : ""}`,
        },
      ],
    })),

  handleThinkingStart: (ev) =>
    set((state) => {
      const baseMessages = finalizePriorAssistantTurns(
        state.messages,
        ev.turn_id
      );
      const idx = baseMessages.findIndex(
        (m) => m.role === "assistant" && m.turn_id === ev.turn_id
      );
      if (idx >= 0) {
        const updated = [...baseMessages];
        updated[idx] = {
          ...updated[idx],
          is_thinking: true,
          thinking_duration_ms: null,
        };
        return { messages: updated };
      }

      return {
        messages: [
          ...baseMessages,
          {
            id: makeId("msg_asst"),
            role: "assistant",
            turn_id: ev.turn_id,
            content: "",
            thinking_text: "",
            is_thinking: true,
            thinking_duration_ms: null,
            done: false,
            turn_count: null,
            max_turns: null,
            timestamp: ev.timestamp > 1e12 ? ev.timestamp : ev.timestamp * 1000,
          },
        ],
      };
    }),

  handleThinkingChunk: (ev) =>
    set((state) => {
      const baseMessages = finalizePriorAssistantTurns(
        state.messages,
        ev.turn_id
      );
      const idx = baseMessages.findIndex(
        (m) => m.role === "assistant" && m.turn_id === ev.turn_id
      );
      if (idx >= 0) {
        const updated = [...baseMessages];
        updated[idx] = {
          ...updated[idx],
          thinking_text: updated[idx].thinking_text + ev.delta,
          is_thinking: true,
        };
        return { messages: updated };
      }
      return {
        messages: [
          ...baseMessages,
          {
            id: makeId("msg_asst"),
            role: "assistant",
            turn_id: ev.turn_id,
            content: "",
            thinking_text: ev.delta,
            is_thinking: true,
            thinking_duration_ms: null,
            done: false,
            turn_count: null,
            max_turns: null,
            timestamp: Date.now(),
          },
        ],
      };
    }),

  handleThinkingEnd: (ev) =>
    set((state) => {
      const idx = state.messages.findIndex(
        (m) => m.role === "assistant" && m.turn_id === ev.turn_id
      );
      if (idx < 0) return state;
      const updated = [...state.messages];
      updated[idx] = {
        ...updated[idx],
        is_thinking: false,
        thinking_duration_ms: ev.duration_ms,
      };
      return { messages: updated };
    }),

  handleToolApprovalRequest: (ev) =>
    set((state) => {
      const alreadyPending = state.pendingApprovals.some(
        (req) => req.request_id === ev.request_id
      );
      const nextPending = alreadyPending
        ? state.pendingApprovals
        : [ev, ...state.pendingApprovals];

      const hasDiff = ev.diff_before !== null || ev.diff_after !== null;
      let nextDiffs = state.diffs;
      let nextActiveDiffId = state.activeDiffId;

      if (hasDiff) {
        const diffId = `diff_${ev.request_id}`;
        const record: DiffRecord = {
          id: diffId,
          request_id: ev.request_id,
          tool_name: ev.tool_name,
          target_path: ev.target_path,
          action_summary: ev.action_summary,
          diff_before: ev.diff_before ?? "",
          diff_after: ev.diff_after ?? "",
          requires_drive_protection: ev.requires_drive_protection,
          risk_level: ev.risk_level,
          created_at: Date.now(),
        };
        const exists = state.diffs.some((d) => d.id === diffId);
        nextDiffs = exists ? state.diffs : [record, ...state.diffs];
        nextActiveDiffId = diffId;
      }

      return {
        pendingApprovals: nextPending,
        diffs: nextDiffs,
        activeDiffId: nextActiveDiffId,
        terminalEntries: [
          ...state.terminalEntries.slice(-299),
          {
            id: makeId("term"),
            timestamp: Date.now(),
            level: ev.requires_drive_protection ? "error" : "info",
            source: ev.tool_name,
            text: `Onay bekleniyor [${ev.target_path}]: ${ev.action_summary}`,
          },
        ],
      };
    }),

  handleCellExecutionStart: (ev) =>
    set((state) => {
      const nextExec: LiveCellExecution = {
        execution_id: ev.execution_id,
        turn_id: ev.turn_id,
        cell_index: ev.cell_index,
        code: ev.code,
        timeout_seconds: ev.timeout_seconds,
        status: "running",
        stdout: "",
        stderr: "",
        exit_code: null,
        duration_ms: null,
        timed_out: false,
        started_at: Date.now(),
      };

      const existingIdx = state.liveExecutions.findIndex(
        (e) => e.execution_id === ev.execution_id
      );
      const nextList =
        existingIdx >= 0
          ? state.liveExecutions.map((item, i) =>
              i === existingIdx ? nextExec : item
            )
          : [nextExec, ...state.liveExecutions];

      return {
        liveExecutions: nextList,
        terminalEntries: [
          ...state.terminalEntries.slice(-299),
          {
            id: makeId("term"),
            timestamp: Date.now(),
            level: "info",
            source: `cell[${ev.cell_index}]`,
            text: `Hücre #${ev.cell_index} başlatıldı (zaman aşımı: ${ev.timeout_seconds}s)`,
          },
        ],
      };
    }),

  handleCellExecutionResult: (ev) =>
    set((state) => {
      const existingIdx = state.liveExecutions.findIndex(
        (e) => e.execution_id === ev.execution_id
      );

      const updatedExec: LiveCellExecution =
        existingIdx >= 0
          ? {
              ...state.liveExecutions[existingIdx],
              status: ev.status,
              stdout: ev.stdout,
              stderr: ev.stderr,
              exit_code: ev.exit_code,
              duration_ms: ev.duration_ms,
              timed_out: ev.timed_out,
            }
          : {
              execution_id: ev.execution_id,
              turn_id: ev.turn_id,
              cell_index: ev.cell_index,
              code: "",
              timeout_seconds: 300,
              status: ev.status,
              stdout: ev.stdout,
              stderr: ev.stderr,
              exit_code: ev.exit_code,
              duration_ms: ev.duration_ms,
              timed_out: ev.timed_out,
              started_at: Date.now(),
            };

      const nextList =
        existingIdx >= 0
          ? state.liveExecutions.map((item, i) =>
              i === existingIdx ? updatedExec : item
            )
          : [updatedExec, ...state.liveExecutions];

      const newTerminalEntries: TerminalEntry[] = [];
      if (ev.stdout.trim().length > 0) {
        newTerminalEntries.push({
          id: makeId("term_out"),
          timestamp: Date.now(),
          level: "stdout",
          source: `cell[${ev.cell_index}]`,
          text: ev.stdout,
          exit_code: ev.exit_code,
          duration_ms: ev.duration_ms,
          timed_out: ev.timed_out,
        });
      }
      if (ev.stderr.trim().length > 0) {
        newTerminalEntries.push({
          id: makeId("term_err"),
          timestamp: Date.now(),
          level: "stderr",
          source: `cell[${ev.cell_index}]`,
          text: ev.stderr,
          exit_code: ev.exit_code,
          duration_ms: ev.duration_ms,
          timed_out: ev.timed_out,
        });
      }
      if (newTerminalEntries.length === 0) {
        newTerminalEntries.push({
          id: makeId("term_res"),
          timestamp: Date.now(),
          level: ev.status === "ok" ? "success" : "error",
          source: `cell[${ev.cell_index}]`,
          text: ev.timed_out
            ? `Hücre #${ev.cell_index} zaman aşımına uğradı.`
            : `Hücre #${ev.cell_index} tamamlandı (çıkış kodu: ${ev.exit_code})`,
          exit_code: ev.exit_code,
          duration_ms: ev.duration_ms,
          timed_out: ev.timed_out,
        });
      }

      return {
        liveExecutions: nextList,
        terminalEntries: [
          ...state.terminalEntries,
          ...newTerminalEntries,
        ].slice(-300),
      };
    }),

  handleAssistantMessage: (ev) =>
    set((state) => {
      const baseMessages = finalizePriorAssistantTurns(
        state.messages,
        ev.turn_id,
        ev.done
      );
      const idx = baseMessages.findIndex(
        (m) => m.role === "assistant" && m.turn_id === ev.turn_id
      );

      if (idx >= 0) {
        const updated = [...baseMessages];
        const prev = updated[idx];
        const nextContent =
          ev.done && ev.full_text != null
            ? ev.full_text
            : prev.content + ev.delta;

        updated[idx] = {
          ...prev,
          content: nextContent,
          done: ev.done,
          is_thinking: ev.done ? false : prev.is_thinking,
          turn_count: ev.turn_count,
          max_turns: ev.max_turns,
        };
        return { messages: updated };
      }

      return {
        messages: [
          ...baseMessages,
          {
            id: makeId("msg_asst"),
            role: "assistant",
            turn_id: ev.turn_id,
            content: ev.done && ev.full_text != null ? ev.full_text : ev.delta,
            thinking_text: "",
            is_thinking: false,
            thinking_duration_ms: null,
            done: ev.done,
            turn_count: ev.turn_count,
            max_turns: ev.max_turns,
            timestamp: Date.now(),
          },
        ],
      };
    }),

  handleIdleWarning25m: (ev) =>
    set((state) => ({
      idleWarning: ev,
      runtimeSyncedPerfMs: state.runtime ? nowPerfMs() : null,
      runtime: state.runtime
        ? {
            ...state.runtime,
            state: "warning_25m",
            warning_active: true,
            idle_seconds: ev.idle_seconds,
            remaining_seconds: ev.remaining_seconds,
            message: ev.message,
          }
        : state.runtime,
      terminalEntries: [
        ...state.terminalEntries.slice(-299),
        {
          id: makeId("term"),
          timestamp: Date.now(),
          level: "error",
          source: "watchdog",
          text: `25. Dakika Uyarısı: ${ev.message}`,
        },
      ],
    })),

  handleRuntimeAutoClosed: (ev) =>
    set((state) => ({
      ...finalizeInterruptedState(state),
      idleWarning: null,
      runtimeSyncedPerfMs: null,
      selectedModelId: null,
      deployMessage: null,
      autoClosedNotice: ev,
      runtime: state.runtime
        ? {
            ...state.runtime,
            state: "auto_closed",
            session_id: null,
            gpu: null,
            system_ram_total_gb: null,
            active_model_id: null,
            warning_active: false,
            idle_seconds: ev.idle_seconds,
            remaining_seconds: 0,
            llama_server_healthy: false,
            message: ev.reason,
          }
        : state.runtime,
      terminalEntries: [
        ...state.terminalEntries.slice(-299),
        {
          id: makeId("term"),
          timestamp: Date.now(),
          level: "error",
          source: "watchdog",
          text: `Oturum 30. dakikada otomatik kapatıldı: ${ev.reason}`,
        },
      ],
    })),

  handleRuntimeMetrics: (ev) =>
    set((state) => {
      const existingGpu = state.runtime?.gpu;
      const updatedGpu =
        ev.gpu_name !== null || ev.vram_total_gb > 0
          ? {
              name: ev.gpu_name ?? existingGpu?.name ?? "GPU",
              vram_total_mb:
                existingGpu?.vram_total_mb ?? Math.round(ev.vram_total_gb * 1024),
              vram_free_mb: Math.round(ev.vram_free_gb * 1024),
              vram_total_gb: ev.vram_total_gb,
              vram_free_gb: ev.vram_free_gb,
              vram_used_gb: ev.vram_used_gb,
              vram_tier: existingGpu?.vram_tier ?? "OTHER",
            }
          : existingGpu ?? null;

      const isInactiveOrTerminal =
        state.runtime?.state === "auto_closed" ||
        state.runtime?.state === "disconnected" ||
        state.runtime?.state === "stopping" ||
        state.runtime?.state === "error";

      const rawWarningActive =
        ev.remaining_seconds <= 300 && ev.idle_seconds >= 1500;

      const nextRuntimeState = state.runtime
        ? rawWarningActive && state.runtime.state === "running"
          ? ("warning_25m" as const)
          : !rawWarningActive && state.runtime.state === "warning_25m"
            ? ("running" as const)
            : state.runtime.state
        : ev.gpu_name
          ? rawWarningActive
            ? ("warning_25m" as const)
            : ("running" as const)
          : ("disconnected" as const);

      const warningActive =
        !isInactiveOrTerminal &&
        (nextRuntimeState === "running" || nextRuntimeState === "warning_25m") &&
        rawWarningActive;

      const nextIdleWarning = warningActive
        ? state.idleWarning
          ? {
              ...state.idleWarning,
              idle_seconds: ev.idle_seconds,
              remaining_seconds: ev.remaining_seconds,
            }
          : {
              type: "idle_warning_25m" as const,
              idle_seconds: ev.idle_seconds,
              remaining_seconds: ev.remaining_seconds,
              message:
                state.runtime?.message ??
                "Oturum 25 dakikadır boşta. GPU otomatik kapatılmadan önce süreyi uzatabilirsiniz.",
            }
        : null;

      return {
        idleWarning: nextIdleWarning,
        runtimeSyncedPerfMs: nowPerfMs(),
        runtime: state.runtime
          ? {
              ...state.runtime,
              state: nextRuntimeState,
              gpu: updatedGpu,
              idle_seconds: ev.idle_seconds,
              remaining_seconds: ev.remaining_seconds,
              warning_active: warningActive,
            }
          : {
              session_id: null,
              state: nextRuntimeState,
              gpu: updatedGpu,
              system_ram_total_gb: null,
              active_model_id: null,
              llama_server_healthy: false,
              llama_server_url: "",
              idle_seconds: ev.idle_seconds,
              remaining_seconds: ev.remaining_seconds,
              warning_active: warningActive,
              last_activity_ts: Math.floor(Date.now() / 1000),
              message: null,
            },
      };
    }),

  handleWsError: (ev) =>
    set((state) => ({
      ...(ev.recoverable ? {} : finalizeInterruptedState(state)),
      wsLastError: ev,
      terminalEntries: [
        ...state.terminalEntries.slice(-299),
        {
          id: makeId("term"),
          timestamp: Date.now(),
          level: "error",
          source: `ws:${ev.code}`,
          text: ev.message,
        },
      ],
    })),

  finalizeInterruptedStream: () =>
    set((state) => finalizeInterruptedState(state)),

  resetSessionState: () =>
    set((state) => ({
      sessionGeneration: state.sessionGeneration + 1,
      user: null,
      authLoading: false,
      authError: null,
      notebooks: [],
      notebooksLoading: false,
      notebooksError: null,
      activeNotebook: null,
      notebookContentLoading: false,
      notebookContentError: null,
      activeCellId: null,
      runtime: null,
      runtimeSyncedPerfMs: null,
      runtimeSpecs: [],
      runtimeSpecsLoading: false,
      selectedVariant: null,
      selectedAccelerator: null,
      selectedShape: null,
      subscription: null,
      subscriptionLoading: false,
      externalRuntimes: [],
      externalRuntimesLoading: false,
      pendingExternalRuntimes: null,
      runtimeBusy: false,
      runtimeError: null,
      extendingTime: false,
      idleWarning: null,
      autoClosedNotice: null,
      modelsCatalog: null,
      modelsLoading: false,
      modelsError: null,
      deployingModelId: null,
      deployingStorageTarget: null,
      rememberedStorageTarget: null,
      deployMessage: null,
      selectedModelId: null,
      wsStatus: "disconnected",
      wsLastError: null,
      activeCenterTab: "cells",
      splitTerminalOpen: true,
      liveExecutions: [],
      terminalEntries: [],
      diffs: [],
      activeDiffId: null,
      thinkingMode: true,
      autonomyMode: "approved",
      messages: [],
      pendingApprovals: [],
      resolvedApprovals: {},
    })),
}));
