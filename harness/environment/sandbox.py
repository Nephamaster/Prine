from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Literal

from ..config.settings import SandboxConfig
from .base import ExecResult, MountSpec, SandboxDriver, SandboxUnavailableError

_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TERM")


def build_sanitized_env(*, home_dir: str = "/tmp") -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            env[key] = val
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = home_dir
    env["TMPDIR"] = "/tmp"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


async def _run_subprocess_tree(
    argv: list[str],
    *,
    cwd: Path,
    reported_cwd: str,
    env: dict[str, str],
    timeout_s: float,
    cancel_event: asyncio.Event,
    command_label: str,
    sandbox_mode: str,
    extra: dict[str, object] | None = None,
) -> ExecResult:
    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    timed_out = False
    cancelled = False

    def _kill_tree() -> None:
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    comm_task = asyncio.create_task(proc.communicate())
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {comm_task, cancel_task},
            timeout=timeout_s,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            timed_out = True
            _kill_tree()
            stdout_b, stderr_b = await comm_task
        elif cancel_task in done and comm_task not in done:
            cancelled = True
            _kill_tree()
            stdout_b, stderr_b = await comm_task
        else:
            stdout_b, stderr_b = await comm_task
    finally:
        cancel_task.cancel()
        await asyncio.gather(cancel_task, return_exceptions=True)

    duration_ms = (time.monotonic() - t0) * 1000.0
    exit_code = proc.returncode if proc.returncode is not None else -1
    return ExecResult(
        command=command_label,
        cwd=reported_cwd,
        exit_code=exit_code,
        sandbox_mode=sandbox_mode,
        stdout=stdout_b.decode("utf-8", errors="replace"),
        stderr=stderr_b.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        cancelled=cancelled,
        duration_ms=round(duration_ms, 2),
        extra=dict(extra or {}),
    )


class BwrapSandboxDriver:
    """
    Linux Bubblewrap (bwrap) OS-level namespace sandbox driver:
      - Read-only binds minimal system directories (/usr, /bin, /sbin, /lib*, /etc)
      - Binds declarative MountSpec table (--ro-bind for RO, --bind for RW) onto canonical virtual POSIX paths
      - Masks host $HOME with empty tmpfs and masks sensitive paths (.git RO, .prine tmpfs, .env* /dev/null)
      - Uses --die-with-parent, --new-session, and optional --unshare-net
    """

    mode = "bwrap"

    def __init__(self, *, bwrap_path: str | None = None) -> None:
        self._bwrap_path = bwrap_path if bwrap_path is not None else shutil.which("bwrap")

    def is_available(self) -> bool:
        return bool(self._bwrap_path and sys.platform.startswith("linux") and Path(self._bwrap_path).exists())

    def build_bwrap_argv(
        self,
        command: str,
        *,
        cwd: Path,
        virtual_cwd: str | None = None,
        mounts: tuple[MountSpec, ...] = (),
        allowed_roots: tuple[Path, ...] = (),
        blocked_paths: tuple[Path | tuple[Path, str], ...] = (),
        network: Literal["none", "allow"],
    ) -> list[str]:
        if not self.is_available() or not self._bwrap_path:
            raise SandboxUnavailableError("Bubblewrap (bwrap) binary is not available on this host")

        argv: list[str] = [
            self._bwrap_path,
            "--die-with-parent",
            "--new-session",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/home",
        ]
        if network == "none":
            argv.append("--unshare-net")

        # Minimal read-only OS system binds
        for sys_dir in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
            if Path(sys_dir).exists():
                argv.extend(["--ro-bind", sys_dir, sys_dir])

        # Build effective mounts (fallback to legacy allowed_roots if mounts omitted)
        effective_mounts: list[MountSpec] = list(mounts)
        if not effective_mounts and allowed_roots:
            for idx, root in enumerate(allowed_roots):
                real_r = Path(os.path.realpath(root))
                effective_mounts.append(
                    MountSpec(
                        alias=f"root_{idx}",
                        virtual_path=str(real_r),
                        host_path=real_r,
                        mode="rw",
                        origin="system",
                    )
                )

        bound_roots: list[tuple[Path, str]] = []
        for m in effective_mounts:
            resolved = Path(os.path.realpath(m.host_path))
            if m.origin == "system":
                resolved.mkdir(parents=True, exist_ok=True)
            if not resolved.exists():
                continue
            flag = "--ro-bind" if m.mode == "ro" else "--bind"
            argv.extend([flag, str(resolved), m.virtual_path])
            bound_roots.append((resolved, m.virtual_path))

        # Mask sensitive paths inside bound mounts
        for item in blocked_paths:
            if isinstance(item, tuple):
                b_host, b_virt = item
                if not b_host.exists():
                    continue
                real_b = Path(os.path.realpath(b_host))
                target_virt = b_virt
            else:
                if not item.exists():
                    continue
                real_b = Path(os.path.realpath(item))
                target_virt = None
                for r_host, r_virt in bound_roots:
                    if real_b == r_host or r_host in real_b.parents:
                        rel = real_b.relative_to(r_host).as_posix()
                        target_virt = r_virt if rel == "." else f"{r_virt.rstrip('/')}/{rel}"
                        break
                if target_virt is None:
                    continue

            if real_b.is_dir():
                if real_b.name == ".git":
                    # Read-only .git lets `git status`/`git diff` work while blocking hook/config tampering
                    argv.extend(["--ro-bind", str(real_b), target_virt])
                else:
                    argv.extend(["--tmpfs", target_virt])
            else:
                argv.extend(["--ro-bind", "/dev/null", target_virt])

        chdir_target = virtual_cwd or str(Path(os.path.realpath(cwd)))
        argv.extend(["--chdir", chdir_target])
        argv.extend(["/bin/bash", "-lc", command])
        return argv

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
    ) -> ExecResult:
        argv = self.build_bwrap_argv(
            command,
            cwd=cwd,
            virtual_cwd=virtual_cwd,
            mounts=mounts,
            allowed_roots=allowed_roots,
            blocked_paths=blocked_paths,
            network=network,
        )
        env = build_sanitized_env(home_dir="/tmp")
        return await _run_subprocess_tree(
            argv,
            cwd=cwd,
            reported_cwd=virtual_cwd or str(cwd),
            env=env,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
            command_label=command,
            sandbox_mode="bwrap",
            extra={"virtual_mounts_enforced": bool(mounts)},
        )


