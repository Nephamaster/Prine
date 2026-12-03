from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .store import EventBus
from .types import Entry, RuntimeEvent, ToolCall, ToolResult, ToolSpec, WaitRequest


@dataclass
class BeforeToolDecision:
    action: Literal["allow", "modify", "block", "wait"] = "allow"
    modified_arguments: dict[str, Any] | None = None
    reason: str = ""
    error_code: str | None = None
    wait_request: WaitRequest | None = None


@dataclass
class OnYieldDecision:
    action: Literal["accept", "continue"] = "accept"
    reason: str = ""
    inject_message: str | None = None


@dataclass(frozen=True)
class PromptSection:
    section_id: str
    title: str
    content: str | Callable[[Any], str]
    stability: Literal["static", "volatile"] = "static"
    order: int = 100
    extension_name: str = ""

    def render(self, ctx: Any) -> str:
        if callable(self.content):
            return str(self.content(ctx) or "")
        return self.content


ToolHandler = Callable[[Any, dict[str, Any]], Awaitable[ToolResult]]


@dataclass(frozen=True)
class RegisteredTool:
    spec: ToolSpec
    handler: ToolHandler
    extension_name: str = ""


@dataclass
class ExtensionHooks:
    prepare_request: Callable[[Any], Awaitable[None]] | None = None
    transform_context: Callable[[Any, list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]] | None = None
    before_provider_call: Callable[[Any, dict[str, Any]], Awaitable[None]] | None = None
    before_tool: Callable[[Any, ToolCall, ToolSpec], Awaitable[BeforeToolDecision | None]] | None = None
    after_tool: Callable[[Any, ToolCall, ToolSpec, ToolResult], Awaitable[ToolResult | None]] | None = None
    on_yield: Callable[[Any, Any], Awaitable[OnYieldDecision | None]] | None = None
    finish_turn: Callable[[Any, dict[str, Any]], Awaitable[None]] | None = None
    before_compact: Callable[[Any, list[Entry]], Awaitable[list[str] | None]] | None = None


class Extension(Protocol):
    name: str

    async def setup(self, scope: "ExtensionScope") -> None: ...


