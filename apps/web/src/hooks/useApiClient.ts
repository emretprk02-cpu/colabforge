"use client";

import { useCallback, useEffect, useRef } from "react";
import { useRouter } from "next/navigation";
import {
  ApiError,
  deployModel,
  fetchCompatibleModels,
  fetchExternalRuntimes,
  fetchNotebookContent,
  fetchNotebooks,
  fetchRuntimeSpecs,
  fetchRuntimeStatus,
  fetchSubscription,
  logout,
  sendRestHeartbeat,
  startRuntime,
  stopRuntime,
} from "@/lib/api";
import { useIdeStore } from "@/store/ideStore";
import type {
  HeartbeatSource,
  RuntimeStatusResponse,
  StorageTarget,
} from "@/types/agent";

function errorToMessage(err: unknown): string {
  if (err instanceof ApiError) {
    return err.detail;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return "Beklenmeyen bir hata oluştu.";
}

function syncSelectedSpecFromStatus(status: RuntimeStatusResponse): void {
  const s = useIdeStore.getState();
  const specs = s.runtimeSpecs;

  if (status.gpu) {
    const gpuNameUpper = status.gpu.name.toUpperCase();
    const gpuMatches = specs.filter(
      (spec) =>
        spec.variant === "VARIANT_GPU" &&
        spec.accelerator !== "NONE" &&
        gpuNameUpper.includes(spec.accelerator.toUpperCase())
    );
    if (gpuMatches.length > 0) {
      let best =
        gpuMatches.find((spec) => spec.shape === s.selectedShape) ??
        gpuMatches[0];
      if (status.system_ram_total_gb !== null) {
        const measuredRam = status.system_ram_total_gb;
        const withExpected = gpuMatches.filter(
          (spec) => spec.expected_ram_gb !== null
        );
        if (withExpected.length > 0) {
          best = withExpected.reduce((closest, candidate) => {
            const closestDiff = Math.abs(
              (closest.expected_ram_gb ?? measuredRam) - measuredRam
            );
            const candidateDiff = Math.abs(
              (candidate.expected_ram_gb ?? measuredRam) - measuredRam
            );
            if (candidateDiff < closestDiff) return candidate;
            if (
              candidateDiff === closestDiff &&
              candidate.shape === s.selectedShape
            ) {
              return candidate;
            }
            return closest;
          });
        }
      }
      s.setSelectedGpuSpec(best.variant, best.accelerator, best.shape);
    }
    return;
  }

  if (status.state === "running" || status.state === "warning_25m") {
    const cpuSpecs = specs.filter((spec) => spec.variant === "VARIANT_CPU");
    if (cpuSpecs.length > 0) {
      const preferredShape =
        s.selectedVariant === "VARIANT_CPU" && s.selectedShape
          ? s.selectedShape
          : status.system_ram_total_gb !== null &&
              status.system_ram_total_gb >= 24
            ? "SHAPE_HIGHMEM"
            : "SHAPE_STANDARD";
      const bestCpu =
        cpuSpecs.find((spec) => spec.shape === preferredShape) ?? cpuSpecs[0];
      s.setSelectedGpuSpec(
        bestCpu.variant,
        bestCpu.accelerator,
        bestCpu.shape
      );
    } else {
      s.setSelectedGpuSpec(
        "VARIANT_CPU",
        "NONE",
        s.selectedVariant === "VARIANT_CPU" && s.selectedShape
          ? s.selectedShape
          : "SHAPE_STANDARD"
      );
    }
  }
}

export function useApiClient(
  sendWsHeartbeat?: (source: "user" | "extend_button") => boolean
) {
  const router = useRouter();
  const sessionGenRef = useRef<number>(0);
  const runtimeReqSeqRef = useRef<number>(0);
  const runtimePollSeqRef = useRef<number>(0);
  const runtimeLifecycleSeqRef = useRef<number>(0);
  const activeRuntimeMutationsRef = useRef<number>(0);
  const externalRuntimesReqSeqRef = useRef<number>(0);
  const deployReqSeqRef = useRef<number>(0);

  useEffect(() => {
    return () => {
      sessionGenRef.current += 1;
    };
  }, []);

  const captureSessionToken = useCallback(
    () => ({
      hookGen: sessionGenRef.current,
      storeGen: useIdeStore.getState().sessionGeneration,
    }),
    []
  );

  const isSessionCurrent = useCallback(
    (token: { hookGen: number; storeGen: number }) =>
      token.hookGen === sessionGenRef.current &&
      token.storeGen === useIdeStore.getState().sessionGeneration,
    []
  );

  const handleUnauthorized = useCallback(
    (err: unknown): boolean => {
      if (err instanceof ApiError && err.status === 401) {
        sessionGenRef.current += 1;
        useIdeStore.getState().resetSessionState();
        router.replace("/login");
        return true;
      }
      return false;
    },
    [router]
  );

  const refreshNotebooks = useCallback(async () => {
    const session = captureSessionToken();
    const store = useIdeStore.getState();
    store.setNotebooksLoading(true);
    store.setNotebooksError(null);
    try {
      const data = await fetchNotebooks();
      if (!isSessionCurrent(session)) return;
      useIdeStore.getState().setNotebooks(data.notebooks);
    } catch (err) {
      if (!isSessionCurrent(session)) return;
      if (handleUnauthorized(err)) return;
      useIdeStore.getState().setNotebooksError(errorToMessage(err));
    } finally {
      if (isSessionCurrent(session)) {
        useIdeStore.getState().setNotebooksLoading(false);
      }
    }
  }, [captureSessionToken, handleUnauthorized, isSessionCurrent]);

  const openNotebook = useCallback(
    async (fileId: string) => {
      const session = captureSessionToken();
      const store = useIdeStore.getState();
      store.setNotebookContentLoading(true);
      store.setNotebookContentError(null);
      try {
        const content = await fetchNotebookContent(fileId);
        if (!isSessionCurrent(session)) return;
        const s = useIdeStore.getState();
        s.setActiveNotebook(content);
        s.setActiveCenterTab("cells");
        s.appendTerminalEntry({
          level: "info",
          source: "drive",
          text: `Defter açıldı: ${content.name} (${content.cells.length} hücre)`,
        });
      } catch (err) {
        if (!isSessionCurrent(session)) return;
        if (handleUnauthorized(err)) return;
        useIdeStore.getState().setNotebookContentError(errorToMessage(err));
      } finally {
        if (isSessionCurrent(session)) {
          useIdeStore.getState().setNotebookContentLoading(false);
        }
      }
    },
    [captureSessionToken, handleUnauthorized, isSessionCurrent]
  );

  const refreshModels = useCallback(
    async (vramGb?: number) => {
      const session = captureSessionToken();
      const store = useIdeStore.getState();
      store.setModelsLoading(true);
      store.setModelsError(null);
      try {
        const catalog = await fetchCompatibleModels(vramGb);
        if (!isSessionCurrent(session)) return;
        useIdeStore.getState().setModelsCatalog(catalog);
      } catch (err) {
        if (!isSessionCurrent(session)) return;
        if (handleUnauthorized(err)) return;
        useIdeStore.getState().setModelsError(errorToMessage(err));
      } finally {
        if (isSessionCurrent(session)) {
          useIdeStore.getState().setModelsLoading(false);
        }
      }
    },
    [captureSessionToken, handleUnauthorized, isSessionCurrent]
  );

  const refreshSubscription = useCallback(async () => {
    const session = captureSessionToken();
    useIdeStore.getState().setSubscriptionLoading(true);
    try {
      const sub = await fetchSubscription();
      if (!isSessionCurrent(session)) return null;
      useIdeStore.getState().setSubscription(sub);
      return sub;
    } catch (err) {
      if (!isSessionCurrent(session)) return null;
      if (handleUnauthorized(err)) return null;
      return null;
    } finally {
      if (isSessionCurrent(session)) {
        useIdeStore.getState().setSubscriptionLoading(false);
      }
    }
  }, [captureSessionToken, handleUnauthorized, isSessionCurrent]);

  const refreshExternalRuntimes = useCallback(async () => {
    const session = captureSessionToken();
    if (activeRuntimeMutationsRef.current > 0) {
      return null;
    }
    const reqSeq = ++externalRuntimesReqSeqRef.current;
    const lifecycleSeqSnapshot = runtimeLifecycleSeqRef.current;
    useIdeStore.getState().setExternalRuntimesLoading(true);
    try {
      const data = await fetchExternalRuntimes();
      if (
        !isSessionCurrent(session) ||
        activeRuntimeMutationsRef.current > 0 ||
        reqSeq !== externalRuntimesReqSeqRef.current ||
        lifecycleSeqSnapshot !== runtimeLifecycleSeqRef.current
      ) {
        return null;
      }
      const externalOnly = data.runtimes.filter((rt) => !rt.managed_by_app);
      useIdeStore.getState().setExternalRuntimes(externalOnly);
      return externalOnly;
    } catch (err) {
      if (
        !isSessionCurrent(session) ||
        activeRuntimeMutationsRef.current > 0 ||
        reqSeq !== externalRuntimesReqSeqRef.current ||
        lifecycleSeqSnapshot !== runtimeLifecycleSeqRef.current
      ) {
        return null;
      }
      if (handleUnauthorized(err)) return null;
      return null;
    } finally {
      if (
        isSessionCurrent(session) &&
        reqSeq === externalRuntimesReqSeqRef.current
      ) {
        useIdeStore.getState().setExternalRuntimesLoading(false);
      }
    }
  }, [captureSessionToken, handleUnauthorized, isSessionCurrent]);

  const refreshRuntimeSpecs = useCallback(async () => {
    const session = captureSessionToken();
    useIdeStore.getState().setRuntimeSpecsLoading(true);
    try {
      const data = await fetchRuntimeSpecs();
      if (!isSessionCurrent(session)) return null;
      const s = useIdeStore.getState();
      s.setRuntimeSpecs(data.specs, data.default_accelerator, data.default_shape);
      const currentRuntime = useIdeStore.getState().runtime;
      if (
        currentRuntime &&
        (currentRuntime.state === "running" ||
          currentRuntime.state === "warning_25m")
      ) {
        syncSelectedSpecFromStatus(currentRuntime);
      }
      return data;
    } catch (err) {
      if (!isSessionCurrent(session)) return null;
      if (handleUnauthorized(err)) return null;
      useIdeStore.getState().appendTerminalEntry({
        level: "info",
        source: "runtime",
        text: `GPU/CPU seçenekleri alınamadı: ${errorToMessage(err)}`,
      });
      return null;
    } finally {
      if (isSessionCurrent(session)) {
        useIdeStore.getState().setRuntimeSpecsLoading(false);
      }
    }
  }, [captureSessionToken, handleUnauthorized, isSessionCurrent]);

  const refreshRuntime = useCallback(
    async (options?: { preserveError?: boolean }) => {
      const session = captureSessionToken();
      if (activeRuntimeMutationsRef.current > 0) {
        return null;
      }
      const pollSeq = ++runtimePollSeqRef.current;
      const reqSeqSnapshot = runtimeReqSeqRef.current;
      try {
        const status = await fetchRuntimeStatus();
        if (
          !isSessionCurrent(session) ||
          activeRuntimeMutationsRef.current > 0 ||
          pollSeq !== runtimePollSeqRef.current ||
          reqSeqSnapshot !== runtimeReqSeqRef.current
        ) {
          return null;
        }
        const store = useIdeStore.getState();
        const prevRuntime = store.runtime;
        const prevVram = prevRuntime?.gpu?.vram_total_gb ?? null;
        const nextVram = status.gpu?.vram_total_gb ?? null;
        const transitionedInactive =
          prevRuntime !== null &&
          (prevRuntime.state === "running" ||
            prevRuntime.state === "warning_25m" ||
            prevRuntime.gpu !== null) &&
          (status.state === "auto_closed" ||
            status.state === "disconnected" ||
            status.state === "error" ||
            status.gpu === null);

        store.setRuntime(status);
        if (!options?.preserveError) {
          store.setRuntimeError(null);
        }
        if (
          (status.state === "running" || status.state === "warning_25m") &&
          (prevRuntime === null ||
            prevVram !== nextVram ||
            prevRuntime.state !== status.state)
        ) {
          syncSelectedSpecFromStatus(status);
        }
        if (
          prevRuntime !== null &&
          (prevVram !== nextVram || transitionedInactive)
        ) {
          void refreshModels(status.gpu?.vram_total_gb);
        }
        return status;
      } catch (err) {
        if (
          !isSessionCurrent(session) ||
          activeRuntimeMutationsRef.current > 0 ||
          pollSeq !== runtimePollSeqRef.current ||
          reqSeqSnapshot !== runtimeReqSeqRef.current
        ) {
          return null;
        }
        if (handleUnauthorized(err)) return null;
        if (!options?.preserveError) {
          useIdeStore.getState().setRuntimeError(errorToMessage(err));
        }
        return null;
      }
    },
    [captureSessionToken, handleUnauthorized, isSessionCurrent, refreshModels]
  );

  const handleStartRuntime = useCallback(
    async (terminateExternalRuntimes = false) => {
      const initialState = useIdeStore.getState();
      if (
        !terminateExternalRuntimes &&
        initialState.externalRuntimes.length > 0
      ) {
        initialState.setPendingExternalRuntimes(initialState.externalRuntimes);
        return;
      }
      if (terminateExternalRuntimes) {
        initialState.setPendingExternalRuntimes(null);
      }

      const session = captureSessionToken();
      const lifecycleSeq = ++runtimeLifecycleSeqRef.current;
      runtimeReqSeqRef.current += 1;
      const store = useIdeStore.getState();
      store.setRuntimeBusy(true);
      store.setRuntimeError(null);
      store.appendTerminalEntry({
        level: "info",
        source: "runtime",
        text:
          store.selectedVariant === "VARIANT_CPU"
            ? "Colab CPU oturumu başlatılıyor..."
            : "Colab GPU oturumu başlatılıyor ve nvidia-smi okunuyor...",
      });

      try {
        const currentState = useIdeStore.getState();
        const activeNotebookId = currentState.activeNotebook?.id ?? null;
        activeRuntimeMutationsRef.current += 1;
        let status;
        try {
          status = await startRuntime({
            notebook_id: activeNotebookId,
            variant: currentState.selectedVariant,
            accelerator:
              currentState.selectedVariant === "VARIANT_CPU"
                ? null
                : currentState.selectedAccelerator,
            shape: currentState.selectedShape,
            terminate_external_runtimes: terminateExternalRuntimes,
          });
        } finally {
          activeRuntimeMutationsRef.current = Math.max(
            0,
            activeRuntimeMutationsRef.current - 1
          );
        }
        if (
          !isSessionCurrent(session) ||
          lifecycleSeq !== runtimeLifecycleSeqRef.current
        ) {
          return;
        }
        const s = useIdeStore.getState();
        s.setRuntime(status);
        syncSelectedSpecFromStatus(status);
        s.appendTerminalEntry({
          level: "success",
          source: "runtime",
          text: status.gpu
            ? `GPU hazır: ${status.gpu.name} (${status.gpu.vram_total_gb.toFixed(1)} GB VRAM${
                status.system_ram_total_gb !== null
                  ? ` · ${status.system_ram_total_gb.toFixed(1)} GB RAM`
                  : ""
              })`
            : status.message ??
              (status.system_ram_total_gb !== null
                ? `CPU çalışma zamanı hazır (${status.system_ram_total_gb.toFixed(1)} GB RAM)`
                : "Çalışma zamanı başlatıldı."),
        });
        if (
          status.gpu &&
          status.message &&
          status.message.trim().length > 0 &&
          !status.message.startsWith("Connected to ")
        ) {
          s.appendTerminalEntry({
            level: "info",
            source: "runtime",
            text: status.message,
          });
        }
        // Immediately refresh model catalog based on detected real VRAM & reconcile external runtimes
        await Promise.all([
          refreshModels(status.gpu?.vram_total_gb),
          refreshExternalRuntimes(),
        ]);
      } catch (err) {
        if (
          !isSessionCurrent(session) ||
          lifecycleSeq !== runtimeLifecycleSeqRef.current
        ) {
          return;
        }
        if (handleUnauthorized(err)) return;
        if (
          err instanceof ApiError &&
          err.code === "EXTERNAL_RUNTIMES_ACTIVE" &&
          err.externalRuntimes
        ) {
          const s = useIdeStore.getState();
          s.setRuntimeError(null);
          s.setExternalRuntimes(err.externalRuntimes);
          s.setPendingExternalRuntimes(err.externalRuntimes);
          s.appendTerminalEntry({
            level: "info",
            source: "runtime",
            text: err.detail,
          });
          return;
        }
        const msg = errorToMessage(err);
        const s = useIdeStore.getState();
        s.setRuntimeError(msg);
        s.appendTerminalEntry({
          level: "error",
          source: "runtime",
          text: `Oturum başlatma hatası: ${msg}`,
        });
        await Promise.all([
          refreshRuntime({ preserveError: true }),
          refreshExternalRuntimes(),
        ]);
      } finally {
        if (isSessionCurrent(session)) {
          useIdeStore.getState().setRuntimeBusy(false);
        }
      }
    },
    [
      captureSessionToken,
      handleUnauthorized,
      isSessionCurrent,
      refreshExternalRuntimes,
      refreshModels,
      refreshRuntime,
    ]
  );

  const handleStopRuntime = useCallback(async () => {
    const session = captureSessionToken();
    const lifecycleSeq = ++runtimeLifecycleSeqRef.current;
    runtimeReqSeqRef.current += 1;
    const store = useIdeStore.getState();
    store.setRuntimeBusy(true);
    store.setRuntimeError(null);
    try {
      activeRuntimeMutationsRef.current += 1;
      let res;
      try {
        res = await stopRuntime();
      } finally {
        activeRuntimeMutationsRef.current = Math.max(
          0,
          activeRuntimeMutationsRef.current - 1
        );
      }
      if (
        !isSessionCurrent(session) ||
        lifecycleSeq !== runtimeLifecycleSeqRef.current
      ) {
        return;
      }
      const s = useIdeStore.getState();
      s.setDeployMessage(null);
      s.setDeployingModelId(null);
      s.setDeployingStorageTarget(null);
      s.appendTerminalEntry({
        level: "info",
        source: "runtime",
        text: res.message,
      });
      await Promise.all([refreshRuntime(), refreshExternalRuntimes()]);
      if (
        !isSessionCurrent(session) ||
        lifecycleSeq !== runtimeLifecycleSeqRef.current
      ) {
        return;
      }
      await refreshModels(undefined);
    } catch (err) {
      if (
        !isSessionCurrent(session) ||
        lifecycleSeq !== runtimeLifecycleSeqRef.current
      ) {
        return;
      }
      if (handleUnauthorized(err)) return;
      const msg = errorToMessage(err);
      useIdeStore.getState().setRuntimeError(msg);
      useIdeStore.getState().appendTerminalEntry({
        level: "error",
        source: "runtime",
        text: `Oturum durdurma hatası: ${msg}`,
      });
      await Promise.all([
        refreshRuntime({ preserveError: true }),
        refreshExternalRuntimes(),
      ]);
    } finally {
      if (isSessionCurrent(session)) {
        useIdeStore.getState().setRuntimeBusy(false);
      }
    }
  }, [
    captureSessionToken,
    handleUnauthorized,
    isSessionCurrent,
    refreshExternalRuntimes,
    refreshModels,
    refreshRuntime,
  ]);

  const handleHeartbeat = useCallback(
    async (source: HeartbeatSource) => {
      const session = captureSessionToken();
      if (source === "extend_button") {
        useIdeStore.getState().setExtendingTime(true);
        // Send over WS first if connected
        sendWsHeartbeat?.("extend_button");
      } else if (source === "user") {
        sendWsHeartbeat?.("user");
      }

      try {
        const res = await sendRestHeartbeat(source);
        if (!isSessionCurrent(session)) return;
        const s = useIdeStore.getState();
        s.applyHeartbeatReset(
          res.last_activity_ts,
          res.idle_seconds,
          res.remaining_seconds
        );
        if (source === "extend_button") {
          s.appendTerminalEntry({
            level: "success",
            source: "watchdog",
            text: "30:00 GPU çalışma süresi uzatıldı.",
          });
        }
      } catch (err) {
        if (!isSessionCurrent(session)) return;
        if (handleUnauthorized(err)) return;
        if (source === "extend_button") {
          useIdeStore.getState().setRuntimeError(errorToMessage(err));
        }
      } finally {
        if (source === "extend_button" && isSessionCurrent(session)) {
          useIdeStore.getState().setExtendingTime(false);
        }
      }
    },
    [captureSessionToken, handleUnauthorized, isSessionCurrent, sendWsHeartbeat]
  );

  const handleDeployModel = useCallback(
    async (
      modelId: string,
      contextLength?: number | null,
      storageTarget: StorageTarget = "nvme"
    ) => {
      const session = captureSessionToken();
      const reqSeq = ++runtimeReqSeqRef.current;
      const lifecycleSeq = runtimeLifecycleSeqRef.current;
      const deploySeq = ++deployReqSeqRef.current;
      const store = useIdeStore.getState();
      store.setDeployingModelId(modelId);
      store.setDeployingStorageTarget(storageTarget);
      store.setDeployMessage(null);
      store.setModelsError(null);
      store.appendTerminalEntry({
        level: "info",
        source: "llama-server",
        text:
          storageTarget === "nvme_and_gdrive"
            ? `Model Drive önbelleğinde aranıyor, yoksa indirilip Drive'a kaydedilecek: ${modelId}...`
            : `Model Colab NVMe üzerine indiriliyor ve başlatılıyor: ${modelId}...`,
      });

      try {
        const res = await deployModel({
          model_id: modelId,
          context_length: contextLength ?? null,
          storage_target: storageTarget,
        });
        if (
          !isSessionCurrent(session) ||
          lifecycleSeq !== runtimeLifecycleSeqRef.current ||
          reqSeq !== runtimeReqSeqRef.current
        ) {
          return;
        }
        const s = useIdeStore.getState();
        s.setSelectedModelId(res.model_id);
        s.setDeployMessage(res.message);

        if (res.loaded_from_drive_cache) {
          s.appendTerminalEntry({
            level: "success",
            source: "drive-cache",
            text: "Model Google Drive önbelleğinden geri yüklendi (Hugging Face indirmesi atlandı).",
          });
        } else if (res.drive_cached) {
          s.appendTerminalEntry({
            level: "success",
            source: "drive-cache",
            text: "Model Google Drive önbelleğine kaydedildi ('Colab Agent IDE Models').",
          });
        } else if (res.storage_target === "nvme_and_gdrive" && !res.drive_cached) {
          s.appendTerminalEntry({
            level: "stderr",
            source: "drive-cache",
            text: res.message,
          });
        }

        s.appendTerminalEntry({
          level: res.healthy ? "success" : "info",
          source: "llama-server",
          text: `${res.message} (ctx: ${res.context_length}, sağlıklı: ${res.healthy ? "evet" : "hayır"})`,
        });
        await refreshRuntime();
      } catch (err) {
        if (
          !isSessionCurrent(session) ||
          lifecycleSeq !== runtimeLifecycleSeqRef.current ||
          reqSeq !== runtimeReqSeqRef.current
        ) {
          return;
        }
        if (handleUnauthorized(err)) return;
        const msg = errorToMessage(err);
        const s = useIdeStore.getState();
        s.setModelsError(msg);
        s.appendTerminalEntry({
          level: "error",
          source: "llama-server",
          text: `Model dağıtım hatası (${modelId}): ${msg}`,
        });
        if (err instanceof ApiError && err.status === 409) {
          await refreshRuntime();
          if (isSessionCurrent(session)) {
            await refreshModels(undefined);
          }
        }
      } finally {
        if (isSessionCurrent(session) && deploySeq === deployReqSeqRef.current) {
          const s = useIdeStore.getState();
          s.setDeployingModelId(null);
          s.setDeployingStorageTarget(null);
        }
      }
    },
    [
      captureSessionToken,
      handleUnauthorized,
      isSessionCurrent,
      refreshModels,
      refreshRuntime,
    ]
  );

  const handleLogout = useCallback(async () => {
    sessionGenRef.current += 1;
    try {
      await logout();
    } catch {
      // Clear client state and route to /login regardless
    } finally {
      useIdeStore.getState().resetSessionState();
      router.replace("/login");
    }
  }, [router]);

  return {
    refreshNotebooks,
    openNotebook,
    refreshModels,
    refreshRuntime,
    refreshRuntimeSpecs,
    refreshSubscription,
    refreshExternalRuntimes,
    handleStartRuntime,
    handleStopRuntime,
    handleHeartbeat,
    handleDeployModel,
    handleLogout,
  };
}
