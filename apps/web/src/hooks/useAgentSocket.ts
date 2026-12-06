"use client";

import { useCallback, useEffect, useRef } from "react";
import { getWsAgentUrl } from "@/lib/api";
import { useIdeStore } from "@/store/ideStore";
import type {
  AutonomyMode,
  ClientHeartbeatEvent,
  ClientWsMessage,
  ServerWsMessage,
  ToolApprovalResponseEvent,
  UserPromptEvent,
} from "@/types/agent";

export interface AgentSocketControls {
  sendPrompt: (params: {
    prompt: string;
    modelId: string;
    thinkingMode: boolean;
    autonomyMode: AutonomyMode;
    notebookId?: string | null;
    activeCellId?: string | null;
  }) => boolean;
  sendApprovalResponse: (
    requestId: string,
    approved: boolean,
    reason?: string | null
  ) => boolean;
  sendWsHeartbeat: (source: "user" | "extend_button") => boolean;
  reconnect: () => void;
}

const MAX_RECONNECT_DELAY_MS = 15000;

export function useAgentSocket(enabled: boolean): AgentSocketControls {
  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const reconnectAttemptRef = useRef<number>(0);
  const manualCloseRef = useRef<boolean>(false);

  const clearReconnectTimer = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
  }, []);

  const dispatchServerEvent = useCallback((raw: string) => {
    let parsed: ServerWsMessage;
    try {
      parsed = JSON.parse(raw) as ServerWsMessage;
    } catch {
      return;
    }

    const store = useIdeStore.getState();

    switch (parsed.type) {
      case "thinking_start":
        store.handleThinkingStart(parsed);
        break;
      case "thinking_chunk":
        store.handleThinkingChunk(parsed);
        break;
      case "thinking_end":
        store.handleThinkingEnd(parsed);
        break;
      case "tool_approval_request":
        store.handleToolApprovalRequest(parsed);
        break;
      case "cell_execution_start":
        store.handleCellExecutionStart(parsed);
        break;
      case "cell_execution_result":
        store.handleCellExecutionResult(parsed);
        break;
      case "assistant_message":
        store.handleAssistantMessage(parsed);
        break;
      case "idle_warning_25m":
        store.handleIdleWarning25m(parsed);
        break;
      case "runtime_auto_closed":
        store.handleRuntimeAutoClosed(parsed);
        break;
      case "runtime_metrics":
        store.handleRuntimeMetrics(parsed);
        break;
      case "error":
        store.handleWsError(parsed);
        break;
    }
  }, []);

  const connect = useCallback(() => {
    if (!enabled) return;

    clearReconnectTimer();
    const existing = wsRef.current;
    if (
      existing &&
      (existing.readyState === WebSocket.OPEN ||
        existing.readyState === WebSocket.CONNECTING)
    ) {
      return;
    }

    const url = getWsAgentUrl();
    manualCloseRef.current = false;
    useIdeStore.getState().setWsStatus("connecting");

    try {
      const socket = new WebSocket(url);
      wsRef.current = socket;

      socket.onopen = () => {
        reconnectAttemptRef.current = 0;
        useIdeStore.getState().setWsStatus("connected");
      };

      socket.onmessage = (event: MessageEvent<string>) => {
        if (typeof event.data === "string") {
          dispatchServerEvent(event.data);
        }
      };

      socket.onerror = () => {
        useIdeStore.getState().setWsStatus("error");
      };

      socket.onclose = (closeEvent) => {
        if (wsRef.current === socket) {
          wsRef.current = null;
        }
        useIdeStore.getState().setWsStatus("disconnected");

        // Do not aggressively reconnect if closed explicitly or unauthorized (1008/4401)
        const isAuthClose =
          closeEvent.code === 1008 ||
          closeEvent.code === 4401 ||
          closeEvent.code === 4001;

        if (isAuthClose) {
          useIdeStore.getState().handleWsError({
            type: "error",
            code: "WS_UNAUTHORIZED",
            message:
              closeEvent.reason ||
              "WebSocket oturum yetkisi reddedildi. Lütfen yeniden giriş yapın.",
            recoverable: false,
          });
          return;
        }

        if (manualCloseRef.current) {
          return;
        }

        const delay = Math.min(
          1000 * Math.pow(2, reconnectAttemptRef.current),
          MAX_RECONNECT_DELAY_MS
        );
        reconnectAttemptRef.current += 1;
        reconnectTimerRef.current = setTimeout(() => {
          connect();
        }, delay);
      };
    } catch {
      useIdeStore.getState().setWsStatus("error");
    }
  }, [clearReconnectTimer, dispatchServerEvent, enabled]);

  useEffect(() => {
    if (!enabled) {
      manualCloseRef.current = true;
      clearReconnectTimer();
      wsRef.current?.close(1000, "Disabled");
      wsRef.current = null;
      useIdeStore.getState().setWsStatus("disconnected");
      return;
    }

    connect();

    return () => {
      manualCloseRef.current = true;
      clearReconnectTimer();
      const socket = wsRef.current;
      wsRef.current = null;
      if (
        socket &&
        (socket.readyState === WebSocket.OPEN ||
          socket.readyState === WebSocket.CONNECTING)
      ) {
        socket.close(1000, "Component unmounted");
      }
    };
  }, [clearReconnectTimer, connect, enabled]);

  const sendMessage = useCallback((payload: ClientWsMessage): boolean => {
    const socket = wsRef.current;
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      return false;
    }
    socket.send(JSON.stringify(payload));
    return true;
  }, []);

  const sendPrompt = useCallback<AgentSocketControls["sendPrompt"]>(
    ({
      prompt,
      modelId,
      thinkingMode,
      autonomyMode,
      notebookId,
      activeCellId,
    }) => {
      const event: UserPromptEvent = {
        type: "user_prompt",
        prompt,
        model_id: modelId,
        thinking_mode: thinkingMode,
        autonomy_mode: autonomyMode,
        notebook_id: notebookId ?? null,
        active_cell_id: activeCellId ?? null,
      };
      const sent = sendMessage(event);
      if (sent) {
        useIdeStore.getState().addUserMessage(prompt, modelId);
      }
      return sent;
    },
    [sendMessage]
  );

  const sendApprovalResponse = useCallback<
    AgentSocketControls["sendApprovalResponse"]
  >(
    (requestId, approved, reason) => {
      const event: ToolApprovalResponseEvent = {
        type: "tool_approval_response",
        request_id: requestId,
        approved,
        reason: reason ?? null,
      };
      const sent = sendMessage(event);
      if (sent) {
        useIdeStore.getState().markApprovalResolved(requestId, approved, reason);
      }
      return sent;
    },
    [sendMessage]
  );

  const sendWsHeartbeat = useCallback<AgentSocketControls["sendWsHeartbeat"]>(
    (source) => {
      const event: ClientHeartbeatEvent = {
        type: "heartbeat",
        source,
      };
      return sendMessage(event);
    },
    [sendMessage]
  );

  const reconnect = useCallback(() => {
    manualCloseRef.current = true;
    clearReconnectTimer();
    wsRef.current?.close(1000, "Manual reconnect");
    wsRef.current = null;
    reconnectAttemptRef.current = 0;
    manualCloseRef.current = false;
    connect();
  }, [clearReconnectTimer, connect]);

  return {
    sendPrompt,
    sendApprovalResponse,
    sendWsHeartbeat,
    reconnect,
  };
}
