"use client";

import { useEffect, useMemo, useState } from "react";
import { DiffEditor, type Monaco } from "@monaco-editor/react";
import { inferLanguageFromPath } from "@/lib/utils";

interface MonacoDiffPaneProps {
  original: string;
  modified: string;
  targetPath: string;
}

type DiffLineKind = "context" | "removed" | "added";

interface DiffLine {
  kind: DiffLineKind;
  oldLine: number | null;
  newLine: number | null;
  text: string;
}

const MONACO_LOAD_TIMEOUT_MS = 6000;
const MAX_LCS_CELLS = 400_000;

function splitLines(text: string): string[] {
  return text.length === 0 ? [] : text.split(/\r?\n/);
}

function hasWindowMonaco(): boolean {
  return (
    typeof window !== "undefined" &&
    Boolean((window as Window & { monaco?: unknown }).monaco)
  );
}

function computeLineDiff(original: string, modified: string): DiffLine[] {
  const oldLines = splitLines(original);
  const newLines = splitLines(modified);

  let prefix = 0;
  while (
    prefix < oldLines.length &&
    prefix < newLines.length &&
    oldLines[prefix] === newLines[prefix]
  ) {
    prefix++;
  }

  let suffix = 0;
  while (
    suffix < oldLines.length - prefix &&
    suffix < newLines.length - prefix &&
    oldLines[oldLines.length - 1 - suffix] ===
      newLines[newLines.length - 1 - suffix]
  ) {
    suffix++;
  }

  const result: DiffLine[] = [];
  for (let i = 0; i < prefix; i++) {
    result.push({
      kind: "context",
      oldLine: i + 1,
      newLine: i + 1,
      text: oldLines[i],
    });
  }

  const midOld = oldLines.slice(prefix, oldLines.length - suffix);
  const midNew = newLines.slice(prefix, newLines.length - suffix);
  const m = midOld.length;
  const n = midNew.length;

  if (m === 0 || n === 0 || m * n > MAX_LCS_CELLS) {
    for (let i = 0; i < m; i++) {
      result.push({
        kind: "removed",
        oldLine: prefix + i + 1,
        newLine: null,
        text: midOld[i],
      });
    }
    for (let j = 0; j < n; j++) {
      result.push({
        kind: "added",
        oldLine: null,
        newLine: prefix + j + 1,
        text: midNew[j],
      });
    }
  } else {
    const cols = n + 1;
    const dp = new Int32Array((m + 1) * cols);
    for (let i = m - 1; i >= 0; i--) {
      for (let j = n - 1; j >= 0; j--) {
        if (midOld[i] === midNew[j]) {
          dp[i * cols + j] = dp[(i + 1) * cols + (j + 1)] + 1;
        } else {
          const down = dp[(i + 1) * cols + j];
          const right = dp[i * cols + (j + 1)];
          dp[i * cols + j] = down >= right ? down : right;
        }
      }
    }

    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midOld[i] === midNew[j]) {
        result.push({
          kind: "context",
          oldLine: prefix + i + 1,
          newLine: prefix + j + 1,
          text: midOld[i],
        });
        i++;
        j++;
      } else if (dp[(i + 1) * cols + j] >= dp[i * cols + (j + 1)]) {
        result.push({
          kind: "removed",
          oldLine: prefix + i + 1,
          newLine: null,
          text: midOld[i],
        });
        i++;
      } else {
        result.push({
          kind: "added",
          oldLine: null,
          newLine: prefix + j + 1,
          text: midNew[j],
        });
        j++;
      }
    }
    while (i < m) {
      result.push({
        kind: "removed",
        oldLine: prefix + i + 1,
        newLine: null,
        text: midOld[i],
      });
      i++;
    }
    while (j < n) {
      result.push({
        kind: "added",
        oldLine: null,
        newLine: prefix + j + 1,
        text: midNew[j],
      });
      j++;
    }
  }

  for (let k = 0; k < suffix; k++) {
    const oldIdx = oldLines.length - suffix + k;
    const newIdx = newLines.length - suffix + k;
    result.push({
      kind: "context",
      oldLine: oldIdx + 1,
      newLine: newIdx + 1,
      text: oldLines[oldIdx],
    });
  }

  return result;
}

function defineHighContrastTheme(monaco: Monaco) {
  monaco.editor.defineTheme("colab-agent-dark", {
    base: "vs-dark",
    inherit: true,
    rules: [
      { token: "comment", foreground: "6b7280", fontStyle: "italic" },
      { token: "keyword", foreground: "38bdf8" },
      { token: "string", foreground: "34d399" },
      { token: "number", foreground: "fbbf24" },
      { token: "type", foreground: "c084fc" },
    ],
    colors: {
      "editor.background": "#0b0d10",
      "editor.foreground": "#f4f4f5",
      "editorLineNumber.foreground": "#52525b",
      "editorLineNumber.activeForeground": "#e4e4e7",
      "editorGutter.background": "#0b0d10",
      "editor.lineHighlightBackground": "#11151c",
      "editor.selectionBackground": "#0284c740",
      "diffEditor.insertedTextBackground": "#10b98126",
      "diffEditor.removedTextBackground": "#f43f5e26",
      "diffEditor.insertedLineBackground": "#10b98118",
      "diffEditor.removedLineBackground": "#f43f5e18",
      "editorWidget.background": "#11151c",
      "editorWidget.border": "#27272a",
    },
  });
}

