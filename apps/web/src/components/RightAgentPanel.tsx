"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  Bot,
  Brain,
  Check,
  ChevronDown,
  ChevronRight,
  FileDiff,
  Loader2,
  Send,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  User as UserIcon,
  X,
  Zap,
} from "lucide-react";
import { getMessages } from "@/lib/i18n";
import { useIdeStore, type AgentChatMessage } from "@/store/ideStore";
import { cn, formatDurationMs, formatTimeOnly } from "@/lib/utils";
import type { AutonomyMode, ToolApprovalRequestEvent } from "@/types/agent";

interface RightAgentPanelProps {
  onSendPrompt: (prompt: string) => boolean;
  onRespondApproval: (
    requestId: string,
    approved: boolean,
    reason?: string | null
  ) => void;
}

function ThinkingAccordion({ message }: { message: AgentChatMessage }) {
  const locale = useIdeStore((s) => s.locale);
  const msg = getMessages(locale);
  const [open, setOpen] = useState(true);

  if (!message.is_thinking && message.thinking_text.length === 0) {
    return null;
  }

  return (
    <div className="mb-2.5 overflow-hidden rounded-lg border border-white/[0.08] bg-[#0b0d10]/70">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left text-[11px] font-medium text-zinc-300 transition hover:bg-white/[0.04]"
      >
        <div className="flex items-center gap-1.5">
          {open ? (
            <ChevronDown className="h-3.5 w-3.5 text-zinc-400" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 text-zinc-400" />
          )}
          <Brain
            className={cn(
              "h-3.5 w-3.5",
              message.is_thinking
                ? "animate-pulse text-violet-400"
                : "text-zinc-400"
            )}
          />
          <span className="font-mono text-zinc-400">&lt;think&gt;</span>
          <span>
            {message.is_thinking
              ? msg.rightAgentPanel.thinking
              : msg.rightAgentPanel.thinkingProcess}
          </span>
        </div>
        {message.thinking_duration_ms !== null && (
          <span className="font-mono text-[10px] tabular-nums text-zinc-500">
            {formatDurationMs(message.thinking_duration_ms)}
          </span>
        )}
      </button>

      {open && (
        <div className="max-h-56 overflow-y-auto border-t border-white/[0.06] px-3 py-2 font-mono text-[11px] leading-relaxed text-zinc-400 whitespace-pre-wrap">
          {message.thinking_text || (
            <span className="italic text-zinc-600">
              {msg.rightAgentPanel.waitingReasoning}
            </span>
          )}
        </div>
      )}
    </div>
  );
}

function normalizePosixPath(rawPath: string): string {
  const normalizedSlashes = rawPath.replace(/\\/g, "/").trim();
  const parts = normalizedSlashes.split("/");
  const stack: string[] = [];
  for (const part of parts) {
    if (!part || part === ".") continue;
    if (part === "..") {
      stack.pop();
    } else {
      stack.push(part);
    }
  }
  return `/${stack.join("/")}`;
}

