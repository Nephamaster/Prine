from __future__ import annotations

from typing import Any

from .config.settings import FalcoSettings
from .environment.local import LocalWorkspaceEnv
from .environment.sandbox import select_sandbox_driver
from .extensions.hitl import GovernanceHitlExtension
from .extensions.telemetry import TelemetryExtension
from .extensions.workspace import WorkspaceExtension
from .kernel.harness import FalcoHarness
from .kernel.loop import LoopDriver
from .kernel.model_gateway import ModelGateway


async def assemble_harness(
    settings: FalcoSettings,
    *,
    gateway: ModelGateway | None = None,
    loop_driver: LoopDriver | None = None,
    enable_hitl: bool = True,
    enable_telemetry: bool = True,
    enable_skills: bool = True,
    enable_mcp: bool = True,
    enable_memory: bool = True,
    enable_subagents: bool = True,
    extra_extensions: list[Any] | None = None,
) -> FalcoHarness:
    """Thin default assembler wiring FalcoHarness + configured Extensions."""
    try:
        sandbox_mode = select_sandbox_driver(settings.governance.sandbox).mode
    except Exception:
        sandbox_mode = "unavailable(fail-closed)"

    harness = FalcoHarness(
        settings,
        gateway=gateway,
        loop_driver=loop_driver,
        extra_context={"sandbox_mode": sandbox_mode},
    )
    await harness.open()

    env = LocalWorkspaceEnv(settings, harness.blobs)
    harness.extra_context["workspace_env"] = env

    await harness.register_extension(WorkspaceExtension(env))

    if enable_hitl:
        await harness.register_extension(GovernanceHitlExtension())

    if enable_telemetry:
        await harness.register_extension(TelemetryExtension(settings.runtime.telemetry_path))

    # Optional M2/M3 extensions loaded cleanly when present & enabled
    if enable_skills:
        try:
            from .extensions.skills import SkillExtension

            skill_ext = SkillExtension(settings)
            await harness.register_extension(skill_ext)
            harness.extra_context["skill_extension"] = skill_ext
        except ImportError:
            pass

    if enable_mcp and settings.mcp.enabled:
        try:
            from .extensions.mcp import McpExtension

            mcp_ext = McpExtension(settings)
            await harness.register_extension(mcp_ext)
            harness.extra_context["mcp_extension"] = mcp_ext
        except ImportError:
            pass

    if enable_memory and settings.memory.enabled:
        try:
            from .extensions.memory import MemoryExtension

            mem_ext = MemoryExtension(settings, harness.gateway)
            await harness.register_extension(mem_ext)
            harness.extra_context["memory_extension"] = mem_ext
        except ImportError:
            pass

    if enable_subagents:
        try:
            from .extensions.subagents import SubagentExtension

            sub_ext = SubagentExtension(harness, env)
            await harness.register_extension(sub_ext)
            harness.extra_context["subagent_extension"] = sub_ext
        except ImportError:
            pass

    for ext in extra_extensions or []:
        await harness.register_extension(ext)

    return harness