export function MonacoDiffPane({
  original,
  modified,
  targetPath,
}: MonacoDiffPaneProps) {
  const language = inferLanguageFromPath(targetPath);
  const [monacoLoaded, setMonacoLoaded] = useState(false);
  const [useFallback, setUseFallback] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const [retryHint, setRetryHint] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const editorOptions = useMemo(
    () => ({
      readOnly: true,
      renderSideBySide: true,
      minimap: { enabled: false },
      scrollBeyondLastLine: false,
      fontSize: 12,
      lineHeight: 19,
      fontFamily:
        "JetBrains Mono, Cascadia Code, Fira Code, Consolas, monospace",
      automaticLayout: true,
      renderOverviewRuler: true,
      diffWordWrap: "on" as const,
      originalEditable: false,
    }),
    []
  );

  useEffect(() => {
    if (monacoLoaded || useFallback) {
      return;
    }
    const timer = window.setTimeout(() => {
      setUseFallback(true);
    }, MONACO_LOAD_TIMEOUT_MS);

    return () => {
      window.clearTimeout(timer);
    };
  }, [retryKey, monacoLoaded, useFallback]);

  const diffLines = useMemo(
    () => (useFallback ? computeLineDiff(original, modified) : []),
    [useFallback, original, modified]
  );

  const handleRetryMonaco = () => {
    if (hasWindowMonaco()) {
      setMonacoLoaded(false);
      setUseFallback(false);
      setRetryHint(null);
      setRetryKey((prev) => prev + 1);
      return;
    }
    setRetryHint(
      "Monaco CDN erişilemediğinden çevrimdışı fark görünümü aktif; bağlantı geri geldiğinde sayfayı yenileyebilirsiniz."
    );
  };

  const handleCopyDiff = async () => {
    const formatted = diffLines
      .map((line) => {
        const prefix =
          line.kind === "removed" ? "-" : line.kind === "added" ? "+" : " ";
        return `${prefix}${line.text}`;
      })
      .join("\n");
    try {
      await navigator.clipboard.writeText(formatted);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setRetryHint("Panoya kopyalama tarayıcı izni nedeniyle başarısız oldu.");
    }
  };

  if (useFallback) {
    const canRemountMonaco = hasWindowMonaco();
    return (
      <div className="flex h-full flex-col bg-[#0b0d10] text-zinc-100">
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[#27272a] bg-[#11151c] px-3 py-2 text-xs">
          <div className="flex flex-col gap-0.5">
            <span className="font-medium text-zinc-200">
              Çevrimdışı fark görünümü aktif (Monaco CDN yüklenemedi)
            </span>
            <span className="text-[11px] text-zinc-400">
              {retryHint ??
                "Yerel satır bazlı diff gösteriliyor; tüm değişiklikler eksiksiz incelenebilir."}
            </span>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void handleCopyDiff()}
              className="shrink-0 rounded border border-[#27272a] bg-[#0b0d10] px-2.5 py-1 text-[11px] font-medium text-zinc-200 transition hover:border-zinc-500 hover:bg-[#161b24]"
            >
              {copied ? "Kopyalandı" : "Farkı Kopyala"}
            </button>
            {canRemountMonaco && (
              <button
                type="button"
                onClick={handleRetryMonaco}
                className="shrink-0 rounded border border-[#27272a] bg-[#0b0d10] px-2.5 py-1 text-[11px] font-medium text-zinc-200 transition hover:border-zinc-500 hover:bg-[#161b24]"
              >
                Monaco&apos;yu tekrar dene
              </button>
            )}
          </div>
        </div>
        <div className="flex-1 overflow-auto font-mono text-[12px] leading-[19px]">
          {diffLines.length === 0 ? (
            <div className="flex h-full items-center justify-center text-xs text-zinc-500">
              Görüntülenecek satır farkı yok.
            </div>
          ) : (
            diffLines.map((line, index) => {
              const rowClass =
                line.kind === "removed"
                  ? "bg-rose-500/10 text-rose-200"
                  : line.kind === "added"
                    ? "bg-emerald-500/10 text-emerald-200"
                    : "text-zinc-300";
              const sigil =
                line.kind === "removed"
                  ? "-"
                  : line.kind === "added"
                    ? "+"
                    : " ";
              const sigilClass =
                line.kind === "removed"
                  ? "text-rose-400"
                  : line.kind === "added"
                    ? "text-emerald-400"
                    : "text-zinc-600";

              return (
                <div
                  key={`${index}-${line.kind}`}
                  className={`flex items-start ${rowClass}`}
                >
                  <span className="w-11 shrink-0 select-none border-r border-[#27272a]/70 px-2 text-right text-zinc-500">
                    {line.oldLine ?? ""}
                  </span>
                  <span className="w-11 shrink-0 select-none border-r border-[#27272a]/70 px-2 text-right text-zinc-500">
                    {line.newLine ?? ""}
                  </span>
                  <span
                    className={`w-6 shrink-0 select-none text-center ${sigilClass}`}
                  >
                    {sigil}
                  </span>
                  <span className="min-w-0 flex-1 whitespace-pre-wrap break-words pr-3">
                    {line.text.length > 0 ? line.text : " "}
                  </span>
                </div>
              );
            })
          )}
        </div>
      </div>
    );
  }

  return (
    <DiffEditor
      key={retryKey}
      height="100%"
      language={language}
      original={original}
      modified={modified}
      theme="colab-agent-dark"
      keepCurrentOriginalModel
      keepCurrentModifiedModel
      beforeMount={defineHighContrastTheme}
      onMount={() => {
        setMonacoLoaded(true);
        setUseFallback(false);
        setRetryHint(null);
      }}
      options={editorOptions}
      loading={
        <div className="flex h-full items-center justify-center bg-[#0b0d10] text-xs text-zinc-400">
          Monaco Diff Editor yükleniyor...
        </div>
      }
    />
  );
}
