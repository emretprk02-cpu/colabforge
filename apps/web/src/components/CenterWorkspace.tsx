"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import dynamic from "next/dynamic";
import { Panel, PanelGroup, PanelResizeHandle } from "react-resizable-panels";
import {
  AlertCircle,
  Check,
  CheckCircle2,
  Clock,
  FileDiff,
  FileText,
  Layers,
  Loader2,
  PanelBottom,
  ShieldAlert,
  Terminal as TerminalIcon,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { getMessages } from "@/lib/i18n";
import { useIdeStore } from "@/store/ideStore";
import { cn, formatDurationMs, formatTimeOnly } from "@/lib/utils";
import type { NotebookCell } from "@/types/agent";

function MonacoDiffLoadingFallback() {
  const locale = useIdeStore((s) => s.locale);
  const msg = getMessages(locale);
  return (
    <div className="flex h-full items-center justify-center bg-[#0b0d10] text-xs text-zinc-400">
      {msg.centerWorkspace.monacoLoading}
    </div>
  );
}

const MonacoDiffPane = dynamic(
  () => import("@/components/MonacoDiffPane").then((mod) => mod.MonacoDiffPane),
  {
    ssr: false,
    loading: () => <MonacoDiffLoadingFallback />,
  }
);

interface CenterWorkspaceProps {
  onRespondApproval: (
    requestId: string,
    approved: boolean,
    reason?: string | null
  ) => void;
}

function extractNotebookOutputText(output: Record<string, unknown>): {
  kind: "stdout" | "stderr" | "error" | "result";
  text: string;
} | null {
  const outputType = String(output.output_type ?? "");

  if (outputType === "stream") {
    const rawText = output.text;
    const text = Array.isArray(rawText)
      ? rawText.map(String).join("")
      : typeof rawText === "string"
        ? rawText
        : "";
    const streamName = output.name === "stderr" ? "stderr" : "stdout";
    return text ? { kind: streamName, text } : null;
  }

  if (outputType === "error") {
    const ename = String(output.ename ?? "Error");
    const evalue = String(output.evalue ?? "");
    const tb = Array.isArray(output.traceback)
      ? output.traceback.map(String).join("\n")
      : "";
    return {
      kind: "error",
      text: tb || `${ename}: ${evalue}`,
    };
  }

  if (outputType === "execute_result" || outputType === "display_data") {
    const data = output.data as Record<string, unknown> | undefined;
    if (!data) return null;
    const plain = data["text/plain"];
    const text = Array.isArray(plain)
      ? plain.map(String).join("")
      : typeof plain === "string"
        ? plain
        : "";
    return text ? { kind: "result", text } : null;
  }

  return null;
}

function NotebookCellCard({
  cell,
  index,
  selected,
  onSelect,
  activeContextLabel,
}: {
  cell: NotebookCell;
  index: number;
  selected: boolean;
  onSelect: () => void;
  activeContextLabel: string;
}) {
  const parsedOutputs = useMemo(
    () =>
      cell.outputs
        .map(extractNotebookOutputText)
        .filter((item): item is NonNullable<typeof item> => item !== null),
    [cell.outputs]
  );

  return (
      <div
        role="button"
        tabIndex={0}
        onClick={onSelect}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onSelect();
          }
        }}
        className={cn(
          "cursor-pointer rounded-lg border transition focus:outline-none focus:ring-2 focus:ring-sky-500/50",
          selected
            ? "border-white/25 bg-[#11151c]"
            : "border-white/[0.07] bg-[#11151c]/60 hover:border-white/15"
        )}
      >
        <div className="flex items-center justify-between border-b border-white/[0.06] px-3 py-1.5 text-[11px]">
          <div className="flex items-center gap-2">
            <span className="font-mono text-zinc-400">
              {cell.cell_type === "code"
                ? `In [${cell.execution_count ?? " "}]`
                : cell.cell_type.toUpperCase()}
            </span>
            <span className="rounded bg-white/[0.05] px-1.5 py-0.5 font-mono text-[10px] text-zinc-500">
              #{index}
            </span>
          </div>
          {selected && (
            <span className="rounded bg-white/[0.07] px-1.5 py-0.5 text-[10px] font-medium text-zinc-200">
              {activeContextLabel}
            </span>
          )}
        </div>

        <pre
          className={cn(
            "overflow-x-auto p-3 text-xs leading-relaxed",
            cell.cell_type === "markdown"
              ? "whitespace-pre-wrap font-sans text-zinc-300"
              : "font-mono text-zinc-100"
          )}
        >
          {cell.source || " "}
        </pre>

        {parsedOutputs.length > 0 && (
          <div className="space-y-1.5 border-t border-white/[0.06] bg-[#0b0d10]/80 p-2.5">
            {parsedOutputs.map((out, idx) => (
              <pre
                key={idx}
                className={cn(
                  "max-h-56 overflow-auto whitespace-pre-wrap rounded p-2 font-mono text-[11px] leading-relaxed",
                  out.kind === "error" || out.kind === "stderr"
                    ? "bg-rose-950/35 text-rose-200"
                    : "bg-white/[0.03] text-zinc-300"
                )}
              >
              {out.text}
            </pre>
          ))}
        </div>
      )}
    </div>
  );
}

