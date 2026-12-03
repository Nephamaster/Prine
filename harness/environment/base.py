from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol


class WorkspaceAccessError(PermissionError):
    """Raised when a path escapes workspace roots or hits a blocked secret/part."""

    def __init__(self, message: str, *, error_code: str = "PATH_DENIED") -> None:
        super().__init__(message)
        self.error_code = error_code


class SandboxUnavailableError(RuntimeError):
    """Raised in fail-closed mode when OS sandbox driver (bwrap) is unavailable."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.error_code = "SANDBOX_UNAVAILABLE"


@dataclass(frozen=True)
class ReadResult:
    path: str
    content: str
    total_chars: int
    truncated: bool


@dataclass(frozen=True)
class WriteResult:
    path: str
    bytes_written: int
    snapshot_id: str
    existed_before: bool
    previous_sha256: str | None
    diff_preview: str = ""


@dataclass(frozen=True)
class RollbackResult:
    snapshot_id: str
    path: str
    action: Literal["restored", "deleted"]
    bytes_restored: int


@dataclass(frozen=True)
class DirEntry:
    name: str
    path: str
    is_dir: bool
    size_bytes: int


@dataclass(frozen=True)
class SearchMatch:
    path: str
    line_number: int
    line: str


@dataclass(frozen=True)
class SearchResult:
    pattern: str
    root: str
    matches: list[SearchMatch] = field(default_factory=list)
    files_scanned: int = 0
    truncated: bool = False


@dataclass(frozen=True)
class ExecResult:
    command: str
    cwd: str
    exit_code: int
    sandbox_mode: str  # bwrap | host
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False
    duration_ms: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


class SandboxDriver(Protocol):
    mode: str

    def is_available(self) -> bool: ...

    async def execute(
        self,
        command: str,
        *,
        cwd: Path,
        allowed_roots: tuple[Path, ...],
        blocked_paths: tuple[Path, ...],
        network: Literal["none", "allow"],
        timeout_s: float,
        cancel_event: asyncio.Event,
    ) -> ExecResult: ...


class ExecutionEnv(Protocol):
    env_id: str

    def resolve_path(
        self,
        thread_id: str,
        raw_path: str,
        *,
        cwd: Path | None = None,
        write: bool = False,
        write_root_override: Path | None = None,
    ) -> Path: ...

    async def read_text(
        self, thread_id: str, raw_path: str, *, cwd: Path | None = None, max_tokens: int | None = None
    ) -> ReadResult: ...

    async def write_text(
        self,
        thread_id: str,
        raw_path: str,
        content: str,
        *,
        cwd: Path | None = None,
        write_root_override: Path | None = None,
    ) -> WriteResult: ...

    async def edit_text(
        self,
        thread_id: str,
        raw_path: str,
        old_text: str,
        new_text: str,
        *,
        cwd: Path | None = None,
        replace_all: bool = False,
        write_root_override: Path | None = None,
    ) -> WriteResult: ...

    async def rollback_file(self, thread_id: str, snapshot_id: str) -> RollbackResult: ...

    async def list_dir(
        self, thread_id: str, raw_path: str = ".", *, cwd: Path | None = None, max_items: int | None = None
    ) -> list[DirEntry]: ...

    async def search_regex(
        self, thread_id: str, pattern: str, raw_path: str = ".", *, cwd: Path | None = None
    ) -> SearchResult: ...

    async def exec_command(
        self,
        thread_id: str,
        command: str,
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ExecResult: ...
