import { ApiError, errorText, type ApiErrorReason } from "@/api/apiError";
import { ref } from "vue";

import { defineStore } from "pinia";

import { fetchAgentSessions } from "@/api/http";
import type { AgentSession, AgentTool } from "@/api/types";

export const TOOLS: readonly AgentTool[] = ["claude", "codex", "agy"];

/** Default resume command per tool. `{id}` is replaced server-side with the session UUID. */
export const DEFAULT_RESUME_TEMPLATES: Record<AgentTool, string> = {
  claude: "claude --resume {id}",
  codex: "codex resume {id}",
  agy: "agy --conversation {id}",
};
export const DEFAULT_RESUME_TEMPLATE = DEFAULT_RESUME_TEMPLATES.claude;

const TEMPLATES_KEY = "sshler:sessions:resumeTemplates";
const OVERRIDES_KEY = "sshler:sessions:resumeOverrides";
const LAST_TOOL_KEY = "sshler:sessions:tool";
// Before the page served every tool, only Claude's templates were kept, under these keys.
const OLD_TEMPLATE_KEY = "sshler:claude:resumeTemplate";
const OLD_OVERRIDES_KEY = "sshler:claude:resumeOverrides";

export function isTool(value: unknown): value is AgentTool {
  return typeof value === "string" && (TOOLS as readonly string[]).includes(value);
}

export function lastTool(): AgentTool | null {
  try {
    const stored = localStorage.getItem(LAST_TOOL_KEY);
    return isTool(stored) ? stored : null;
  } catch {
    return null;
  }
}

export function rememberTool(tool: AgentTool): void {
  try {
    localStorage.setItem(LAST_TOOL_KEY, tool);
  } catch {
    /* ignore persistence failures */
  }
}

/** The tool a page shows: ?tool=, else the last tool used, else Claude. */
export function resolveTool(queryValue: unknown): AgentTool {
  const raw = Array.isArray(queryValue) ? queryValue[0] : queryValue;
  if (isTool(raw)) return raw;
  return lastTool() ?? "claude";
}

function readObject(key: string): Record<string, unknown> {
  try {
    const raw = localStorage.getItem(key);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function write(key: string, value: unknown): void {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* ignore persistence failures */
  }
}

type Templates = Partial<Record<AgentTool, string>>;
type Overrides = Partial<Record<AgentTool, Record<string, string>>>;

/** Move the old Claude-only keys under `claude`, once, then delete them. */
function migrateOldKeys(): void {
  try {
    const oldTemplate = localStorage.getItem(OLD_TEMPLATE_KEY);
    const oldOverrides = localStorage.getItem(OLD_OVERRIDES_KEY);
    if (oldTemplate === null && oldOverrides === null) return;
    if (oldTemplate) {
      const templates = readObject(TEMPLATES_KEY) as Templates;
      if (!templates.claude) write(TEMPLATES_KEY, { ...templates, claude: oldTemplate });
    }
    if (oldOverrides) {
      let parsed: unknown = null;
      try {
        parsed = JSON.parse(oldOverrides);
      } catch {
        parsed = null;
      }
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const overrides = readObject(OVERRIDES_KEY) as Overrides;
        if (!overrides.claude) {
          write(OVERRIDES_KEY, { ...overrides, claude: parsed as Record<string, string> });
        }
      }
    }
    localStorage.removeItem(OLD_TEMPLATE_KEY);
    localStorage.removeItem(OLD_OVERRIDES_KEY);
  } catch {
    /* ignore persistence failures */
  }
}

function loadTemplates(): Templates {
  migrateOldKeys();
  const raw = readObject(TEMPLATES_KEY);
  const out: Templates = {};
  for (const tool of TOOLS) {
    const value = raw[tool];
    if (typeof value === "string" && value) out[tool] = value;
  }
  return out;
}

function loadOverrides(): Overrides {
  const raw = readObject(OVERRIDES_KEY);
  const out: Overrides = {};
  for (const tool of TOOLS) {
    const value = raw[tool];
    if (value && typeof value === "object" && !Array.isArray(value)) {
      out[tool] = value as Record<string, string>;
    }
  }
  return out;
}