function TerminalPane() {
  const locale = useIdeStore((s) => s.locale);
  const msg = getMessages(locale);

  const terminalEntries = useIdeStore((s) => s.terminalEntries);
  const clearTerminal = useIdeStore((s) => s.clearTerminal);
  const [onlyErrors, setOnlyErrors] = useState(false);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const visibleEntries = useMemo(
    () =>
      onlyErrors
        ? terminalEntries.filter(
            (e) => e.level === "stderr" || e.level === "error" || e.timed_out
          )
        : terminalEntries,
    [onlyErrors, terminalEntries]
  );

  const latestEntryId = visibleEntries[visibleEntries.length - 1]?.id ?? null;

  useEffect(() => {
    if (latestEntryId) {
      bottomRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }, [latestEntryId]);

  return (
    <div className="flex h-full flex-col bg-[#0b0d10]">
      <div className="flex h-8 shrink-0 items-center justify-between border-b border-[#27272a] bg-[#11151c] px-3">
        <div className="flex items-center gap-2">
          <TerminalIcon className="h-3.5 w-3.5 text-zinc-400" />
          <span className="text-[11px] font-semibold uppercase tracking-wider text-zinc-300">
            {msg.centerWorkspace.liveTerminal}
          </span>
          <span className="rounded bg-white/[0.06] px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">
            {visibleEntries.length}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setOnlyErrors((v) => !v)}
            className={cn(
              "rounded px-2 py-0.5 text-[10px] font-medium transition",
              onlyErrors
                ? "bg-rose-500/20 text-rose-300"
                : "bg-white/[0.04] text-zinc-400 hover:bg-white/[0.08] hover:text-zinc-200"
            )}
          >
            {msg.centerWorkspace.onlyErrors}
          </button>
          <button
            type="button"
            onClick={clearTerminal}
            title={msg.centerWorkspace.clearTerminalTooltip}
            className="rounded p-1 text-zinc-400 transition hover:bg-white/[0.06] hover:text-zinc-100"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto p-3 font-mono text-xs">
        {visibleEntries.length === 0 ? (
          <div className="flex h-full items-center justify-center text-zinc-600">
            {msg.centerWorkspace.noTerminalOutput}
          </div>
        ) : (
          <div className="space-y-1.5">
            {visibleEntries.map((entry) => (
              <div
                key={entry.id}
                className={cn(
                  "rounded px-2.5 py-1.5",
                  entry.level === "error" || entry.level === "stderr"
                    ? "bg-rose-950/30 text-rose-200"
                    : entry.level === "success"
                      ? "bg-emerald-950/25 text-emerald-200"
                      : entry.level === "stdout"
                        ? "bg-white/[0.04] text-zinc-200"
                        : "bg-white/[0.02] text-zinc-400"
                )}
              >
                <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-[10px] text-zinc-500">
                  <div className="flex items-center gap-2">
                    <span className="tabular-nums">
                      {formatTimeOnly(entry.timestamp)}
                    </span>
                    <span className="rounded bg-white/[0.05] px-1.5 py-0.5 text-zinc-300">
                      {entry.source}
                    </span>
                    <span className="uppercase">{entry.level}</span>
                  </div>
                  <div className="flex items-center gap-2 tabular-nums">
                    {typeof entry.exit_code === "number" && (
                      <span
                        className={cn(
                          entry.exit_code === 0
                            ? "text-emerald-400"
                            : "text-rose-400"
                        )}
                      >
                        exit={entry.exit_code}
                      </span>
                    )}
                    {typeof entry.duration_ms === "number" && (
                      <span>{formatDurationMs(entry.duration_ms)}</span>
                    )}
                    {entry.timed_out && (
                      <span className="rounded bg-amber-500/20 px-1 text-amber-300">
                        TIMEOUT
                      </span>
                    )}
                  </div>
                </div>
                <pre className="whitespace-pre-wrap break-words leading-relaxed">
                  {entry.text}
                </pre>
              </div>
            ))}
            <div ref={bottomRef} />
          </div>
        )}
      </div>
    </div>
  );
}

