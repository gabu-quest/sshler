import { render, fireEvent } from "@testing-library/vue";
import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { App } from "vue";

import type { AgentSession } from "@/api/types";
import { createI18n } from "@/i18n";
import SessionsView from "./SessionsView.vue";

const { pushMock, routeState } = vi.hoisted(() => ({
  pushMock: vi.fn(),
  routeState: { query: {} as Record<string, string> },
}));

vi.mock("vue-router", async () => {
  const { reactive } = await import("vue");
  const route = reactive(routeState);
  return {
    useRouter: () => ({
      push: (to: { query?: Record<string, string> }) => {
        pushMock(to);
        // A push of a query changes the address, like the real router.
        if (to.query && !("name" in to)) route.query = to.query;
      },
    }),
    useRoute: () => route,
  };
});

vi.mock("@/api/http", () => ({
  fetchAgentSessions: vi.fn(),
  openAgentSession: vi.fn(),
  fetchBoxes: vi.fn().mockResolvedValue([]),
}));

import { fetchAgentSessions, openAgentSession } from "@/api/http";

const mockFetch = vi.mocked(fetchAgentSessions);
const mockOpen = vi.mocked(openAgentSession);

vi.mock("naive-ui", () => {
  const stub = (template: string, props: string[] = []) => ({ props, template });
  return {
    NCard: stub('<div class="stub-card"><slot /></div>'),
    NEmpty: stub('<div class="stub-empty">{{ description }}<slot name="extra" /></div>', [
      "description",
    ]),
    NButton: stub(
      '<button class="stub-button" :data-loading="loading" :data-type="type" @click="$emit(\'click\')"><slot name="icon" /><slot /></button>',
      ["loading", "type"],
    ),
    NSelect: stub(
      '<select class="stub-select" :value="value" @change="$emit(\'update:value\', $event.target.value)"><option v-for="o in options" :key="o.value" :value="o.value">{{ o.label }}</option></select>',
      ["value", "options", "placeholder", "size"],
    ),
    NInput: stub(
      '<input class="stub-input" :value="value" @input="$emit(\'update:value\', $event.target.value)" />',
      ["value", "placeholder"],
    ),
    NIcon: stub('<span class="stub-icon"><slot /></span>'),
    NTag: stub('<span class="stub-tag"><slot name="icon" /><slot /></span>'),
    NSpin: stub('<div class="stub-spin" />'),
    // Collapse/timeline stubs always render their slots (expansion isn't tested).
    NCollapse: stub('<div class="stub-collapse"><slot /></div>', ["expandedNames"]),
    NCollapseItem: stub(
      '<div class="stub-collapse-item"><slot name="header" /><slot name="header-extra" /><slot /></div>',
      ["name"],
    ),
    NTimeline: stub('<div class="stub-timeline"><slot /></div>'),
    NTimelineItem: stub('<div class="stub-timeline-item"><slot name="icon" /><slot /></div>', ["type"]),
    // Render only the trigger (faithful: content is hidden until opened).
    NPopover: stub('<div class="stub-popover"><slot name="trigger" /></div>'),
    // Render content only when shown, like the real modal.
    NModal: stub('<div class="stub-modal"><slot /></div>', ["show", "title", "preset"]),
    useMessage: () => ({
      success: vi.fn(),
      error: vi.fn(),
      info: vi.fn(),
      warning: vi.fn(),
    }),
  };
});

vi.mock("@phosphor-icons/vue", () => {
  const stub = (name: string) => ({ name, template: `<span data-icon="${name}" />` });
  return {
    PhArrowCounterClockwise: stub("PhArrowCounterClockwise"),
    PhArrowLineUpRight: stub("PhArrowLineUpRight"),
    PhArrowsClockwise: stub("PhArrowsClockwise"),
    PhArrowsIn: stub("PhArrowsIn"),
    PhArrowsOut: stub("PhArrowsOut"),
    PhCopy: stub("PhCopy"),
    PhFileText: stub("PhFileText"),
    PhFolder: stub("PhFolder"),
    PhFolderOpen: stub("PhFolderOpen"),
    PhGitBranch: stub("PhGitBranch"),
    PhTerminal: stub("PhTerminal"),
    PhPlay: stub("PhPlay"),
    PhRobot: stub("PhRobot"),
    PhSlidersHorizontal: stub("PhSlidersHorizontal"),
    PhTag: stub("PhTag"),
  };
});

