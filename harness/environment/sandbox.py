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
from .base import ExecResult, SandboxDriver, SandboxUnavailableError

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
    env: dict[str, str],
    timeout_s: float,
    cancel_event: asyncio.Event,
    command_label: str,
    sandbox_mode: str,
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
        done, pending = await asyncio.wait(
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
        cwd=str(cwd),
        exit_code=exit_code,
        sandbox_mode=sandbox_mode,
        stdout=stdout_b.decode("utf-8", errors="replace"),
        stderr=stderr_b.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        cancelled=cancelled,
        duration_ms=round(duration_ms, 2),
    )


class BwrapSandboxDriver:
    """
    Linux Bubblewrap (bwrap) OS-level namespace sandbox driver.
    - Read-only binds minimal system directories (/usr, /bin, /lib*, /etc)
    - Read-write binds ONLY allowed workspace roots
    - Masks host $HOME with empty tmpfs and masks sensitive paths (.git, .prine, .env)
    - Uses --die-with-parent and optional --unshare-net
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
        allowed_roots: tuple[Path, ...],
        blocked_paths: tuple[Path, ...],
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

        # Read-write bind allowed workspace roots (ensure parents exist in mount namespace)
        real_roots: list[Path] = []
        for root in allowed_roots:
            resolved = Path(os.path.realpath(root))
            resolved.mkdir(parents=True, exist_ok=True)
            real_roots.append(resolved)
            argv.extend(["--bind", str(resolved), str(resolved)])

        # Mask sensitive paths that may reside inside or adjacent to workspace
        for bpath in blocked_paths:
            if not bpath.exists():
                continue
            real_b = Path(os.path.realpath(bpath))
            # Only need to mask if inside one of the bound roots
            if any(real_b == r or r in real_b.parents for r in real_roots):
                if real_b.is_dir():
                    argv.extend(["--tmpfs", str(real_b)])
                else:
                    argv.extend(["--ro-bind", "/dev/null", str(real_b)])

        real_cwd = Path(os.path.realpath(cwd))
        argv.extend(["--chdir", str(real_cwd)])
        argv.extend(["/bin/bash", "-lc", command])
        return argv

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
    ) -> ExecResult:
        argv = self.build_bwrap_argv(
            command,
            cwd=cwd,
            allowed_roots=allowed_roots,
            blocked_paths=blocked_paths,
            network=network,
        )
        env = build_sanitized_env(home_dir="/tmp")
        return await _run_subprocess_tree(
            argv,
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
            command_label=command,
            sandbox_mode="bwrap",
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
        allowed_roots: tuple[Path, ...],
        blocked_paths: tuple[Path, ...],
        network: Literal["none", "allow"],
        timeout_s: float,
        cancel_event: asyncio.Event,
    ) -> ExecResult:
        env = build_sanitized_env(home_dir=str(cwd))
        return await _run_subprocess_tree(
            ["/bin/bash", "-lc", command],
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
            command_label=command,
            sandbox_mode="host",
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
