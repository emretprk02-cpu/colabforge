"use client";

import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Cloud,
  HardDrive,
  Sparkles,
  X,
  Zap,
} from "lucide-react";
import { cn } from "@/lib/utils";
import type { ModelCatalogEntry, StorageTarget } from "@/types/agent";

interface DeployStorageDialogProps {
  model: ModelCatalogEntry | null;
  onClose: () => void;
  onConfirm: (storageTarget: StorageTarget, rememberForSession: boolean) => void;
}

const DRIVE_BENEFITS: readonly string[] = [
  "Bir sonraki oturumda Hugging Face'ten yeniden indirme yok; Drive → Colab kopyası Google'ın kendi ağında çok daha hızlıdır.",
  "30 dakikalık otomatik kapanma veya Colab runtime sıfırlanması sonrası model kaybolmaz.",
  "Hugging Face hız sınırlarına ve geçici kesintilerine takılmazsın.",
  "Farklı GPU'larda (T4 / L4 / A100) aynı Drive kopyası yeniden kullanılır.",
  "Model yine Colab yerel NVMe'den (/content/models) çalışır; çıkarım hızında kayıp olmaz.",
];

export function DeployStorageDialog({
  model,
  onClose,
  onConfirm,
}: DeployStorageDialogProps) {
  const [selectedTarget, setSelectedTarget] =
    useState<StorageTarget>("nvme_and_gdrive");
  const [rememberForSession, setRememberForSession] = useState(false);

  const dialogRef = useRef<HTMLDivElement>(null);
  const firstOptionRef = useRef<HTMLButtonElement>(null);
  const secondOptionRef = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  const modelId = model?.id ?? null;
  const isOpen = modelId !== null;

  useEffect(() => {
    if (!modelId) return;
    setSelectedTarget("nvme_and_gdrive");
    setRememberForSession(false);

    const timer = window.setTimeout(() => {
      firstOptionRef.current?.focus();
    }, 0);

    return () => {
      window.clearTimeout(timer);
    };
  }, [modelId]);

  useEffect(() => {
    if (!isOpen) return;

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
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

  const handleRadioGroupKeyDown = (
    event: React.KeyboardEvent<HTMLDivElement>
  ) => {
    if (
      event.key === "ArrowDown" ||
      event.key === "ArrowRight" ||
      event.key === "ArrowUp" ||
      event.key === "ArrowLeft"
    ) {
      event.preventDefault();
      const nextTarget: StorageTarget =
        selectedTarget === "nvme_and_gdrive" ? "nvme" : "nvme_and_gdrive";
      setSelectedTarget(nextTarget);
      if (nextTarget === "nvme_and_gdrive") {
        firstOptionRef.current?.focus();
      } else {
        secondOptionRef.current?.focus();
      }
    }
  };

  if (!model) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4 backdrop-blur-sm"
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="deploy-storage-dialog-title"
        className="w-full max-w-xl rounded-xl border border-[#27272a] bg-[#11151c] text-zinc-100 shadow-2xl"
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-[#27272a] px-5 py-4">
          <div>
            <h2
              id="deploy-storage-dialog-title"
              className="text-base font-semibold tracking-tight text-zinc-100"
            >
              Model nereye kaydedilsin?
            </h2>
            <p className="mt-1 text-xs text-zinc-400">
              <span className="font-semibold text-zinc-200">{model.name}</span>{" "}
              <span className="font-mono text-zinc-400">
                ({model.model_weight_gb.toFixed(2)} GB)
              </span>{" "}
              modelini başlatmadan önce depolama tercihini seç.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Diyaloğu kapat"
            className="rounded-md p-1.5 text-zinc-400 transition hover:bg-[#1c222e] hover:text-zinc-100"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Options */}
        <div
          role="radiogroup"
          aria-label="Model depolama seçimi"
          onKeyDown={handleRadioGroupKeyDown}
          className="space-y-3 p-5"
        >
          {/* Option 1: NVMe + Google Drive Cache */}
          <button
            ref={firstOptionRef}
            type="button"
            role="radio"
            aria-checked={selectedTarget === "nvme_and_gdrive"}
            tabIndex={selectedTarget === "nvme_and_gdrive" ? 0 : -1}
            onClick={() => setSelectedTarget("nvme_and_gdrive")}
            className={cn(
              "w-full rounded-lg border p-3.5 text-left transition focus:outline-none focus:ring-2 focus:ring-sky-500/60",
              selectedTarget === "nvme_and_gdrive"
                ? "border-sky-500/70 bg-sky-500/10"
                : "border-[#27272a] bg-[#0b0d10] hover:border-zinc-600"
            )}
          >
            <div className="flex items-start justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <div
                  className={cn(
                    "flex h-8 w-8 shrink-0 items-center justify-center rounded-md border",
                    selectedTarget === "nvme_and_gdrive"
                      ? "border-sky-500/50 bg-sky-500/20 text-sky-300"
                      : "border-[#27272a] bg-[#161b24] text-zinc-400"
                  )}
                >
                  <Cloud className="h-4 w-4" />
                </div>
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-zinc-100">
                      NVMe + Google Drive Önbelleği
                    </span>
                    <span className="inline-flex items-center gap-1 rounded border border-emerald-500/40 bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-300">
                      <Sparkles className="h-2.5 w-2.5" />
                      Kalıcı · Tekrar kullanım için önerilir
                    </span>
                  </div>
                </div>
              </div>

              <span
                className={cn(
                  "mt-1 h-4 w-4 shrink-0 rounded-full border-2",
                  selectedTarget === "nvme_and_gdrive"
                    ? "border-sky-400 bg-sky-400 shadow-[inset_0_0_0_3px_#0b0d10]"
                    : "border-zinc-600 bg-transparent"
                )}
              />
            </div>

            <ul className="mt-3 space-y-1.5 pl-1">
              {DRIVE_BENEFITS.map((benefit) => (
                <li
                  key={benefit}
                  className="flex items-start gap-2 text-xs text-zinc-300"
                >
                  <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-400" />
                  <span>{benefit}</span>
                </li>
              ))}
            </ul>

            <div className="mt-3 flex items-start gap-2 rounded-md border border-amber-500/35 bg-amber-500/10 px-2.5 py-2 text-[11px] text-amber-200">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-400" />
              <span>
                Google Drive kotandan{" "}
                <strong className="font-mono">
                  {model.model_weight_gb.toFixed(2)} GB
                </strong>{" "}
                kullanır (ücretsiz hesapta toplam 15 GB). İlk kayıt ek yükleme
                süresi ister. Dosya Drive&apos;da{" "}
                <code className="rounded bg-[#0b0d10] px-1 py-0.5 text-[10px] text-amber-100">
                  Colab Agent IDE Models
                </code>{" "}
                klasörüne kaydedilir.
              </span>
            </div>
          </button>

          {/* Option 2: Colab NVMe Only */}
          <button
            ref={secondOptionRef}
            type="button"
            role="radio"
            aria-checked={selectedTarget === "nvme"}
            tabIndex={selectedTarget === "nvme" ? 0 : -1}
            onClick={() => setSelectedTarget("nvme")}
            className={cn(
              "w-full rounded-lg border p-3.5 text-left transition focus:outline-none focus:ring-2 focus:ring-sky-500/60",
              selectedTarget === "nvme"
                ? "border-sky-500/70 bg-sky-500/10"
                : "border-[#27272a] bg-[#0b0d10] hover:border-zinc-600"
            )}
          >
            <div className="flex items-start justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <div
                  className={cn(
                    "flex h-8 w-8 shrink-0 items-center justify-center rounded-md border",
                    selectedTarget === "nvme"
                      ? "border-sky-500/50 bg-sky-500/20 text-sky-300"
                      : "border-[#27272a] bg-[#161b24] text-zinc-400"
                  )}
                >
                  <HardDrive className="h-4 w-4" />
                </div>
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-zinc-100">
                      Sadece Colab NVMe
                    </span>
                    <span className="inline-flex items-center gap-1 rounded border border-[#27272a] bg-[#161b24] px-1.5 py-0.5 text-[10px] font-semibold text-zinc-300">
                      <Zap className="h-2.5 w-2.5 text-sky-400" />
                      Hızlı · Geçici
                    </span>
                  </div>
                </div>
              </div>

              <span
                className={cn(
                  "mt-1 h-4 w-4 shrink-0 rounded-full border-2",
                  selectedTarget === "nvme"
                    ? "border-sky-400 bg-sky-400 shadow-[inset_0_0_0_3px_#0b0d10]"
                    : "border-zinc-600 bg-transparent"
                )}
              />
            </div>

            <p className="mt-2 text-xs leading-relaxed text-zinc-400">
              En hızlı yükleme. Oturum kapanınca (veya 30 dk watchdog GPU&apos;yu
              kapatınca) model silinir; bir sonraki oturumda Hugging Face&apos;ten
              yeniden indirilir.
            </p>
          </button>

          {/* Remember for session checkbox */}
          <label className="flex cursor-pointer items-center gap-2 pt-1 text-xs text-zinc-300 select-none">
            <input
              type="checkbox"
              checked={rememberForSession}
              onChange={(event) => setRememberForSession(event.target.checked)}
              className="h-3.5 w-3.5 rounded border-[#27272a] bg-[#0b0d10] accent-sky-500"
            />
            <span>Bu oturum boyunca seçimimi hatırla</span>
          </label>
        </div>

        {/* Footer */}
        <div className="flex items-center justify-end gap-2.5 border-t border-[#27272a] px-5 py-3.5">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-[#27272a] bg-[#0b0d10] px-3.5 py-1.5 text-xs font-medium text-zinc-300 transition hover:border-zinc-600 hover:text-zinc-100"
          >
            İptal
          </button>
          <button
            type="button"
            onClick={() => onConfirm(selectedTarget, rememberForSession)}
            className="rounded-md border border-sky-500/50 bg-sky-500 px-4 py-1.5 text-xs font-semibold text-zinc-950 transition hover:bg-sky-400"
          >
            İndir &amp; Başlat
          </button>
        </div>
      </div>
    </div>
  );
}