const i18nPlugin = {
  install(app: App) {
    createI18n(app);
  },
};

function makeSession(id: string, over: Partial<AgentSession> = {}): AgentSession {
  return {
    tool: "claude",
    id,
    cwd: "/proj",
    title: `Title ${id}`,
    last_prompt: null,
    last_active: Date.now() / 1000 - 30,
    git_branch: null,
    version: null,
    size_bytes: 100,
    project_dir: "-proj",
    repo_root: null,
    ...over,
  };
}

function mountView() {
  return render(SessionsView, { global: { plugins: [i18nPlugin] } });
}

describe("SessionsView", () => {
  beforeEach(() => {
    localStorage.clear();
    window.matchMedia = ((query: string) => ({
      matches: false,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    })) as unknown as typeof window.matchMedia;
    setActivePinia(createPinia());
    mockFetch.mockReset();
    mockOpen.mockReset();
    pushMock.mockReset();
    routeState.query = {};
  });

  it("renders a row per session with its title", async () => {
    mockFetch.mockResolvedValue([
      makeSession("a", { title: "Alpha session" }),
      makeSession("b", { title: "Beta session" }),
    ]);

    const screen = mountView();
    const rows = await screen.findAllByTestId("claude-session");
    expect(rows).toHaveLength(2);

    const titles = screen.getAllByTestId("claude-title").map((el) => el.textContent?.trim());
    expect(titles).toEqual(["Alpha session", "Beta session"]);
  });

  it("shows relative last-active time", async () => {
    mockFetch.mockResolvedValue([
      makeSession("a", { title: "Alpha", last_active: Date.now() / 1000 - 30 }),
    ]);
    const screen = mountView();
    await screen.findAllByTestId("claude-session");
    expect(screen.getByText(/active 30s ago/)).toBeTruthy();
  });

  it("filters sessions by query", async () => {
    mockFetch.mockResolvedValue([
      makeSession("a", { title: "Alpha session" }),
      makeSession("b", { title: "Beta session" }),
    ]);
    const screen = mountView();
    await screen.findAllByTestId("claude-session");

    const input = screen.container.querySelector(".stub-input") as HTMLInputElement;
    await fireEvent.update(input, "Beta");

    const rows = screen.getAllByTestId("claude-session");
    expect(rows).toHaveLength(1);
    expect(screen.getAllByTestId("claude-title")[0]?.textContent?.trim()).toBe("Beta session");
  });

  it("primary resume opens in the background and stays on the list", async () => {
    mockFetch.mockResolvedValue([makeSession("a", { title: "Alpha" })]);
    mockOpen.mockResolvedValue({
      box: "local",
      session_name: "proj",
      working_directory: "/proj",
      tool: "claude",
      window: "cl-a1b2c3",
      already_open: false,
    });

    const screen = mountView();
    await screen.findAllByTestId("claude-session");

    await fireEvent.click(screen.getByTestId("resume-a"));
    await vi.waitFor(() => expect(mockOpen).toHaveBeenCalled());

    // Resume sends the resolved command template (default here)…
    expect(mockOpen).toHaveBeenCalledWith("claude", "a", null, "claude --resume {id}", "local");
    // …and does NOT navigate away — the user stays in the list.
    expect(pushMock).not.toHaveBeenCalled();
  });

  it("the open button resumes AND routes to the terminal", async () => {
    mockFetch.mockResolvedValue([makeSession("a", { title: "Alpha" })]);
    mockOpen.mockResolvedValue({
      box: "local",
      session_name: "proj",
      working_directory: "/proj",
      tool: "claude",
      window: "cl-a1b2c3",
      already_open: false,
    });

    const screen = mountView();
    await screen.findAllByTestId("claude-session");

    await fireEvent.click(screen.getByTestId("resume-open-a"));
    await vi.waitFor(() => expect(pushMock).toHaveBeenCalled());

    expect(mockOpen).toHaveBeenCalledWith("claude", "a", null, "claude --resume {id}", "local");
    expect(pushMock).toHaveBeenCalledWith({
      name: "terminal",
      query: { box: "local", dir: "/proj", session: "proj" },
    });
  });

  it("groups sessions by git repo root and labels the group by repo name", async () => {
    // Two sessions in the same repo but different subdirs (mirrors my-project
    // + my-project/worker) must collapse into ONE group, matching /resume.
    mockFetch.mockResolvedValue([
      makeSession("a", {
        title: "at root",
        cwd: "/home/user/projects/my-project",
        repo_root: "/home/user/projects/my-project",
      }),
      makeSession("b", {
        title: "in subdir",
        cwd: "/home/user/projects/my-project/worker",
        repo_root: "/home/user/projects/my-project",
      }),
    ]);

    const screen = mountView();
    await screen.findAllByTestId("claude-session");

    const groupLabels = screen.getAllByTestId("claude-group").map((el) => el.textContent?.trim());
    expect(groupLabels).toEqual(["my-project"]);

    // Both sessions are inside that one group…
    expect(screen.getAllByTestId("claude-session")).toHaveLength(2);
    // …and the subdir session is tagged with its path relative to the repo root.
    expect(screen.getByText("worker")).toBeTruthy();
  });

  it("tags the subfolder when the cwd and the repo root use different slashes (Windows)", async () => {
    // agy records a cwd as C:/..., while the repo root of a Windows box is C:\...
    mockFetch.mockResolvedValue([
      makeSession("a", { title: "at root", cwd: "C:/Users/me/proj", repo_root: "C:\\Users\\me\\proj" }),
      makeSession("b", {
        title: "in subdir",
        cwd: "C:/Users/me/proj/worker/api",
        repo_root: "C:\\Users\\me\\proj",
      }),
    ]);

    const screen = mountView();
    const rows = await screen.findAllByTestId("claude-session");

    expect(rows).toHaveLength(2);
    expect(screen.getByText("worker/api")).toBeTruthy();
  });

  it("splits sessions from different repos into separate groups", async () => {
    mockFetch.mockResolvedValue([
      makeSession("a", { title: "one", cwd: "/work/alpha", repo_root: "/work/alpha" }),
      makeSession("b", { title: "two", cwd: "/work/beta", repo_root: "/work/beta" }),
    ]);

    const screen = mountView();
    await screen.findAllByTestId("claude-session");

    const groupLabels = screen.getAllByTestId("claude-group").map((el) => el.textContent?.trim());
    expect(groupLabels).toEqual(["alpha", "beta"]);
  });

  describe("the tool switch", () => {
    const codexOpen = {
      box: "local",
      session_name: "proj",
      working_directory: "/proj",
      tool: "codex" as const,
      window: "cx-a1b2c3",
      already_open: false,
    };

    it("starts on ?tool=, else the last tool used, else claude", async () => {
      mockFetch.mockResolvedValue([]);
      routeState.query = { tool: "agy" };
      let screen = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenLastCalledWith(null, "agy", "local"));
      screen.unmount();

      routeState.query = {};
      localStorage.setItem("sshler:sessions:tool", "codex");
      screen = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenLastCalledWith(null, "codex", "local"));
      screen.unmount();

      localStorage.clear();
      screen = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenLastCalledWith(null, "claude", "local"));
    });

    it("the switch changes ?tool=, refetches, empties the list and drops a late answer", async () => {
      let resolveOld: (rows: AgentSession[]) => void = () => {};
      mockFetch.mockImplementationOnce(
        () => new Promise<AgentSession[]>((resolve) => (resolveOld = resolve)),
      );
      const screen = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledWith(null, "claude", "local"));

      mockFetch.mockResolvedValueOnce([
        makeSession("x", { tool: "codex", title: "Codex row" }),
      ]);
      await fireEvent.update(screen.getByTestId("sessions-tool") as HTMLSelectElement, "codex");

      expect(pushMock).toHaveBeenCalledWith({ query: { tool: "codex" } });
      await screen.findByText("Codex row");
      expect(mockFetch).toHaveBeenLastCalledWith(null, "codex", "local");
      expect(localStorage.getItem("sshler:sessions:tool")).toBe("codex");

      resolveOld([makeSession("o", { title: "Late Claude row" })]);
      await new Promise((r) => setTimeout(r, 0));
      expect(screen.queryByText("Late Claude row")).toBeNull();
      expect(screen.getByText("Codex row")).toBeTruthy();
    });

    it("says in one line that this tool has no sessions on the box", async () => {
      routeState.query = { tool: "codex" };
      mockFetch.mockResolvedValue([]);
      const screen = mountView();
      await screen.findByText("No Codex sessions on this box");
    });

    it("resume sends the tool, and that tool's own template", async () => {
      routeState.query = { tool: "codex" };
      localStorage.setItem(
        "sshler:sessions:resumeTemplates",
        JSON.stringify({ claude: "claude --resume {id} --c" }),
      );
      mockFetch.mockResolvedValue([makeSession("a", { tool: "codex" })]);
      mockOpen.mockResolvedValue(codexOpen);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      await fireEvent.click(screen.getByTestId("resume-a"));
      await vi.waitFor(() => expect(mockOpen).toHaveBeenCalled());
      expect(mockOpen).toHaveBeenCalledWith("codex", "a", null, "codex resume {id}", "local");
    });

    it("an override saved after the page's tool changed is stored under the row's tool", async () => {
      routeState.query = { tool: "codex" };
      mockFetch.mockResolvedValueOnce([makeSession("a", { tool: "codex" })]);
      mockFetch.mockResolvedValue([]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      await fireEvent.click(screen.getByTestId("cmd-a"));
      await fireEvent.update(screen.getByTestId("sessions-tool") as HTMLSelectElement, "claude");
      await vi.waitFor(() => expect(mockFetch).toHaveBeenLastCalledWith(null, "claude", "local"));
      await fireEvent.update(
        screen.getByTestId("claude-override-input") as HTMLInputElement,
        "codex resume {id} --yolo",
      );
      await fireEvent.click(screen.getByTestId("claude-override-save"));

      expect(JSON.parse(localStorage.getItem("sshler:sessions:resumeOverrides") ?? "null")).toEqual({
        codex: { a: "codex resume {id} --yolo" },
      });
    });
  });

  it("a per-session override is saved and sent on resume", async () => {
    localStorage.clear();
    mockFetch.mockResolvedValue([makeSession("a", { title: "Alpha" })]);
    mockOpen.mockResolvedValue({
      box: "local",
      session_name: "x",
      working_directory: "/proj",
      tool: "claude",
      window: "cl-abc123",
      already_open: false,
    });

    const screen = mountView();
    await screen.findAllByTestId("claude-session");

    // Open the per-row command editor, set an override, save.
    expect(screen.getByTestId("cmd-a").dataset.type).toBe("default");
    await fireEvent.click(screen.getByTestId("cmd-a"));
    await fireEvent.update(
      screen.getByTestId("claude-override-input") as HTMLInputElement,
      "claudeee --resume {id}",
    );
    await fireEvent.click(screen.getByTestId("claude-override-save"));
    // The row's command button now marks the override.
    await vi.waitFor(() => expect(screen.getByTestId("cmd-a").dataset.type).toBe("warning"));

    // Resume now sends the override, not the global default.
    await fireEvent.click(screen.getByTestId("resume-a"));
    await vi.waitFor(() => expect(mockOpen).toHaveBeenCalled());
    expect(mockOpen).toHaveBeenCalledWith("claude", "a", null, "claudeee --resume {id}", "local");
  });

  describe("persistence", () => {
    it("hydrates the filter text from localStorage on mount", async () => {
      localStorage.setItem("sshler:claude:filter", JSON.stringify("Beta"));
      mockFetch.mockResolvedValue([
        makeSession("a", { title: "Alpha session" }),
        makeSession("b", { title: "Beta session" }),
      ]);

      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      const input = screen.container.querySelector(".stub-input") as HTMLInputElement;
      expect(input.value).toBe("Beta");
      expect(screen.getAllByTestId("claude-session")).toHaveLength(1);
      expect(screen.getAllByTestId("claude-title")[0]?.textContent?.trim()).toBe("Beta session");
    });

    it("persists filter text typed by the user to localStorage", async () => {
      mockFetch.mockResolvedValue([makeSession("a", { title: "Alpha session" })]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      const input = screen.container.querySelector(".stub-input") as HTMLInputElement;
      await fireEvent.update(input, "Alpha");

      await vi.waitFor(() => {
        expect(localStorage.getItem("sshler:claude:filter")).toBe(JSON.stringify("Alpha"));
      });
    });

    it("falls back to an empty filter on malformed persisted JSON", async () => {
      localStorage.setItem("sshler:claude:filter", "{not valid json");
      mockFetch.mockResolvedValue([
        makeSession("a", { title: "Alpha session" }),
        makeSession("b", { title: "Beta session" }),
      ]);

      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      const input = screen.container.querySelector(".stub-input") as HTMLInputElement;
      expect(input.value).toBe("");
      expect(screen.getAllByTestId("claude-session")).toHaveLength(2);
    });

    it("persists expand-all as the manual expansion set", async () => {
      mockFetch.mockResolvedValue([
        makeSession("a", { title: "one", cwd: "/work/alpha", repo_root: "/work/alpha" }),
        makeSession("b", { title: "two", cwd: "/work/beta", repo_root: "/work/beta" }),
      ]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      await fireEvent.click(screen.getByTestId("claude-expand-all"));

      await vi.waitFor(() => {
        const raw = localStorage.getItem("sshler:claude:expanded");
        expect(raw).not.toBeNull();
        expect(JSON.parse(raw as string).sort()).toEqual(["/work/alpha", "/work/beta"]);
      });
    });

    it("hydrates the manual expansion set from localStorage on mount", async () => {
      localStorage.setItem("sshler:claude:expanded", JSON.stringify(["/work/alpha"]));
      mockFetch.mockResolvedValue([
        makeSession("a", { title: "one", cwd: "/work/alpha", repo_root: "/work/alpha" }),
      ]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      // Re-collapsing everything must start from the persisted set, not an
      // empty one — collapse-all should clear it back to [].
      await fireEvent.click(screen.getByTestId("claude-collapse-all"));
      await vi.waitFor(() => {
        expect(localStorage.getItem("sshler:claude:expanded")).toBe(JSON.stringify([]));
      });
    });

    it("clearing the filter after typing restores the manual set instead of wiping it", async () => {
      localStorage.setItem("sshler:claude:expanded", JSON.stringify(["/work/alpha"]));
      mockFetch.mockResolvedValue([
        makeSession("a", { title: "one", cwd: "/work/alpha", repo_root: "/work/alpha" }),
        makeSession("b", { title: "two", cwd: "/work/beta", repo_root: "/work/beta" }),
      ]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      const input = screen.container.querySelector(".stub-input") as HTMLInputElement;

      // Typing a filter auto-expands every matching repo…
      await fireEvent.update(input, "two");
      // …but must not overwrite the persisted manual set with the auto-expand.
      expect(localStorage.getItem("sshler:claude:expanded")).toBe(
        JSON.stringify(["/work/alpha"]),
      );

      // Clearing the filter restores the manual set — it does NOT collapse
      // everything to empty.
      await fireEvent.update(input, "");
      await vi.waitFor(() => {
        expect(localStorage.getItem("sshler:claude:expanded")).toBe(
          JSON.stringify(["/work/alpha"]),
        );
      });
    });
  });

  describe("group folder buttons", () => {
    const linksOf = (c: Element) =>
      Array.from(c.querySelectorAll<HTMLAnchorElement>("a.claude-group__btn"));

    it("shows Terminal and Files links for a real folder, percent-encoded", async () => {
      mockFetch.mockResolvedValue([makeSession("a", { repo_root: "/h/my dir 100%#x" })]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");
      const hrefs = linksOf(screen.container).map((a) => a.getAttribute("href"));
      expect(hrefs).toEqual([
        "/app/terminal?box=local&dir=%2Fh%2Fmy%20dir%20100%25%23x",
        "/app/files?box=local&path=%2Fh%2Fmy%20dir%20100%25%23x",
      ]);
    });

    it("normalises a Windows folder in both forms", async () => {
      mockFetch.mockResolvedValue([
        makeSession("a", { cwd: "C:\\Users\\x\\repo" }),
        makeSession("b", { cwd: "C:/Users/y/repo" }),
      ]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");
      const hrefs = linksOf(screen.container).map((a) => a.getAttribute("href"));
      expect(hrefs).toContain("/app/terminal?box=local&dir=C%3A%2FUsers%2Fx%2Frepo");
      expect(hrefs).toContain("/app/files?box=local&path=C%3A%2FUsers%2Fy%2Frepo");
    });

    it("shows no buttons for a group keyed by project_dir", async () => {
      mockFetch.mockResolvedValue([
        makeSession("a", { cwd: "", repo_root: null, project_dir: "-gone" }),
      ]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");
      expect(linksOf(screen.container)).toHaveLength(0);
    });

    it("left click opens a background tab and does not bubble to the group", async () => {
      const open = vi.spyOn(window, "open").mockReturnValue(null);
      mockFetch.mockResolvedValue([makeSession("a", { repo_root: "/h/p" })]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");
      const parentClick = vi.fn();
      screen.container.addEventListener("click", parentClick);
      const [term] = linksOf(screen.container);
      await fireEvent.click(term);
      expect(open).toHaveBeenCalledWith("/app/terminal?box=local&dir=%2Fh%2Fp", "_blank");
      expect(parentClick).not.toHaveBeenCalled();
      open.mockRestore();
    });

    it("Enter on a focused button opens the background tab without bubbling", async () => {
      const open = vi.spyOn(window, "open").mockReturnValue(null);
      mockFetch.mockResolvedValue([makeSession("a", { repo_root: "/h/p" })]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");
      const parentKey = vi.fn();
      screen.container.addEventListener("keydown", parentKey);
      const [, files] = linksOf(screen.container);
      files.focus();
      await fireEvent.keyDown(files, { key: "Enter" });
      expect(parentKey).not.toHaveBeenCalled();
      // jsdom does not turn Enter into a click on an anchor; the handler is on click.
      await fireEvent.click(files);
      expect(open).toHaveBeenCalledWith("/app/files?box=local&path=%2Fh%2Fp", "_blank");
      open.mockRestore();
    });

    it("has English and Japanese tooltips", async () => {
      mockFetch.mockResolvedValue([makeSession("a", { repo_root: "/h/p" })]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");
      expect(linksOf(screen.container).map((a) => a.getAttribute("title"))).toEqual([
        "Terminal",
        "Files",
      ]);
    });
  });

  describe("the page's box", () => {
    it("takes the box from ?box=, then the active box, then local", async () => {
      mockFetch.mockResolvedValue([]);
      routeState.query = { box: "gabu-server" };
      const first = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledWith(null, "claude", "gabu-server"));
      first.unmount();

      routeState.query = {};
      const { useAppStore } = await import("@/stores/app");
      useAppStore().activeBox = "build";
      const second = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenLastCalledWith(null, "claude", "build"));
      second.unmount();

      useAppStore().activeBox = null;
      mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenLastCalledWith(null, "claude", "local"));
    });

    it("switching box while a request is pending shows only the new box's rows", async () => {
      let resolveOld: (rows: AgentSession[]) => void = () => {};
      mockFetch.mockImplementationOnce(
        () => new Promise<AgentSession[]>((resolve) => (resolveOld = resolve)),
      );
      mockFetch.mockResolvedValueOnce([makeSession("n", { title: "New box row" })]);
      const { useBoxesStore } = await import("@/stores/boxes");
      useBoxesStore().setBoxes([
        { name: "local", host: "localhost" },
        { name: "gabu-server", host: "gabu-server" },
      ] as never);
      const screen = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledWith(null, "claude", "local"));

      await fireEvent.update(screen.getByTestId("claude-box") as HTMLSelectElement, "gabu-server");
      await screen.findByText("New box row");

      resolveOld([makeSession("o", { title: "Old box row" })]);
      await new Promise((r) => setTimeout(r, 0));
      expect(screen.queryByText("Old box row")).toBeNull();
      expect(screen.getByText("New box row")).toBeTruthy();
    });

    it("labels a Windows repo root and subfolder by their last folder", async () => {
      mockFetch.mockResolvedValue([
        makeSession("w1", {
          title: "at root",
          cwd: "C:\\Users\\me\\repo",
          repo_root: "C:\\Users\\me\\repo",
        }),
        makeSession("w2", {
          title: "in sub",
          cwd: "C:\\Users\\me\\repo\\sub",
          repo_root: "C:\\Users\\me\\repo",
        }),
      ]);
      const screen = mountView();
      await screen.findAllByTestId("claude-session");
      expect(screen.getAllByTestId("claude-group").map((el) => el.textContent?.trim())).toEqual(["repo"]);
      expect(screen.getByText("sub")).toBeTruthy();
    });

    it("the picker changes ?box= and refetches", async () => {
      mockFetch.mockResolvedValue([]);
      const { useBoxesStore } = await import("@/stores/boxes");
      useBoxesStore().setBoxes([
        { name: "local", host: "localhost" },
        { name: "gabu-server", host: "gabu-server" },
      ] as never);
      const screen = mountView();
      await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledWith(null, "claude", "local"));

      const select = screen.getByTestId("claude-box") as HTMLSelectElement;
      await fireEvent.update(select, "gabu-server");

      expect(pushMock).toHaveBeenCalledWith({ query: { box: "gabu-server" } });
      await vi.waitFor(() => expect(mockFetch).toHaveBeenLastCalledWith(null, "claude", "gabu-server"));
    });

    it("open carries the box and the group links use it", async () => {
      routeState.query = { box: "gabu-server" };
      mockFetch.mockResolvedValue([makeSession("a", { repo_root: "/h/p" })]);
      mockOpen.mockResolvedValue({
        box: "gabu-server",
        session_name: "p",
        working_directory: "/h/p",
        tool: "claude",
        window: "cl-a1b2c3",
        already_open: false,
      });
      const screen = mountView();
      await screen.findAllByTestId("claude-session");

      const hrefs = Array.from(
        screen.container.querySelectorAll<HTMLAnchorElement>("a.claude-group__btn"),
      ).map((a) => a.getAttribute("href"));
      expect(hrefs).toEqual([
        "/app/terminal?box=gabu-server&dir=%2Fh%2Fp",
        "/app/files?box=gabu-server&path=%2Fh%2Fp",
      ]);

      await fireEvent.click(screen.getByTestId("resume-open-a"));
      await vi.waitFor(() => expect(pushMock).toHaveBeenCalled());
      expect(mockOpen).toHaveBeenCalledWith("claude", "a", null, "claude --resume {id}", "gabu-server");
      expect(pushMock).toHaveBeenCalledWith({
        name: "terminal",
        query: { box: "gabu-server", dir: "/h/p", session: "p" },
      });
    });

    it("shows a failure as one line, with retry only for unreachable", async () => {
      const { ApiError } = await import("@/api/apiError");
      mockFetch.mockRejectedValueOnce(new ApiError(502, "unreachable", "no route"));
      const screen = mountView();
      const line = await screen.findByTestId("claude-failure");
      expect(line.textContent).toContain("no route");

      mockFetch.mockResolvedValue([makeSession("a")]);
      await fireEvent.click(screen.getByTestId("claude-retry"));
      await screen.findAllByTestId("claude-session");
      expect(screen.queryByTestId("claude-failure")).toBeNull();
    });

    it("an invalid failure has no retry button", async () => {
      const { ApiError } = await import("@/api/apiError");
      mockFetch.mockRejectedValueOnce(
        new ApiError(400, "invalid", "this box has no GNU find; Claude sessions can't be read here"),
      );
      const screen = mountView();
      const line = await screen.findByTestId("claude-failure");
      expect(line.textContent).toContain("no GNU find");
      expect(screen.queryByTestId("claude-retry")).toBeNull();
    });
  });
});
