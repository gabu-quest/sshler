import type { FailureReason } from "./apiError";

export interface WindowsShell {
  id: string;
  label: string;
  available: boolean;
}

export interface BootstrapPayload {
  version: string;
  token_header: string;
  token: string | null;
  /** A password is set: the page is used signed in. */
  auth_required: boolean;
  /** This page's requests carry a live session (always true with no password set). */
  authenticated: boolean;
  allow_origins: string[];
  spa_base: string;
  spa_enabled: boolean;
  wsl_distro?: string | null;
  pdf_available?: boolean;
  platform?: string;
  windows_shells?: WindowsShell[];
  default_shell?: string | null;
  artifact_server_enabled?: boolean;
  artifact_server_port?: number | null;
}

export interface ApiBox {
  name: string;
  host: string;
  user: string;
  port: number;
  transport: string;
  pinned: boolean;
  default_dir?: string | null;
  favorites: string[];
  terminal_theme?: string | null;
  /** Why the box's ssh config values could not be resolved, when they could not. */
  error?: string | null;
}

export interface DirectoryEntry {
  name: string;
  path: string;
  is_directory: boolean;
  size?: number | null;
  modified?: number | null;
  mode?: number | null;
  gitignored?: boolean;
}

export interface DirectoryListing {
  box: string;
  directory: string;
  entries: DirectoryEntry[];
}

export interface FilePreview {
  box: string;
  path: string;
  parent: string;
  content?: string | null;
  syntax_class?: string | null;
  image_data?: string | null;
  image_mime?: string | null;
  image_too_large: boolean;
  image_limit_kb: number;
  is_markdown: boolean;
}

export interface SessionInfo {
  sessions: string[];
}

export interface ApiSession {
  id: string;
  box: string;
  session_name: string;
  working_directory: string;
  created_at: number;
  last_accessed_at: number;
  active: boolean;
  window_count: number;
  metadata: Record<string, unknown>;
  // Ended, with its last layout kept: "Restore layout" recreates it (`recreateSession`).
  restorable: boolean;
}

export interface TerminalHandshake {
  ws_url: string;
  token_header?: string;
  token?: string | null;
  /** Seconds between the server's ping frames; absent from a server that does not say. */
  ping_interval?: number;
}

export interface PinToggle {
  name: string;
  pinned: boolean;
}

export interface FavoriteToggle {
  path: string;
  favorite: boolean;
}

export interface SimpleMessage {
  status: string;
  message: string;
  path?: string | null;
}

/** "offline" carries why in `error` and `reason`; "online" carries neither. */
export interface BoxStatus {
  name: string;
  status: string;
  latency_ms: number | null;
  error?: string | null;
  reason?: string | null;
}

export interface BoxStats {
  name: string;
  cpu_percent: number | null;
  memory_used_mb: number | null;
  memory_total_mb: number | null;
  memory_percent: number | null;
  uptime_seconds: number | null;
  /** Set, with `reason`, only in a stats event of a box whose stats failed. */
  error?: string | null;
  reason?: string | null;
}

export interface GitInfo {
  branch: string | null;
  commit: string | null;
  is_repo: boolean;
  dirty: boolean;
}

export interface DownloadResponse {
  blob: Blob;
  filename: string;
}

export interface SearchResult {
  path: string;
  score: number;
  source: "frecency" | "discovery";
  is_directory?: boolean;
}

/** `error` and `reason` say why the walk of the box did not run; `results` still holds
 * the folders found before. Both are absent from an answer whose walk ran. */
export interface SearchResponse {
  box: string;
  query: string;
  results: SearchResult[];
  error?: string | null;
  reason?: string | null;
}

export interface BatchResult {
  status: "ok" | "partial";
  succeeded: string[];
  /** `reason` is "exists" when a regular file has the name (a retry with overwrite replaces it),
   * "cannot_replace" when the name is taken by something overwrite cannot replace, else
   * the reason the item failed. */
  failed: { path: string; error: string; reason?: FailureReason }[];
  /** Only an answer to a request sent with keep_both has it: one entry per item that
   * landed under another name than asked, empty when none did. */
  placed?: { path: string; placed: string }[];
}

export interface GrepMatch {
  file: string;
  line_number: number;
  line: string;
}

export interface GrepResponse {
  box: string;
  pattern: string;
  directory: string;
  matches: GrepMatch[];
  truncated: boolean;
}

export interface ApiSnippet {
  id: string;
  box: string;
  label: string;
  command: string;
  category: string;
  sort_order: number;
  created_at: number;
}

export interface ApiTunnel {
  id: string;
  box: string;
  tunnel_type: "local" | "remote";
  local_host: string;
  local_port: number;
  remote_host: string;
  remote_port: number;
  created_at: number;
}

export interface RecoveryPane {
  index: number;
  command: string;
  path: string;
}

export interface RecoveryWindow {
  index: number;
  name: string;
  command: string;
  path: string;
  panes?: RecoveryPane[];
}

export interface LostSession {
  id: string;
  box: string;
  session_name: string;
  working_directory: string;
  last_snapshot_at: number;
  windows: RecoveryWindow[];
}

