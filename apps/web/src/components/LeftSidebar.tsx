"use client";

import { useCallback, useMemo, useState } from "react";
import {
  AlertCircle,
  BookOpen,
  CheckCircle2,
  Cpu,
  Download,
  FileCode2,
  Loader2,
  Lock,
  LogOut,
  RefreshCw,
  Search,
  User as UserIcon,
} from "lucide-react";
import { DeployStorageDialog } from "@/components/DeployStorageDialog";
import { getMessages } from "@/lib/i18n";
import { useIdeStore } from "@/store/ideStore";
import { cn, formatTimestamp } from "@/lib/utils";
import type { ModelCatalogEntry, StorageTarget } from "@/types/agent";

type ModelCategoryFilter =
  | "all"
  | "uncensored"
  | "cybersec_systems"
  | "thinking";

const MODEL_CATEGORY_IDS: ModelCategoryFilter[] = [
  "all",
  "uncensored",
  "cybersec_systems",
  "thinking",
];

interface LeftSidebarProps {
  onRefreshNotebooks: () => void;
  onOpenNotebook: (fileId: string) => void;
  onRefreshModels: () => void;
  onDeployModel: (
    modelId: string,
    contextLength: number | null,
    storageTarget: StorageTarget
  ) => void;
  onLogout: () => void;
}

