from __future__ import annotations

from pydantic import BaseModel, Field, StrictBool, computed_field, field_validator

from ..snapshot import saved_layout
from .helpers import MAX_IMAGE_PREVIEW_BYTES


class APIBox(BaseModel):
    """Lightweight box representation for the SPA API."""

    name: str
    host: str
    user: str
    port: int
    transport: str
    pinned: bool = False
    default_dir: str | None = None
    favorites: list[str] = []
    terminal_theme: str | None = None
    # Why asyncssh cannot resolve this box's values (the ssh config it refuses).
    error: str | None = None


class APIDirectoryEntry(BaseModel):
    name: str
    path: str
    is_directory: bool
    size: int | None = None
    modified: float | None = None
    mode: int | None = None
    gitignored: bool = False


class APIDirectoryListing(BaseModel):
    box: str
    directory: str
    entries: list[APIDirectoryEntry]


class APISimpleMessage(BaseModel):
    status: str
    message: str
    path: str | None = None


class APIThemeUpdate(BaseModel):
    """Body of ``PUT /boxes/{name}/theme``; a missing, empty or null name clears the theme."""

    terminal_theme: str | None = ""


class APIThemeResult(BaseModel):
    status: str
    terminal_theme: str | None


class APIRecreateBatchRequest(BaseModel):
    """Body of ``POST /recovery/recreate-batch``; a missing key is an empty batch."""

    session_ids: list[str] = Field(default_factory=list)


class APIRecreateBatchResult(BaseModel):
    """The shape of the file batch routes' answer: ``succeeded`` holds the session ids
    recreated; ``failed`` holds ``{"path": <session id>, "error", "reason"}`` per other
    session, from ``failure_entry`` (``failure.py``)."""

    status: str  # "ok" | "partial"
    succeeded: list[str]
    failed: list[dict[str, str]]


class APITouchRequest(BaseModel):
    directory: str
    filename: str


class APIDeleteRequest(BaseModel):
    path: str


class APIRenameRequest(BaseModel):
    path: str
    new_name: str
    # Replace a regular file that has the name; a JSON boolean only, never "true" or 1.
    overwrite: StrictBool = False
    # Land beside a taken name under the first free name of its series; never with
    # `overwrite` (`placement.refuse_replace_and_keep_both`).
    keep_both: StrictBool = False


class APIMoveRequest(BaseModel):
    source: str
    destination: str
    overwrite: StrictBool = False
    keep_both: StrictBool = False


class APICopyRequest(BaseModel):
    source: str
    destination: str
    new_name: str | None = None
    overwrite: StrictBool = False
    keep_both: StrictBool = False


class APIChmodRequest(BaseModel):
    path: str
    mode: str  # octal string like "755"


class APIFilePreview(BaseModel):
    box: str
    path: str
    parent: str
    content: str | None = None
    syntax_class: str | None = None
    image_data: str | None = None
    image_mime: str | None = None
    image_too_large: bool = False
    image_limit_kb: int = MAX_IMAGE_PREVIEW_BYTES // 1024
    is_markdown: bool = False


class APISessionInfo(BaseModel):
    sessions: list[str] = []


class APITerminalHandshake(BaseModel):
    ws_url: str
    token_header: str
    token: str | None = None
    # Seconds between the server's ping frames: the page's silence limit is a multiple of it.
    ping_interval: float


class APIPinToggle(BaseModel):
    name: str
    pinned: bool


class APIFavoriteToggle(BaseModel):
    path: str
    favorite: bool


class APIBoxStatus(BaseModel):
    """Whether a box answers. "offline" carries why: the failure's text in ``error``
    and its word in ``reason``; "online" carries neither."""

    name: str
    status: str
    latency_ms: float | None
    error: str | None = None
    reason: str | None = None


class APISession(BaseModel):
    id: str
    box: str
    session_name: str
    working_directory: str
    created_at: float
    last_accessed_at: float
    active: bool
    window_count: int
    metadata: dict

    @computed_field  # type: ignore[prop-decorator]
    @property
    def restorable(self) -> bool:
        """Whether the session has ended and its layout is kept, so the page offers
        "Restore layout" (``snapshot.saved_layout``)."""
        return bool(saved_layout(self.active, self.box, self.metadata))


class APISessionCreate(BaseModel):
    session_name: str
    working_directory: str
    metadata: dict | None = None


class APISessionUpdate(BaseModel):
    active: bool | None = None
    window_count: int | None = None
    metadata: dict | None = None
    session_name: str | None = Field(
        None, min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$"
    )


class APIAgentSession(BaseModel):
    """A resumable session of one tool (``claude``, ``codex``, ``agy``) on one box.
    A field the tool does not have is null (Codex and agy keep no git branch; agy
    sends a ``size_bytes`` of 0)."""

    tool: str
    id: str  # session UUID
    cwd: str
    title: str
    last_prompt: str | None = None
    last_active: float
    git_branch: str | None = None
    version: str | None = None
    size_bytes: int
    project_dir: str
    repo_root: str | None = None


