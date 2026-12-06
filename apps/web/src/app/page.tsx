"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { Loader2, Terminal } from "lucide-react";
import { fetchMe } from "@/lib/api";
import { useIdeStore } from "@/store/ideStore";
import { IdeShell } from "@/components/IdeShell";

export default function HomePage() {
  const router = useRouter();
  const user = useIdeStore((s) => s.user);
  const authLoading = useIdeStore((s) => s.authLoading);
  const setUser = useIdeStore((s) => s.setUser);
  const setAuthLoading = useIdeStore((s) => s.setAuthLoading);
  const setAuthError = useIdeStore((s) => s.setAuthError);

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
      .catch(() => {
        if (!active) return;
        setUser(null);
        setAuthLoading(false);
        router.replace("/login");
      });

    return () => {
      active = false;
    };
  }, [router, setAuthError, setAuthLoading, setUser]);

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