class HostProcessDriver:
    """Explicit unsandboxed host process driver (process-group isolated, stripped secrets)."""

    mode = "host"

    def is_available(self) -> bool:
        return True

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
    ) -> ExecResult:
        env = build_sanitized_env(home_dir=str(cwd))
        return await _run_subprocess_tree(
            ["/bin/bash", "-lc", command],
            cwd=cwd,
            reported_cwd=virtual_cwd or str(cwd),
            env=env,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
            command_label=command,
            sandbox_mode="host",
            extra={"virtual_mounts_enforced": False},
        )


def select_sandbox_driver(
    config: SandboxConfig, *, bwrap_path: str | None = None
) -> SandboxDriver:
    """
    Resolve SandboxDriver strictly honoring fail-closed semantics:
      - driver='bwrap': requires bwrap; otherwise fail-closed (SandboxUnavailableError).
      - driver='auto': prefers bwrap; if unavailable, ONLY falls back to HostProcessDriver when
        allow_unsandboxed_fallback=True, otherwise fail-closed.
      - driver='host': uses HostProcessDriver only if allow_unsandboxed_fallback=True (or explicit host).
    """
    bwrap = BwrapSandboxDriver(bwrap_path=bwrap_path)
    if config.driver == "bwrap":
        if not bwrap.is_available():
            raise SandboxUnavailableError(
                "Sandbox driver is set to 'bwrap', but Bubblewrap (bwrap) is unavailable. "
                "Install bwrap or explicitly enable allow_unsandboxed_fallback."
            )
        return bwrap

    if config.driver == "auto":
        if bwrap.is_available():
            return bwrap
        if config.allow_unsandboxed_fallback:
            return HostProcessDriver()
        raise SandboxUnavailableError(
            "Bubblewrap (bwrap) is unavailable and allow_unsandboxed_fallback=false (fail-closed)."
        )

    if config.driver == "host":
        if not config.allow_unsandboxed_fallback:
            raise SandboxUnavailableError(
                "Host process execution requires governance.sandbox.allow_unsandboxed_fallback: true."
            )
        return HostProcessDriver()

    raise SandboxUnavailableError(f"Unsupported sandbox driver: {config.driver}")