export function LeftSidebar({
  onRefreshNotebooks,
  onOpenNotebook,
  onRefreshModels,
  onDeployModel,
  onLogout,
}: LeftSidebarProps) {
  const locale = useIdeStore((s) => s.locale);
  const msg = getMessages(locale);

  const user = useIdeStore((s) => s.user);
  const subscription = useIdeStore((s) => s.subscription);
  const notebooks = useIdeStore((s) => s.notebooks);
  const notebooksLoading = useIdeStore((s) => s.notebooksLoading);
  const notebooksError = useIdeStore((s) => s.notebooksError);
  const activeNotebook = useIdeStore((s) => s.activeNotebook);
  const notebookContentLoading = useIdeStore((s) => s.notebookContentLoading);

  const runtime = useIdeStore((s) => s.runtime);
  const modelsCatalog = useIdeStore((s) => s.modelsCatalog);
  const modelsLoading = useIdeStore((s) => s.modelsLoading);
  const modelsError = useIdeStore((s) => s.modelsError);
  const deployingModelId = useIdeStore((s) => s.deployingModelId);
  const deployingStorageTarget = useIdeStore((s) => s.deployingStorageTarget);
  const rememberedStorageTarget = useIdeStore(
    (s) => s.rememberedStorageTarget
  );
  const setRememberedStorageTarget = useIdeStore(
    (s) => s.setRememberedStorageTarget
  );
  const deployMessage = useIdeStore((s) => s.deployMessage);
  const selectedModelId = useIdeStore((s) => s.selectedModelId);
  const setSelectedModelId = useIdeStore((s) => s.setSelectedModelId);

  const [notebookQuery, setNotebookQuery] = useState("");
  const [modelCategory, setModelCategory] =
    useState<ModelCategoryFilter>("all");
  const [pendingDeployModel, setPendingDeployModel] =
    useState<ModelCatalogEntry | null>(null);

  const handleCloseDeployDialog = useCallback(() => {
    setPendingDeployModel(null);
  }, []);

  const isRuntimeRunning =
    runtime?.state === "running" || runtime?.state === "warning_25m";

  const subscriptionTier = subscription?.tier ?? "UNKNOWN";
  const subscriptionLabel =
    subscriptionTier === "PRO_PLUS"
      ? "Pro+"
      : subscriptionTier === "PRO"
        ? "Pro"
        : subscriptionTier === "FREE"
          ? "Free"
          : subscription?.label || msg.leftSidebar.unknownPlan;

  const subscriptionBadgeClass =
    subscriptionTier === "PRO_PLUS"
      ? "border-amber-500/40 bg-amber-500/15 text-amber-300"
      : subscriptionTier === "PRO"
        ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
        : subscriptionTier === "FREE"
          ? "border-sky-500/35 bg-sky-500/15 text-sky-300"
          : "border-[#27272a] bg-white/[0.04] text-zinc-400";

  const subscriptionTooltip =
    subscriptionTier === "UNKNOWN" || !subscription
      ? msg.leftSidebar.planUnknownTooltip
      : subscription.paid_compute_units_balance !== null
        ? `${msg.leftSidebar.planLabel}: ${subscriptionLabel} · ${msg.leftSidebar.remainingComputeUnits}: ${subscription.paid_compute_units_balance.toFixed(1)}`
        : `${msg.leftSidebar.planLabel}: ${subscriptionLabel}`;

  const filteredNotebooks = useMemo(() => {
    const q = notebookQuery.trim().toLowerCase();
    if (!q) return notebooks;
    return notebooks.filter((nb) => nb.name.toLowerCase().includes(q));
  }, [notebookQuery, notebooks]);

  const filteredModels = useMemo(() => {
    const allModels = modelsCatalog?.models ?? [];
    switch (modelCategory) {
      case "uncensored":
        return allModels.filter((m) => m.tags.includes("uncensored"));
      case "cybersec_systems":
        return allModels.filter(
          (m) => m.tags.includes("cybersec") || m.tags.includes("systems")
        );
      case "thinking":
        return allModels.filter((m) => m.supports_thinking);
      default:
        return allModels;
    }
  }, [modelCategory, modelsCatalog]);

  return (
    <aside className="flex h-full flex-col bg-[#11151c] text-zinc-100">
      {/* Section 1: Google User Profile + Logout */}
      <div className="shrink-0 border-b border-[#27272a] p-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2.5">
            {user?.picture ? (
              <img
                src={user.picture}
                alt={user.name}
                referrerPolicy="no-referrer"
                className="h-8 w-8 shrink-0 rounded-full border border-[#27272a] object-cover"
              />
            ) : (
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-[#27272a] bg-[#161b24] text-zinc-400">
                <UserIcon className="h-4 w-4" />
              </div>
            )}
            <div className="min-w-0">
              <div className="flex items-center gap-1.5">
                <p className="truncate text-xs font-semibold text-zinc-100">
                  {user?.name ?? msg.leftSidebar.googleUserFallback}
                </p>
                <span
                  title={subscriptionTooltip}
                  className={cn(
                    "shrink-0 rounded border px-1.5 py-0.5 text-[10px] font-semibold leading-none",
                    subscriptionBadgeClass
                  )}
                >
                  {subscriptionLabel}
                </span>
              </div>
              <p className="truncate text-[11px] text-zinc-400">
                {user?.email ?? ""}
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={onLogout}
            title={msg.leftSidebar.logoutTooltip}
            className="flex shrink-0 items-center gap-1 rounded-md px-2 py-1.5 text-[11px] font-medium text-zinc-400 transition hover:bg-white/[0.06] hover:text-rose-300"
          >
            <LogOut className="h-3.5 w-3.5" />
            <span className="hidden xl:inline">{msg.leftSidebar.logout}</span>
          </button>
        </div>
      </div>

      {/* Scrollable Sections: Drive Notebooks & Compatible Models */}
      <div className="flex min-h-0 flex-1 flex-col divide-y divide-[#27272a] overflow-hidden">
        {/* Section 2: Google Drive .ipynb Notebooks */}
        <section className="flex min-h-0 flex-[4] flex-col">
          <div className="flex shrink-0 items-center justify-between px-3 py-2">
            <div className="flex items-center gap-1.5">
              <BookOpen className="h-3.5 w-3.5 text-zinc-400" />
              <h2 className="text-[11px] font-semibold uppercase tracking-wider text-zinc-400">
                {msg.leftSidebar.driveNotebooks}
              </h2>
              <span className="rounded bg-white/[0.05] px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">
                {notebooks.length}
              </span>
            </div>
            <button
              type="button"
              onClick={onRefreshNotebooks}
              disabled={notebooksLoading}
              title={msg.leftSidebar.refreshNotebooksTooltip}
              className="rounded p-1 text-zinc-400 transition hover:bg-white/[0.06] hover:text-zinc-100 disabled:opacity-50"
            >
              <RefreshCw
                className={cn("h-3.5 w-3.5", notebooksLoading && "animate-spin")}
              />
            </button>
          </div>

          <div className="shrink-0 px-3 pb-2">
            <div className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-500" />
              <input
                type="text"
                value={notebookQuery}
                onChange={(e) => setNotebookQuery(e.target.value)}
                placeholder={msg.leftSidebar.searchNotebooksPlaceholder}
                className="w-full rounded-md border border-white/10 bg-white/[0.03] py-1.5 pl-8 pr-2.5 text-xs text-zinc-200 placeholder:text-zinc-500 focus:border-white/25 focus:outline-none"
              />
            </div>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
            {notebooksError && (
              <div className="mx-1 mb-2 flex items-start gap-2 rounded-md border border-rose-500/30 bg-rose-500/10 p-2 text-[11px] text-rose-200">
                <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-400" />
                <span>{notebooksError}</span>
              </div>
            )}

            {notebooksLoading && notebooks.length === 0 ? (
              <div className="flex items-center justify-center gap-2 py-6 text-xs text-zinc-500">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                <span>{msg.leftSidebar.loadingNotebooks}</span>
              </div>
            ) : filteredNotebooks.length === 0 ? (
              <div className="px-2 py-5 text-center text-xs text-zinc-500">
                {notebooks.length === 0
                  ? msg.leftSidebar.noNotebooksFound
                  : msg.leftSidebar.noMatchingNotebooks}
              </div>
            ) : (
              <ul className="space-y-0.5">
                {filteredNotebooks.map((nb) => {
                  const isActive = activeNotebook?.id === nb.id;
                  return (
                    <li key={nb.id}>
                      <button
                        type="button"
                        onClick={() => onOpenNotebook(nb.id)}
                        disabled={notebookContentLoading}
                        className={cn(
                          "group flex w-full items-start gap-2 rounded-md px-2.5 py-2 text-left transition",
                          isActive
                            ? "bg-white/[0.08] text-zinc-100"
                            : "text-zinc-300 hover:bg-white/[0.04]"
                        )}
                      >
                        <FileCode2
                          className={cn(
                            "mt-0.5 h-3.5 w-3.5 shrink-0",
                            isActive
                              ? "text-zinc-200"
                              : "text-zinc-500 group-hover:text-zinc-300"
                          )}
                        />
                        <div className="min-w-0 flex-1">
                          <p className="truncate font-mono text-xs font-medium">
                            {nb.name}
                          </p>
                          <p className="mt-0.5 text-[10px] text-zinc-500">
                            {formatTimestamp(nb.modified_time)}
                          </p>
                        </div>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </section>

        {/* Section 3: Dynamic VRAM Compatible Model Catalog */}
        <section className="flex min-h-0 flex-[6] flex-col">
          <div className="flex shrink-0 items-center justify-between px-3 py-2">
            <div className="flex items-center gap-1.5">
              <Cpu className="h-3.5 w-3.5 text-zinc-400" />
              <h2 className="text-[11px] font-semibold uppercase tracking-wider text-zinc-400">
                {msg.leftSidebar.modelCatalog}
              </h2>
            </div>
            <div className="flex items-center gap-1.5">
              {modelsCatalog && (
                <span
                  title={modelsCatalog.formula}
                  className="rounded bg-white/[0.05] px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-zinc-300"
                >
                  {modelsCatalog.available_vram_gb.toFixed(1)} GB VRAM
                </span>
              )}
              <button
                type="button"
                onClick={onRefreshModels}
                disabled={modelsLoading}
                title={msg.leftSidebar.refreshModelsTooltip}
                className="rounded p-1 text-zinc-400 transition hover:bg-white/[0.06] hover:text-zinc-100 disabled:opacity-50"
              >
                <RefreshCw
                  className={cn("h-3.5 w-3.5", modelsLoading && "animate-spin")}
                />
              </button>
            </div>
          </div>

          {/* Model Category Filter Pills */}
          <div className="shrink-0 px-3 pb-2">
            <div
              role="tablist"
              aria-label={msg.leftSidebar.categoryFilterAriaLabel}
              className="grid grid-cols-4 gap-0.5 rounded-md bg-white/[0.03] p-0.5"
            >
              {MODEL_CATEGORY_IDS.map((tabId) => {
                const active = modelCategory === tabId;
                return (
                  <button
                    key={tabId}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setModelCategory(tabId)}
                    className={cn(
                      "truncate rounded px-1.5 py-1 text-[10px] font-medium transition",
                      active
                        ? "bg-white/[0.11] text-zinc-100"
                        : "text-zinc-400 hover:text-zinc-200"
                    )}
                  >
                    {msg.leftSidebar.categories[tabId]}
                  </button>
                );
              })}
            </div>
          </div>

          {rememberedStorageTarget && (
            <div className="mx-3 mb-2 flex items-center justify-between rounded-md bg-white/[0.03] px-2.5 py-1 text-[10px] text-zinc-400">
              <span>
                {msg.leftSidebar.storageLabel}{" "}
                <strong className="font-semibold text-zinc-200">
                  {rememberedStorageTarget === "nvme_and_gdrive"
                    ? "NVMe + Drive"
                    : "NVMe"}
                </strong>
              </span>
              <button
                type="button"
                onClick={() => setRememberedStorageTarget(null)}
                className="font-medium text-zinc-300 underline-offset-2 hover:text-zinc-100 hover:underline"
              >
                {msg.leftSidebar.changeStorage}
              </button>
            </div>
          )}

          {modelsError && (
            <div className="mx-3 mb-2 flex items-start gap-2 rounded-md border border-rose-500/30 bg-rose-500/10 p-2 text-[11px] text-rose-200">
              <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-400" />
              <span>{modelsError}</span>
            </div>
          )}

          {deployMessage && !modelsError && (
            <div className="mx-3 mb-2 flex items-start gap-2 rounded-md border border-emerald-500/30 bg-emerald-500/10 p-2 text-[11px] text-emerald-200">
              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-400" />
              <span>{deployMessage}</span>
            </div>
          )}

          <div className="min-h-0 flex-1 space-y-2 overflow-y-auto px-3 pb-3">
            {modelsLoading && !modelsCatalog ? (
              <div className="flex items-center justify-center gap-2 py-6 text-xs text-zinc-500">
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                <span>{msg.leftSidebar.calculatingCatalog}</span>
              </div>
            ) : !modelsCatalog || modelsCatalog.models.length === 0 ? (
              <div className="py-5 text-center text-xs text-zinc-500">
                {msg.leftSidebar.catalogNotLoaded}
              </div>
            ) : filteredModels.length === 0 ? (
              <div className="py-5 text-center text-xs text-zinc-500">
                {msg.leftSidebar.noModelsInCategory}
              </div>
            ) : (
              filteredModels.map((model) => {
                const isDeployed =
                  runtime?.active_model_id === model.id &&
                  runtime?.llama_server_healthy;
                const isDeploying = deployingModelId === model.id;
                const isSelected = selectedModelId === model.id;
                const isUncensored = model.tags.includes("uncensored");
                const isCybersec = model.tags.includes("cybersec");
                const isSystems = model.tags.includes("systems");

                return (
                  <div
                    key={model.id}
                    role="button"
                    tabIndex={model.compatible ? 0 : -1}
                    aria-disabled={!model.compatible}
                    onClick={() => {
                      if (model.compatible) {
                        setSelectedModelId(model.id);
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.target !== e.currentTarget) return;
                      if (
                        model.compatible &&
                        (e.key === "Enter" || e.key === " ")
                      ) {
                        e.preventDefault();
                        setSelectedModelId(model.id);
                      }
                    }}
                    className={cn(
                      "rounded-lg border p-2.5 transition focus:outline-none focus:ring-2 focus:ring-sky-500/50",
                      !model.compatible
                        ? "cursor-not-allowed border-transparent bg-white/[0.015] opacity-60"
                        : isSelected
                          ? "cursor-pointer border-white/25 bg-white/[0.06]"
                          : "cursor-pointer border-white/[0.06] bg-white/[0.02] hover:border-white/15 hover:bg-white/[0.04]"
                    )}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <span className="block truncate text-xs font-semibold text-zinc-100">
                          {model.name}
                        </span>
                        {(isUncensored ||
                          isCybersec ||
                          isSystems ||
                          model.supports_thinking) && (
                          <div className="mt-1 flex flex-wrap items-center gap-1">
                            {isUncensored && (
                              <span
                                title={msg.leftSidebar.tagUncensoredTooltip}
                                className="rounded bg-white/[0.06] px-1.5 py-0.5 text-[9px] font-medium text-zinc-300"
                              >
                                {msg.leftSidebar.tagUncensored}
                              </span>
                            )}
                            {isCybersec && (
                              <span
                                title={msg.leftSidebar.tagCybersecTooltip}
                                className="rounded bg-white/[0.06] px-1.5 py-0.5 text-[9px] font-medium text-zinc-300"
                              >
                                {msg.leftSidebar.tagCybersec}
                              </span>
                            )}
                            {isSystems && (
                              <span
                                title={msg.leftSidebar.tagSystemsTooltip}
                                className="rounded bg-white/[0.06] px-1.5 py-0.5 text-[9px] font-medium text-zinc-300"
                              >
                                {msg.leftSidebar.tagSystems}
                              </span>
                            )}
                            {model.supports_thinking && (
                              <span
                                title={msg.leftSidebar.tagThinkTooltip}
                                className="rounded bg-white/[0.06] px-1.5 py-0.5 text-[9px] font-medium text-zinc-300"
                              >
                                {msg.leftSidebar.tagThink}
                              </span>
                            )}
                          </div>
                        )}
                        <div className="mt-1 flex flex-wrap items-center gap-1.5 font-mono text-[10px] text-zinc-500">
                          <span>{model.parameters_b}B</span>
                          <span>•</span>
                          <span>{model.quantization}</span>
                          <span>•</span>
                          <span>ctx {(model.recommended_ctx / 1024).toFixed(0)}k</span>
                        </div>
                      </div>

                      <span
                        className={cn(
                          "shrink-0 rounded px-1.5 py-0.5 font-mono text-[10px] font-medium tabular-nums",
                          model.compatible
                            ? "bg-white/[0.07] text-zinc-200"
                            : "text-zinc-500"
                        )}
                      >
                        {model.required_vram_gb.toFixed(1)} GB
                      </span>
                    </div>

                    {!model.compatible ? (
                      <div className="mt-2 flex items-start gap-1.5 text-[10px] text-zinc-500">
                        <Lock className="mt-0.5 h-3 w-3 shrink-0 text-zinc-500" />
                        <span>
                          {model.locked_reason ??
                            msg.leftSidebar.insufficientVram(
                              model.required_vram_gb.toFixed(1)
                            )}
                        </span>
                      </div>
                    ) : (
                      <div className="mt-2.5 flex items-center justify-between gap-2">
                        {isDeployed ? (
                          <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-400">
                            <CheckCircle2 className="h-3.5 w-3.5" />
                            {msg.leftSidebar.llamaServerActive}
                          </span>
                        ) : (
                          <span className="font-mono text-[10px] text-zinc-500">
                            {msg.leftSidebar.weightLabel}{" "}
                            {model.model_weight_gb.toFixed(1)}G + KV{" "}
                            {model.kv_cache_q8_0_gb.toFixed(1)}G
                          </span>
                        )}

                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            if (!isRuntimeRunning) return;
                            if (rememberedStorageTarget) {
                              onDeployModel(
                                model.id,
                                model.recommended_ctx,
                                rememberedStorageTarget
                              );
                            } else {
                              setPendingDeployModel(model);
                            }
                          }}
                          disabled={!isRuntimeRunning || deployingModelId !== null}
                          title={
                            !isRuntimeRunning
                              ? msg.leftSidebar.startGpuFirstTooltip
                              : undefined
                          }
                          className={cn(
                            "flex shrink-0 items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-semibold transition disabled:cursor-not-allowed disabled:opacity-50",
                            isDeployed
                              ? "bg-white/[0.08] text-zinc-200 hover:bg-white/[0.14]"
                              : "bg-zinc-100 text-zinc-950 hover:bg-white"
                          )}
                        >
                          {isDeploying ? (
                            <>
                              <Loader2 className="h-3 w-3 animate-spin" />
                              <span>
                                {deployingStorageTarget === "nvme_and_gdrive"
                                  ? msg.leftSidebar.downloadingDrive
                                  : msg.leftSidebar.downloading}
                              </span>
                            </>
                          ) : (
                            <>
                              <Download className="h-3 w-3" />
                              <span>
                                {isDeployed
                                  ? msg.leftSidebar.restart
                                  : msg.leftSidebar.downloadAndStart}
                              </span>
                            </>
                          )}
                        </button>
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </section>
      </div>

      <DeployStorageDialog
        model={pendingDeployModel}
        onClose={handleCloseDeployDialog}
        onConfirm={(storageTarget, rememberForSession) => {
          const targetModel = pendingDeployModel;
          setPendingDeployModel(null);
          if (!isRuntimeRunning) {
            return;
          }
          if (rememberForSession) {
            setRememberedStorageTarget(storageTarget);
          }
          if (targetModel) {
            onDeployModel(
              targetModel.id,
              targetModel.recommended_ctx,
              storageTarget
            );
          }
        }}
      />
    </aside>
  );
}