class APISessionOpenRequest(BaseModel):
    """Optional body for resuming a session.

    ``command_template`` is the command typed into the new tmux window, with
    ``{id}`` replaced by the (validated) session UUID. Defaults server-side to the
    tool's own (``claude --resume {id}``, ``codex resume {id}``,
    ``agy --conversation {id}``) when omitted. ``box`` is the box whose session it
    is (and where it opens), the local box when omitted.
    """

    command_template: str | None = Field(default=None, max_length=500)
    box: str = Field(default="local", min_length=1, max_length=255)


class APISessionOpenResult(BaseModel):
    """The tmux session/window, on ``box``, a session of ``tool`` was resumed into."""

    tool: str
    box: str
    session_name: str
    working_directory: str
    window: str  # tmux window (tab) within the session running this conversation
    already_open: bool  # true if the window already existed (selected, not re-spawned)


class APILayout(BaseModel):
    id: str
    name: str
    terminals: list[dict]
    created_at: float


class APILayoutCreate(BaseModel):
    name: str
    terminals: list[dict]


class APIWindowsShell(BaseModel):
    """A selectable local shell on a Windows host."""

    id: str
    label: str
    available: bool


class APIBootstrap(BaseModel):
    version: str
    token_header: str
    token: str | None = None
    auth_required: bool
    authenticated: bool
    allow_origins: list[str]
    spa_base: str = "/app/"
    spa_enabled: bool = True
    wsl_distro: str | None = None
    pdf_available: bool = False
    platform: str = "posix"
    windows_shells: list[APIWindowsShell] = []
    default_shell: str | None = None
    artifact_server_enabled: bool = False
    artifact_server_port: int | None = None


class APIPoolConfig(BaseModel):
    """SSH connection pool configuration."""

    idle_timeout: int | None
    max_lifetime: int | None
    max_connections_per_box: int


class APIPoolConfigUpdate(BaseModel):
    """Update SSH connection pool configuration."""

    idle_timeout: int | None = None
    max_lifetime: int | None = None
    max_connections_per_box: int | None = None


class APISnapshotConfig(BaseModel):
    enabled: bool
    interval: int


class APISnapshotConfigUpdate(BaseModel):
    enabled: bool | None = None
    interval: int | None = None


class APIBoxStats(BaseModel):
    """System statistics for a box (CPU, memory, uptime). ``error`` is set only in an
    event of the stats stream for a box whose stats failed, beside the failure's
    ``reason``; the stats route answers a failure by its reason instead."""

    name: str
    cpu_percent: float | None = None
    memory_used_mb: float | None = None
    memory_total_mb: float | None = None
    memory_percent: float | None = None
    uptime_seconds: int | None = None
    error: str | None = None
    reason: str | None = None


class APIRefreshResult(BaseModel):
    """Result of refreshing a box's connection overrides."""

    name: str
    refreshed: bool


class APIGitInfo(BaseModel):
    """Git repository info for a directory."""

    branch: str | None = None
    commit: str | None = None
    is_repo: bool = False
    dirty: bool = False


class APISnippet(BaseModel):
    """A saved command snippet."""

    id: str
    box: str
    label: str
    command: str
    category: str = ""
    sort_order: int = 0
    created_at: float = 0


class APISnippetCreate(BaseModel):
    """Request body for creating a snippet."""

    box: str = Field(..., max_length=128)
    label: str = Field(..., max_length=256)
    command: str = Field(..., max_length=65536)
    category: str = Field("", max_length=128)


class APISnippetUpdate(BaseModel):
    """Request body for updating a snippet."""

    label: str | None = None
    command: str | None = None
    category: str | None = None
    sort_order: int | None = None


class APITunnelCreate(BaseModel):
    """Request body for creating an SSH tunnel."""

    tunnel_type: str  # "local" or "remote"
    local_host: str = Field("127.0.0.1", max_length=253)
    local_port: int
    remote_host: str = Field("127.0.0.1", max_length=253)
    remote_port: int

    @field_validator("local_host")
    @classmethod
    def local_host_must_be_loopback(cls, v: str) -> str:
        if v not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("local_host must be a loopback address")
        return v


class APITunnel(BaseModel):
    """An active SSH tunnel."""

    id: str
    box: str
    tunnel_type: str
    local_host: str
    local_port: int
    remote_host: str
    remote_port: int
    created_at: float


class APIRecoveryPane(BaseModel):
    """A single pane within a tmux window."""

    index: int
    command: str
    path: str


class APIRecoveryWindow(BaseModel):
    """A window from a lost tmux session snapshot."""

    index: int
    name: str
    command: str  # first pane (backward compat)
    path: str  # first pane (backward compat)
    panes: list[APIRecoveryPane] = []


class APILostSession(BaseModel):
    """A lost tmux session with its last-known window state."""

    id: str
    box: str
    session_name: str
    working_directory: str
    last_snapshot_at: float
    windows: list[APIRecoveryWindow]


class APISnapshotStatus(BaseModel):
    """Current snapshot loop status."""

    last_snapshot_at: float | None = None
