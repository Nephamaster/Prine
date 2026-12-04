"use client";

import React from "react";

export type OrbState = "idle" | "thinking" | "working" | "waiting" | "error";

type Props = {
  state?: OrbState;
  size?: number;
  className?: string;
};

/**
 * Dynamic geometric living Dot inspired by OpenAI Dots & Meta Muse.
 * Inherits the user's chosen Accent Spill color via CSS variables.
 */
export function AgentOrb({ state = "idle", size = 28, className = "" }: Props) {
  return (
    <span
      className={`agent-orb orb-${state} ${className}`}
      style={{ width: size, height: size }}
      aria-hidden="true"
    >
      <span className="orb-halo" />
      <span className="orb-core" />
      <span className="orb-shine" />
    </span>
  );
}