export interface SnapshotStatus {
  last_snapshot_at: number | null;
}

// Git Integration types (Commander M4)

export interface GitCommit {
  hash: string;
  short_hash: string;
  message: string;
  author: string;
  date: string;
}

export interface GitLogResponse {
  box: string;
  directory: string;
  commits: GitCommit[];
  is_repo: boolean;
}

export interface GitBlameLine {
  line_number: number;
  content: string;
  commit: string;
  author: string;
  date: string;
}

export interface GitBlameResponse {
  box: string;
  path: string;
  lines: GitBlameLine[];
  truncated?: boolean;
}

export interface GitBranch {
  name: string;
  is_current: boolean;
  last_commit: string | null;
}

export interface GitBranchesResponse {
  box: string;
  directory: string;
  branches: GitBranch[];
  root: string | null;
  is_repo: boolean;
}

export interface GitDiffFile {
  path: string;
  status: string;
}

export interface GitDiffFilesResponse {
  box: string;
  directory: string;
  ref_a: string;
  ref_b: string;
  files: GitDiffFile[];
}

export interface GitShowResponse {
  content: string;
  ref: string;
  path: string;
}

export type ProgressStatus = "running" | "done" | "failed" | "cancelled";

export interface ProgressBar {
  name: string;
  current: number;
  total: number;
  color: string | null;
  label: string | null;
  status: ProgressStatus;
  created_at: number;
  updated_at: number;
  metadata: Record<string, unknown>;
  metadata_error: string | null;
}

export interface ProgressList {
  bars: ProgressBar[];
}

export interface ProgressDeleteResult {
  ok: boolean;
  removed: boolean;
}

export type ProgressEvent =
  | { type: "snapshot"; bars: ProgressBar[] }
  | { type: "upsert"; name: string; bar: ProgressBar }
  | { type: "delete"; name: string; bar: null };

// Diff Notebook (server-side persistence)
export interface DiffNotebookEnvelope {
  v: number;
  cells: Array<{
    l: { box: string; directory: string; ref: string; path: string };
    r: { box: string; directory: string; ref: string; path: string };
  }>;
  def?: { box: string; directory: string };
}

export interface DiffNotebookMeta {
  id: string;
  label: string;
  cell_count: number;
  created_at: number;
  updated_at: number;
}

export interface DiffNotebookFull extends DiffNotebookMeta {
  envelope: DiffNotebookEnvelope;
}

export interface DiffNotebookList {
  notebooks: DiffNotebookMeta[];
}

export interface DiffNotebookDeleteResult {
  ok: boolean;
  removed: boolean;
}

export type ArtifactMode = "file" | "site" | "collection";

export interface ArtifactProject {
  id: string;
  name: string;
  slug: string;
  registration_count: number;
  created_at: number;
  updated_at: number;
}

export interface ArtifactRegistration {
  id: string;
  project_id: string;
  project_name: string;
  project_slug: string;
  group_path: string;
  source_path: string;
  mode: ArtifactMode;
  entrypoint: string | null;
  title: string | null;
  slug: string;
  alias_path: string;
  mount_path: string | null;
  exists: boolean;
  created_at: number;
  updated_at: number;
}

export interface ArtifactCreateResult extends ArtifactRegistration {
  created: boolean;
}

export interface ArtifactPage {
  relative_path: string;
  title: string;
  group_path: string;
  serve_path: string;
}

export interface ArtifactProjectList {
  projects: ArtifactProject[];
}

export interface ArtifactList {
  artifacts: ArtifactRegistration[];
}

export interface ArtifactPageList {
  pages: ArtifactPage[];
}

export interface ArtifactDeleteResult {
  ok: boolean;
  removed: boolean;
}

export interface ExcelSheet {
  name: string;
  rows: string[][];
  truncated_rows: boolean;
  truncated_cols: boolean;
}

export interface ExcelPreview {
  sheets: ExcelSheet[];
  active_sheet: string;
  file_too_large: boolean;
}

export interface PingEvent {
  type: "ping";
  id: string;
  title: string;
  body?: string | null;
  color?: "success" | "warning" | "error" | "info" | null;
  icon?: string | null;
  duration?: number | null;
  source?: string | null;
  metadata?: Record<string, unknown> | null;
  sent_at: number;
}

// Sessions page — resumable Claude, Codex and agy conversations on one box.
export type AgentTool = "claude" | "codex" | "agy";

export interface AgentSession {
  tool: AgentTool;
  id: string; // session UUID
  cwd: string;
  title: string;
  last_prompt: string | null;
  last_active: number; // epoch seconds
  git_branch: string | null; // Claude only
  version: string | null;
  size_bytes: number; // 0 for agy
  project_dir: string;
  repo_root: string | null; // git repo root containing cwd (grouping key)
}

export interface AgentOpenResult {
  tool: AgentTool;
  box: string;
  session_name: string;
  working_directory: string;
  window: string; // tmux window (tab) within the session running this conversation
  already_open: boolean; // window already existed (selected, not re-spawned)
}
