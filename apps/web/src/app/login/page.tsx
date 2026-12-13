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
import { getMessages, type UiMessages } from "@/lib/i18n";
import { useIdeStore } from "@/store/ideStore";
import { cn } from "@/lib/utils";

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

function mapOAuthErrorCode(
  rawError: string | null,
  t: UiMessages["login"]
): string | null {
  if (!rawError) return null;
  const normalized = rawError.trim().toLowerCase();
  return t.oauthErrors[normalized] ?? t.oauthFallbackError;
}

function LoginContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const oauthError = searchParams.get("error");

  const locale = useIdeStore((s) => s.locale);
  const setLocale = useIdeStore((s) => s.setLocale);
  const initLocaleFromBrowser = useIdeStore((s) => s.initLocaleFromBrowser);
  const msg = getMessages(locale);

  const [checkingSession, setCheckingSession] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => {
    initLocaleFromBrowser();
  }, [initLocaleFromBrowser]);

  const errorMsg = submitError ?? mapOAuthErrorCode(oauthError, msg.login);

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
    setSubmitError(null);
    try {
      const targetUrl = await startGoogleLogin();
      window.location.assign(targetUrl);
    } catch (err) {
      const detail =
        err instanceof ApiError
          ? err.detail
          : err instanceof Error
            ? err.message
            : msg.login.authProxyUnreachable;
      setSubmitError(detail);
      setSubmitting(false);
    }
  };

  if (checkingSession) {
    return (
      <div className="flex h-screen w-screen items-center justify-center bg-[#0b0d10]">
        <div className="flex items-center gap-3 rounded-lg border border-[#27272a] bg-[#11151c] px-5 py-3 text-sm text-zinc-300">
          <span className="h-2.5 w-2.5 animate-pulse rounded-full bg-sky-400" />
          {msg.login.checkingSession}
        </div>
      </div>
    );
  }

  return (
    <main className="relative flex min-h-screen w-full items-center justify-center overflow-hidden bg-[#0b0d10] px-4 py-12">
      {/* Top-Right TR | EN Language Switcher */}
      <div
        role="group"
        aria-label={msg.topBar.languageToggleAriaLabel}
        className="absolute right-4 top-4 z-20 flex items-center rounded-md border border-[#27272a] bg-[#11151c]/90 p-0.5 text-[11px] font-semibold backdrop-blur-sm"
      >
        <button
          type="button"
          onClick={() => setLocale("tr")}
          aria-pressed={locale === "tr"}
          className={cn(
            "rounded px-2 py-1 transition",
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
            "rounded px-2 py-1 transition",
            locale === "en"
              ? "bg-white/[0.12] text-zinc-100"
              : "text-zinc-400 hover:text-zinc-200"
          )}
        >
          EN
        </button>
      </div>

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
              <p className="text-xs text-zinc-400">{msg.login.tagline}</p>
            </div>
          </div>
        </div>

        {/* Capabilities list */}
        <div className="mb-7 space-y-2.5 rounded-lg border border-[#27272a] bg-[#0b0d10]/80 p-4">
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <Lock className="mt-0.5 h-4 w-4 shrink-0 text-sky-400" />
            <span>
              <span className="font-medium text-zinc-100">
                {msg.login.featureAuthTitle}
              </span>{" "}
              {msg.login.featureAuthBodyPrefix}{" "}
              <span className="font-mono text-zinc-100">HttpOnly</span>{" "}
              {msg.login.featureAuthBodySuffix}
            </span>
          </div>
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <Cpu className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
            <span>
              {msg.login.featureGpuPrefix}{" "}
              <span className="font-mono text-zinc-100">nvidia-smi</span>{" "}
              {msg.login.featureGpuMiddle}{" "}
              <span className="font-mono text-zinc-100">llama-server</span>
            </span>
          </div>
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <Sparkles className="mt-0.5 h-4 w-4 shrink-0 text-violet-400" />
            <span>
              {msg.login.featureThinkPrefix}{" "}
              <span className="font-mono text-zinc-100">&lt;think&gt;</span>{" "}
              {msg.login.featureThinkSuffix}
            </span>
          </div>
          <div className="flex items-start gap-2.5 text-xs text-zinc-300">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
            <span>
              {msg.login.featureWatchdogPrefix}{" "}
              <span className="font-mono text-zinc-100">/content/drive</span>{" "}
              {msg.login.featureWatchdogSuffix}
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
            {submitting ? msg.login.redirectingPkce : msg.login.signInGoogle}
          </span>
        </button>

        <p className="mt-3 text-center text-[11px] leading-relaxed text-zinc-400">
          {msg.login.unverifiedHint}
        </p>

        {/* Security footer */}
        <div className="mt-5 flex items-center justify-between border-t border-[#27272a] pt-4 text-[11px] text-zinc-500">
          <span className="flex items-center gap-1.5">
            <Lock className="h-3.5 w-3.5 text-zinc-400" />
            {msg.login.securityFooterLeft}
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
          ...
        </div>
      }
    >
      <LoginContent />
    </Suspense>
  );
}
