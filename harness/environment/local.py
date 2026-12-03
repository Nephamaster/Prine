from __future__ import annotations

import asyncio
import difflib
import os
import re
from pathlib import Path
from typing import Any

from ..config.settings import FalcoSettings
from ..kernel.blobs import BlobStore
from ..kernel.types import new_id
from ..tokenization import count_tokens, truncate_tokens
from .base import (
    DirEntry,
    ExecResult,
    ReadResult,
    RollbackResult,
    SandboxDriver,
    SearchMatch,
    SearchResult,
    WorkspaceAccessError,
    WriteResult,
)
from .sandbox import select_sandbox_driver


class LocalWorkspaceEnv:
    """
    Controlled local workspace execution environment:
      - Single realpath/symlink guard across allowed_roots and thread-scoped aliases
      - Blocked parts / secret file names / secret suffixes enforcement
      - Pre-write blob snapshots for exact byte-level rollback
      - Literal-preserving edit_text & write_text (never mangles \\n / \\t)
      - Plug-in SandboxDriver for exec_command
    """

    env_id = "local_workspace"

    def __init__(
        self,
        settings: FalcoSettings,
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

        # Ensure workspace directories exist
        settings.workspace.default_working_directory.mkdir(parents=True, exist_ok=True)
        settings.workspace.uploads_root.mkdir(parents=True, exist_ok=True)
        settings.workspace.runtime_root.mkdir(parents=True, exist_ok=True)
        settings.workspace.deliverables_root.mkdir(parents=True, exist_ok=True)

    def _allowed_real_roots(self) -> tuple[Path, ...]:
        roots: list[Path] = []
        candidates = list(self.settings.workspace.allowed_roots) + [
            self.settings.workspace.default_working_directory,
            self.settings.workspace.uploads_root,
            self.settings.workspace.runtime_root,
            self.settings.workspace.deliverables_root,
        ]
        seen: set[str] = set()
        for r in candidates:
            # Exclude .falco data dir from regular workspace file access
            if r.resolve() == self.settings.runtime.data_dir.resolve():
                continue
            rp = Path(os.path.realpath(r))
            key = str(rp)
            if key not in seen:
                seen.add(key)
                roots.append(rp)
        return tuple(roots)

    def _alias_root(self, alias: str, thread_id: str) -> Path:
        ws = self.settings.workspace
        mapping = {
            "uploads": ws.uploads_root,
            "runtime": ws.runtime_root,
            "deliverables": ws.deliverables_root,
        }
        base = mapping[alias]
        if ws.thread_scoped_directories and thread_id:
            safe_tid = re.sub(r"[^a-zA-Z0-9._-]", "_", thread_id)
            target = base / safe_tid
            target.mkdir(parents=True, exist_ok=True)
            return target
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _is_within_root(self, target: Path, root: Path) -> bool:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            return False

    def _check_blocked(self, path: Path, allowed_roots: tuple[Path, ...]) -> None:
        gov = self.settings.governance
        # Check relative segments inside allowed root as well as full filename
        rel_parts: tuple[str, ...] = path.parts
        for root in allowed_roots:
            if self._is_within_root(path, root):
                rel_parts = path.relative_to(root).parts
                break

        blocked_parts = set(gov.blocked_path_parts)
        for part in rel_parts:
            if part in blocked_parts:
                raise WorkspaceAccessError(
                    f"Access to blocked path segment '{part}' is denied: {path}",
                    error_code="BLOCKED_PATH_PART",
                )

        fname = path.name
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

    def resolve_path(
        self,
        thread_id: str,
        raw_path: str,
        *,
        cwd: Path | None = None,
        write: bool = False,
        write_root_override: Path | None = None,
    ) -> Path:
        raw = (raw_path or ".").strip()
        base_cwd = cwd or self.settings.workspace.default_working_directory

        candidate: Path
        alias_match = re.match(r"^(uploads|runtime|deliverables):/(.*)$", raw)
        if alias_match:
            alias_name = alias_match.group(1)
            rel_sub = alias_match.group(2).lstrip("/")
            alias_base = self._alias_root(alias_name, thread_id)
            candidate = alias_base / rel_sub if rel_sub else alias_base
        else:
            p = Path(raw).expanduser()
            candidate = p if p.is_absolute() else (base_cwd / p)

        # Resolve symlinks at BOTH parent and target level via os.path.realpath
        real_target = Path(os.path.realpath(candidate))
        real_parent = Path(os.path.realpath(candidate.parent))

        allowed_roots = self._allowed_real_roots()
        if write and write_root_override is not None:
            override_real = Path(os.path.realpath(write_root_override))
            if not self._is_within_root(real_target, override_real) or not self._is_within_root(
                real_parent, override_real
            ):
                raise WorkspaceAccessError(
                    f"Write path '{raw_path}' escapes scoped write root '{override_real}'",
                    error_code="WRITE_ROOT_ESCAPE",
                )

        if not any(self._is_within_root(real_target, r) for r in allowed_roots):
            raise WorkspaceAccessError(
                f"Path '{raw_path}' resolves outside allowed workspace roots: {real_target}",
                error_code="WORKSPACE_ESCAPE",
            )
        if not any(self._is_within_root(real_parent, r) for r in allowed_roots):
            raise WorkspaceAccessError(
                f"Parent of '{raw_path}' resolves outside allowed workspace roots: {real_parent}",
                error_code="WORKSPACE_ESCAPE",
            )

        # Explicitly forbid symlinks pointing outside even if candidate itself is a symlink
        if candidate.is_symlink():
            link_target = Path(os.path.realpath(candidate))
            if not any(self._is_within_root(link_target, r) for r in allowed_roots):
                raise WorkspaceAccessError(
                    f"Symlink '{raw_path}' points outside workspace roots",
                    error_code="SYMLINK_ESCAPE",
                )

        self._check_blocked(real_target, allowed_roots)
        return real_target

    def _record_snapshot(self, target: Path) -> tuple[str, bool, str | None]:
        snapshot_id = new_id("snap")
        if target.exists() and target.is_file():
            raw_bytes = target.read_bytes()
            ref = self.blobs.put_bytes(raw_bytes, mime="application/octet-stream", source=f"snapshot:{target}")
            self._snapshots[snapshot_id] = {
                "snapshot_id": snapshot_id,
                "path": str(target),
                "existed": True,
                "sha256": ref.sha256,
                "ref_id": ref.ref_id,
            }
            return snapshot_id, True, ref.sha256
        self._snapshots[snapshot_id] = {
            "snapshot_id": snapshot_id,
            "path": str(target),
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
        cwd: Path | None = None,
        max_tokens: int | None = None,
    ) -> ReadResult:
        target = self.resolve_path(thread_id, raw_path, cwd=cwd, write=False)
        if not target.exists():
            raise FileNotFoundError(f"File not found: {raw_path}")
        if target.is_dir():
            raise IsADirectoryError(f"Path is a directory: {raw_path}")

        text = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
        limit = max_tokens or self.settings.governance.tool_read_max_tokens
        toks = count_tokens(text)
        truncated = False
        if toks > limit:
            text = truncate_tokens(text, limit)
            truncated = True
        return ReadResult(path=str(target), content=text, total_chars=len(text), truncated=truncated)

    async def write_text(
        self,
        thread_id: str,
        raw_path: str,
        content: str,
        *,
        cwd: Path | None = None,
        write_root_override: Path | None = None,
    ) -> WriteResult:
        max_toks = self.settings.governance.tool_write_max_tokens
        if count_tokens(content) > max_toks:
            raise ValueError(f"Content exceeds tool_write_max_tokens ({max_toks})")

        target = self.resolve_path(
            thread_id, raw_path, cwd=cwd, write=True, write_root_override=write_root_override
        )
        old_text = ""
        if target.exists() and target.is_file():
            old_text = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")

        snapshot_id, existed, prev_sha = await asyncio.to_thread(self._record_snapshot, target)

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
        cwd: Path | None = None,
        replace_all: bool = False,
        write_root_override: Path | None = None,
    ) -> WriteResult:
        if not old_text:
            raise ValueError("old_text must be non-empty")

        target = self.resolve_path(
            thread_id, raw_path, cwd=cwd, write=True, write_root_override=write_root_override
        )
        if not target.exists():
            raise FileNotFoundError(f"File not found: {raw_path}")

        current = await asyncio.to_thread(target.read_text, encoding="utf-8")
        count = current.count(old_text)
        if count == 0:
            raise ValueError(f"old_text not found in {raw_path}")
        if count > 1 and not replace_all:
            raise ValueError(
                f"old_text matched {count} times in {raw_path}; pass replace_all=True or provide more context"
            )

        updated = current.replace(old_text, new_text) if replace_all else current.replace(old_text, new_text, 1)
        return await self.write_text(
            thread_id,
            str(target),
            updated,
            cwd=cwd,
            write_root_override=write_root_override,
        )

    async def rollback_file(self, thread_id: str, snapshot_id: str) -> RollbackResult:
        meta = self._snapshots.get(snapshot_id)
        if meta is None:
            raise KeyError(f"Snapshot '{snapshot_id}' not found")
        target = self.resolve_path(thread_id, str(meta["path"]), write=True)

        if not meta.get("existed"):
            def _delete() -> None:
                if target.exists():
                    target.unlink()

            await asyncio.to_thread(_delete)
            return RollbackResult(
                snapshot_id=snapshot_id, path=str(target), action="deleted", bytes_restored=0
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
            action="restored",
            bytes_restored=len(raw_bytes),
        )

    async def list_dir(
        self,
        thread_id: str,
        raw_path: str = ".",
        *,
        cwd: Path | None = None,
        max_items: int | None = None,
    ) -> list[DirEntry]:
        target = self.resolve_path(thread_id, raw_path, cwd=cwd, write=False)
        if not target.exists():
            raise FileNotFoundError(f"Directory not found: {raw_path}")
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: {raw_path}")

        limit = max_items or self.settings.governance.tool_list_max_items
        allowed = self._allowed_real_roots()

        def _scan() -> list[DirEntry]:
            out: list[DirEntry] = []
            for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
                if len(out) >= limit:
                    break
                real_e = Path(os.path.realpath(entry))
                try:
                    if not any(self._is_within_root(real_e, r) for r in allowed):
                        continue
                    self._check_blocked(real_e, allowed)
                except WorkspaceAccessError:
                    continue
                size = 0 if entry.is_dir() else entry.stat().st_size
                out.append(
                    DirEntry(name=entry.name, path=str(real_e), is_dir=entry.is_dir(), size_bytes=size)
                )
            return out

        return await asyncio.to_thread(_scan)

    async def search_regex(
        self,
        thread_id: str,
        pattern: str,
        raw_path: str = ".",
        *,
        cwd: Path | None = None,
    ) -> SearchResult:
        target = self.resolve_path(thread_id, raw_path, cwd=cwd, write=False)
        compiled = re.compile(pattern)
        gov = self.settings.governance
        allowed = self._allowed_real_roots()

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
                    if not any(self._is_within_root(real_f, r) for r in allowed):
                        return
                    self._check_blocked(real_f, allowed)
                except WorkspaceAccessError:
                    return
                try:
                    if real_f.stat().st_size > gov.tool_search_file_max_bytes:
                        return
                    files_scanned += 1
                    text = real_f.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    return
                for idx, line in enumerate(text.splitlines(), start=1):
                    if compiled.search(line):
                        matches.append(SearchMatch(path=str(real_f), line_number=idx, line=line[:400]))
                        if len(matches) >= 200:
                            truncated = True
                            return

            if target.is_file():
                _scan_file(target)
            else:
                for root_dir, dirnames, filenames in os.walk(target):
                    dirnames[:] = [
                        d for d in sorted(dirnames) if d not in gov.blocked_path_parts
                    ]
                    for fname in sorted(filenames):
                        _scan_file(Path(root_dir) / fname)
                        if truncated:
                            break
                    if truncated:
                        break

            return SearchResult(
                pattern=pattern,
                root=str(target),
                matches=matches,
                files_scanned=files_scanned,
                truncated=truncated,
            )

        return await asyncio.to_thread(_search)

    def resolve_active_sandbox_driver(self) -> SandboxDriver:
        if self._explicit_driver is not None:
            return self._explicit_driver
        return select_sandbox_driver(self.settings.governance.sandbox, bwrap_path=self._bwrap_path)

    async def exec_command(
        self,
        thread_id: str,
        command: str,
        *,
        cwd: Path | None = None,
        timeout_s: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ExecResult:
        if not self.settings.governance.bash_enabled:
            raise WorkspaceAccessError("Bash execution is disabled by governance policy", error_code="BASH_DISABLED")

        resolved_cwd = self.resolve_path(thread_id, ".", cwd=cwd, write=False)
        driver = self.resolve_active_sandbox_driver()

        allowed_roots = self._allowed_real_roots()
        blocked_paths: list[Path] = []
        ws_root = self.settings.workspace.root
        for part in (".git", ".falco", ".env", ".env.local"):
            p = ws_root / part
            if p.exists():
                blocked_paths.append(p)
        for root in allowed_roots:
            for part in (".git", ".falco", ".env", ".env.local"):
                p = root / part
                if p.exists():
                    blocked_paths.append(p)

        return await driver.execute(
            command,
            cwd=resolved_cwd,
            allowed_roots=allowed_roots,
            blocked_paths=tuple(blocked_paths),
            network=self.settings.governance.sandbox.network,
            timeout_s=timeout_s or self.settings.governance.bash_timeout_s,
            cancel_event=cancel_event or asyncio.Event(),
        )