function ApprovalCard({
  request,
  onRespond,
  onInspectDiff,
}: {
  request: ToolApprovalRequestEvent;
  onRespond: (requestId: string, approved: boolean, reason?: string | null) => void;
  onInspectDiff: (requestId: string) => void;
}) {
  const locale = useIdeStore((s) => s.locale);
  const msg = getMessages(locale);

  const [denyReason, setDenyReason] = useState("");
  const normalizedTargetPath = normalizePosixPath(request.target_path);
  const isDriveProtected =
    request.requires_drive_protection ||
    normalizedTargetPath === "/content/drive" ||
    normalizedTargetPath.startsWith("/content/drive/");

  const hasDiff = request.diff_before !== null || request.diff_after !== null;

  const riskBadgeClass =
    request.risk_level === "critical" || isDriveProtected
      ? "border-rose-500/60 bg-rose-500/20 text-rose-200"
      : request.risk_level === "high"
        ? "border-orange-500/50 bg-orange-500/15 text-orange-200"
        : request.risk_level === "medium"
          ? "border-amber-500/50 bg-amber-500/15 text-amber-200"
          : "border-sky-500/40 bg-sky-500/15 text-sky-200";

  return (
    <div
      className={cn(
        "rounded-lg border p-3 shadow-lg",
        isDriveProtected
          ? "border-rose-500/70 bg-rose-950/30"
          : "border-amber-500/40 bg-[#161b24]"
      )}
    >
      {/* Critical /content/drive protection badge */}
      {isDriveProtected && (
        <div className="mb-2 flex items-center gap-1.5 rounded-md border border-rose-500/60 bg-rose-600/25 px-2 py-1 text-[11px] font-bold text-rose-100">
          <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-rose-300" />
          <span>{msg.rightAgentPanel.criticalDriveProtection}</span>
        </div>
      )}

      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <p className="font-mono text-xs font-semibold text-zinc-100">
            {request.tool_name}
          </p>
          <p className="mt-0.5 truncate font-mono text-[11px] text-sky-300">
            {request.target_path}
          </p>
        </div>
        <span
          className={cn(
            "shrink-0 rounded border px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase",
            riskBadgeClass
          )}
        >
          {request.risk_level}
        </span>
      </div>

      <p className="mt-2 text-xs leading-relaxed text-zinc-300">
        {request.action_summary}
      </p>

      {hasDiff && (
        <button
          type="button"
          onClick={() => onInspectDiff(request.request_id)}
          className="mt-2 flex items-center gap-1.5 rounded border border-white/10 bg-[#0b0d10] px-2 py-1 text-[11px] font-medium text-amber-300 transition hover:border-amber-500/40 hover:bg-amber-500/10"
        >
          <FileDiff className="h-3.5 w-3.5" />
          <span>{msg.rightAgentPanel.inspectInDiff}</span>
        </button>
      )}

      <input
        type="text"
        value={denyReason}
        onChange={(e) => setDenyReason(e.target.value)}
        placeholder={msg.rightAgentPanel.optionalDenyReason}
        className="mt-2.5 w-full rounded border border-white/10 bg-[#0b0d10] px-2 py-1 text-[11px] text-zinc-200 placeholder:text-zinc-600 focus:border-white/25 focus:outline-none"
      />

      <div className="mt-2.5 flex items-center gap-2">
        <button
          type="button"
          onClick={() => onRespond(request.request_id, true)}
          className="flex flex-1 items-center justify-center gap-1.5 rounded-md border border-emerald-500/50 bg-emerald-500/20 px-3 py-1.5 text-xs font-semibold text-emerald-200 transition hover:bg-emerald-500/30"
        >
          <Check className="h-3.5 w-3.5" />
          <span>{msg.rightAgentPanel.approve}</span>
        </button>
        <button
          type="button"
          onClick={() =>
            onRespond(
              request.request_id,
              false,
              denyReason.trim() || msg.rightAgentPanel.deniedByUserReason
            )
          }
          className="flex flex-1 items-center justify-center gap-1.5 rounded-md border border-rose-500/50 bg-rose-500/20 px-3 py-1.5 text-xs font-semibold text-rose-200 transition hover:bg-rose-500/30"
        >
          <X className="h-3.5 w-3.5" />
          <span>{msg.rightAgentPanel.deny}</span>
        </button>
      </div>
    </div>
  );
}

