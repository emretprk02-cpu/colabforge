"use client";

import { useEffect, useRef } from "react";
import { AlertTriangle, Cpu, Trash2, X } from "lucide-react";
import type { ExternalRuntimeInfo } from "@/types/agent";

interface ExternalRuntimeConfirmDialogProps {
  runtimes: ExternalRuntimeInfo[] | null;
  busy?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}

export function ExternalRuntimeConfirmDialog({
  runtimes,
  busy = false,
  onCancel,
  onConfirm,
}: ExternalRuntimeConfirmDialogProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const cancelButtonRef = useRef<HTMLButtonElement>(null);
  const onCancelRef = useRef(onCancel);
  const busyRef = useRef(busy);

  useEffect(() => {
    onCancelRef.current = onCancel;
  }, [onCancel]);

  useEffect(() => {
    busyRef.current = busy;
  }, [busy]);

  const isOpen = runtimes !== null && runtimes.length > 0;
  const runtimeKey = runtimes?.map((rt) => rt.name).join("|") ?? "";

  useEffect(() => {
    if (!isOpen) return;

    const timer = window.setTimeout(() => {
      cancelButtonRef.current?.focus();
    }, 0);

    return () => {
      window.clearTimeout(timer);
    };
  }, [isOpen, runtimeKey]);

  useEffect(() => {
    if (!isOpen) return;

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        if (!busyRef.current) {
          event.preventDefault();
          onCancelRef.current();
        }
        return;
      }

      if (event.key === "Tab" && dialogRef.current) {
        const focusables = dialogRef.current.querySelectorAll<HTMLElement>(
          'button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'
        );
        if (focusables.length === 0) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [isOpen]);

  if (!runtimes || runtimes.length === 0) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
      onClick={(event) => {
        if (!busy && event.target === event.currentTarget) {
          onCancel();
        }
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="external-runtime-dialog-title"
        aria-describedby="external-runtime-dialog-description"
        className="w-full max-w-lg rounded-xl border border-[#27272a] bg-[#11151c] text-zinc-100 shadow-2xl"
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-[#27272a] px-5 py-4">
          <div className="flex items-start gap-3">
            <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-amber-500/40 bg-amber-500/15 text-amber-400">
              <AlertTriangle className="h-4 w-4" />
            </div>
            <div>
              <h2
                id="external-runtime-dialog-title"
                className="text-base font-semibold tracking-tight text-zinc-100"
              >
                Harici Colab Çalışma Zamanı Açık
              </h2>
              <p
                id="external-runtime-dialog-description"
                className="mt-1 text-xs leading-relaxed text-zinc-400"
              >
                Google hesabınızda ColabForge dışında (başka bir tarayıcı
                sekmesinde veya harici oturumda) aktif Colab çalışma zamanı
                algılandı.
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            aria-label="Diyaloğu kapat"
            className="rounded-md p-1.5 text-zinc-400 transition hover:bg-[#1c222e] hover:text-zinc-100 disabled:opacity-50"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Body */}
        <div className="space-y-3.5 p-5">
          <div>
            <p className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-zinc-400">
              Algılanan Harici Oturumlar ({runtimes.length})
            </p>
            <ul className="max-h-44 space-y-2 overflow-y-auto">
              {runtimes.map((rt) => (
                <li
                  key={rt.name}
                  className="flex items-center justify-between gap-3 rounded-lg border border-[#27272a] bg-[#0b0d10] px-3 py-2.5"
                >
                  <div className="flex min-w-0 items-center gap-2.5">
                    <Cpu className="h-4 w-4 shrink-0 text-amber-400" />
                    <div className="min-w-0">
                      <p className="truncate text-xs font-semibold text-zinc-100">
                        {rt.label}
                      </p>
                      <p className="truncate font-mono text-[11px] text-zinc-400">
                        {rt.name}
                      </p>
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          </div>

          <div className="flex items-start gap-2.5 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2.5 text-xs leading-relaxed text-rose-200">
            <Trash2 className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
            <span>
              Devam ederseniz Colab MCP{" "}
              <code className="rounded bg-[#0b0d10] px-1.5 py-0.5 font-mono text-[11px] font-semibold text-rose-100">
                delete_runtime
              </code>{" "}
              komutu çağrılacak ve diğer tarayıcı/oturumdaki çalışma zamanı
              kalıcı olarak kapatılacaktır. O oturumdaki kaydedilmemiş RAM
              verileri ve değişkenler kalıcı olarak silinir.
            </span>
          </div>
        </div>

        {/* Footer */}
        <div className="flex items-center justify-end gap-2.5 border-t border-[#27272a] px-5 py-3.5">
          <button
            ref={cancelButtonRef}
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-md border border-[#27272a] bg-[#0b0d10] px-3.5 py-1.5 text-xs font-medium text-zinc-300 transition hover:border-zinc-600 hover:text-zinc-100 focus:outline-none focus:ring-2 focus:ring-sky-500/50 disabled:opacity-50"
          >
            Vazgeç
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className="rounded-md border border-rose-500/60 bg-rose-500 px-4 py-1.5 text-xs font-semibold text-zinc-950 transition hover:bg-rose-400 focus:outline-none focus:ring-2 focus:ring-rose-400/60 disabled:opacity-50"
          >
            {busy
              ? "Kapatılıyor ve Başlatılıyor..."
              : "Diğerini Kapat (delete_runtime) ve Başlat"}
          </button>
        </div>
      </div>
    </div>
  );
}
