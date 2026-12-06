"use client";

import { DiffEditor, type Monaco } from "@monaco-editor/react";
import { inferLanguageFromPath } from "@/lib/utils";

interface MonacoDiffPaneProps {
  original: string;
  modified: string;
  targetPath: string;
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

  return (
    <DiffEditor
      height="100%"
      language={language}
      original={original}
      modified={modified}
      theme="colab-agent-dark"
      beforeMount={defineHighContrastTheme}
      options={{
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
        diffWordWrap: "on",
        originalEditable: false,
      }}
      loading={
        <div className="flex h-full items-center justify-center bg-[#0b0d10] text-xs text-zinc-400">
          Monaco Diff Editor yükleniyor...
        </div>
      }
    />
  );
}
