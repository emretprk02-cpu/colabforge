"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { AlertTriangle, Loader2, RefreshCw, Terminal } from "lucide-react";
import { ApiError, fetchMe } from "@/lib/api";
import { useIdeStore } from "@/store/ideStore";
import { IdeShell } from "@/components/IdeShell";

export default function HomePage() {
  const router = useRouter();
  const user = useIdeStore((s) => s.user);
  const authLoading = useIdeStore((s) => s.authLoading);
  const authError = useIdeStore((s) => s.authError);
  const setUser = useIdeStore((s) => s.setUser);
  const setAuthLoading = useIdeStore((s) => s.setAuthLoading);
  const setAuthError = useIdeStore((s) => s.setAuthError);
  const [retryAttempt, setRetryAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    setAuthLoading(true);
    setAuthError(null);

    fetchMe()
      .then((profile) => {
        if (!active) return;
        setUser(profile);
        setAuthLoading(false);
      })
      .catch((err: unknown) => {
        if (!active) return;
        setUser(null);
        setAuthLoading(false);
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login");
          return;
        }
        const message =
          err instanceof ApiError
            ? `Sunucu hatası (HTTP ${err.status}): ${err.detail}`
            : err instanceof Error
              ? err.message
              : "Backend sunucusuna bağlanılamadı.";
        setAuthError(message);
      });

    return () => {
      active = false;
    };
  }, [retryAttempt, router, setAuthError, setAuthLoading, setUser]);

  if (!authLoading && !user && authError) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-[#0b0d10] px-4 text-zinc-200">
        <div className="w-full max-w-md rounded-xl border border-[#27272a] bg-[#11151c] p-6 shadow-2xl">
          <div className="mb-4 flex items-center gap-3">
            <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-amber-500/30 bg-amber-500/10 text-amber-400">
              <AlertTriangle className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-sm font-semibold text-zinc-100">
                Bağlantı Kurulamadı
              </h1>
              <p className="text-xs text-zinc-400">
                Backend oturum kontrolü sırasında geçici bir sorun oluştu.
              </p>
            </div>
          </div>

          <div
            role="alert"
            className="mb-5 rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2.5 text-xs text-rose-200"
          >
            {authError}
          </div>

          <div className="flex items-center gap-2.5">
            <button
              type="button"
              onClick={() => setRetryAttempt((n) => n + 1)}
              className="flex flex-1 items-center justify-center gap-2 rounded-lg bg-zinc-100 px-4 py-2 text-xs font-semibold text-zinc-950 transition hover:bg-white"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              <span>Yeniden Dene</span>
            </button>
            <button
              type="button"
              onClick={() => router.replace("/login")}
              className="rounded-lg border border-[#27272a] bg-[#0b0d10] px-3.5 py-2 text-xs font-medium text-zinc-300 transition hover:border-zinc-600 hover:text-zinc-100"
            >
              Giriş Sayfası
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (authLoading || !user) {
    return (
      <div className="flex h-screen w-screen flex-col items-center justify-center gap-4 bg-[#0b0d10] text-zinc-300">
        <div className="flex h-11 w-11 items-center justify-center rounded-xl border border-sky-500/30 bg-sky-500/10 text-sky-400">
          <Terminal className="h-5 w-5" />
        </div>
        <div className="flex items-center gap-2 text-xs text-zinc-400">
          <Loader2 className="h-3.5 w-3.5 animate-spin text-sky-400" />
          <span>Google oturumu doğrulanıyor...</span>
        </div>
      </div>
    );
  }

  return <IdeShell />;
}
