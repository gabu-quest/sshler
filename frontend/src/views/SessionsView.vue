<script setup lang="ts">
import { errorText } from "@/api/apiError";
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { useI18n } from "@/i18n";

import {
  NButton,
  NCollapse,
  NCollapseItem,
  NEmpty,
  NIcon,
  NInput,
  NModal,
  NPopover,
  NSelect,
  NSpin,
  NTag,
  NTimeline,
  NTimelineItem,
  useMessage,
} from "naive-ui";
import {
  PhArrowCounterClockwise,
  PhArrowLineUpRight,
  PhArrowsClockwise,
  PhArrowsIn,
  PhArrowsOut,
  PhCopy,
  PhFileText,
  PhFolder,
  PhFolderOpen,
  PhGitBranch,
  PhPlay,
  PhRobot,
  PhSlidersHorizontal,
  PhTerminal,
  PhTag,
} from "@phosphor-icons/vue";

import { openAgentSession } from "@/api/http";
import type { AgentSession, AgentTool } from "@/api/types";
import { useBoxAnswer } from "@/composables/useBoxAnswer";
import { isString, isStringArray, usePersistedRef } from "@/composables/usePersistedRef";
import { useAppStore } from "@/stores/app";
import { useBootstrapStore } from "@/stores/bootstrap";
import { useBoxesStore } from "@/stores/boxes";
import {
  DEFAULT_RESUME_TEMPLATES,
  rememberTool,
  resolveTool,
  TOOLS,
  useAgentSessionsStore,
} from "@/stores/agentSessions";
import { filesUrl, normalizeDir, openInBackgroundTab, terminalUrl } from "@/utils/dirLinks";
import { getEmojiForBox, getEmojiForString } from "@/utils/emoji-favicon";
import { getColorForSession } from "@/utils/sessionName";

const { t } = useI18n();
const router = useRouter();
const route = useRoute();
const message = useMessage();
const store = useAgentSessionsStore();
const bootstrapStore = useBootstrapStore();
const appStore = useAppStore();
const boxesStore = useBoxesStore();

// The box this page reads: ?box=, else the rail's box, else the machine itself.
const { answer } = useBoxAnswer(
  () => (Array.isArray(route.query.box) ? route.query.box[0] : route.query.box) || appStore.activeBox || "local",
  () => boxesStore.items,
);
const box = computed(() => {
  const current = answer.value;
  return current.kind === "known" ? current.box.name : current.kind === "unknown" ? current.name : "local";
});
const boxOptions = computed(() => {
  const options = boxesStore.items.map((item) => ({
    label: `${getEmojiForBox(item.name)} ${item.name}`,
    value: item.name,
  }));
  // A box the address names but the list lacks stays selectable, so the page can say what failed.
  if (!options.some((o) => o.value === box.value)) {
    options.unshift({ label: `${getEmojiForBox(box.value)} ${box.value}`, value: box.value });
  }
  return options;
});

function pickBox(name: string) {
  if (name === box.value) return;
  router.push({ query: { ...route.query, box: name } });
}

// The tool this page reads: ?tool=, else the last tool used, else Claude.
const tool = computed<AgentTool>(() => resolveTool(route.query.tool));
const toolOptions = computed(() =>
  TOOLS.map((value) => ({ label: t(`agentSessions.tool.${value}`), value })),
);
function pickTool(value: AgentTool) {
  if (value === tool.value) return;
  router.push({ query: { ...route.query, tool: value } });
}
watch(tool, (value) => rememberTool(value), { immediate: true });

const token = computed(
  () => bootstrapStore.token || bootstrapStore.payload?.token || null,
);

const filter = usePersistedRef<string>("sshler:claude:filter", "", isString);
const resumingId = ref<string | null>(null);

// Global resume-command template (draft edited in the header popover).
const defaultTemplate = computed(() => DEFAULT_RESUME_TEMPLATES[tool.value]);
const globalDraft = ref(store.globalTemplate(tool.value));
watch(tool, (value) => {
  globalDraft.value = store.globalTemplate(value);
});
function saveGlobalTemplate() {
  store.setGlobalTemplate(tool.value, globalDraft.value);
  globalDraft.value = store.globalTemplate(tool.value);
  message.success(t("agentSessions.command.saved"));
}
function resetGlobalTemplate() {
  store.setGlobalTemplate(tool.value, defaultTemplate.value);
  globalDraft.value = store.globalTemplate(tool.value);
}