export function CenterWorkspace({ onRespondApproval }: CenterWorkspaceProps) {
  const locale = useIdeStore((s) => s.locale);
  const msg = getMessages(locale);

  const activeCenterTab = useIdeStore((s) => s.activeCenterTab);
  const setActiveCenterTab = useIdeStore((s) => s.setActiveCenterTab);
  const splitTerminalOpen = useIdeStore((s) => s.splitTerminalOpen);
  const toggleSplitTerminal = useIdeStore((s) => s.toggleSplitTerminal);

  const activeNotebook = useIdeStore((s) => s.activeNotebook);
  const notebookContentLoading = useIdeStore((s) => s.notebookContentLoading);
  const notebookContentError = useIdeStore((s) => s.notebookContentError);
  const activeCellId = useIdeStore((s) => s.activeCellId);
  const setActiveCellId = useIdeStore((s) => s.setActiveCellId);

  const liveExecutions = useIdeStore((s) => s.liveExecutions);
  const diffs = useIdeStore((s) => s.diffs);
  const activeDiffId = useIdeStore((s) => s.activeDiffId);
  const setActiveDiffId = useIdeStore((s) => s.setActiveDiffId);
  const pendingApprovals = useIdeStore((s) => s.pendingApprovals);

  const selectedDiff = useMemo(
    () => diffs.find((d) => d.id === activeDiffId) ?? diffs[0] ?? null,
    [activeDiffId, diffs]
  );

  const matchingPendingApproval = useMemo(() => {
    if (!selectedDiff?.request_id) return null;
    return (
      pendingApprovals.find((p) => p.request_id === selectedDiff.request_id) ??
      null
    );
  }, [pendingApprovals, selectedDiff]);

  const primaryView = (
    <div className="flex h-full flex-col bg-[#0b0d10]">
      {activeCenterTab === "cells" && (
        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          {notebookContentError && (
            <div className="mb-4 flex items-center gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-200">
              <AlertCircle className="h-4 w-4 shrink-0 text-rose-400" />
              <span>{notebookContentError}</span>
            </div>
          )}

          {/* Live Agent Cell Execution Stream */}
          {liveExecutions.length > 0 && (
            <div className="mb-5">
              <div className="mb-2 flex items-center gap-2">
                <span className="h-2 w-2 rounded-full bg-sky-400" />
                <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-300">
                  {msg.centerWorkspace.liveAgentCellStream} ({liveExecutions.length})
                </h3>
              </div>

              <div className="space-y-3">
                {liveExecutions.map((exec) => (
                  <div
                    key={exec.execution_id}
                    className={cn(
                      "rounded-lg border bg-[#11151c]",
                      exec.status === "running"
                        ? "border-white/25"
                        : exec.status === "ok"
                          ? "border-white/[0.08]"
                          : "border-rose-500/40"
                    )}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.06] px-3 py-1.5 text-[11px]">
                      <div className="flex items-center gap-2">
                        {exec.status === "running" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin text-sky-400" />
                        ) : exec.status === "ok" ? (
                          <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
                        ) : (
                          <XCircle className="h-3.5 w-3.5 text-rose-400" />
                        )}
                        <span className="font-mono font-semibold text-zinc-100">
                          {msg.centerWorkspace.cellLabel} #{exec.cell_index}
                        </span>
                        <span className="font-mono text-[10px] text-zinc-500">
                          {exec.execution_id}
                        </span>
                      </div>

                      <div className="flex items-center gap-2 font-mono text-[10px] tabular-nums text-zinc-400">
                        <span className="flex items-center gap-1">
                          <Clock className="h-3 w-3" />
                          {exec.duration_ms !== null
                            ? formatDurationMs(exec.duration_ms)
                            : `max ${exec.timeout_seconds}s`}
                        </span>
                        {exec.exit_code !== null && (
                          <span
                            className={cn(
                              "rounded px-1.5 py-0.5 font-semibold",
                              exec.exit_code === 0
                                ? "bg-emerald-500/15 text-emerald-300"
                                : "bg-rose-500/15 text-rose-300"
                            )}
                          >
                            exit {exec.exit_code}
                          </span>
                        )}
                        {exec.timed_out && (
                          <span className="rounded bg-amber-500/20 px-1.5 py-0.5 font-semibold text-amber-300">
                            TIMEOUT
                          </span>
                        )}
                      </div>
                    </div>

                    {exec.code && (
                      <pre className="overflow-x-auto p-3 font-mono text-xs leading-relaxed text-zinc-100">
                        {exec.code}
                      </pre>
                    )}

                    {(exec.stdout || exec.stderr) && (
                      <div className="space-y-1.5 border-t border-white/[0.06] bg-[#0b0d10]/80 p-2.5">
                        {exec.stdout && (
                          <pre className="max-h-56 overflow-auto whitespace-pre-wrap rounded bg-white/[0.03] p-2 font-mono text-[11px] text-zinc-200">
                            {exec.stdout}
                          </pre>
                        )}
                        {exec.stderr && (
                          <pre className="max-h-56 overflow-auto whitespace-pre-wrap rounded bg-rose-950/35 p-2 font-mono text-[11px] text-rose-200">
                            {exec.stderr}
                          </pre>
                        )}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Opened Google Drive Notebook Cells */}
          {notebookContentLoading ? (
            <div className="flex items-center justify-center gap-2 py-16 text-xs text-zinc-400">
              <Loader2 className="h-4 w-4 animate-spin text-sky-400" />
              <span>{msg.centerWorkspace.loadingNotebookCells}</span>
            </div>
          ) : activeNotebook ? (
            <div className="space-y-3">
              <div className="flex items-center justify-between border-b border-white/[0.06] pb-2">
                <div className="flex items-center gap-2">
                  <FileText className="h-4 w-4 text-zinc-400" />
                  <h3 className="font-mono text-xs font-semibold text-zinc-100">
                    {activeNotebook.name}
                  </h3>
                </div>
                <span className="font-mono text-[11px] text-zinc-500">
                  {msg.centerWorkspace.cellsCount(activeNotebook.cells.length)}
                </span>
              </div>

              {activeNotebook.cells.length === 0 ? (
                <div className="rounded-lg bg-white/[0.02] p-8 text-center text-xs text-zinc-500">
                  {msg.centerWorkspace.noCellsInNotebook}
                </div>
              ) : (
                activeNotebook.cells.map((cell, index) => {
                  const resolvedId = cell.id || String(index);
                  return (
                    <NotebookCellCard
                      key={resolvedId}
                      cell={cell}
                      index={index}
                      selected={activeCellId === resolvedId}
                      onSelect={() => setActiveCellId(resolvedId)}
                      activeContextLabel={msg.centerWorkspace.activeContext}
                    />
                  );
                })
              )}
            </div>
          ) : liveExecutions.length === 0 ? (
            <div className="flex h-full min-h-[260px] flex-col items-center justify-center gap-3 text-center">
              <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-white/[0.04] text-zinc-400">
                <Layers className="h-5 w-5" />
              </div>
              <div className="max-w-sm space-y-1">
                <p className="text-sm font-medium text-zinc-200">
                  {msg.centerWorkspace.liveCellStreamReady}
                </p>
                <p className="text-xs text-zinc-500">
                  {msg.centerWorkspace.liveCellStreamEmptyPrefix}{" "}
                  <span className="font-mono">.ipynb</span>{" "}
                  {msg.centerWorkspace.liveCellStreamEmptySuffix}
                </p>
              </div>
            </div>
          ) : null}
        </div>
      )}

      {activeCenterTab === "diff" && (
        <div className="flex min-h-0 flex-1 flex-col">
          {selectedDiff ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#27272a] bg-[#11151c] px-3 py-2">
                <div className="flex min-w-0 items-center gap-2">
                  <select
                    aria-label={msg.centerWorkspace.selectDiffAriaLabel}
                    value={selectedDiff.id}
                    onChange={(e) => setActiveDiffId(e.target.value)}
                    className="max-w-[260px] truncate rounded border border-[#27272a] bg-[#0b0d10] px-2 py-1 font-mono text-xs text-zinc-100 focus:border-sky-500 focus:outline-none"
                  >
                    {diffs.map((d) => (
                      <option key={d.id} value={d.id}>
                        {d.target_path} ({d.tool_name})
                      </option>
                    ))}
                  </select>

                  {selectedDiff.requires_drive_protection && (
                    <span className="inline-flex items-center gap-1 rounded border border-rose-500/50 bg-rose-500/15 px-2 py-0.5 text-[10px] font-bold text-rose-300">
                      <ShieldAlert className="h-3 w-3" />
                      {msg.centerWorkspace.driveProtectionBadge}
                    </span>
                  )}

                  <span className="hidden truncate text-xs text-zinc-400 xl:inline">
                    {selectedDiff.action_summary}
                  </span>
                </div>

                {matchingPendingApproval && (
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() =>
                        onRespondApproval(
                          matchingPendingApproval.request_id,
                          true
                        )
                      }
                      className="flex items-center gap-1 rounded border border-emerald-500/50 bg-emerald-500/20 px-2.5 py-1 text-xs font-semibold text-emerald-200 transition hover:bg-emerald-500/30"
                    >
                      <Check className="h-3.5 w-3.5" />
                      {msg.centerWorkspace.approve}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        onRespondApproval(
                          matchingPendingApproval.request_id,
                          false,
                          msg.centerWorkspace.deniedInDiffReason
                        )
                      }
                      className="flex items-center gap-1 rounded border border-rose-500/50 bg-rose-500/20 px-2.5 py-1 text-xs font-semibold text-rose-200 transition hover:bg-rose-500/30"
                    >
                      <X className="h-3.5 w-3.5" />
                      {msg.centerWorkspace.deny}
                    </button>
                  </div>
                )}
              </div>

              <div className="min-h-0 flex-1">
                <MonacoDiffPane
                  original={selectedDiff.diff_before}
                  modified={selectedDiff.diff_after}
                  targetPath={selectedDiff.target_path}
                />
              </div>
            </>
          ) : (
            <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center">
              <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-white/[0.04] text-zinc-400">
                <FileDiff className="h-5 w-5" />
              </div>
              <div className="max-w-sm space-y-1">
                <p className="text-sm font-medium text-zinc-200">
                  {msg.centerWorkspace.monacoDiffTitle}
                </p>
                <p className="text-xs text-zinc-500">
                  {msg.centerWorkspace.monacoDiffEmptyPrefix}
                  <span className="font-mono">tool_approval_request</span>
                  {msg.centerWorkspace.monacoDiffEmptySuffix}
                </p>
              </div>
            </div>
          )}
        </div>
      )}

      {activeCenterTab === "terminal" && <TerminalPane />}
    </div>
  );

  const showSplitTerminal = activeCenterTab !== "terminal" && splitTerminalOpen;

  return (
    <main className="flex h-full flex-col bg-[#0b0d10]">
      {/* Center Workspace Tab Header */}
      <div className="flex h-10 shrink-0 items-center justify-between border-b border-[#27272a] bg-[#11151c] px-2">
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => setActiveCenterTab("cells")}
            className={cn(
              "flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition",
              activeCenterTab === "cells"
                ? "bg-white/[0.08] text-zinc-100"
                : "text-zinc-400 hover:bg-white/[0.04] hover:text-zinc-200"
            )}
          >
            <Layers
              className={cn(
                "h-3.5 w-3.5",
                activeCenterTab === "cells" ? "text-zinc-200" : "text-zinc-500"
              )}
            />
            <span>{msg.centerWorkspace.tabLiveCells}</span>
            {liveExecutions.length > 0 && (
              <span className="rounded bg-white/[0.08] px-1.5 py-0.5 font-mono text-[10px] text-zinc-300">
                {liveExecutions.length}
              </span>
            )}
          </button>

          <button
            type="button"
            onClick={() => setActiveCenterTab("diff")}
            className={cn(
              "flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition",
              activeCenterTab === "diff"
                ? "bg-white/[0.08] text-zinc-100"
                : "text-zinc-400 hover:bg-white/[0.04] hover:text-zinc-200"
            )}
          >
            <FileDiff
              className={cn(
                "h-3.5 w-3.5",
                activeCenterTab === "diff" ? "text-zinc-200" : "text-zinc-500"
              )}
            />
            <span>{msg.centerWorkspace.tabDiffEditor}</span>
            {diffs.length > 0 && (
              <span className="rounded bg-white/[0.08] px-1.5 py-0.5 font-mono text-[10px] text-zinc-300">
                {diffs.length}
              </span>
            )}
          </button>

          <button
            type="button"
            onClick={() => setActiveCenterTab("terminal")}
            className={cn(
              "flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition",
              activeCenterTab === "terminal"
                ? "bg-white/[0.08] text-zinc-100"
                : "text-zinc-400 hover:bg-white/[0.04] hover:text-zinc-200"
            )}
          >
            <TerminalIcon
              className={cn(
                "h-3.5 w-3.5",
                activeCenterTab === "terminal" ? "text-zinc-200" : "text-zinc-500"
              )}
            />
            <span>{msg.centerWorkspace.tabTerminal}</span>
          </button>
        </div>

        {/* Split Bottom Terminal Toggle */}
        {activeCenterTab !== "terminal" && (
          <button
            type="button"
            onClick={toggleSplitTerminal}
            title={msg.centerWorkspace.splitTerminalTooltip}
            className={cn(
              "flex items-center gap-1.5 rounded-md px-2.5 py-1 text-[11px] font-medium transition",
              splitTerminalOpen
                ? "bg-white/[0.08] text-zinc-100"
                : "text-zinc-400 hover:bg-white/[0.04] hover:text-zinc-200"
            )}
          >
            <PanelBottom className="h-3.5 w-3.5" />
            <span className="hidden md:inline">
              {msg.centerWorkspace.splitTerminal}
            </span>
          </button>
        )}
      </div>

      {/* Main Content + Optional Docked Live Terminal */}
      <div className="min-h-0 flex-1">
        <PanelGroup direction="vertical" autoSaveId="colab-ide-center-split">
          <Panel
            id="center-primary"
            order={1}
            defaultSize={showSplitTerminal ? 70 : 100}
            minSize={30}
          >
            {primaryView}
          </Panel>
          {showSplitTerminal && (
            <>
              <PanelResizeHandle className="h-px bg-[#27272a]/80" />
              <Panel id="center-terminal" order={2} defaultSize={30} minSize={15}>
                <TerminalPane />
              </Panel>
            </>
          )}
        </PanelGroup>
      </div>
    </main>
  );
}
