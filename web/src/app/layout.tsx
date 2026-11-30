import type { Metadata } from "next";
import { JetBrains_Mono, Space_Grotesk } from "next/font/google";
import type { ReactNode } from "react";
import "./globals.css";

const spaceGrotesk = Space_Grotesk({
  subsets: ["latin"],
  weight: ["300", "400", "500", "600", "700"],
  variable: "--font-sans",
});

const jetbrainsMono = JetBrains_Mono({
  subsets: ["latin"],
  weight: ["400", "500", "600", "700"],
  variable: "--font-mono",
});

export const metadata: Metadata = {
  title: "BTCPERP.OS — Quant Operations Dashboard",
  description:
    "Deterministic BTCUSDT Perpetual Futures backtest telemetry, $0 multi-exchange positioning, Hard Gates, and indicator ablation.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html
      lang="en"
      className={`${spaceGrotesk.variable} ${jetbrainsMono.variable}`}
    >
      <body className="bg-tech-grid min-h-screen text-[#0b0c0f]">
        <header className="sticky top-0 z-30 border-b border-[#dde1e7] bg-white/85 backdrop-blur-md">
          <div className="mx-auto flex max-w-7xl items-center justify-between px-4 py-3 sm:px-6 lg:px-8">
            <div className="flex items-center gap-3">
              <svg width="24" height="24" viewBox="0 0 28 28" fill="none" aria-hidden="true">
                <rect x="2" y="2" width="24" height="24" stroke="#0b0c0f" strokeWidth="1.5" />
                <circle cx="14" cy="14" r="6.5" stroke="#0b0c0f" strokeWidth="1.4" />
                <circle cx="14" cy="14" r="2" fill="#06b6d4" />
              </svg>
              <span className="font-mono-tech text-xs font-semibold tracking-[0.18em] text-[#0b0c0f] uppercase">
                BTCPERP.OS
              </span>
              <span className="font-mono-tech hidden border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] tracking-[0.14em] text-[#5c6370] uppercase sm:inline-block">
                BTCUSDT PERP · ISOLATED
              </span>
            </div>
            <div className="font-mono-tech flex items-center gap-4 text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
              <span className="hidden sm:inline">// BINANCE + BYBIT + OKX + COINBASE</span>
              <span className="inline-flex items-center gap-1.5 border border-cyan-300 bg-cyan-50 px-2 py-0.5 text-cyan-800">
                <span className="h-1.5 w-1.5 rounded-full bg-cyan-500" />
                PAPER / PHASE 0
              </span>
            </div>
          </div>
        </header>
        <main className="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8">{children}</main>
      </body>
    </html>
  );
}
