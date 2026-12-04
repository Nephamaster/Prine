export type ThemeMode = "light" | "dark";

export type AccentId = "cobalt" | "sage" | "amber" | "terracotta" | "plum" | "graphite";

export type AccentPreset = {
  id: AccentId;
  name: string;
  tagline: string;
  light: string;
  dark: string;
  orbFrom: string;
  orbTo: string;
};

export const ACCENT_PRESETS: AccentPreset[] = [
  {
    id: "cobalt",
    name: "Cobalt",
    tagline: "理性精准",
    light: "#2563EB",
    dark: "#6092FF",
    orbFrom: "#2563EB",
    orbTo: "#6366F1",
  },
  {
    id: "sage",
    name: "Sage",
    tagline: "宁静松弛",
    light: "#15803D",
    dark: "#34D399",
    orbFrom: "#15803D",
    orbTo: "#0D9488",
  },
  {
    id: "amber",
    name: "Amber",
    tagline: "温暖活力",
    light: "#D97706",
    dark: "#F5B942",
    orbFrom: "#D97706",
    orbTo: "#F59E0B",
  },
  {
    id: "terracotta",
    name: "Terracotta",
    tagline: "人文暖陶",
    light: "#C2410C",
    dark: "#FB8248",
    orbFrom: "#C2410C",
    orbTo: "#E11D48",
  },
  {
    id: "plum",
    name: "Plum",
    tagline: "深邃创意",
    light: "#7E22CE",
    dark: "#B48CFF",
    orbFrom: "#7E22CE",
    orbTo: "#C026D3",
  },
  {
    id: "graphite",
    name: "Graphite",
    tagline: "单色极简",
    light: "#18181B",
    dark: "#E4E4E7",
    orbFrom: "#27272A",
    orbTo: "#52525B",
  },
];

export type UiPreferences = {
  theme: ThemeMode;
  accent: AccentId;
  agentName: string;
};

const STORAGE_KEY = "prine.ui.prefs.v1";

export const DEFAULT_PREFS: UiPreferences = {
  theme: "light",
  accent: "cobalt",
  agentName: "Prine",
};

export function loadUiPreferences(): UiPreferences {
  if (typeof window === "undefined") return DEFAULT_PREFS;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULT_PREFS;
    const parsed = JSON.parse(raw) as Partial<UiPreferences>;
    return {
      theme: parsed.theme === "dark" ? "dark" : "light",
      accent: ACCENT_PRESETS.some((p) => p.id === parsed.accent)
        ? (parsed.accent as AccentId)
        : "cobalt",
      agentName:
        typeof parsed.agentName === "string" && parsed.agentName.trim()
          ? parsed.agentName.trim().slice(0, 24)
          : "Prine",
    };
  } catch {
    return DEFAULT_PREFS;
  }
}

export function saveUiPreferences(prefs: UiPreferences): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
  } catch {
    // ignore storage quota errors
  }
}

export function applyThemeToDocument(theme: ThemeMode, accent: AccentId): void {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  root.setAttribute("data-theme", theme);
  root.setAttribute("data-accent", accent);
}

export function getAccentPreset(id: AccentId): AccentPreset {
  return ACCENT_PRESETS.find((p) => p.id === id) || ACCENT_PRESETS[0];
}
