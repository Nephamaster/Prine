from __future__ import annotations

import asyncio
import difflib
import os
import posixpath
import re
import shutil
from pathlib import Path
from typing import Any

from ..config.settings import PrineSettings
from ..kernel.blobs import BlobStore
from ..kernel.types import new_id
from ..tokenization import count_tokens, truncate_tokens
from .base import (
    DirEntry,
    ExecResult,
    MountMode,
    MountSpec,
    ReadResult,
    ResolvedPath,
    RollbackResult,
    SandboxDriver,
    SearchMatch,
    SearchResult,
    WorkspaceAccessError,
    WriteResult,
)
from .sandbox import select_sandbox_driver

_MOUNT_ALIAS_RE = re.compile(r"^[a-zA-Z0-9._-]{1,48}$")
_RESERVED_MOUNT_ALIASES = frozenset({"workspace", "uploads", "outputs", "runtime", "parent"})
_FORBIDDEN_SYSTEM_ROOTS = (
    "/",
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/bin",
    "/sbin",
    "/usr",
    "/lib",
    "/lib64",
    "/boot",
    "/root",
)
_FORBIDDEN_HOME_SUBDIRS = (".ssh", ".aws", ".gnupg", ".kube")


class LocalWorkspaceEnv:
    """
    Mount-Based Controlled Local Workspace Execution Environment:
      - Declarative per-thread MountSpec table:
          /workspace (RW), /uploads (RO), /outputs (RW), plus optional /mounts/<alias> (RO/RW)
      - Single canonical POSIX virtual path view shared by file tools and bwrap sandbox
      - Thin compatibility shim for legacy `uploads:/`, `runtime:/`, `deliverables:/` aliases
      - Realpath + symlink escape guard (without false-positive parent rejection on mount roots)
      - Recursive secret masking for OS sandbox execution (.git RO, .prine tmpfs, .env* /dev/null)
      - Pre-write blob snapshots for exact byte-level rollback
      - Safe thread-scoped cleanup that never touches user_mount host directories
    """

    env_id = "local_workspace"

    def __init__(
        self,
        settings: PrineSettings,
        blobs: BlobStore,
        *,
        sandbox_driver: SandboxDriver | None = None,
        bwrap_path: str | None = None,
    ) -> None:
        self.settings = settings
        self.blobs = blobs
        self._explicit_driver = sandbox_driver
        self._bwrap_path = bwrap_path
        self._snapshots: dict[str, dict[str, Any]] = {}

        # Ensure base workspace root exists
        if settings.workspace.isolation_mode == "thread":
            (settings.workspace.workspaces_root / "threads").mkdir(parents=True, exist_ok=True)
        else:
            settings.workspace.default_working_directory.mkdir(parents=True, exist_ok=True)
            settings.workspace.uploads_root.mkdir(parents=True, exist_ok=True)
            settings.workspace.runtime_root.mkdir(parents=True, exist_ok=True)
            settings.workspace.deliverables_root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _safe_thread_id(thread_id: str) -> str:
        cleaned = re.sub(r"[^a-zA-Z0-9._-]", "_", (thread_id or "default").strip())
        return cleaned or "default"

    @staticmethod
    def _is_within_root(target: Path, root: Path) -> bool:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            return False

    def thread_root_dir(self, thread_id: str) -> Path:
        """Physical thread workspace root under `<workspaces_root>/threads/<safe_tid>`."""
        return self.settings.workspace.workspaces_root / "threads" / self._safe_thread_id(thread_id)

    def _legacy_alias_root(self, alias: str, thread_id: str) -> Path:
        ws = self.settings.workspace
        mapping = {
            "uploads": ws.uploads_root,
            "runtime": ws.runtime_root,
            "deliverables": ws.deliverables_root,
        }
        base = mapping[alias]
        if ws.thread_scoped_directories and thread_id:
            target = base / self._safe_thread_id(thread_id)
            target.mkdir(parents=True, exist_ok=True)
            return target
        base.mkdir(parents=True, exist_ok=True)
        return base

    def validate_user_mount(
        self,
        host_path: str | Path,
        *,
        alias: str,
        mode: MountMode = "ro",
    ) -> MountSpec:
        """Validate a user-supplied host folder before adding it to a conversation's mount table."""
        clean_alias = (alias or "").strip()
        if not _MOUNT_ALIAS_RE.fullmatch(clean_alias) or clean_alias in _RESERVED_MOUNT_ALIASES:
            raise WorkspaceAccessError(
                f"Invalid mount alias '{alias}'. Use 1-48 chars [a-zA-Z0-9._-] and avoid reserved names.",
                error_code="INVALID_MOUNT_ALIAS",
            )
        if mode not in ("ro", "rw"):
            raise WorkspaceAccessError(
                f"Invalid mount mode '{mode}'. Must be 'ro' or 'rw'.",
                error_code="INVALID_MOUNT_MODE",
            )

        raw = Path(str(host_path)).expanduser()
        if not raw.is_absolute():
            raise WorkspaceAccessError(
                f"User mount host_path must be an absolute path: {host_path}",
                error_code="INVALID_MOUNT_PATH",
            )
        real_host = Path(os.path.realpath(raw))
        if not real_host.exists() or not real_host.is_dir():
            raise WorkspaceAccessError(
                f"Mount target does not exist or is not a directory: {host_path}",
                error_code="MOUNT_NOT_FOUND",
            )

        # Reject forbidden OS roots
        for sys_root in _FORBIDDEN_SYSTEM_ROOTS:
            rp = Path(os.path.realpath(sys_root))
            if real_host == rp:
                raise WorkspaceAccessError(
                    f"Mounting system directory '{sys_root}' is prohibited",
                    error_code="FORBIDDEN_MOUNT_PATH",
                )
            if sys_root in ("/etc", "/proc", "/sys", "/dev", "/boot", "/root") and self._is_within_root(
                real_host, rp
            ):
                raise WorkspaceAccessError(
                    f"Mounting inside system directory '{sys_root}' is prohibited",
                    error_code="FORBIDDEN_MOUNT_PATH",
                )

        # Reject sensitive user credential directories
        home = Path(os.path.realpath(Path.home()))
        for sub in _FORBIDDEN_HOME_SUBDIRS:
            sec_dir = home / sub
            if real_host == sec_dir or self._is_within_root(real_host, sec_dir):
                raise WorkspaceAccessError(
                    f"Mounting sensitive credential directory '~/{sub}' is prohibited",
                    error_code="FORBIDDEN_MOUNT_PATH",
                )

        # Reject Prine internal data_dir (.prine)
        data_real = Path(os.path.realpath(self.settings.runtime.data_dir))
        if real_host == data_real or self._is_within_root(real_host, data_real):
            raise WorkspaceAccessError(
                "Mounting Prine internal runtime data directory (.prine) is prohibited",
                error_code="FORBIDDEN_MOUNT_PATH",
            )

        return MountSpec(
            alias=clean_alias,
            virtual_path=f"/mounts/{clean_alias}",
            host_path=real_host,
            mode=mode,
            origin="user_mount",
        )

    def get_mounts(
        self,
        thread_id: str,
        *,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> tuple[MountSpec, ...]:
        """Build the effective ordered mount table for a conversation."""
        ws = self.settings.workspace
        mounts: list[MountSpec] = []

        if ws.isolation_mode == "thread":
            base = self.thread_root_dir(thread_id)
            work_dir = base / "work"
            uploads_dir = base / "uploads"
            outputs_dir = base / "outputs"
            work_dir.mkdir(parents=True, exist_ok=True)
            uploads_dir.mkdir(parents=True, exist_ok=True)
            outputs_dir.mkdir(parents=True, exist_ok=True)
            mounts.extend(
                [
                    MountSpec("workspace", "/workspace", Path(os.path.realpath(work_dir)), "rw", "system"),
                    MountSpec("uploads", "/uploads", Path(os.path.realpath(uploads_dir)), "ro", "system"),
                    MountSpec("outputs", "/outputs", Path(os.path.realpath(outputs_dir)), "rw", "system"),
                ]
            )
        else:
            ws.default_working_directory.mkdir(parents=True, exist_ok=True)
            uploads_dir = self._legacy_alias_root("uploads", thread_id)
            outputs_dir = self._legacy_alias_root("deliverables", thread_id)
            runtime_dir = self._legacy_alias_root("runtime", thread_id)
            mounts.extend(
                [
                    MountSpec(
                        "workspace",
                        "/workspace",
                        Path(os.path.realpath(ws.default_working_directory)),
                        "rw",
                        "system",
                    ),
                    MountSpec("uploads", "/uploads", Path(os.path.realpath(uploads_dir)), "ro", "system"),
                    MountSpec("outputs", "/outputs", Path(os.path.realpath(outputs_dir)), "rw", "system"),
                    MountSpec("runtime", "/runtime", Path(os.path.realpath(runtime_dir)), "rw", "system"),
                ]
            )

        # Append configured default_mounts (validated)
        seen_vpaths = {m.virtual_path for m in mounts}
        for raw_m in ws.default_mounts:
            try:
                spec = self.validate_user_mount(
                    raw_m["host_path"],
                    alias=str(raw_m.get("alias", "")),
                    mode="rw" if str(raw_m.get("mode", "ro")).lower() == "rw" else "ro",
                )
            except Exception:
                continue
            if spec.virtual_path not in seen_vpaths:
                mounts.append(spec)
                seen_vpaths.add(spec.virtual_path)

        # Append thread-level extra_mounts (e.g., persisted user_mounts)
        for em in extra_mounts:
            vpath = posixpath.normpath(em.virtual_path)
            if vpath in seen_vpaths:
                continue
            mounts.append(
                MountSpec(
                    alias=em.alias,
                    virtual_path=vpath,
                    host_path=Path(os.path.realpath(em.host_path)),
                    mode=em.mode,
                    origin=em.origin,
                )
            )
            seen_vpaths.add(vpath)

        return tuple(mounts)

    def _normalize_legacy_raw(self, raw: str) -> str:
        """Thin compatibility shim translating legacy `uploads:/`, `runtime:/`, `deliverables:/`."""
        alias_match = re.match(r"^(uploads|runtime|deliverables):/(.*)$", raw)
        if not alias_match:
            return raw
        alias_name = alias_match.group(1)
        rel_sub = alias_match.group(2).lstrip("/")
        if alias_name == "uploads":
            prefix = "/uploads"
        elif alias_name == "deliverables":
            prefix = "/outputs"
        else:
            prefix = "/workspace" if self.settings.workspace.isolation_mode == "thread" else "/runtime"
        return f"{prefix}/{rel_sub}" if rel_sub else prefix

    def _host_to_virtual(self, host_candidate: Path, mounts: tuple[MountSpec, ...]) -> str | None:
        """Map an absolute host path inside one of the active mounts back to its canonical virtual path."""
        real_c = Path(os.path.realpath(host_candidate))
        # Prefer longest host_path match so nested mounts (e.g. uploads inside workspace in shared mode) win cleanly
        ordered = sorted(mounts, key=lambda m: len(str(m.host_path)), reverse=True)
        for m in ordered:
            real_m = Path(os.path.realpath(m.host_path))
            if self._is_within_root(real_c, real_m):
                rel = real_c.relative_to(real_m)
                rel_posix = rel.as_posix()
                return m.virtual_path if rel_posix == "." else f"{m.virtual_path}/{rel_posix}"
        return None

    def _match_virtual_mount(
        self, norm_vpath: str, mounts: tuple[MountSpec, ...]
    ) -> tuple[MountSpec, str] | None:
        ordered = sorted(mounts, key=lambda m: len(m.virtual_path), reverse=True)
        for m in ordered:
            vp = m.virtual_path.rstrip("/")
            if norm_vpath == vp:
                return m, ""
            if norm_vpath.startswith(vp + "/"):
                return m, norm_vpath[len(vp) + 1 :]
        return None

    def normalize_cwd(
        self,
        thread_id: str,
        cwd: str | Path | None,
        *,
        mounts: tuple[MountSpec, ...],
    ) -> str:
        """Normalize a stored or passed cwd (virtual POSIX or legacy host Path) to a valid virtual cwd."""
        if cwd is None:
            return "/workspace"
        raw_s = str(cwd).strip()
        if not raw_s:
            return "/workspace"
        raw_s = self._normalize_legacy_raw(raw_s)
        if raw_s.startswith("/"):
            norm_v = posixpath.normpath(raw_s)
            if self._match_virtual_mount(norm_v, mounts) is not None:
                return norm_v
            # Could be a host path from legacy sessions or direct Python API callers
            mapped = self._host_to_virtual(Path(raw_s), mounts)
            if mapped is not None:
                return mapped
            return "/workspace"
        norm_rel = posixpath.normpath(posixpath.join("/workspace", raw_s))
        if self._match_virtual_mount(norm_rel, mounts) is not None:
            return norm_rel
        return "/workspace"

    def _check_blocked(self, real_target: Path, real_mount_root: Path) -> None:
        gov = self.settings.governance
        rel_parts = (
            real_target.relative_to(real_mount_root).parts
            if self._is_within_root(real_target, real_mount_root)
            else real_target.parts
        )
        blocked_parts = set(gov.blocked_path_parts)
        for part in rel_parts:
            if part in blocked_parts:
                raise WorkspaceAccessError(
                    f"Access to blocked path segment '{part}' is denied: {real_target.name}",
                    error_code="BLOCKED_PATH_PART",
                )

        if real_target != real_mount_root:
            fname = real_target.name
            if fname in gov.blocked_file_names or fname.startswith(".env"):
                raise WorkspaceAccessError(
                    f"Access to sensitive file '{fname}' is denied",
                    error_code="BLOCKED_SECRET_FILE",
                )
            for suffix in gov.blocked_file_suffixes:
                if fname.lower().endswith(suffix.lower()):
                    raise WorkspaceAccessError(
                        f"Access to sensitive file suffix '{suffix}' is denied: {fname}",
                        error_code="BLOCKED_SECRET_SUFFIX",
                    )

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
    ) -> ResolvedPath:
        mounts = (
            mounts_override
            if mounts_override is not None
            else self.get_mounts(thread_id, extra_mounts=extra_mounts)
        )
        virtual_cwd = self.normalize_cwd(thread_id, cwd, mounts=mounts)
        raw = self._normalize_legacy_raw((raw_path or ".").strip())

        matched: tuple[MountSpec, str] | None = None
        if raw.startswith("/"):
            norm_v = posixpath.normpath(raw)
            matched = self._match_virtual_mount(norm_v, mounts)
            if matched is None:
                # Allow internal host paths that fall strictly inside an active mount
                mapped = self._host_to_virtual(Path(raw), mounts)
                if mapped is not None:
                    matched = self._match_virtual_mount(mapped, mounts)
        else:
            norm_v = posixpath.normpath(posixpath.join(virtual_cwd, raw))
            matched = self._match_virtual_mount(norm_v, mounts)

        if matched is None:
            raise WorkspaceAccessError(
                f"Path '{raw_path}' resolves outside mounted workspace roots",
                error_code="WORKSPACE_ESCAPE",
            )

        mount, rel_sub = matched
        if write and mount.mode != "rw":
            raise WorkspaceAccessError(
                f"Mount '{mount.virtual_path}' is read-only; write denied for '{raw_path}'",
                error_code="READ_ONLY_MOUNT",
            )

        real_mount_root = Path(os.path.realpath(mount.host_path))
        candidate = real_mount_root / rel_sub if rel_sub else real_mount_root
        real_target = Path(os.path.realpath(candidate))

        # Check explicit symlink escape first for clearer error_code
        if candidate.is_symlink() and not self._is_within_root(real_target, real_mount_root):
            raise WorkspaceAccessError(
                f"Symlink '{raw_path}' points outside mount root '{mount.virtual_path}'",
                error_code="SYMLINK_ESCAPE",
            )

        if not self._is_within_root(real_target, real_mount_root):
            raise WorkspaceAccessError(
                f"Path '{raw_path}' resolves outside mount root '{mount.virtual_path}'",
                error_code="WORKSPACE_ESCAPE",
            )

        # BUG-01 FIX: Only validate parent inside mount root when target is NOT the mount root itself
        if real_target != real_mount_root:
            real_parent = Path(os.path.realpath(candidate.parent))
            if not self._is_within_root(real_parent, real_mount_root):
                raise WorkspaceAccessError(
                    f"Parent of '{raw_path}' resolves outside mount root '{mount.virtual_path}'",
                    error_code="WORKSPACE_ESCAPE",
                )

        # Legacy write_root_override guard (kept for backward compatibility)
        if write and write_root_override is not None:
            override_real = Path(os.path.realpath(write_root_override))
            if not self._is_within_root(real_target, override_real):
                raise WorkspaceAccessError(
                    f"Write path '{raw_path}' escapes scoped write root",
                    error_code="WRITE_ROOT_ESCAPE",
                )
            if real_target != override_real:
                real_parent = Path(os.path.realpath(candidate.parent))
                if not self._is_within_root(real_parent, override_real):
                    raise WorkspaceAccessError(
                        f"Write path '{raw_path}' parent escapes scoped write root",
                        error_code="WRITE_ROOT_ESCAPE",
                    )

        self._check_blocked(real_target, real_mount_root)
        rel_final = real_target.relative_to(real_mount_root).as_posix()
        canonical_vpath = mount.virtual_path if rel_final == "." else f"{mount.virtual_path}/{rel_final}"
        return ResolvedPath(virtual_path=canonical_vpath, host_path=real_target, mount=mount)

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
    ) -> Path:
        return self.resolve_mount_path(
            thread_id,
            raw_path,
            cwd=cwd,
            write=write,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
            write_root_override=write_root_override,
        ).host_path

    def _record_snapshot(self, target: Path, virtual_path: str) -> tuple[str, bool, str | None]:
        snapshot_id = new_id("snap")
        if target.exists() and target.is_file():
            raw_bytes = target.read_bytes()
            ref = self.blobs.put_bytes(raw_bytes, mime="application/octet-stream", source=f"snapshot:{virtual_path}")
            self._snapshots[snapshot_id] = {
                "snapshot_id": snapshot_id,
                "path": str(target),
                "virtual_path": virtual_path,
                "existed": True,
                "sha256": ref.sha256,
                "ref_id": ref.ref_id,
            }
            return snapshot_id, True, ref.sha256
        self._snapshots[snapshot_id] = {
            "snapshot_id": snapshot_id,
            "path": str(target),
            "virtual_path": virtual_path,
            "existed": False,
            "sha256": None,
            "ref_id": None,
        }
        return snapshot_id, False, None

    def get_snapshot_meta(self, snapshot_id: str) -> dict[str, Any] | None:
        return self._snapshots.get(snapshot_id)

    def register_snapshot_meta(self, meta: dict[str, Any]) -> None:
        sid = meta.get("snapshot_id")
        if sid:
            self._snapshots[str(sid)] = dict(meta)

    async def read_text(
        self,
        thread_id: str,
        raw_path: str,
        *,
        cwd: str | Path | None = None,
        max_tokens: int | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> ReadResult:
        resolved = self.resolve_mount_path(
            thread_id,
            raw_path,
            cwd=cwd,
            write=False,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
        )
        target = resolved.host_path
        if not target.exists():
            raise FileNotFoundError(f"File not found: {resolved.virtual_path}")
        if target.is_dir():
            raise IsADirectoryError(f"Path is a directory: {resolved.virtual_path}")

        text = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
        limit = max_tokens or self.settings.governance.tool_read_max_tokens
        toks = count_tokens(text)
        truncated = False
        if toks > limit:
            text = truncate_tokens(text, limit)
            truncated = True
        return ReadResult(
            path=str(target),
            virtual_path=resolved.virtual_path,
            content=text,
            total_chars=len(text),
            truncated=truncated,
        )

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
    ) -> WriteResult:
        max_toks = self.settings.governance.tool_write_max_tokens
        if count_tokens(content) > max_toks:
            raise ValueError(f"Content exceeds tool_write_max_tokens ({max_toks})")

        resolved = self.resolve_mount_path(
            thread_id,
            raw_path,
            cwd=cwd,
            write=True,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
            write_root_override=write_root_override,
        )
        target = resolved.host_path
        old_text = ""
        if target.exists() and target.is_file():
            old_text = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")

        snapshot_id, existed, prev_sha = await asyncio.to_thread(
            self._record_snapshot, target, resolved.virtual_path
        )

        def _write() -> int:
            target.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode("utf-8")
            target.write_bytes(data)
            return len(data)

        written = await asyncio.to_thread(_write)
        diff = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                content.splitlines(keepends=True),
                fromfile=f"a/{target.name}",
                tofile=f"b/{target.name}",
                n=2,
            )
        )[:4000]
        return WriteResult(
            path=str(target),
            virtual_path=resolved.virtual_path,
            bytes_written=written,
            snapshot_id=snapshot_id,
            existed_before=existed,
            previous_sha256=prev_sha,
            diff_preview=diff,
        )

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
    ) -> WriteResult:
        if not old_text:
            raise ValueError("old_text must be non-empty")

        resolved = self.resolve_mount_path(
            thread_id,
            raw_path,
            cwd=cwd,
            write=True,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
            write_root_override=write_root_override,
        )
        target = resolved.host_path
        if not target.exists():
            raise FileNotFoundError(f"File not found: {resolved.virtual_path}")

        current = await asyncio.to_thread(target.read_text, encoding="utf-8")
        count = current.count(old_text)
        if count == 0:
            raise ValueError(f"old_text not found in {resolved.virtual_path}")
        if count > 1 and not replace_all:
            raise ValueError(
                f"old_text matched {count} times in {resolved.virtual_path}; pass replace_all=True or provide more context"
            )

        updated = current.replace(old_text, new_text) if replace_all else current.replace(old_text, new_text, 1)
        return await self.write_text(
            thread_id,
            resolved.virtual_path,
            updated,
            cwd=cwd,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
            write_root_override=write_root_override,
        )

    async def rollback_file(
        self,
        thread_id: str,
        snapshot_id: str,
        *,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> RollbackResult:
        meta = self._snapshots.get(snapshot_id)
        if meta is None:
            raise KeyError(f"Snapshot '{snapshot_id}' not found")
        raw_ref = str(meta.get("virtual_path") or meta["path"])
        resolved = self.resolve_mount_path(
            thread_id,
            raw_ref,
            write=True,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
        )
        target = resolved.host_path

        if not meta.get("existed"):

            def _delete() -> None:
                if target.exists():
                    target.unlink()

            await asyncio.to_thread(_delete)
            return RollbackResult(
                snapshot_id=snapshot_id,
                path=str(target),
                virtual_path=resolved.virtual_path,
                action="deleted",
                bytes_restored=0,
            )

        sha = str(meta["sha256"])
        raw_bytes = self.blobs.get_bytes(sha)

        def _restore() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw_bytes)

        await asyncio.to_thread(_restore)
        return RollbackResult(
            snapshot_id=snapshot_id,
            path=str(target),
            virtual_path=resolved.virtual_path,
            action="restored",
            bytes_restored=len(raw_bytes),
        )

    async def list_dir(
        self,
        thread_id: str,
        raw_path: str = ".",
        *,
        cwd: str | Path | None = None,
        max_items: int | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> list[DirEntry]:
        resolved = self.resolve_mount_path(
            thread_id,
            raw_path,
            cwd=cwd,
            write=False,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
        )
        target = resolved.host_path
        if not target.exists():
            raise FileNotFoundError(f"Directory not found: {resolved.virtual_path}")
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: {resolved.virtual_path}")

        limit = max_items or self.settings.governance.tool_list_max_items
        real_mount_root = Path(os.path.realpath(resolved.mount.host_path))

        def _scan() -> list[DirEntry]:
            out: list[DirEntry] = []
            for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
                if len(out) >= limit:
                    break
                real_e = Path(os.path.realpath(entry))
                try:
                    if not self._is_within_root(real_e, real_mount_root):
                        continue
                    self._check_blocked(real_e, real_mount_root)
                except WorkspaceAccessError:
                    continue
                size = 0 if entry.is_dir() else entry.stat().st_size
                v_entry = f"{resolved.virtual_path.rstrip('/')}/{entry.name}"
                out.append(
                    DirEntry(
                        name=entry.name,
                        path=str(real_e),
                        virtual_path=v_entry,
                        is_dir=entry.is_dir(),
                        size_bytes=size,
                    )
                )
            return out

        return await asyncio.to_thread(_scan)

    async def search_regex(
        self,
        thread_id: str,
        pattern: str,
        raw_path: str = ".",
        *,
        cwd: str | Path | None = None,
        mounts_override: tuple[MountSpec, ...] | None = None,
        extra_mounts: tuple[MountSpec, ...] = (),
    ) -> SearchResult:
        resolved = self.resolve_mount_path(
            thread_id,
            raw_path,
            cwd=cwd,
            write=False,
            mounts_override=mounts_override,
            extra_mounts=extra_mounts,
        )
        target = resolved.host_path
        compiled = re.compile(pattern)
        gov = self.settings.governance
        real_mount_root = Path(os.path.realpath(resolved.mount.host_path))

        def _to_vpath(real_f: Path) -> str:
            rel = real_f.relative_to(real_mount_root).as_posix()
            return resolved.mount.virtual_path if rel == "." else f"{resolved.mount.virtual_path}/{rel}"

        def _search() -> SearchResult:
            matches: list[SearchMatch] = []
            files_scanned = 0
            truncated = False

            def _scan_file(fpath: Path) -> None:
                nonlocal files_scanned, truncated
                if files_scanned >= gov.tool_search_max_files:
                    truncated = True
                    return
                real_f = Path(os.path.realpath(fpath))
                try:
                    if not self._is_within_root(real_f, real_mount_root):
                        return
                    self._check_blocked(real_f, real_mount_root)
                except WorkspaceAccessError:
                    return
                try:
                    if real_f.stat().st_size > gov.tool_search_file_max_bytes:
                        return
                    files_scanned += 1
                    text = real_f.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    return
                v_f = _to_vpath(real_f)
                for idx, line in enumerate(text.splitlines(), start=1):
                    if compiled.search(line):
                        matches.append(
                            SearchMatch(
                                path=str(real_f),
                                virtual_path=v_f,
                                line_number=idx,
                                line=line[:400],
                            )
                        )
                        if len(matches) >= 200:
                            truncated = True
                            return

            if target.is_file():
                _scan_file(target)
            else:
                for root_dir, dirnames, filenames in os.walk(target):
                    dirnames[:] = [d for d in sorted(dirnames) if d not in gov.blocked_path_parts]
                    for fname in sorted(filenames):
                        _scan_file(Path(root_dir) / fname)
                        if truncated:
                            break
                    if truncated:
                        break

            return SearchResult(
                pattern=pattern,
                root=str(target),
                virtual_root=resolved.virtual_path,
                matches=matches,
                files_scanned=files_scanned,
                truncated=truncated,
            )

        return await asyncio.to_thread(_search)

    def collect_blocked_masks(self, mounts: tuple[MountSpec, ...]) -> tuple[tuple[Path, str], ...]:
        """
        Recursively discover sensitive files/dirs (.git, .prine, .env*, *.pem, *.key) inside mounts
        so the OS sandbox driver masks them at their exact virtual paths.
        """
        gov = self.settings.governance
        ws = self.settings.workspace
        max_depth = max(1, ws.max_secret_scan_depth)
        max_entries = max(100, ws.max_secret_scan_entries)
        blocked_dir_names = {".git", ".hg", ".svn", ".prine"}
        blocked_file_names = set(gov.blocked_file_names)
        blocked_suffixes = tuple(s.lower() for s in gov.blocked_file_suffixes)

        masks: list[tuple[Path, str]] = []
        seen_vpaths: set[str] = set()
        scanned = 0

        for m in mounts:
            real_root = Path(os.path.realpath(m.host_path))
            if not real_root.exists() or not real_root.is_dir():
                continue

            for dirpath, dirnames, filenames in os.walk(real_root):
                cur = Path(dirpath)
                rel = cur.relative_to(real_root)
                depth = len(rel.parts)

                # Mask blocked subdirectories and prune traversal inside them
                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    scanned += 1
                    if scanned > max_entries:
                        break
                    if dname in blocked_dir_names:
                        d_host = cur / dname
                        d_rel = d_host.relative_to(real_root).as_posix()
                        d_virt = f"{m.virtual_path.rstrip('/')}/{d_rel}"
                        if d_virt not in seen_vpaths:
                            masks.append((Path(os.path.realpath(d_host)), d_virt))
                            seen_vpaths.add(d_virt)
                    elif dname not in ("node_modules", ".venv", "venv", "__pycache__", ".next"):
                        if depth < max_depth:
                            kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    scanned += 1
                    if scanned > max_entries:
                        break
                    lower = fname.lower()
                    is_secret = (
                        fname in blocked_file_names
                        or fname.startswith(".env")
                        or any(lower.endswith(suf) for suf in blocked_suffixes)
                    )
                    if is_secret:
                        f_host = cur / fname
                        f_rel = f_host.relative_to(real_root).as_posix()
                        f_virt = f"{m.virtual_path.rstrip('/')}/{f_rel}"
                        if f_virt not in seen_vpaths:
                            masks.append((Path(os.path.realpath(f_host)), f_virt))
                            seen_vpaths.add(f_virt)

                if scanned > max_entries:
                    break

        return tuple(masks)

    def resolve_active_sandbox_driver(self) -> SandboxDriver:
        if self._explicit_driver is not None:
            return self._explicit_driver
        return select_sandbox_driver(self.settings.governance.sandbox, bwrap_path=self._bwrap_path)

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
    ) -> ExecResult:
        if not self.settings.governance.bash_enabled:
            raise WorkspaceAccessError("Bash execution is disabled by governance policy", error_code="BASH_DISABLED")

        mounts = (
            mounts_override
            if mounts_override is not None
            else self.get_mounts(thread_id, extra_mounts=extra_mounts)
        )
        resolved = self.resolve_mount_path(
            thread_id,
            ".",
            cwd=cwd,
            write=False,
            mounts_override=mounts,
        )
        driver = self.resolve_active_sandbox_driver()
        blocked_masks = await asyncio.to_thread(self.collect_blocked_masks, mounts)

        return await driver.execute(
            command,
            cwd=resolved.host_path,
            virtual_cwd=resolved.virtual_path,
            mounts=mounts,
            blocked_paths=blocked_masks,
            network=self.settings.governance.sandbox.network,
            timeout_s=timeout_s or self.settings.governance.bash_timeout_s,
            cancel_event=cancel_event or asyncio.Event(),
        )

    async def cleanup_thread(self, thread_id: str) -> bool:
        """
        Safely delete system-owned per-thread workspace directories (`<workspaces_root>/threads/<safe_tid>`).
        NEVER deletes user-mounted host directories or shared roots.
        """
        threads_base = Path(os.path.realpath(self.settings.workspace.workspaces_root / "threads"))
        target = threads_base / self._safe_thread_id(thread_id)
        if not target.exists():
            return False
        real_target = Path(os.path.realpath(target))
        if real_target == threads_base or not self._is_within_root(real_target, threads_base):
            return False
        await asyncio.to_thread(shutil.rmtree, real_target, True)
        return True
