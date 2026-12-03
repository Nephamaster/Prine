import "./globals.css";
import type { Metadata } from "next";
import React from "react";

export const metadata: Metadata = {
  title: "Falco Studio — Agent Runtime & Trajectory DevTools",
  description:
    "Minimalist durable agent workspace with multi-protocol model control, real-time SSE streaming, HITL governance, and Trajectory DevTools.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN" data-theme="dark">
      <body>{children}</body>
    </html>
  );
}
