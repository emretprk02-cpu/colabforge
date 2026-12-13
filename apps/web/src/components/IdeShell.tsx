"use client";

import { useEffect } from "react";
import { Panel, PanelGroup, PanelResizeHandle } from "react-resizable-panels";
import { TopBar } from "@/components/TopBar";
import { LeftSidebar } from "@/components/LeftSidebar";
import { CenterWorkspace } from "@/components/CenterWorkspace";
import { RightAgentPanel } from "@/components/RightAgentPanel";
import { ExternalRuntimeConfirmDialog } from "@/components/ExternalRuntimeConfirmDialog";
import { useAgentSocket } from "@/hooks/useAgentSocket";
import { useApiClient } from "@/hooks/useApiClient";
import { useIdeStore } from "@/store/ideStore";

export function IdeShell() {
  const user = useIdeStore((s) => s.user);
  const autoClosedNotice = useIdeStore((s) => s.autoClosedNotice);
  const pendingExternalRuntimes = useIdeStore((s) => s.pendingExternalRuntimes);
  const setPendingExternalRuntimes = useIdeStore(
    (s) => s.setPendingExternalRuntimes
  );
  const runtimeBusy = useIdeStore((s) => s.runtimeBusy);
  const { sendPrompt, sendApprovalResponse, sendWsHeartbeat, reconnect } =
    useAgentSocket(user !== null);

  const {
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
  } = useApiClient(sendWsHeartbeat);

  // Initial real data hydration once authenticated
  useEffect(() => {
    if (!user) return;
    let active = true;

    async function hydrate() {
      const [status] = await Promise.all([
        refreshRuntime(),
        refreshRuntimeSpecs(),
        refreshNotebooks(),
        refreshSubscription(),
        refreshExternalRuntimes(),
      ]);
      if (!active) return;
      await refreshModels(status?.gpu?.vram_total_gb);
    }

    void hydrate();

    return () => {
      active = false;
    };
  }, [
    refreshExternalRuntimes,
    refreshModels,
    refreshNotebooks,
    refreshRuntime,
    refreshRuntimeSpecs,
    refreshSubscription,
    user,
  ]);

  // Smooth 1-second local countdown using monotonic runtimeSyncedPerfMs in ideStore
  useEffect(() => {
    const syncElapsed = () => {
      useIdeStore.getState().tickCountdown();
    };

    const timer = setInterval(syncElapsed, 1000);
    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        syncElapsed();
      }
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);

    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, []);

  // Periodic runtime status & external runtimes reconciliation every 30s
  useEffect(() => {
    if (!user) return;
    const poller = setInterval(() => {
      void Promise.all([refreshRuntime(), refreshExternalRuntimes()]);
    }, 30000);
    return () => clearInterval(poller);
  }, [refreshExternalRuntimes, refreshRuntime, user]);

  // Immediately re-lock GPU-gated models when 30m watchdog auto-closes runtime
  useEffect(() => {
    if (!user || !autoClosedNotice) return;
    void refreshModels(undefined);
  }, [autoClosedNotice, refreshModels, user]);

  const handleSendPrompt = (prompt: string): boolean => {
    const state = useIdeStore.getState();
    const modelId =
      state.selectedModelId ??
      state.runtime?.active_model_id ??
      state.modelsCatalog?.models.find((m) => m.compatible)?.id ??
      "";
    if (!modelId) {
      state.handleWsError({
        type: "error",
        code: "MODEL_NOT_SELECTED",
        message: "İstem göndermeden önce uyumlu bir model seçin veya başlatın.",
        recoverable: true,
      });
      return false;
    }

    const sent = sendPrompt({
      prompt,
      modelId,
      thinkingMode: state.thinkingMode,
      autonomyMode: state.autonomyMode,
      notebookId: state.activeNotebook?.id ?? null,
      activeCellId: state.activeCellId ?? null,
    });

    if (sent) {
      void handleHeartbeat("user");
      return true;
    }

    state.handleWsError({
      type: "error",
      code: "WS_NOT_CONNECTED",
      message: "WebSocket bağlantısı açık değil; mesaj gönderilemedi.",
      recoverable: true,
    });
    return false;
  };

  const handleRespondApproval = (
    requestId: string,
    approved: boolean,
    reason?: string | null
  ) => {
    const sent = sendApprovalResponse(requestId, approved, reason);
    if (sent) {
      void handleHeartbeat("user");
    } else {
      useIdeStore.getState().handleWsError({
        type: "error",
        code: "WS_NOT_CONNECTED",
        message: "WebSocket bağlantısı koptuğu için izin yanıtı iletilemedi.",
        recoverable: true,
      });
    }
  };

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-[#0b0d10] text-zinc-100">
      <TopBar
        onStartRuntime={() => void handleStartRuntime()}
        onStopRuntime={() => void handleStopRuntime()}
        onRefreshRuntime={() =>
          void Promise.all([
            refreshRuntime(),
            refreshRuntimeSpecs(),
            refreshSubscription(),
            refreshExternalRuntimes(),
          ])
        }
        onExtendTime={() => void handleHeartbeat("extend_button")}
        onReconnectWs={reconnect}
      />

      <div className="min-h-0 flex-1">
        <PanelGroup direction="horizontal" autoSaveId="colab-ide-main-layout-v2">
          {/* Left Panel: Profile, Drive Notebooks, Dynamic VRAM Model Catalog */}
          <Panel defaultSize={22} minSize={15} maxSize={34}>
            <LeftSidebar
              onRefreshNotebooks={() => void refreshNotebooks()}
              onOpenNotebook={(id) => void openNotebook(id)}
              onRefreshModels={() =>
                void refreshModels(
                  useIdeStore.getState().runtime?.gpu?.vram_total_gb
                )
              }
              onDeployModel={(modelId, ctx, storageTarget) =>
                void handleDeployModel(modelId, ctx, storageTarget)
              }
              onLogout={() => void handleLogout()}
            />
          </Panel>

          <PanelResizeHandle className="w-px bg-[#27272a]/80" />

          {/* Center Panel: Agent Chat, <think> Accordion, Autonomy, Approve/Deny */}
          <Panel defaultSize={48} minSize={30}>
            <RightAgentPanel
              onSendPrompt={handleSendPrompt}
              onRespondApproval={handleRespondApproval}
            />
          </Panel>

          <PanelResizeHandle className="w-px bg-[#27272a]/80" />

          {/* Right Panel: Live Cells, Monaco Diff Editor, Live Terminal */}
          <Panel defaultSize={30} minSize={20} maxSize={48}>
            <CenterWorkspace onRespondApproval={handleRespondApproval} />
          </Panel>
        </PanelGroup>
      </div>

      <ExternalRuntimeConfirmDialog
        runtimes={pendingExternalRuntimes}
        busy={runtimeBusy}
        onCancel={() => setPendingExternalRuntimes(null)}
        onConfirm={() => void handleStartRuntime(true)}
      />
    </div>
  );
}
