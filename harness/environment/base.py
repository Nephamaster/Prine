from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol


MountMode = Literal["ro", "rw"]
MountOrigin = Literal["system", "project", "user_mount"]


@dataclass(frozen=True)
class MountSpec:
    """Declarative mapping between a host directory and its canonical virtual POSIX mount point."""

    alias: str
    virtual_path: str
    host_path: Path
    mode: MountMode = "rw"
    origin: MountOrigin = "system"

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "virtual_path": self.virtual_path,
            "host_path": str(self.host_path),
            "mode": self.mode,
            "origin": self.origin,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MountSpec":
        mode_raw = str(data.get("mode", "ro")).strip().lower()
        mode: MountMode = "rw" if mode_raw == "rw" else "ro"
        origin_raw = str(data.get("origin", "user_mount")).strip().lower()
        origin: MountOrigin = (
            origin_raw if origin_raw in ("system", "project", "user_mount") else "user_mount"  # type: ignore[assignment]
        )
        return cls(
            alias=str(data["alias"]).strip(),
            virtual_path=str(data["virtual_path"]).strip(),
            host_path=Path(str(data["host_path"])),
            mode=mode,
            origin=origin,
        )


@dataclass(frozen=True)
class ResolvedPath:
    """Result of resolving a virtual/relative path against a thread's active mount table."""

    virtual_path: str
    host_path: Path
    mount: MountSpec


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
    virtual_path: str = ""


@dataclass(frozen=True)
class WriteResult:
    path: str
    bytes_written: int
    snapshot_id: str
    existed_before: bool
    previous_sha256: str | None
    diff_preview: str = ""
    virtual_path: str = ""


@dataclass(frozen=True)
class RollbackResult:
    snapshot_id: str
    path: str
    action: Literal["restored", "deleted"]
    bytes_restored: int
    virtual_path: str = ""


@dataclass(frozen=True)
class DirEntry:
    name: str
    path: str
    is_dir: bool
    size_bytes: int
    virtual_path: str = ""


@dataclass(frozen=True)
class SearchMatch:
    path: str
    line_number: int
    line: str
    virtual_path: str = ""


@dataclass(frozen=True)
class SearchResult:
    pattern: str
    root: str
    matches: list[SearchMatch] = field(default_factory=list)
    files_scanned: int = 0
    truncated: bool = False
    virtual_root: str = ""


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
        virtual_cwd: str | None = None,
        mounts: tuple[MountSpec, ...] = (),
        allowed_roots: tuple[Path, ...] = (),
        blocked_paths: tuple[Path | tuple[Path, str], ...] = (),
        network: Literal["none", "allow"],
        timeout_s: float,
        cancel_event: asyncio.Event,
    ) -> ExecResult: ...


class ExecutionEnv(Protocol):
    env_id: str

    def get_mounts(
        self, thread_id: str, *, extra_mounts: tuple[MountSpec, ...] = ()
    ) -> tuple[MountSpec, ...]: ...

    def resolve_mount_path(
        self,
        thread_id: str,
        raw_path: str,
        *,
        cwd: str | Path | None = None,
        write: bool = False,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
        write_root_override: Path | None = None,
    ) -> ResolvedPath: ...

    def resolve_path(
        self,
        thread_id: str,
        raw_path: str,
        *,
        cwd: str | Path | None = None,
        write: bool = False,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
        write_root_override: Path | None = None,
    ) -> Path: ...

    async def read_text(
        self,
        thread_id: str,
        raw_path: str,
        *,
        cwd: str | Path | None = None,
        max_tokens: int | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> ReadResult: ...

    async def write_text(
        self,
        thread_id: str,
        raw_path: str,
        content: str,
        *,
        cwd: str | Path | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
        write_root_override: Path | None = None,
    ) -> WriteResult: ...

    async def edit_text(
        self,
        thread_id: str,
        raw_path: str,
        old_text: str,
        new_text: str,
        *,
        cwd: str | Path | None = None,
        replace_all: bool = False,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
        write_root_override: Path | None = None,
    ) -> WriteResult: ...

    async def rollback_file(
        self,
        thread_id: str,
        snapshot_id: str,
        *,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> RollbackResult: ...

    async def list_dir(
        self,
        thread_id: str,
        raw_path: str = ".",
        *,
        cwd: str | Path | None = None,
        max_items: int | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> list[DirEntry]: ...

    async def search_regex(
        self,
        thread_id: str,
        pattern: str,
        raw_path: str = ".",
        *,
        cwd: str | Path | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> SearchResult: ...

    async def exec_command(
        self,
        thread_id: str,
        command: str,
        *,
        cwd: str | Path | None = None,
        timeout_s: float | None = None,
        cancel_event: asyncio.Event | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> ExecResult: ...

    async def cleanup_thread(self, thread_id: str) -> bool: ...