// Per-session override editor (single modal, reused per row).
const showOverrideEditor = ref(false);
const editingSession = ref<AgentSession | null>(null);
const overrideDraft = ref("");
function openOverrideEditor(session: AgentSession) {
  editingSession.value = session;
  overrideDraft.value = store.overrideFor(session.tool, session.id);
  showOverrideEditor.value = true;
}
function saveOverride() {
  if (editingSession.value) store.setOverride(editingSession.value.tool, editingSession.value.id, overrideDraft.value);
  showOverrideEditor.value = false;
}
function clearOverride() {
  if (editingSession.value) store.setOverride(editingSession.value.tool, editingSession.value.id, null);
  overrideDraft.value = "";
  showOverrideEditor.value = false;
}

const filtered = computed<AgentSession[]>(() => {
  const query = filter.value.trim().toLowerCase();
  if (!query) return store.sessions;
  return store.sessions.filter((session) => {
    const haystack = [
      session.title,
      session.cwd,
      session.project_dir,
      session.git_branch ?? "",
      session.last_prompt ?? "",
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });
});

interface SessionGroup {
  key: string; // full grouping path (repo root, or cwd fallback) — stable + unique
  folder: string | null; // real working folder (normalised), null when keyed by Claude's log folder
  label: string; // display name (repo basename)
  emoji: string; // same per-directory emoji the rest of the app uses (local:<path>)
  color: string; // deterministic accent per repo
  totalBytes: number; // summed transcript size across the repo's sessions
  lastActive: number; // most-recent activity in the repo
  sessions: AgentSession[];
}

/** Last path segment of a directory (the human-readable repo/dir name). */
function baseName(path: string): string {
  const trimmed = path.replace(/[\\/]+$/, "");
  const idx = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  return (idx >= 0 ? trimmed.slice(idx + 1) : trimmed) || path;
}

/** Subdirectory of a session relative to its repo root, or "" if at the root. Both
 *  paths are compared with "/" only: on Windows a cwd may be C:/x and its root C:\x. */
function subdirLabel(session: AgentSession): string {
  const root = session.repo_root?.replace(/\\/g, "/").replace(/\/+$/, "");
  const cwd = session.cwd?.replace(/\\/g, "/");
  if (!root || !cwd || cwd === root) return "";
  return cwd.startsWith(`${root}/`) ? cwd.slice(root.length + 1) : "";
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

type TimelineType = "default" | "success" | "info" | "warning" | "error";
/** Recency → timeline dot color: green <1h, blue <1d, amber <1wk, grey older. */
function recencyType(ts: number): TimelineType {
  const delta = Date.now() / 1000 - ts;
  if (delta < 3600) return "success";
  if (delta < 86400) return "info";
  if (delta < 7 * 86400) return "warning";
  return "default";
}

/**
 * Group by git repo root (matching Claude Code's `/resume`, which collapses
 * subdirectories under their repo). Sessions with no repo fall back to their
 * exact cwd. Store ordering (most-recently-active first) is preserved.
 */
const groups = computed<SessionGroup[]>(() => {
  const order: string[] = [];
  const map = new Map<string, AgentSession[]>();
  const realFolders = new Set<string>();
  for (const session of filtered.value) {
    const folder = session.repo_root || session.cwd;
    const key = folder || session.project_dir;
    if (folder) realFolders.add(key);
    if (!map.has(key)) {
      map.set(key, []);
      order.push(key);
    }
    map.get(key)!.push(session);
  }
  return order.map((key) => {
    const sessions = map.get(key)!;
    return {
      key,
      folder: realFolders.has(key) ? normalizeDir(key) : null,
      label: baseName(key),
      // Match the directory emoji used across the app (favicon, favorites,
      // command palette): keyed by `<box>:<path>`.
      emoji: getEmojiForString(`${box.value}:${key}`),
      color: getColorForSession(key),
      totalBytes: sessions.reduce((sum, s) => sum + s.size_bytes, 0),
      lastActive: sessions.reduce((max, s) => Math.max(max, s.last_active), 0),
      sessions,
    };
  });
});

// The user's manual expand/collapse choices (expand-all / collapse-all, or
// toggling individual repos) persist across visits. A live filter expands
// every matching repo on top of that so search hits are never hidden inside
// a collapsed section; clearing the filter restores the manual set rather
// than collapsing everything — typing a search must never wipe out what the
// user had deliberately expanded.
const manualExpanded = usePersistedRef<string[]>("sshler:claude:expanded", [], isStringArray);
const expandedNames = ref<string[]>([...manualExpanded.value]);

watch(filter, (query) => {
  expandedNames.value = query.trim()
    ? groups.value.map((g) => g.key)
    : [...manualExpanded.value];
});

// Any change to expandedNames while no filter is active is a genuine manual
// choice (toggling a panel, or the expand-all/collapse-all buttons below) —
// persist it. While a filter is active, expandedNames reflects the forced
// auto-expand above, not the user's manual intent, so it's left untouched.
watch(expandedNames, (names) => {
  if (!filter.value.trim()) {
    manualExpanded.value = [...names];
  }
});

function expandAll(): void {
  expandedNames.value = groups.value.map((g) => g.key);
}
function collapseAll(): void {
  expandedNames.value = [];
}

const isEmpty = computed(() => store.sessions.length === 0);
const hasNoMatch = computed(
  () => !isEmpty.value && filtered.value.length === 0,
);

function formatRelative(ts: number): string {
  const delta = Math.max(0, Date.now() / 1000 - ts);
  if (delta < 60) return `${Math.round(delta)}s ago`;
  if (delta < 3600) return `${Math.round(delta / 60)}m ago`;
  if (delta < 86400) return `${Math.round(delta / 3600)}h ago`;
  return `${Math.round(delta / 86400)}d ago`;
}

async function handleRefresh() {
  await store.refresh(token.value, box.value, tool.value);
}

/**
 * Resume a session into its tmux window. Default (`navigate: false`) opens it in
 * the background and stays on this list; `navigate: true` also switches to the
 * terminal. Either way the window is created + the resume command is typed.
 */
async function handleResume(session: AgentSession, navigate = false) {
  resumingId.value = session.id;
  try {
    const result = await openAgentSession(
      session.tool,
      session.id,
      token.value,
      store.templateFor(session.tool, session.id),
      box.value,
    );
    if (result.already_open) {
      message.info(t("agentSessions.already_open", { dir: result.session_name }));
    } else {
      message.success(t("agentSessions.opened", { name: result.session_name }));
    }
    if (navigate) {
      router.push({
        name: "terminal",
        query: {
          box: result.box,
          dir: result.working_directory,
          session: result.session_name,
        },
      });
    }
  } catch (err) {
    message.error(errorText(err));
  } finally {
    resumingId.value = null;
  }
}

async function handleCopy(session: AgentSession) {
  const command = store.templateFor(session.tool, session.id).replace("{id}", session.id);
  try {
    await navigator.clipboard.writeText(command);
    message.success(t("agentSessions.copied"));
  } catch {
    message.error(t("agentSessions.copy_failed", { command }));
  }
}

const onFocus = () => handleRefresh();

// Like Files and Terminal, the page tells the rail which box it is on.
watch(
  box,
  (name) => {
    appStore.activeBox = name;
  },
  { immediate: true },
);
// A new box or tool reloads the list; no other box or tool is contacted.
watch([box, tool], () => handleRefresh());

onMounted(() => {
  if (!boxesStore.items.length && !boxesStore.loading) {
    void boxesStore.load(token.value);
  }
  handleRefresh();
  window.addEventListener("focus", onFocus);
});

onUnmounted(() => {
  window.removeEventListener("focus", onFocus);
});
</script>

<template>
  <div class="claude-view">
    <header class="claude-view__header">
      <div class="claude-view__title">
        <NIcon size="22" :component="PhRobot" />
        <h1>{{ t("agentSessions.title") }}</h1>
      </div>
      <div class="claude-view__meta">
        <NSelect
          :value="tool"
          size="small"
          class="claude-view__tool"
          :options="toolOptions"
          :placeholder="t('agentSessions.tool')"
          data-testid="sessions-tool"
          @update:value="pickTool"
        />
        <NSelect
          :value="box"
          size="small"
          class="claude-view__box"
          :options="boxOptions"
          :placeholder="t('agentSessions.box')"
          data-testid="claude-box"
          @update:value="pickBox"
        />
        <span class="claude-view__count">
          {{ t(
            store.sessions.length === 1
              ? "agentSessions.session_count_one"
              : "agentSessions.session_count",
            { n: store.sessions.length },
          ) }}
        </span>
        <NPopover trigger="click" placement="bottom-end" :width="340">
          <template #trigger>
            <NButton
              size="small"
              quaternary
              :title="t('agentSessions.command.global_label')"
              data-testid="claude-global-cmd"
            >
              <template #icon>
                <NIcon :component="PhSlidersHorizontal" />
              </template>
            </NButton>
          </template>
          <div class="claude-cmd-pop">
            <div class="claude-cmd-pop__label">{{ t("agentSessions.command.global_label") }}</div>
            <NInput
              v-model:value="globalDraft"
              :placeholder="defaultTemplate"
              data-testid="claude-global-cmd-input"
            />
            <div class="claude-cmd-pop__hint">{{ t("agentSessions.command.hint") }}</div>
            <div class="claude-cmd-pop__actions">
              <NButton size="tiny" quaternary @click="resetGlobalTemplate">
                <template #icon>
                  <NIcon :component="PhArrowCounterClockwise" />
                </template>
                {{ t("agentSessions.command.reset") }}
              </NButton>
              <NButton size="tiny" type="primary" @click="saveGlobalTemplate">
                {{ t("agentSessions.command.save") }}
              </NButton>
            </div>
          </div>
        </NPopover>
        <NButton size="small" :loading="store.loading" @click="handleRefresh">
          <template #icon>
            <NIcon :component="PhArrowsClockwise" />
          </template>
          {{ t("common.refresh") }}
        </NButton>
      </div>
    </header>

    <div class="claude-view__toolbar">
      <NInput
        v-model:value="filter"
        clearable
        data-testid="claude-filter"
        :placeholder="t('agentSessions.filter_placeholder')"
        class="claude-view__filter"
      />
      <NButton
        size="small"
        quaternary
        :disabled="isEmpty"
        :title="t('agentSessions.expand_all')"
        data-testid="claude-expand-all"
        @click="expandAll"
      >
        <template #icon>
          <NIcon :component="PhArrowsOut" />
        </template>
      </NButton>
      <NButton
        size="small"
        quaternary
        :disabled="isEmpty"
        :title="t('agentSessions.collapse_all')"
        data-testid="claude-collapse-all"
        @click="collapseAll"
      >
        <template #icon>
          <NIcon :component="PhArrowsIn" />
        </template>
      </NButton>
    </div>

    <div v-if="store.loading && isEmpty" class="claude-view__center">
      <NSpin />
    </div>

    <div v-else-if="store.error" class="claude-view__center claude-view__failure" data-testid="claude-failure">
      <span class="claude-view__failure-text">{{ store.error }}</span>
      <NButton
        v-if="store.errorReason === 'unreachable'"
        size="small"
        data-testid="claude-retry"
        @click="handleRefresh"
      >
        {{ t("agentSessions.retry") }}
      </NButton>
    </div>

    <div v-else-if="isEmpty" class="claude-view__center">
      <NEmpty :description="t(`agentSessions.empty.${tool}`)">
        <template #extra>
          <code class="claude-view__hint">{{ t(`agentSessions.empty_hint.${tool}`) }}</code>
        </template>
      </NEmpty>
    </div>

    <div v-else-if="hasNoMatch" class="claude-view__center">
      <NEmpty :description="t('agentSessions.no_match', { query: filter })" />
    </div>

    <div v-else class="claude-view__groups">
      <NCollapse v-model:expanded-names="expandedNames" arrow-placement="right">
        <NCollapseItem
          v-for="group in groups"
          :key="group.key"
          :name="group.key"
        >
          <template #header>
            <div class="claude-group__header">
              <span
                class="claude-group__emoji"
                :style="{ backgroundColor: `${group.color}22` }"
                aria-hidden="true"
              >{{ group.emoji }}</span>
              <span class="claude-group__name" :title="group.key" data-testid="claude-group">{{ group.label }}</span>
            </div>
          </template>
          <template #header-extra>
            <span v-if="group.folder" class="claude-group__links">
              <a
                :href="terminalUrl(box, group.folder)"
                class="claude-group__btn claude-group__btn--accent"
                :title="t('overview.terminal')"
                :aria-label="t('overview.terminal')"
                @click.stop="openInBackgroundTab($event, terminalUrl(box, group.folder))"
                @keydown.stop
              >
                <NIcon size="14"><PhTerminal weight="duotone" /></NIcon>
              </a>
              <a
                :href="filesUrl(box, group.folder)"
                class="claude-group__btn"
                :title="t('overview.files')"
                :aria-label="t('overview.files')"
                @click.stop="openInBackgroundTab($event, filesUrl(box, group.folder))"
                @keydown.stop
              >
                <NIcon size="14"><PhFolderOpen weight="duotone" /></NIcon>
              </a>
            </span>
            <span class="claude-group__summary">
              {{ group.totalBytes > 0
                ? t(
                  group.sessions.length === 1
                    ? "agentSessions.group.summary_one"
                    : "agentSessions.group.summary",
                  { n: group.sessions.length, size: formatSize(group.totalBytes) },
                )
                : t(
                  group.sessions.length === 1
                    ? "agentSessions.session_count_one"
                    : "agentSessions.session_count",
                  { n: group.sessions.length },
                ) }}
            </span>
          </template>

          <NTimeline :icon-size="16">
            <NTimelineItem
              v-for="session in group.sessions"
              :key="session.id"
              :type="recencyType(session.last_active)"
              :line-type="recencyType(session.last_active) === 'default' ? 'dashed' : 'default'"
            >
              <div class="claude-row" data-testid="claude-session">
                <div class="claude-row__text">
                  <div class="claude-row__title" data-testid="claude-title">
                    {{ session.title }}
                  </div>
                  <div class="claude-row__sub">
                    <span class="claude-row__time">{{
                      t("agentSessions.last_active", { time: formatRelative(session.last_active) })
                    }}</span>
                    <NTag
                      v-if="subdirLabel(session)"
                      size="small"
                      round
                      type="info"
                      :bordered="false"
                      :title="`${t('agentSessions.meta.subdir')}: ${session.cwd}`"
                    >
                      <template #icon>
                        <NIcon :component="PhFolder" />
                      </template>
                      {{ subdirLabel(session) }}
                    </NTag>
                    <NTag
                      v-if="session.git_branch"
                      size="small"
                      round
                      :bordered="false"
                    >
                      <template #icon>
                        <NIcon :component="PhGitBranch" />
                      </template>
                      {{ session.git_branch }}
                    </NTag>
                    <NTag
                      v-if="session.size_bytes > 0"
                      size="small"
                      round
                      :bordered="false"
                      :title="t('agentSessions.meta.size')"
                    >
                      <template #icon>
                        <NIcon :component="PhFileText" />
                      </template>
                      {{ formatSize(session.size_bytes) }}
                    </NTag>
                    <NTag
                      v-if="session.version"
                      size="small"
                      round
                      :bordered="false"
                      :title="t('agentSessions.meta.version')"
                    >
                      <template #icon>
                        <NIcon :component="PhTag" />
                      </template>
                      v{{ session.version }}
                    </NTag>
                    <NTag
                      v-if="store.hasOverride(session.tool, session.id)"
                      size="small"
                      type="warning"
                      round
                      :bordered="false"
                      :title="t('agentSessions.command.custom_badge')"
                    >
                      {{ t("agentSessions.command.custom_badge") }}
                    </NTag>
                  </div>
                  <div
                    v-if="session.last_prompt && session.last_prompt !== session.title"
                    class="claude-row__preview"
                    :title="session.last_prompt"
                  >
                    {{ session.last_prompt }}
                  </div>
                </div>
                <div class="claude-row__actions">
                  <NButton
                    size="small"
                    type="primary"
                    :loading="resumingId === session.id"
                    :title="t('agentSessions.resume_here_hint')"
                    :data-testid="`resume-${session.id}`"
                    @click="handleResume(session, false)"
                  >
                    <template #icon>
                      <NIcon :component="PhPlay" />
                    </template>
                    {{ resumingId === session.id ? t("agentSessions.resuming") : t("agentSessions.resume") }}
                  </NButton>
                  <NButton
                    size="small"
                    secondary
                    type="primary"
                    :disabled="resumingId === session.id"
                    :title="t('agentSessions.resume_open')"
                    :data-testid="`resume-open-${session.id}`"
                    @click="handleResume(session, true)"
                  >
                    <template #icon>
                      <NIcon :component="PhArrowLineUpRight" />
                    </template>
                  </NButton>
                  <NButton
                    size="small"
                    quaternary
                    :title="t('agentSessions.copy_command')"
                    @click="handleCopy(session)"
                  >
                    <template #icon>
                      <NIcon :component="PhCopy" />
                    </template>
                  </NButton>
                  <NButton
                    size="small"
                    quaternary
                    :type="store.hasOverride(session.tool, session.id) ? 'warning' : 'default'"
                    :title="t('agentSessions.command.edit')"
                    :data-testid="`cmd-${session.id}`"
                    @click="openOverrideEditor(session)"
                  >
                    <template #icon>
                      <NIcon :component="PhSlidersHorizontal" />
                    </template>
                  </NButton>
                </div>
              </div>
            </NTimelineItem>
          </NTimeline>
        </NCollapseItem>
      </NCollapse>
    </div>

    <NModal
      v-model:show="showOverrideEditor"
      preset="card"
      :title="t('agentSessions.command.override_title')"
      style="max-width: 460px"
    >
      <div class="claude-cmd-pop">
        <div v-if="editingSession" class="claude-cmd-pop__sub">{{ editingSession.title }}</div>
        <NInput
          v-model:value="overrideDraft"
          :placeholder="editingSession ? store.globalTemplate(editingSession.tool) : ''"
          data-testid="claude-override-input"
        />
        <div class="claude-cmd-pop__hint">{{ t("agentSessions.command.hint") }}</div>
        <div class="claude-cmd-pop__hint">{{ t("agentSessions.command.override_help") }}</div>
        <div class="claude-cmd-pop__actions">
          <NButton size="small" quaternary @click="clearOverride">
            {{ t("agentSessions.command.use_global") }}
          </NButton>
          <NButton size="small" type="primary" data-testid="claude-override-save" @click="saveOverride">
            {{ t("agentSessions.command.save") }}
          </NButton>
        </div>
      </div>
    </NModal>
  </div>
</template>

<style scoped>
.claude-view {
  max-width: 960px;
  margin: 0 auto;
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.claude-view__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.claude-view__title {
  display: flex;
  align-items: center;
  gap: 8px;
}
.claude-view__title h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
}

.claude-view__meta {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 13px;
}
.claude-view__tool {
  width: 120px;
}
.claude-view__box {
  min-width: 160px;
}
.claude-view__failure {
  align-items: center;
  gap: 12px;
}
.claude-view__failure-text {
  color: var(--error);
}
.claude-view__count {
  opacity: 0.7;
}

.claude-view__center {
  padding: 48px 0;
  display: flex;
  justify-content: center;
}

.claude-view__hint {
  display: inline-block;
  background: var(--n-action-color, color-mix(in srgb, currentColor 8%, transparent));
  padding: 4px 8px;
  border-radius: 4px;
  font-family: var(--font-mono);
}

.claude-view__toolbar {
  display: flex;
  align-items: center;
  gap: 6px;
}
.claude-view__filter {
  flex: 1;
}

.claude-view__groups {
  display: flex;
  flex-direction: column;
}

/* Repo accordion header: emoji chip + repo name, with a summary on the right. */
.claude-group__header {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.claude-group__emoji {
  width: 24px;
  height: 24px;
  border-radius: 6px;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  line-height: 1;
}
.claude-group__name {
  font-weight: 600;
  font-size: 14px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.claude-group__links {
  display: inline-flex;
  align-items: center;
  margin-right: 4px;
}
.claude-group__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 32px;
  height: 32px;
  border-radius: 8px;
  color: var(--muted);
  text-decoration: none;
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease-out), color var(--dur-fast) var(--ease-out);
}
.claude-group__btn:hover {
  background: var(--hover-overlay);
  color: var(--text);
}
.claude-group__btn--accent {
  color: var(--accent);
}
.claude-group__summary {
  font-size: 12px;
  opacity: 0.6;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.claude-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 2px 0;
}
.claude-row__text {
  flex: 1;
  min-width: 0;
}
.claude-row__title {
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.claude-row__sub {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
  font-size: 12px;
}
.claude-row__time {
  opacity: 0.65;
  white-space: nowrap;
}
.claude-row__preview {
  margin-top: 4px;
  font-size: 12px;
  opacity: 0.5;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 100%;
}
.claude-row__actions {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 6px;
}

.claude-cmd-pop {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.claude-cmd-pop__label {
  font-weight: 500;
  font-size: 13px;
}
.claude-cmd-pop__sub {
  font-size: 12px;
  opacity: 0.7;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.claude-cmd-pop__hint {
  font-size: 11px;
  opacity: 0.6;
}
.claude-cmd-pop__actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 2px;
}
</style>
