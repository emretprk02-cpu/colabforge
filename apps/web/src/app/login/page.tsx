"use client";

import { Suspense, useEffect, useState } from "react";
import Image from "next/image";
import { useRouter, useSearchParams } from "next/navigation";
import {
  AlertCircle,
  Cpu,
  Lock,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { ApiError, fetchMe, startGoogleLogin } from "@/lib/api";

function GoogleIcon() {
  return (
    <svg
      className="h-5 w-5 shrink-0"
      viewBox="0 0 24 24"
      aria-hidden="true"
    >
      <path
        fill="#4285F4"
        d="M23.49 12.27c0-.79-.07-1.55-.2-2.27H12v4.3h6.45a5.52 5.52 0 0 1-2.39 3.62v3h3.87c2.26-2.08 3.56-5.15 3.56-8.65Z"
      />
      <path
        fill="#34A853"
        d="M12 24c3.24 0 5.95-1.07 7.93-2.91l-3.87-3c-1.07.72-2.44 1.15-4.06 1.15-3.12 0-5.77-2.11-6.72-4.95H1.28v3.1A12 12 0 0 0 12 24Z"
      />
      <path
        fill="#FBBC05"
        d="M5.28 14.29A7.19 7.19 0 0 1 4.9 12c0-.8.14-1.57.38-2.29V6.61H1.28A12 12 0 0 0 0 12c0 1.94.46 3.77 1.28 5.39l4-3.1Z"
      />
      <path
        fill="#EA4335"
        d="M12 4.77c1.76 0 3.34.61 4.58 1.8l3.44-3.44C17.95 1.19 15.24 0 12 0A12 12 0 0 0 1.28 6.61l4 3.1C6.23 6.88 8.88 4.77 12 4.77Z"
      />
    </svg>
  );
}

const OAUTH_ERROR_MESSAGES: Record<string, string> = {
  access_denied: "Google giriş izni reddedildi veya iptal edildi.",
  invalid_state:
    "OAuth güvenlik doğrulaması (state) başarısız oldu. Lütfen tekrar deneyin.",
  missing_state:
    "OAuth oturum durumu eksik veya süresi dolmuş. Lütfen tekrar deneyin.",
  missing_code: "Google yetkilendirme kodu alınamadı. Lütfen tekrar deneyin.",
  token_exchange_failed:
    "Google oturum belirteci alınırken hata oluştu. Lütfen tekrar deneyin.",
  auth_proxy_error: "Merkezi Auth Proxy doğrulama hatası oluştu.",
  invalid_request: "Geçersiz OAuth giriş isteği.",
  server_error: "Kimlik doğrulama sunucusunda geçici bir hata oluştu.",
};

function mapOAuthErrorCode(rawError: string | null): string | null {
  if (!rawError) return null;
  const normalized = rawError.trim().toLowerCase();
  return (
    OAUTH_ERROR_MESSAGES[normalized] ??
    "OAuth yetkilendirmesi tamamlanamadı. Lütfen tekrar deneyin."
  );
}

function LoginContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const oauthError = searchParams.get("error");

  const [checkingSession, setCheckingSession] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(() =>
    mapOAuthErrorCode(oauthError)
  );

  useEffect(() => {
    setErrorMsg(mapOAuthErrorCode(oauthError));
  }, [oauthError]);

  useEffect(() => {
    const handlePageShow = () => {
      setSubmitting(false);
    };
    window.addEventListener("pageshow", handlePageShow);
    return () => {
      window.removeEventListener("pageshow", handlePageShow);
    };
  }, []);

  useEffect(() => {
    let active = true;
    fetchMe()
      .then(() => {
        if (active) {
          router.replace("/");
        }
      })
      .catch(() => {
        if (active) {
          setCheckingSession(false);
        }
      });
    return () => {
      active = false;
    };
  }, [router]);

  const handleGoogleLogin = async () => {
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const targetUrl = await startGoogleLogin();
      window.location.assign(targetUrl);
    } catch (err) {
      const msg =
        err instanceof ApiError
          ? err.detail
          : err instanceof Error
            ? err.message
            : "Merkezi Auth Proxy giriş uç noktasına ulaşılamadı.";
      setErrorMsg(msg);
      setSubmitting(false);
    }
  };

  if (checkingSession) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-[#0b0d10]">
        <div className="flex items-center gap-3 rounded-lg border border-[#27272a] bg-[#11151c] px-5 py-3 text-sm text-zinc-300">
          <span className="h-2.5 w-2.5 animate-pulse rounded-full bg-sky-400" />
          Oturum doğrulanıyor...
        </div>
      </div>
    );
  }

  return (
    <main className="relative flex min-h-screen w-full items-center justify-center overflow-hidden bg-[#0b0d10] px-4 py-12">
      {/* Subtle architectural grid backdrop */}
      <div
        className="pointer-events-none absolute inset-0 opacity-25"
        style={{
          backgroundImage:
            "linear-gradient(to right, #1f2430 1px, transparent 1px), linear-gradient(to bottom, #1f2430 1px, transparent 1px)",
          backgroundSize: "48px 48px",
        }}
      />
      <div className="pointer-events-none absolute left-1/2 top-1/3 h-96 w-96 -translate-x-1/2 -translate-y-1/2 rounded-full bg-sky-500/10 blur-3xl" />

      <div className="relative z-10 w-full max-w-md rounded-xl border border-[#27272a] bg-[#11151c] p-8 shadow-2xl shadow-black/70">
        {/* Header */}
        <div className="mb-7 flex flex-col items-start gap-3">
          <div className="flex items-center gap-2.5">
            <Image
              src="/logo.png"
              alt="ColabForge"
              width={40}
              height={40}
              unoptimized
              className="h-10 w-10 rounded-lg border border-white/10 object-cover"
            />
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-lg font-semibold tracking-tight text-zinc-100">
                  ColabForge
                </h1>
                <span className="rounded border border-[#27272a] bg-[#161b24] px-1.5 py-0.5 font-mono text-[10px] font-medium text-sky-400">
                  v2.0
                </span>
              </div>
              <p className="text-xs text-zinc-400">
                İzole GPU LLM &amp; Otonom Defter Çalışma Ortamı
              </p>
            </div>
          </div>
        </div>

        {/* Capabilities list */}
        <div className="mb-7 space-y-2.5 rounded-lg border border-[#27272a] bg-[#0b0d10]/80 p-4">
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <Lock className="mt-0.5 h-4 w-4 shrink-0 text-sky-400" />
            <span>
              <span className="font-medium text-zinc-100">
                Merkezi Auth Proxy + PKCE S256:
              </span>{" "}
              Sıfır istemci sırrı ve şifreli{" "}
              <span className="font-mono text-zinc-100">HttpOnly</span> oturum
            </span>
          </div>
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <Cpu className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
            <span>
              Gerçek <span className="font-mono text-zinc-100">nvidia-smi</span>{" "}
              VRAM algılama ve Colab içi izole{" "}
              <span className="font-mono text-zinc-100">llama-server</span>
            </span>
          </div>
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <Sparkles className="mt-0.5 h-4 w-4 shrink-0 text-violet-400" />
            <span>
              Canlı <span className="font-mono text-zinc-100">&lt;think&gt;</span>{" "}
              akışı, Monaco Diff inceleme ve gerçek zamanlı hücre yürütme
            </span>
          </div>
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
            <span>
              30 dakikalık Watchdog GPU koruması ve{" "}
              <span className="font-mono text-zinc-100">/content/drive</span>{" "}
              yazma kilidi
            </span>
          </div>
        </div>

        {/* Error notice */}
        {errorMsg && (
          <div
            role="alert"
            className="mb-5 flex items-start gap-2.5 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-200"
          >
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
            <span>{errorMsg}</span>
          </div>
        )}

        {/* Google Sign-In CTA */}
        <button
          type="button"
          onClick={handleGoogleLogin}
          disabled={submitting}
          className="flex w-full items-center justify-center gap-3 rounded-lg border border-zinc-200/20 bg-zinc-100 px-4 py-3 text-sm font-semibold text-zinc-950 transition hover:bg-white focus:outline-none focus:ring-2 focus:ring-sky-400 focus:ring-offset-2 focus:ring-offset-[#11151c] disabled:cursor-not-allowed disabled:opacity-60"
        >
          <GoogleIcon />
          <span>
            {submitting
              ? "Auth Proxy PKCE akışına yönlendiriliyor..."
              : "Google ile Giriş Yap"}
          </span>
        </button>

        <p className="mt-3 text-center text-[11px] leading-relaxed text-zinc-400">
          İlk girişte Google &quot;Bu uygulama doğrulanmadı&quot; uyarısı çıkarsa
          Gelişmiş → ColabForge&apos;a git adımıyla güvenle devam edebilirsiniz.
        </p>

        {/* Security footer */}
        <div className="mt-5 flex items-center justify-between border-t border-[#27272a] pt-4 text-[11px] text-zinc-500">
          <span className="flex items-center gap-1.5">
            <Lock className="h-3.5 w-3.5 text-zinc-400" />
            Sıfır İstemci Sırrı · HttpOnly
          </span>
          <span className="font-mono text-zinc-500">PKCE + Auth Proxy</span>
        </div>
      </div>
    </main>
  );
}

export default function LoginPage() {
  return (
    <Suspense
      fallback={
        <div className="flex h-screen w-screen items-center justify-center bg-[#0b0d10] text-sm text-zinc-400">
          Yükleniyor...
        </div>
      }
    >
      <LoginContent />
    </Suspense>
  );
}
