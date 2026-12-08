"use client";

import { useCallback, useEffect, useRef } from "react";
import { useRouter } from "next/navigation";
import {
  ApiError,
  deployModel,
  fetchCompatibleModels,
  fetchNotebookContent,
  fetchNotebooks,
  fetchRuntimeSpecs,
  fetchRuntimeStatus,
  logout,
  sendRestHeartbeat,
  startRuntime,
  stopRuntime,
} from "@/lib/api";
import { useIdeStore } from "@/store/ideStore";
import type { HeartbeatSource, StorageTarget } from "@/types/agent";

function errorToMessage(err: unknown): string {
  if (err instanceof ApiError) {
    return err.detail;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return "Beklenmeyen bir hata oluştu.";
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

  const refreshRuntimeSpecs = useCallback(async () => {
    const session = captureSessionToken();
    useIdeStore.getState().setRuntimeSpecsLoading(true);
    try {
      const data = await fetchRuntimeSpecs();
      if (!isSessionCurrent(session)) return null;
      const s = useIdeStore.getState();
      s.setRuntimeSpecs(data.specs);

      const currentValid =
        s.selectedAccelerator !== null &&
        s.selectedShape !== null &&
        data.specs.some(
          (spec) =>
            spec.eligible &&
            spec.accelerator === s.selectedAccelerator &&
            spec.shape === s.selectedShape
        );

      if (!currentValid) {
        const defaultMatch =
          data.default_accelerator && data.default_shape
            ? data.specs.find(
                (spec) =>
                  spec.eligible &&
                  spec.accelerator === data.default_accelerator &&
                  spec.shape === data.default_shape
              )
            : undefined;
        const firstEligible = data.specs.find((spec) => spec.eligible);
        const chosen = defaultMatch ?? firstEligible ?? null;

        if (chosen) {
          s.setSelectedGpuSpec(chosen.accelerator, chosen.shape);
        } else {
          s.setSelectedGpuSpec(null, null);
        }
      }
      return data;
    } catch (err) {
      if (!isSessionCurrent(session)) return null;
      if (handleUnauthorized(err)) return null;
      useIdeStore.getState().appendTerminalEntry({
        level: "info",
        source: "runtime",
        text: `GPU seçenekleri alınamadı: ${errorToMessage(err)}`,
      });
      return null;
    } finally {
      if (isSessionCurrent(session)) {
        useIdeStore.getState().setRuntimeSpecsLoading(false);
      }
    }
  }, [captureSessionToken, handleUnauthorized, isSessionCurrent]);

  const refreshRuntime = useCallback(async () => {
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
      store.setRuntimeError(null);
      if (prevRuntime !== null && (prevVram !== nextVram || transitionedInactive)) {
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
      useIdeStore.getState().setRuntimeError(errorToMessage(err));
      return null;
    }
  }, [captureSessionToken, handleUnauthorized, isSessionCurrent, refreshModels]);

  const handleStartRuntime = useCallback(async () => {
    const session = captureSessionToken();
    const lifecycleSeq = ++runtimeLifecycleSeqRef.current;
    runtimeReqSeqRef.current += 1;
    const store = useIdeStore.getState();
    store.setRuntimeBusy(true);
    store.setRuntimeError(null);
    store.appendTerminalEntry({
      level: "info",
      source: "runtime",
      text: "Colab GPU oturumu başlatılıyor ve nvidia-smi okunuyor...",
    });

    try {
      const currentState = useIdeStore.getState();
      const activeNotebookId = currentState.activeNotebook?.id ?? null;
      activeRuntimeMutationsRef.current += 1;
      let status;
      try {
        status = await startRuntime({
          notebook_id: activeNotebookId,
          accelerator: currentState.selectedAccelerator,
          shape: currentState.selectedShape,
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
      s.appendTerminalEntry({
        level: "success",
        source: "runtime",
        text: status.gpu
          ? `GPU hazır: ${status.gpu.name} (${status.gpu.vram_total_gb.toFixed(1)} GB VRAM)`
          : status.message ?? "Çalışma zamanı başlatıldı.",
      });
      // Immediately refresh model catalog based on detected real VRAM
      await refreshModels(status.gpu?.vram_total_gb);
    } catch (err) {
      if (
        !isSessionCurrent(session) ||
        lifecycleSeq !== runtimeLifecycleSeqRef.current
      ) {
        return;
      }
      if (handleUnauthorized(err)) return;
      const msg = errorToMessage(err);
      const s = useIdeStore.getState();
      s.setRuntimeError(msg);
      s.appendTerminalEntry({
        level: "error",
        source: "runtime",
        text: `Oturum başlatma hatası: ${msg}`,
      });
    } finally {
      if (isSessionCurrent(session)) {
        useIdeStore.getState().setRuntimeBusy(false);
      }
    }
  }, [captureSessionToken, handleUnauthorized, isSessionCurrent, refreshModels]);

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
      await refreshRuntime();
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
      await refreshRuntime();
    } finally {
      if (isSessionCurrent(session)) {
        useIdeStore.getState().setRuntimeBusy(false);
      }
    }
  }, [
    captureSessionToken,
    handleUnauthorized,
    isSessionCurrent,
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
    handleStartRuntime,
    handleStopRuntime,
    handleHeartbeat,
    handleDeployModel,
    handleLogout,
  };
}
