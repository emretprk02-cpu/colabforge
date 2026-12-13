"use client";

import { useEffect } from "react";
import Image from "next/image";
import {
  AlertTriangle,
  Clock,
  Cpu,
  Play,
  PowerOff,
  RefreshCw,
  ShieldAlert,
  Square,
  WifiOff,
  X,
} from "lucide-react";
import { getMessages } from "@/lib/i18n";
import { useIdeStore } from "@/store/ideStore";
import { cn, formatCountdown } from "@/lib/utils";
import type { RuntimeShape, RuntimeVariant } from "@/types/agent";

interface TopBarProps {
  onStartRuntime: () => void;
  onStopRuntime: () => void;
  onRefreshRuntime: () => void;
  onExtendTime: () => void;
  onReconnectWs: () => void;
}

export function TopBar({
  onStartRuntime,
  onStopRuntime,
  onRefreshRuntime,
  onExtendTime,
  onReconnectWs,
}: TopBarProps) {
  const locale = useIdeStore((s) => s.locale);
  const setLocale = useIdeStore((s) => s.setLocale);
  const initLocaleFromBrowser = useIdeStore((s) => s.initLocaleFromBrowser);
  const msg = getMessages(locale);

  useEffect(() => {
    initLocaleFromBrowser();
  }, [initLocaleFromBrowser]);

  const runtime = useIdeStore((s) => s.runtime);
  const runtimeSpecs = useIdeStore((s) => s.runtimeSpecs);
  const runtimeSpecsLoading = useIdeStore((s) => s.runtimeSpecsLoading);
  const selectedVariant = useIdeStore((s) => s.selectedVariant);
  const selectedAccelerator = useIdeStore((s) => s.selectedAccelerator);
  const selectedShape = useIdeStore((s) => s.selectedShape);
  const setSelectedGpuSpec = useIdeStore((s) => s.setSelectedGpuSpec);
  const externalRuntimes = useIdeStore((s) => s.externalRuntimes);
  const runtimeBusy = useIdeStore((s) => s.runtimeBusy);
  const runtimeError = useIdeStore((s) => s.runtimeError);
  const setRuntimeError = useIdeStore((s) => s.setRuntimeError);
  const extendingTime = useIdeStore((s) => s.extendingTime);
  const idleWarning = useIdeStore((s) => s.idleWarning);
  const autoClosedNotice = useIdeStore((s) => s.autoClosedNotice);
  const dismissAutoClosedNotice = useIdeStore((s) => s.dismissAutoClosedNotice);
  const wsStatus = useIdeStore((s) => s.wsStatus);
  const activeNotebook = useIdeStore((s) => s.activeNotebook);

  const isStopping = runtime?.state === "stopping";
  const isRunning =
    runtime?.state === "running" || runtime?.state === "warning_25m";
  const isStartingOrStopping =
    runtimeBusy ||
    runtime?.state === "starting" ||
    isStopping;

  const gpu = runtime?.gpu ?? null;
  const systemRamTotalGb = runtime?.system_ram_total_gb ?? null;
  const vramTotal = gpu?.vram_total_gb ?? 0;
  const vramUsed = gpu?.vram_used_gb ?? 0;
  const vramPercent =
    vramTotal > 0 ? Math.min(100, Math.max(0, (vramUsed / vramTotal) * 100)) : 0;

  const remainingSeconds = runtime?.remaining_seconds ?? 1800;
  const showWarningBanner =
    idleWarning !== null ||
    runtime?.warning_active === true ||
    runtime?.state === "warning_25m";

  const countdownTone =
    !isRunning
      ? "text-zinc-500"
      : remainingSeconds <= 60
        ? "rounded bg-rose-500/15 px-1.5 py-0.5 text-rose-300"
        : remainingSeconds <= 300
          ? "rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-300"
          : "text-zinc-200";

  const vramBarColor =
    vramPercent >= 90
      ? "bg-rose-500"
      : vramPercent >= 75
        ? "bg-amber-400"
        : "bg-emerald-400";

  const selectableSpecs = runtimeSpecs.filter(
    (spec) =>
      spec.variant === "VARIANT_GPU" ||
      (spec.variant === "VARIANT_CPU" && spec.eligible)
  );

  const selectedSpecValue =
    selectedVariant && selectedAccelerator && selectedShape
      ? `${selectedVariant}::${selectedAccelerator}::${selectedShape}`
      : "";

  const isGpuSelectorLocked = isRunning || isStartingOrStopping;

  const handleSpecSelectChange = (rawValue: string) => {
    if (!rawValue) {
      setSelectedGpuSpec(null, null, null);
      return;
    }
    const parts = rawValue.split("::");
    if (parts.length !== 3) return;
    const [variant, acc, shp] = parts;
    setSelectedGpuSpec(
      variant as RuntimeVariant,
      acc,
      shp as RuntimeShape
    );
  };

  return (
    <header className="shrink-0 select-none">
      {/* Main TopBar */}
      <div className="flex h-12 items-center justify-between gap-3 border-b border-[#27272a] bg-[#11151c] px-3.5">
        {/* Left: Brand + Active Notebook + WS Status */}
        <div className="flex min-w-0 items-center gap-3">
          <div className="flex items-center gap-2">
            <Image
              src="/logo.png"
              alt="ColabForge"
              width={20}
              height={20}
              unoptimized
              className="h-5 w-5 rounded object-cover"
            />
            <div className="flex items-baseline gap-1.5">
              <span className="text-sm font-semibold tracking-tight text-zinc-100">
                ColabForge
              </span>
              <span className="font-mono text-[10px] text-zinc-500">v2.0</span>
            </div>
          </div>

          <span className="h-3.5 w-px bg-white/10" />

          {/* WS Indicator */}
          <button
            type="button"
            disabled={wsStatus === "connected" || wsStatus === "connecting"}
            onClick={
              wsStatus !== "connected" && wsStatus !== "connecting"
                ? onReconnectWs
                : undefined
            }
            title={
              wsStatus === "connected"
                ? msg.topBar.wsConnectedTooltip
                : wsStatus === "connecting"
                  ? msg.topBar.wsConnectingTooltip
                  : msg.topBar.wsReconnectTooltip
            }
            className={cn(
              "flex items-center gap-1.5 rounded-md px-2 py-1 text-[11px] font-medium transition",
              wsStatus === "connected"
                ? "cursor-default text-zinc-400"
                : wsStatus === "connecting"
                  ? "cursor-default bg-amber-500/10 text-amber-300"
                  : "bg-rose-500/15 text-rose-300 hover:bg-rose-500/25"
            )}
          >
            {wsStatus === "connected" ? (
              <>
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
                <span>{msg.topBar.wsLive}</span>
              </>
            ) : (
              <>
                <WifiOff className="h-3 w-3" />
                <span>
                  {wsStatus === "connecting"
                    ? msg.topBar.wsConnecting
                    : msg.topBar.wsDisconnected}
                </span>
              </>
            )}
          </button>

          {activeNotebook && (
            <>
              <span className="hidden h-3.5 w-px bg-white/10 lg:block" />
              <span className="hidden max-w-[200px] truncate font-mono text-[11px] text-zinc-400 lg:block">
                {activeNotebook.name}
              </span>
            </>
          )}
        </div>

        {/* Center: Unified Live GPU + VRAM Bar + RAM + Watchdog 30:00 Countdown */}
        <div className="flex items-center gap-2.5 text-xs">
          {/* GPU / CPU Hardware Chip */}
          <div className="flex items-center gap-1.5">
            <Cpu
              className={cn(
                "h-3.5 w-3.5",
                gpu
                  ? "text-emerald-400"
                  : isRunning
                    ? "text-sky-400"
                    : "text-zinc-500"
              )}
            />
            <span className="font-medium text-zinc-200">
              {gpu
                ? gpu.name
                : isRunning
                  ? "Colab CPU"
                  : msg.topBar.gpuNotConnected}
            </span>
            {gpu ? (
              <span className="rounded bg-white/[0.06] px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">
                {gpu.vram_tier.replace("_CLASS", "")}
              </span>
            ) : isRunning ? (
              <span className="rounded border border-sky-500/30 bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-sky-300">
                CPU
              </span>
            ) : null}
          </div>

          <span className="hidden h-3.5 w-px bg-white/10 sm:block" />

          {/* VRAM Progress Bar */}
          <div className="hidden items-center gap-2 sm:flex">
            <span className="text-[11px] font-medium text-zinc-500">VRAM</span>
            <div className="h-1.5 w-20 overflow-hidden rounded-full bg-white/[0.08]">
              <div
                className={cn(
                  "h-full rounded-full transition-all duration-300",
                  vramBarColor
                )}
                style={{ width: `${vramPercent.toFixed(1)}%` }}
              />
            </div>
            <span className="font-mono text-[11px] tabular-nums text-zinc-300">
              {gpu
                ? `${vramUsed.toFixed(1)} / ${vramTotal.toFixed(1)} GB`
                : "— / — GB"}
            </span>
          </div>

          {systemRamTotalGb !== null && (
            <>
              <span className="hidden h-3.5 w-px bg-white/10 md:block" />
              <div
                title={`${msg.topBar.ramTooltipPrefix} ${systemRamTotalGb.toFixed(2)} GB`}
                className="hidden items-center gap-1.5 truncate font-mono text-[11px] text-zinc-300 md:flex"
              >
                <span className="text-zinc-500">RAM</span>
                <span className="tabular-nums text-zinc-200">
                  {systemRamTotalGb.toFixed(1)} GB
                </span>
              </div>
            </>
          )}

          <span className="h-3.5 w-px bg-white/10" />

          {/* 30:00 Watchdog Countdown */}
          <div
            title={msg.topBar.watchdogTooltip}
            className={cn(
              "flex items-center gap-1.5 font-mono text-xs font-medium tabular-nums transition-colors",
              countdownTone
            )}
          >
            <Clock className="h-3.5 w-3.5" />
            <span>{isRunning ? formatCountdown(remainingSeconds) : "30:00"}</span>
          </div>

          <button
            type="button"
            onClick={onRefreshRuntime}
            disabled={runtimeBusy || runtimeSpecsLoading}
            title={msg.topBar.refreshTooltip}
            aria-label={msg.topBar.refreshAriaLabel}
            className="flex h-7 w-7 items-center justify-center rounded-md text-zinc-400 transition hover:bg-white/[0.06] hover:text-zinc-100 disabled:opacity-50"
          >
            <RefreshCw
              className={cn(
                "h-3.5 w-3.5",
                (runtimeBusy || runtimeSpecsLoading) && "animate-spin"
              )}
            />
          </button>

          {/* Compact TR | EN Toggle */}
          <div
            role="group"
            aria-label={msg.topBar.languageToggleAriaLabel}
            className="flex items-center rounded-md border border-white/10 bg-white/[0.03] p-0.5 text-[10px] font-semibold"
          >
            <button
              type="button"
              onClick={() => setLocale("tr")}
              aria-pressed={locale === "tr"}
              className={cn(
                "rounded px-1.5 py-0.5 transition",
                locale === "tr"
                  ? "bg-white/[0.12] text-zinc-100"
                  : "text-zinc-400 hover:text-zinc-200"
              )}
            >
              TR
            </button>
            <button
              type="button"
              onClick={() => setLocale("en")}
              aria-pressed={locale === "en"}
              className={cn(
                "rounded px-1.5 py-0.5 transition",
                locale === "en"
                  ? "bg-white/[0.12] text-zinc-100"
                  : "text-zinc-400 hover:text-zinc-200"
              )}
            >
              EN
            </button>
          </div>
        </div>

        {/* Right: GPU & High-RAM Spec Selector + Start / Stop Runtime Controls */}
        <div className="flex items-center gap-2">
          <div
            title={
              isGpuSelectorLocked
                ? msg.topBar.gpuLockedTooltip
                : msg.topBar.gpuApproxTooltip
            }
            className="relative flex items-center"
          >
            <select
              aria-label={msg.topBar.gpuSelectAriaLabel}
              value={selectedSpecValue}
              onChange={(e) => handleSpecSelectChange(e.target.value)}
              disabled={isGpuSelectorLocked || selectableSpecs.length === 0}
              className={cn(
                "h-8 max-w-[310px] truncate rounded-md border border-white/10 bg-white/[0.04] px-2.5 text-xs font-medium text-zinc-200 transition focus:border-white/25 focus:outline-none",
                isGpuSelectorLocked || selectableSpecs.length === 0
                  ? "cursor-not-allowed opacity-60"
                  : "cursor-pointer hover:border-white/20"
              )}
            >
              {selectableSpecs.length === 0 ? (
                <option value="">
                  {runtimeSpecsLoading
                    ? msg.topBar.specsLoading
                    : msg.topBar.specsWaiting}
                </option>
              ) : (
                <>
                  {!selectedSpecValue && (
                    <option value="" disabled className="bg-[#11151c] text-zinc-400">
                      {msg.topBar.noEligibleHardware}
                    </option>
                  )}
                  {selectableSpecs.map((spec) => {
                    const optionVal = `${spec.variant}::${spec.accelerator}::${spec.shape}`;
                    return (
                      <option
                        key={optionVal}
                        value={optionVal}
                        disabled={!spec.eligible}
                        className="bg-[#11151c] text-zinc-100"
                      >
                        {spec.eligible
                          ? spec.label
                          : `${spec.label} ${msg.topBar.lockedSuffix}`}
                      </option>
                    );
                  })}
                </>
              )}
            </select>
          </div>

          {!isRunning && !isStopping ? (
            <button
              type="button"
              onClick={onStartRuntime}
              disabled={isStartingOrStopping}
              className="flex items-center gap-1.5 rounded-md bg-emerald-500/20 px-3 py-1.5 text-xs font-semibold text-emerald-300 transition hover:bg-emerald-500/30 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5 fill-current" />
              <span>
                {isStartingOrStopping
                  ? msg.topBar.starting
                  : msg.topBar.startRuntime}
              </span>
            </button>
          ) : (
            <button
              type="button"
              onClick={onStopRuntime}
              disabled={isStartingOrStopping}
              className="flex items-center gap-1.5 rounded-md bg-rose-500/20 px-3 py-1.5 text-xs font-semibold text-rose-300 transition hover:bg-rose-500/30 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Square className="h-3 w-3 fill-current" />
              <span>
                {isStopping || runtimeBusy
                  ? msg.topBar.stopping
                  : msg.topBar.stopRuntime}
              </span>
            </button>
          )}
        </div>
      </div>

      {/* External Active Colab Runtime Warning Banner */}
      {externalRuntimes.length > 0 && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-500/40 bg-amber-500/15 px-4 py-1.5 text-xs text-amber-100"
        >
          <div className="flex flex-wrap items-center gap-2">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-400" />
            <span>
              {msg.topBar.extBannerPrefix}{" "}
              <strong className="font-semibold text-amber-200">
                {msg.topBar.extBannerCountLabel(externalRuntimes.length)}
              </strong>{" "}
              {msg.topBar.extBannerDetectedPrefix} (
              {externalRuntimes.map((rt) => rt.label).join(", ")}).{" "}
              <code className="rounded bg-amber-950/60 px-1 py-0.5 font-mono text-[11px] text-amber-200">
                delete_runtime
              </code>{" "}
              {msg.topBar.extBannerDeleteSuffix}
            </span>
          </div>
        </div>
      )}

      {/* 25-Minute Idle Warning Notification Banner */}
      {showWarningBanner && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 border-b border-amber-500/50 bg-amber-500/15 px-4 py-2 text-amber-100"
        >
          <div className="flex items-center gap-2.5 text-xs font-medium">
            <AlertTriangle className="h-4 w-4 shrink-0 animate-pulse text-amber-400" />
            <span>
              {idleWarning?.message ??
                runtime?.message ??
                msg.topBar.idleWarningFallback}
            </span>
            <span className="rounded border border-amber-400/40 bg-amber-950/60 px-1.5 py-0.5 font-mono text-[11px] font-bold tabular-nums text-amber-300">
              {msg.topBar.remainingPrefix}{" "}
              {formatCountdown(idleWarning?.remaining_seconds ?? remainingSeconds)}
            </span>
          </div>
          <button
            type="button"
            onClick={onExtendTime}
            disabled={extendingTime}
            className="flex items-center gap-1.5 rounded-md border border-amber-300/60 bg-amber-400 px-3 py-1 text-xs font-bold text-zinc-950 shadow-sm transition hover:bg-amber-300 disabled:opacity-60"
          >
            <Clock className="h-3.5 w-3.5" />
            <span>
              {extendingTime ? msg.topBar.extending : msg.topBar.extendTime}
            </span>
          </button>
        </div>
      )}

      {/* 30-Minute Auto-Closed Banner */}
      {autoClosedNotice && (
        <div
          role="status"
          className="flex items-center justify-between gap-3 border-b border-rose-500/40 bg-rose-950/40 px-4 py-2 text-xs text-rose-200"
        >
          <div className="flex flex-wrap items-center gap-2">
            <PowerOff className="h-4 w-4 shrink-0 text-rose-400" />
            <span className="font-semibold text-rose-100">
              {msg.topBar.autoClosedTitle}
            </span>
            <span>{autoClosedNotice.reason}</span>
            {autoClosedNotice.saved_notebook_path && (
              <span className="rounded bg-[#0b0d10] px-1.5 py-0.5 font-mono text-[11px] text-zinc-300">
                {msg.topBar.notebookLabel} {autoClosedNotice.saved_notebook_path}
              </span>
            )}
            {autoClosedNotice.saved_log_path && (
              <span className="rounded bg-[#0b0d10] px-1.5 py-0.5 font-mono text-[11px] text-zinc-300">
                {msg.topBar.logLabel} {autoClosedNotice.saved_log_path}
              </span>
            )}
          </div>
          <button
            type="button"
            onClick={dismissAutoClosedNotice}
            className="rounded p-1 text-rose-300 hover:bg-rose-500/20"
            aria-label={msg.common.close}
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Runtime Error Inline Strip */}
      {runtimeError && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 border-b border-rose-500/30 bg-rose-500/10 px-4 py-1.5 text-xs text-rose-200"
        >
          <div className="flex items-center gap-2">
            <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-rose-400" />
            <span>{runtimeError}</span>
          </div>
          <button
            type="button"
            onClick={() => setRuntimeError(null)}
            className="rounded p-0.5 text-rose-300 hover:bg-rose-500/20"
            aria-label={msg.topBar.dismissErrorAriaLabel}
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}
    </header>
  );
}
