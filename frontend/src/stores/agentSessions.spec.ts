import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/api/http", () => ({
  fetchAgentSessions: vi.fn(),
}));

import { fetchAgentSessions } from "@/api/http";
import type { AgentSession } from "@/api/types";
import {
  rememberTool,
  resolveTool,
  useAgentSessionsStore,
} from "@/stores/agentSessions";

const mockFetch = vi.mocked(fetchAgentSessions);

function makeSession(id: string, over: Partial<AgentSession> = {}): AgentSession {
  return {
    tool: "claude",
    id,
    cwd: "/proj",
    title: `Title ${id}`,
    last_prompt: null,
    last_active: 1_700_000_000,
    git_branch: null,
    version: null,
    size_bytes: 100,
    project_dir: "-proj",
    repo_root: null,
    ...over,
  };
}

describe("agentSessions store", () => {
  beforeEach(() => {
    localStorage.clear();
    setActivePinia(createPinia());
    mockFetch.mockReset();
  });

  it("load populates sessions in order and marks loaded", async () => {
    mockFetch.mockResolvedValue([
      makeSession("a", { title: "Alpha" }),
      makeSession("b", { title: "Beta" }),
    ]);
    const store = useAgentSessionsStore();

    await store.load("tok");

    expect(mockFetch).toHaveBeenCalledWith("tok", "claude", undefined);
    expect(store.sessions).toHaveLength(2);
    expect(store.sessions[0]?.title).toBe("Alpha");
    expect(store.sessions[1]?.title).toBe("Beta");
    expect(store.loaded).toBe(true);
    expect(store.error).toBeNull();
    expect(store.loading).toBe(false);
  });

  it("empties the list when the box changes and drops an answer for the old box", async () => {
    const store = useAgentSessionsStore();
    let resolveOld: (rows: AgentSession[]) => void = () => {};
    mockFetch.mockResolvedValueOnce([makeSession("keep", { title: "Local row" })]);
    await store.load("tok", "local");
    expect(store.sessions).toHaveLength(1);

    mockFetch.mockImplementationOnce(
      () => new Promise<AgentSession[]>((resolve) => (resolveOld = resolve)),
    );
    const oldLoad = store.load("tok", "local");
    mockFetch.mockImplementationOnce(() => new Promise<AgentSession[]>(() => {}));
    void store.load("tok", "other");

    expect(store.sessions).toEqual([]);
    expect(store.loading).toBe(true);

    resolveOld([makeSession("stale", { title: "Stale row" })]);
    await oldLoad;
    expect(store.sessions).toEqual([]);
    expect(store.loading).toBe(true);
  });

  it("clears sessions and records the error on failure", async () => {
    const store = useAgentSessionsStore();

    mockFetch.mockResolvedValueOnce([makeSession("a", { title: "Alpha" })]);
    await store.load(null);
    expect(store.sessions).toHaveLength(1);

    mockFetch.mockRejectedValueOnce(new Error("boom"));
    await store.refresh(null);

    expect(store.error).toBe("boom");
    expect(store.sessions).toEqual([]);
    expect(store.loading).toBe(false);
  });

  it("empties the list when the tool changes and drops an answer for the old tool", async () => {
    const store = useAgentSessionsStore();
    mockFetch.mockResolvedValueOnce([makeSession("keep", { title: "Claude row" })]);
    await store.load("tok", "local", "claude");
    expect(store.sessions).toHaveLength(1);

    let resolveOld: (rows: AgentSession[]) => void = () => {};
    mockFetch.mockImplementationOnce(
      () => new Promise<AgentSession[]>((resolve) => (resolveOld = resolve)),
    );
    const oldLoad = store.load("tok", "local", "claude");
    mockFetch.mockImplementationOnce(() => new Promise<AgentSession[]>(() => {}));
    void store.load("tok", "local", "codex");

    expect(mockFetch).toHaveBeenLastCalledWith("tok", "codex", "local");
    expect(store.sessions).toEqual([]);
    expect(store.loading).toBe(true);

    resolveOld([makeSession("stale", { title: "Stale Claude row" })]);
    await oldLoad;
    expect(store.sessions).toEqual([]);
    expect(store.loading).toBe(true);
  });

  it("resolveTool takes ?tool=, then the last tool used, then claude", () => {
    expect(resolveTool(undefined)).toBe("claude");
    rememberTool("agy");
    expect(resolveTool(undefined)).toBe("agy");
    expect(resolveTool("codex")).toBe("codex");
    expect(resolveTool(["codex", "agy"])).toBe("codex");
    // An unknown tool in the address falls through to the last one used.
    expect(resolveTool("emacs")).toBe("agy");
  });

  it("templateFor resolves override over global over default, per tool", () => {
    const store = useAgentSessionsStore();
    expect(store.templateFor("claude", "a")).toBe("claude --resume {id}");
    expect(store.templateFor("codex", "a")).toBe("codex resume {id}");
    expect(store.templateFor("agy", "a")).toBe("agy --conversation {id}");

    store.setGlobalTemplate("codex", "codex resume {id} --yolo");
    expect(store.templateFor("codex", "a")).toBe("codex resume {id} --yolo");
    expect(store.templateFor("claude", "a")).toBe("claude --resume {id}");

    store.setOverride("codex", "a", "codex resume {id} -m x");
    expect(store.templateFor("codex", "a")).toBe("codex resume {id} -m x");
    expect(store.templateFor("codex", "b")).toBe("codex resume {id} --yolo");
    expect(store.templateFor("claude", "a")).toBe("claude --resume {id}");
  });

  it("setGlobalTemplate persists per tool; blank resets to default", () => {
    const store = useAgentSessionsStore();
    store.setGlobalTemplate("agy", "agy --conversation {id} --x");
    expect(JSON.parse(localStorage.getItem("sshler:sessions:resumeTemplates")!)).toEqual({
      agy: "agy --conversation {id} --x",
    });

    store.setGlobalTemplate("agy", "   ");
    expect(store.globalTemplate("agy")).toBe("agy --conversation {id}");
  });

  it("setOverride sets, persists, and clears", () => {
    const store = useAgentSessionsStore();
    store.setOverride("claude", "a", "x --resume {id}");
    expect(store.hasOverride("claude", "a")).toBe(true);
    expect(store.hasOverride("codex", "a")).toBe(false);
    expect(JSON.parse(localStorage.getItem("sshler:sessions:resumeOverrides")!)).toEqual({
      claude: { a: "x --resume {id}" },
    });

    store.setOverride("claude", "a", "");
    expect(store.hasOverride("claude", "a")).toBe(false);
    expect(JSON.parse(localStorage.getItem("sshler:sessions:resumeOverrides")!)).toEqual({
      claude: {},
    });
  });

  it("moves the old Claude keys under claude once, then deletes them", () => {
    localStorage.setItem("sshler:claude:resumeTemplate", "claude --resume {id} --old");
    localStorage.setItem("sshler:claude:resumeOverrides", JSON.stringify({ a: "mine {id}" }));

    const store = useAgentSessionsStore();

    expect(store.templateFor("claude", "b")).toBe("claude --resume {id} --old");
    expect(store.templateFor("claude", "a")).toBe("mine {id}");
    expect(store.templateFor("codex", "b")).toBe("codex resume {id}");
    expect(localStorage.getItem("sshler:claude:resumeTemplate")).toBeNull();
    expect(localStorage.getItem("sshler:claude:resumeOverrides")).toBeNull();
    expect(JSON.parse(localStorage.getItem("sshler:sessions:resumeTemplates")!)).toEqual({
      claude: "claude --resume {id} --old",
    });
  });
});
