import "./globals.css";
import type { Metadata } from "next";
import React from "react";

export const metadata: Metadata = {
  title: "Prine — Persistent Personal Agent",
  description:
    "Warm, minimalist durable agent workspace with three-layer progressive disclosure, multi-protocol model control, and live trajectory auditing.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN" data-theme="light" data-accent="cobalt">
      <body>{children}</body>
    </html>
  );
}