/**
 * Agent session dashboard store (Claude, Codex, agy).
 *
 * Pull-based: the data source is one box's session files for one tool,
 * so there's no WebSocket — the view loads on mount and refreshes on demand
 * (button + window focus). Deliberately simpler than the progress/ping stores.
 */
export const useAgentSessionsStore = defineStore("agentSessions", () => {
  const sessions = ref<AgentSession[]>([]);
  const loading = ref(false);
  const error = ref<string | null>(null);
  const errorReason = ref<ApiErrorReason>(null);
  const loaded = ref(false);

  // Resume-command config (persisted to localStorage), kept per tool: a global
  // template and per-session overrides. The resolved template is sent to the open
  // endpoint, which substitutes the validated session id for `{id}`.
  const resumeTemplates = ref<Templates>(loadTemplates());
  const resumeOverrides = ref<Overrides>(loadOverrides());

  function globalTemplate(tool: AgentTool): string {
    return resumeTemplates.value[tool] || DEFAULT_RESUME_TEMPLATES[tool];
  }

  /** Effective template for a session: per-session override, then the tool's global, then its default. */
  function templateFor(tool: AgentTool, id: string): string {
    return resumeOverrides.value[tool]?.[id] || globalTemplate(tool);
  }

  function setGlobalTemplate(tool: AgentTool, value: string): void {
    const trimmed = value.trim();
    const next = { ...resumeTemplates.value };
    if (trimmed && trimmed !== DEFAULT_RESUME_TEMPLATES[tool]) next[tool] = trimmed;
    else delete next[tool];
    resumeTemplates.value = next;
    write(TEMPLATES_KEY, next);
  }

  /** Set (trimmed) or clear (empty/null) a per-session override. */
  function setOverride(tool: AgentTool, id: string, value: string | null): void {
    const forTool = { ...(resumeOverrides.value[tool] ?? {}) };
    const trimmed = value?.trim();
    if (trimmed) forTool[id] = trimmed;
    else delete forTool[id];
    const next = { ...resumeOverrides.value, [tool]: forTool };
    resumeOverrides.value = next;
    write(OVERRIDES_KEY, next);
  }

  function overrideFor(tool: AgentTool, id: string): string {
    return resumeOverrides.value[tool]?.[id] ?? "";
  }

  function hasOverride(tool: AgentTool, id: string): boolean {
    return id in (resumeOverrides.value[tool] ?? {});
  }

  // The box and tool the rows on screen belong to, and the newest request; an answer
  // from an older request (another box or tool, or an earlier reload) is dropped.
  // One key covers both, so no switch can leave another's rows on screen.
  let shownKey: string | null = null;
  let latest = 0;

  async function load(
    token: string | null,
    box?: string | null,
    tool: AgentTool = "claude",
  ): Promise<void> {
    const key = `${tool}\u0000${box ?? ""}`;
    const mine = ++latest;
    if (key !== shownKey) {
      // A new box or tool: its rows must never sit under the old one's name.
      sessions.value = [];
      loaded.value = false;
      shownKey = key;
    }
    loading.value = true;
    error.value = null;
    errorReason.value = null;
    try {
      const rows = await fetchAgentSessions(token, tool, box);
      if (mine !== latest) return;
      sessions.value = rows;
      loaded.value = true;
    } catch (err) {
      if (mine !== latest) return;
      error.value = errorText(err);
      errorReason.value = err instanceof ApiError ? err.reason : null;
      sessions.value = [];
    } finally {
      if (mine === latest) loading.value = false;
    }
  }

  /** Alias for an explicit user-triggered reload (same behavior as load). */
  async function refresh(
    token: string | null,
    box?: string | null,
    tool: AgentTool = "claude",
  ): Promise<void> {
    await load(token, box, tool);
  }

  return {
    sessions,
    loading,
    error,
    errorReason,
    loaded,
    load,
    refresh,
    resumeTemplates,
    resumeOverrides,
    globalTemplate,
    templateFor,
    setGlobalTemplate,
    setOverride,
    overrideFor,
    hasOverride,
  };
});