class DisposableScope:
    """Reversible effect collector (Cordis-inspired): dispose() atomically reverts all registrations."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._disposers: list[Callable[[], Any]] = []
        self._disposed = False

    @property
    def is_disposed(self) -> bool:
        return self._disposed

    def track(self, disposer: Callable[[], Any]) -> None:
        if self._disposed:
            raise RuntimeError(f"DisposableScope '{self.name}' is already disposed")
        self._disposers.append(disposer)

    async def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        errors: list[Exception] = []
        # Reverse LIFO order for clean teardown
        for disposer in reversed(self._disposers):
            try:
                res = disposer()
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                errors.append(exc)
        self._disposers.clear()
        if errors:
            raise errors[0]


class ExtensionScope:
    """Scoped registration handle passed to Extension.setup(scope)."""

    def __init__(
        self,
        extension_name: str,
        registry: "ExtensionRegistry",
        disposable: DisposableScope,
        *,
        event_bus: EventBus | None = None,
    ) -> None:
        self.extension_name = extension_name
        self._registry = registry
        self._disposable = disposable
        self._event_bus = event_bus

    def register_tool(self, spec: ToolSpec, handler: ToolHandler) -> None:
        reg = RegisteredTool(spec=spec, handler=handler, extension_name=self.extension_name)
        undo = self._registry._add_tool(reg)
        self._disposable.track(undo)

    def register_prompt_section(self, section: PromptSection) -> None:
        bound = PromptSection(
            section_id=section.section_id,
            title=section.title,
            content=section.content,
            stability=section.stability,
            order=section.order,
            extension_name=self.extension_name,
        )
        undo = self._registry._add_prompt_section(bound)
        self._disposable.track(undo)

    def register_hooks(self, hooks: ExtensionHooks) -> None:
        undo = self._registry._add_hooks(self.extension_name, hooks)
        self._disposable.track(undo)

    def register_doc_schema(self, doc_kind: str, default_factory: Callable[[], dict[str, Any]]) -> None:
        undo = self._registry._add_doc_schema(doc_kind, default_factory)
        self._disposable.track(undo)

    def add_event_listener(self, listener: Callable[[RuntimeEvent], Any]) -> None:
        if self._event_bus is None:
            return
        undo = self._event_bus.add_listener(listener)
        self._disposable.track(undo)

    def on_dispose(self, callback: Callable[[], Any]) -> None:
        self._disposable.track(callback)


@dataclass(frozen=True)
class ScopedView:
    """Immutable per-turn / per-conversation capability snapshot."""

    version: int
    tools: dict[str, RegisteredTool]
    prompt_sections: tuple[PromptSection, ...]
    hooks: tuple[tuple[str, ExtensionHooks], ...]
    doc_schemas: dict[str, Callable[[], dict[str, Any]]]

    def get_tool(self, name: str) -> RegisteredTool | None:
        return self.tools.get(name)

    def list_tools(
        self, *, include_deferred: bool = True, active_deferred: set[str] | None = None
    ) -> list[RegisteredTool]:
        active = active_deferred or set()
        out: list[RegisteredTool] = []
        for name in sorted(self.tools.keys()):
            rt = self.tools[name]
            if rt.spec.deferred and not include_deferred and name not in active:
                continue
            out.append(rt)
        return out

    def static_sections(self) -> list[PromptSection]:
        return sorted(
            (s for s in self.prompt_sections if s.stability == "static"),
            key=lambda s: (s.order, s.section_id),
        )

    def volatile_sections(self) -> list[PromptSection]:
        return sorted(
            (s for s in self.prompt_sections if s.stability == "volatile"),
            key=lambda s: (s.order, s.section_id),
        )


class ExtensionRegistry:
    """Manages Extensions with reversible DisposableScope and immutable ScopedView snapshots."""

    def __init__(self, *, event_bus: EventBus | None = None) -> None:
        self._event_bus = event_bus
        self._version = 0
        self._scopes: dict[str, DisposableScope] = {}
        self._extensions: dict[str, Extension] = {}
        self._tools: dict[str, RegisteredTool] = {}
        self._prompt_sections: list[PromptSection] = []
        self._hooks: list[tuple[str, ExtensionHooks]] = []
        self._doc_schemas: dict[str, Callable[[], dict[str, Any]]] = {}

    @property
    def version(self) -> int:
        return self._version

    @property
    def installed_extensions(self) -> list[str]:
        return sorted(self._extensions.keys())

    def _bump(self) -> None:
        self._version += 1

    def _add_tool(self, reg: RegisteredTool) -> Callable[[], None]:
        name = reg.spec.name
        if name in self._tools:
            raise ValueError(
                f"Duplicate tool registration '{name}' (existing={self._tools[name].extension_name}, new={reg.extension_name})"
            )
        self._tools[name] = reg
        self._bump()

        def _undo() -> None:
            if self._tools.get(name) is reg:
                self._tools.pop(name, None)
                self._bump()

        return _undo

    def _add_prompt_section(self, section: PromptSection) -> Callable[[], None]:
        self._prompt_sections.append(section)
        self._bump()

        def _undo() -> None:
            try:
                self._prompt_sections.remove(section)
                self._bump()
            except ValueError:
                pass

        return _undo

    def _add_hooks(self, extension_name: str, hooks: ExtensionHooks) -> Callable[[], None]:
        entry = (extension_name, hooks)
        self._hooks.append(entry)
        self._bump()

        def _undo() -> None:
            try:
                self._hooks.remove(entry)
                self._bump()
            except ValueError:
                pass

        return _undo

    def _add_doc_schema(
        self, doc_kind: str, default_factory: Callable[[], dict[str, Any]]
    ) -> Callable[[], None]:
        prev = self._doc_schemas.get(doc_kind)
        self._doc_schemas[doc_kind] = default_factory
        self._bump()

        def _undo() -> None:
            if self._doc_schemas.get(doc_kind) is default_factory:
                if prev is not None:
                    self._doc_schemas[doc_kind] = prev
                else:
                    self._doc_schemas.pop(doc_kind, None)
                self._bump()

        return _undo

    async def install(self, extension: Extension) -> None:
        name = extension.name
        if name in self._scopes:
            raise ValueError(f"Extension '{name}' is already installed")
        disposable = DisposableScope(name)
        scope = ExtensionScope(name, self, disposable, event_bus=self._event_bus)
        try:
            await extension.setup(scope)
        except Exception:
            # Atomic rollback of partial setup registrations.
            await disposable.dispose()
            raise
        self._scopes[name] = disposable
        self._extensions[name] = extension

    async def uninstall(self, extension_name: str) -> bool:
        disposable = self._scopes.pop(extension_name, None)
        self._extensions.pop(extension_name, None)
        if disposable is None:
            return False
        await disposable.dispose()
        return True

    async def reload(self, extension: Extension) -> None:
        """Atomically dispose previous scope and install updated extension."""
        name = extension.name
        old_ext = self._extensions.get(name)
        if name in self._scopes:
            await self.uninstall(name)
        try:
            await self.install(extension)
        except Exception:
            # Best-effort restore previous extension on reload failure.
            if old_ext is not None:
                try:
                    await self.install(old_ext)
                except Exception:
                    pass
            raise

    async def dispose_all(self) -> None:
        for name in list(reversed(list(self._scopes.keys()))):
            await self.uninstall(name)

    def view(
        self,
        *,
        allowed_extensions: set[str] | None = None,
        denied_extensions: set[str] | None = None,
        allowed_tools: set[str] | None = None,
        denied_tools: set[str] | None = None,
    ) -> ScopedView:
        def _ext_ok(ext_name: str) -> bool:
            if not ext_name or ext_name == "kernel":
                return True
            if allowed_extensions is not None and ext_name not in allowed_extensions:
                return False
            if denied_extensions is not None and ext_name in denied_extensions:
                return False
            return True

        filtered_tools: dict[str, RegisteredTool] = {}
        for tname, rt in self._tools.items():
            if not _ext_ok(rt.extension_name):
                continue
            if allowed_tools is not None and tname not in allowed_tools:
                continue
            if denied_tools is not None and tname in denied_tools:
                continue
            filtered_tools[tname] = rt

        filtered_sections = tuple(
            s for s in self._prompt_sections if _ext_ok(s.extension_name)
        )
        filtered_hooks = tuple(
            (ename, h) for ename, h in self._hooks if _ext_ok(ename)
        )
        return ScopedView(
            version=self._version,
            tools=filtered_tools,
            prompt_sections=filtered_sections,
            hooks=filtered_hooks,
            doc_schemas=dict(self._doc_schemas),
        )