export function RightAgentPanel({
  onSendPrompt,
  onRespondApproval,
}: RightAgentPanelProps) {
  const locale = useIdeStore((s) => s.locale);
  const msg = getMessages(locale);

  const modelsCatalog = useIdeStore((s) => s.modelsCatalog);
  const selectedModelId = useIdeStore((s) => s.selectedModelId);
  const setSelectedModelId = useIdeStore((s) => s.setSelectedModelId);

  const thinkingMode = useIdeStore((s) => s.thinkingMode);
  const setThinkingMode = useIdeStore((s) => s.setThinkingMode);
  const autonomyMode = useIdeStore((s) => s.autonomyMode);
  const setAutonomyMode = useIdeStore((s) => s.setAutonomyMode);

  const messages = useIdeStore((s) => s.messages);
  const pendingApprovals = useIdeStore((s) => s.pendingApprovals);
  const wsStatus = useIdeStore((s) => s.wsStatus);
  const wsLastError = useIdeStore((s) => s.wsLastError);
  const clearWsError = useIdeStore((s) => s.clearWsError);

  const activeNotebook = useIdeStore((s) => s.activeNotebook);
  const activeCellId = useIdeStore((s) => s.activeCellId);
  const setActiveCenterTab = useIdeStore((s) => s.setActiveCenterTab);
  const setActiveDiffId = useIdeStore((s) => s.setActiveDiffId);

  const [promptInput, setPromptInput] = useState("");
  const [pendingPromptLock, setPendingPromptLock] = useState(false);
  const chatContainerRef = useRef<HTMLDivElement | null>(null);
  const chatEndRef = useRef<HTMLDivElement | null>(null);
  const isNearBottomRef = useRef<boolean>(true);

  const compatibleModels = useMemo(
    () => modelsCatalog?.models.filter((m) => m.compatible) ?? [],
    [modelsCatalog]
  );

  const isStreaming = useMemo(
    () => messages.some((m) => m.role === "assistant" && !m.done),
    [messages]
  );

  const lastMessage = messages[messages.length - 1];

  useEffect(() => {
    if (!pendingPromptLock) return;
    if (
      isStreaming ||
      lastMessage?.role === "assistant" ||
      wsStatus !== "connected"
    ) {
      setPendingPromptLock(false);
    }
  }, [pendingPromptLock, isStreaming, lastMessage, wsStatus]);

  useEffect(() => {
    if (wsLastError) {
      setPendingPromptLock(false);
    }
  }, [wsLastError]);

  const handleChatScroll = () => {
    const el = chatContainerRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    isNearBottomRef.current = distanceFromBottom <= 80;
  };

  useEffect(() => {
    if (!isNearBottomRef.current) return;
    chatEndRef.current?.scrollIntoView({ behavior: "auto" });
  }, [messages, pendingApprovals.length]);

  const handleInspectDiff = (requestId: string) => {
    setActiveDiffId(`diff_${requestId}`);
    setActiveCenterTab("diff");
  };

  const handleSubmit = () => {
    const trimmed = promptInput.trim();
    if (
      !trimmed ||
      wsStatus !== "connected" ||
      !selectedModelId ||
      isStreaming ||
      pendingPromptLock
    ) {
      return;
    }
    const sent = onSendPrompt(trimmed);
    if (sent) {
      setPendingPromptLock(true);
      setPromptInput("");
    }
  };

  const handleAutonomyChange = (mode: AutonomyMode) => {
    setAutonomyMode(mode);
  };

  return (
    <aside className="flex h-full flex-col bg-[#11151c] text-zinc-100">
      {/* Header Controls: Model Picker, Thinking Mode, Autonomy Mode */}
      <div className="shrink-0 space-y-2.5 border-b border-[#27272a] p-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-1.5">
            <Sparkles className="h-4 w-4 text-zinc-400" />
            <h2 className="text-xs font-semibold uppercase tracking-wider text-zinc-200">
              {msg.rightAgentPanel.aiAgent}
            </h2>
          </div>
          <span className="font-mono text-[10px] text-zinc-500">
            {msg.rightAgentPanel.maxTurns}
          </span>
        </div>

        {/* Model Selector (Compatible Models) */}
        <div>
          <label
            htmlFor="agent-model-select"
            className="mb-1 block text-[10px] font-medium uppercase tracking-wider text-zinc-400"
          >
            {msg.rightAgentPanel.activeModelLabel}
          </label>
          <select
            id="agent-model-select"
            value={selectedModelId ?? ""}
            onChange={(e) => setSelectedModelId(e.target.value || null)}
            disabled={compatibleModels.length === 0}
            className="w-full rounded-md border border-white/10 bg-white/[0.03] px-2.5 py-1.5 font-mono text-xs text-zinc-100 focus:border-white/25 focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
          >
            {compatibleModels.length === 0 ? (
              <option value="" className="bg-[#11151c]">
                {msg.rightAgentPanel.waitingCompatibleModel}
              </option>
            ) : (
              compatibleModels.map((model) => (
                <option key={model.id} value={model.id} className="bg-[#11151c]">
                  {model.name} ({model.quantization} · {model.required_vram_gb.toFixed(1)}G)
                </option>
              ))
            )}
          </select>
        </div>

        {/* Thinking Mode & Autonomy Switches */}
        <div className="grid grid-cols-2 gap-2">
          {/* Thinking Mode Toggle */}
          <button
            type="button"
            onClick={() => setThinkingMode(!thinkingMode)}
            aria-pressed={thinkingMode}
            className={cn(
              "flex items-center justify-between rounded-md px-2.5 py-1.5 text-[11px] font-medium transition",
              thinkingMode
                ? "bg-white/[0.09] text-zinc-100"
                : "bg-white/[0.03] text-zinc-400 hover:bg-white/[0.06] hover:text-zinc-200"
            )}
          >
            <span className="flex items-center gap-1.5">
              <Brain className="h-3.5 w-3.5" />
              {msg.rightAgentPanel.thinkingLabel}
            </span>
            <span
              className={cn(
                "rounded px-1 py-0.5 font-mono text-[9px] uppercase",
                thinkingMode
                  ? "bg-white/[0.12] text-zinc-100"
                  : "bg-white/[0.05] text-zinc-500"
              )}
            >
              {thinkingMode ? msg.rightAgentPanel.on : msg.rightAgentPanel.off}
            </span>
          </button>

          {/* Autonomy Segmented Switch */}
          <div className="flex rounded-md bg-white/[0.03] p-0.5">
            <button
              type="button"
              onClick={() => handleAutonomyChange("approved")}
              aria-pressed={autonomyMode === "approved"}
              className={cn(
                "flex flex-1 items-center justify-center gap-1 rounded py-1 text-[10px] font-semibold transition",
                autonomyMode === "approved"
                  ? "bg-white/[0.11] text-zinc-100"
                  : "text-zinc-500 hover:text-zinc-300"
              )}
            >
              <ShieldCheck className="h-3 w-3" />
              {msg.rightAgentPanel.approvedMode}
            </button>
            <button
              type="button"
              onClick={() => handleAutonomyChange("autonomous")}
              aria-pressed={autonomyMode === "autonomous"}
              className={cn(
                "flex flex-1 items-center justify-center gap-1 rounded py-1 text-[10px] font-semibold transition",
                autonomyMode === "autonomous"
                  ? "bg-amber-500/15 text-amber-300"
                  : "text-zinc-500 hover:text-zinc-300"
              )}
            >
              <Zap className="h-3 w-3" />
              {msg.rightAgentPanel.autonomousMode}
            </button>
          </div>
        </div>

        {autonomyMode === "autonomous" && (
          <p className="text-[10px] leading-snug text-amber-300/80">
            {msg.rightAgentPanel.autonomousNotice}
          </p>
        )}
      </div>

      {/* Pending Tool Approval Cards */}
      {pendingApprovals.length > 0 && (
        <div className="max-h-[42%] shrink-0 space-y-2 overflow-y-auto border-b border-[#27272a] bg-[#0b0d10]/70 p-3">
          <div className="flex items-center justify-between text-[11px] font-semibold text-amber-300">
            <span>
              {msg.rightAgentPanel.pendingApprovals} ({pendingApprovals.length})
            </span>
          </div>
          {pendingApprovals.map((req) => (
            <ApprovalCard
              key={req.request_id}
              request={req}
              onRespond={onRespondApproval}
              onInspectDiff={handleInspectDiff}
            />
          ))}
        </div>
      )}

      {/* WebSocket Structured Error Banner */}
      {wsLastError && (
        <div className="flex shrink-0 items-start justify-between gap-2 border-b border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-200">
          <div className="flex items-start gap-2">
            <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-400" />
            <div>
              <span className="font-mono text-[10px] font-bold uppercase text-rose-300">
                [{wsLastError.code}]
              </span>{" "}
              <span>{wsLastError.message}</span>
            </div>
          </div>
          <button
            type="button"
            onClick={clearWsError}
            className="rounded p-0.5 text-rose-300 hover:bg-rose-500/20"
            aria-label={msg.rightAgentPanel.dismissErrorAriaLabel}
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Streaming Chat History */}
      <div
        ref={chatContainerRef}
        onScroll={handleChatScroll}
        className="min-h-0 flex-1 space-y-2.5 overflow-y-auto p-3"
      >
        {messages.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center gap-2.5 px-4 text-center">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-white/[0.04] text-zinc-400">
              <Bot className="h-5 w-5" />
            </div>
            <p className="text-xs font-medium text-zinc-300">
              {msg.rightAgentPanel.agentReadyTitle}
            </p>
            <p className="text-[11px] leading-relaxed text-zinc-500">
              {msg.rightAgentPanel.agentReadyPrefix}{" "}
              <span className="font-mono text-zinc-400">&lt;think&gt;</span>{" "}
              {msg.rightAgentPanel.agentReadySuffix}
            </p>
          </div>
        ) : (
          messages.map((chatMsg) => (
            <div
              key={chatMsg.id}
              className={cn(
                "rounded-lg px-3 py-2.5",
                chatMsg.role === "user"
                  ? "bg-white/[0.07]"
                  : "bg-white/[0.025]"
              )}
            >
              <div className="mb-1.5 flex items-center justify-between gap-2 text-[10px] text-zinc-400">
                <div className="flex items-center gap-1.5 font-semibold text-zinc-200">
                  {chatMsg.role === "user" ? (
                    <>
                      <UserIcon className="h-3 w-3 text-zinc-300" />
                      <span>{msg.rightAgentPanel.you}</span>
                    </>
                  ) : (
                    <>
                      <Bot className="h-3 w-3 text-emerald-400" />
                      <span>{msg.rightAgentPanel.agent}</span>
                      {!chatMsg.done && (
                        <Loader2 className="h-3 w-3 animate-spin text-zinc-400" />
                      )}
                    </>
                  )}
                </div>

                <div className="flex items-center gap-2 font-mono tabular-nums text-zinc-500">
                  {chatMsg.turn_count !== null && chatMsg.max_turns !== null && (
                    <span>
                      {msg.rightAgentPanel.turnLabel} {chatMsg.turn_count}/
                      {chatMsg.max_turns}
                    </span>
                  )}
                  <span>{formatTimeOnly(chatMsg.timestamp)}</span>
                </div>
              </div>

              {chatMsg.role === "assistant" && (
                <ThinkingAccordion message={chatMsg} />
              )}

              <div className="whitespace-pre-wrap break-words text-xs leading-relaxed text-zinc-100">
                {chatMsg.content ||
                  (chatMsg.role === "assistant" && !chatMsg.done ? (
                    <span className="italic text-zinc-500">
                      {msg.rightAgentPanel.waitingResponse}
                    </span>
                  ) : null)}
              </div>
            </div>
          ))
        )}
        <div ref={chatEndRef} />
      </div>

      {/* Prompt Composer */}
      <div className="shrink-0 border-t border-[#27272a] bg-[#0b0d10] p-3">
        {activeNotebook && (
          <div className="mb-1.5 flex items-center justify-between px-0.5 font-mono text-[10px] text-zinc-500">
            <span className="truncate">
              {msg.rightAgentPanel.contextLabel} {activeNotebook.name}
            </span>
            {activeCellId && (
              <span className="shrink-0 text-zinc-300">
                cell:{activeCellId.slice(0, 8)}
              </span>
            )}
          </div>
        )}

        {wsStatus === "connected" && !selectedModelId && (
          <p className="mb-2 text-[10px] text-amber-300/80">
            {msg.rightAgentPanel.selectModelHint}
          </p>
        )}

        <div className="relative">
          <textarea
            aria-label={msg.rightAgentPanel.promptAriaLabel}
            value={promptInput}
            onChange={(e) => setPromptInput(e.target.value)}
            onKeyDown={(e) => {
              if (
                e.key === "Enter" &&
                !e.shiftKey &&
                !e.nativeEvent.isComposing
              ) {
                e.preventDefault();
                handleSubmit();
              }
            }}
            rows={3}
            placeholder={
              wsStatus === "connected"
                ? msg.rightAgentPanel.promptPlaceholderConnected
                : msg.rightAgentPanel.promptPlaceholderDisconnected
            }
            disabled={wsStatus !== "connected"}
            className="w-full resize-none rounded-lg border border-white/10 bg-[#11151c] p-2.5 pr-11 text-xs text-zinc-100 placeholder:text-zinc-500 focus:border-white/25 focus:outline-none disabled:cursor-not-allowed disabled:opacity-50"
          />

          <button
            type="button"
            onClick={handleSubmit}
            disabled={
              wsStatus !== "connected" ||
              promptInput.trim().length === 0 ||
              !selectedModelId ||
              isStreaming ||
              pendingPromptLock
            }
            aria-label={msg.rightAgentPanel.sendAriaLabel}
            title={msg.rightAgentPanel.sendTooltip}
            className="absolute bottom-2.5 right-2.5 flex h-7 w-7 items-center justify-center rounded-md bg-zinc-100 text-zinc-950 transition hover:bg-white disabled:cursor-not-allowed disabled:bg-white/[0.06] disabled:text-zinc-600"
          >
            {isStreaming || pendingPromptLock ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Send className="h-3.5 w-3.5" />
            )}
          </button>
        </div>
      </div>
    </aside>
  );
}
