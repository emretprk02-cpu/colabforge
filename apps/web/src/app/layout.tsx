import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "ColabForge — GPU AI Coding IDE",
  description:
    "Google Colab GPU üzerinde izole açık kaynak LLM, canlı <think> akışı, Monaco Diff ve 30dk Watchdog korumalı AI IDE.",
  manifest: "/manifest.webmanifest",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="tr" className="dark h-full">
      <body className="h-full overflow-hidden bg-[#0b0d10] text-zinc-100 font-sans antialiased selection:bg-sky-500/30 selection:text-sky-100">
        {children}
      </body>
    </html>
  );
}
