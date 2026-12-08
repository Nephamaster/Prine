from __future__ import annotations

import posixpath
import re
import shlex
from typing import Any

from ..kernel.registry import BeforeToolDecision, ExtensionHooks, ExtensionScope
from ..kernel.tool_runtime import ToolExecutionContext
from ..kernel.types import (
    ToolCall,
    ToolControl,
    ToolResult,
    ToolSpec,
    WaitRequest,
    WaitResolution,
    sha256_json,
)

# Shell metacharacters that disqualify a command from being purely read-only
_SHELL_UNSAFE_RE = re.compile(r"[><|;&`\n\r]|\$\(|\$\{")

# Negation patterns checked BEFORE positive keywords to prevent false approval
_DENY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\s,，.。!！])(?:不同意|不批准|不确认|不允许|拒绝|取消|不要|不行|算了|否|驳回)(?:$|[\s,，.。!！])"),
    re.compile(r"(?:不同意|不批准|不确认|不允许|拒绝|取消|不要执行)"),
    re.compile(r"\b(?:don't|do\s+not|not|never)\s+(?:approve|allow|confirm|accept|proceed|run|execute)\b", re.IGNORECASE),
    re.compile(r"^(?:n|no|nope|deny|denied|reject|rejected|cancel|abort|disagree|refuse)$", re.IGNORECASE),
    re.compile(r"\b(?:deny|reject|disagree|cancel|abort)\b", re.IGNORECASE),
)

_SESSION_GRANT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:s|session|always|grant)$", re.IGNORECASE),
    re.compile(r"(?:本会话|同类放行|会话放行|后续免审|本次及后续)"),
    re.compile(r"\bsession\s*grant\b", re.IGNORECASE),
)

_APPROVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:y|yes|ok|okay|approve|approved|confirm|confirmed|allow|agree|proceed|sure)$", re.IGNORECASE),
    re.compile(r"(?:同意|批准|确认|允许|通过|可以|好的|行|没问题)"),
)


def parse_approval_text(text: str) -> WaitResolution | None:
    """
    Parse CLI / natural-language Chinese & English approval replies with strict negation guard.
    Returns None if ambiguous.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    # 1. Negation / Denial MUST be checked first!
    for pat in _DENY_PATTERNS:
        if pat.search(cleaned):
            return WaitResolution(decision="deny", comment=cleaned)

    # 2. Session grant approval
    for pat in _SESSION_GRANT_PATTERNS:
        if pat.search(cleaned):
            return WaitResolution(decision="approve", session_grant=True, comment=cleaned)

    # 3. Single approval
    for pat in _APPROVE_PATTERNS:
        if pat.search(cleaned):
            return WaitResolution(decision="approve", session_grant=False, comment=cleaned)

    return None


def is_readonly_bash_command(command: str, allowlist: tuple[str, ...]) -> bool:
    """Return True only if command is a single allowlisted read-only command with zero shell redirection/chaining."""
    cmd = (command or "").strip()
    if not cmd:
        return False
    if _SHELL_UNSAFE_RE.search(cmd):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if not tokens:
        return False

    for allowed in allowlist:
        allowed_tokens = allowed.strip().split()
        if not allowed_tokens:
            continue
        if len(tokens) >= len(allowed_tokens) and tokens[: len(allowed_tokens)] == allowed_tokens:
            # Extra safety for `find`: disallow -exec, -delete, -ok
            if allowed_tokens[0] == "find":
                if any(t in ("-exec", "-execdir", "-delete", "-ok", "-okdir") for t in tokens):
                    return False
            return True
    return False


class GovernanceHitlExtension:
    """
    3-tier governance policy & Durable Wait HITL extension:
      - low: read-only tools & allowlisted read-only bash -> auto-allow
      - medium: workspace writes (write_file/edit_file/rollback_file) & medium MCP ->
                approval with optional Session Grant (or auto in auto_workspace mode)
      - high: non-readonly exec_bash, write_final_file, skill_manage, high-risk or drifted MCP ->
              ALWAYS approve (no session grant) + external_operations ledger (reconciles outcome_unknown)
    """

    name = "governance_hitl"

    def __init__(self) -> None:
        # Active external operation IDs keyed by (conversation_id, tool_call_id)
        self._active_extops: dict[tuple[str, str], str] = {}

    async def setup(self, scope: ExtensionScope) -> None:
        scope.register_tool(
            ToolSpec(
                name="ask_clarification",
                category="action",
                description=(
                    "Suspend the turn and ask the user a clarifying question (optionally with suggested options) "
                    "when requirements are genuinely ambiguous."
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                        "context": {"type": "string"},
                    },
                    "required": ["question"],
                },
                risk_level="low",
                replay="none",
                execution_mode="sequential",
                source="builtin",
            ),
            self._handle_ask_clarification,
        )

        scope.register_hooks(
            ExtensionHooks(
                before_tool=self._before_tool,
                after_tool=self._after_tool,
            )
        )

    async def _handle_ask_clarification(
        self, ctx: ToolExecutionContext, args: dict[str, Any]
    ) -> ToolResult:
        question = str(args["question"]).strip()
        options = tuple(str(o) for o in (args.get("options") or []))
        context = str(args.get("context", "") or "")
        payload = {"question": question, "options": list(options), "context": context}
        wait_req = WaitRequest(
            kind="clarification",
            tool_name="ask_clarification",
            question=question,
            payload=payload,
            payload_hash=sha256_json(payload),
            options=options,
            context=context,
            allow_session_grant=False,
        )
        return ToolResult(
            model_output=question,
            control=ToolControl(suspend_wait=wait_req),
        )

    def _effective_risk_and_scope(
        self, ctx: ToolExecutionContext, call: ToolCall, spec: ToolSpec
    ) -> tuple[str, str, bool]:
        """Return (risk_level, grant_scope, allow_session_grant)."""
        gov = ctx.settings.governance
        if spec.name == "exec_bash":
            cmd = str(call.arguments.get("command", ""))
            if is_readonly_bash_command(cmd, gov.bash_readonly_allowlist):
                return "low", "", False
            return "high", "", False

        if spec.name in ("write_final_file", "skill_manage"):
            return "high", "", False

        if spec.name in ("write_file", "edit_file", "rollback_file"):
            # Escalate mutations targeting user-mounted host folders (/mounts/*) to mandatory HIGH approval
            raw_target = str(call.arguments.get("path", "") or "").strip()
            if raw_target:
                norm_target = posixpath.normpath(raw_target) if raw_target.startswith("/") else ""
                if norm_target == "/mounts" or norm_target.startswith("/mounts/"):
                    return "high", "", False
            return "medium", "workspace_write", True

        if spec.risk_level == "high":
            return "high", "", False
        if spec.risk_level == "medium":
            scope_key = f"source:{spec.source}" if spec.source != "builtin" else f"tool:{spec.name}"
            return "medium", scope_key, True
        return "low", "", False

    async def _log_policy(
        self,
        ctx: ToolExecutionContext,
        call: ToolCall,
        *,
        risk_level: str,
        decision: str,
        reason: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload = {
            "tool_name": call.name,
            "tool_call_id": call.call_id,
            "risk_level": risk_level,
            "decision": decision,
            "reason": reason,
            **(extra or {}),
        }
        await ctx.store.append_entry(
            ctx.conversation_id,
            kind="policy_decision",
            turn_id=ctx.turn_id,
            parent_tool_call_id=call.call_id,
            payload=payload,
            meta={"source": "governance_hitl"},
            model_visible=False,
            publish_event_type="system_behavior",
        )

    async def _before_tool(
        self, ctx: ToolExecutionContext, call: ToolCall, spec: ToolSpec
    ) -> BeforeToolDecision | None:
        if spec.name == "ask_clarification":
            return BeforeToolDecision(action="allow")

        gov = ctx.settings.governance
        risk_level, grant_scope, allow_session_grant = self._effective_risk_and_scope(ctx, call, spec)
        req_hash = sha256_json({"tool": call.name, "arguments": call.arguments})

        # 1. External operation reconciliation check (never blindly replay outcome_unknown!)
        if spec.replay == "none" and risk_level == "high":
            prior_unknown = await ctx.store.find_external_operation(
                ctx.conversation_id,
                tool_name=call.name,
                request_hash=req_hash,
                statuses=("outcome_unknown",),
            )
            if prior_unknown is not None and call.call_id not in ctx.approved_call_ids:
                await self._log_policy(
                    ctx,
                    call,
                    risk_level=risk_level,
                    decision="wait_reconcile",
                    reason="prior_external_operation_outcome_unknown",
                    extra={"operation_id": prior_unknown.operation_id},
                )
                wait_req = WaitRequest(
                    kind="external_reconcile",
                    tool_name=call.name,
                    question=(
                        f"此前执行的外部操作 `{call.name}`（operation_id={prior_unknown.operation_id}）"
                        "因进程中断结果未知（outcome_unknown）。为避免重复产生副作用，请确认是否重新执行？"
                    ),
                    payload={
                        "tool_name": call.name,
                        "arguments": call.arguments,
                        "operation_id": prior_unknown.operation_id,
                        "request_hash": req_hash,
                    },
                    payload_hash=req_hash,
                    options=("重新执行 (Approve)", "取消/不再重跑 (Deny)"),
                    allow_session_grant=False,
                )
                return BeforeToolDecision(action="wait", wait_request=wait_req)

        # 2. If already approved via resolved Durable Wait for this exact call_id -> allow & open extop ledger
        if call.call_id in ctx.approved_call_ids:
            await self._log_policy(
                ctx,
                call,
                risk_level=risk_level,
                decision="allow_approved",
                reason="explicit_user_approval",
            )
            await self._maybe_start_extop(ctx, call, spec, risk_level, req_hash)
            return BeforeToolDecision(action="allow")

        # 3. Evaluate risk tier + approval_mode
        if risk_level == "low":
            if gov.approval_mode == "always" and spec.category == "action":
                pass  # require approval in strict always mode for action tools
            else:
                await self._log_policy(
                    ctx,
                    call,
                    risk_level="low",
                    decision="allow",
                    reason="low_risk_auto_allow",
                )
                return BeforeToolDecision(action="allow")

        if risk_level == "medium":
            if gov.approval_mode == "auto_workspace" and grant_scope == "workspace_write":
                await self._log_policy(
                    ctx,
                    call,
                    risk_level="medium",
                    decision="allow_auto_workspace",
                    reason="approval_mode=auto_workspace",
                )
                return BeforeToolDecision(action="allow")

            if gov.approval_mode == "policy" and allow_session_grant and grant_scope:
                grants_doc = await ctx.store.get_document(
                    ctx.conversation_id, "hitl.grants", default={"grants": {}}
                )
                if grant_scope in (grants_doc.get("grants") or {}):
                    await self._log_policy(
                        ctx,
                        call,
                        risk_level="medium",
                        decision="allow_session_grant",
                        reason=f"session_grant:{grant_scope}",
                    )
                    return BeforeToolDecision(action="allow")

        # 4. Otherwise suspend with Durable Wait for user approval
        await self._log_policy(
            ctx,
            call,
            risk_level=risk_level,
            decision="wait_approval",
            reason=f"risk={risk_level}, mode={gov.approval_mode}",
            extra={"allow_session_grant": allow_session_grant and gov.approval_mode != "always"},
        )
        can_grant = allow_session_grant and gov.approval_mode != "always"
        arg_preview = ", ".join(
            f"{k}={repr(v)[:80]}" for k, v in call.arguments.items()
        )
        question = f"请求批准执行 [{risk_level.upper()}] 工具 `{call.name}`({arg_preview})"
        wait_req = WaitRequest(
            kind="approval",
            tool_name=call.name,
            question=question,
            payload={
                "tool_name": call.name,
                "risk_level": risk_level,
                "arguments": call.arguments,
                "request_hash": req_hash,
            },
            payload_hash=req_hash,
            options=(
                ("批准本次", "本会话同类放行", "拒绝")
                if can_grant
                else ("批准本次", "拒绝")
            ),
            allow_session_grant=can_grant,
            grant_scope=grant_scope if can_grant else "",
        )
        return BeforeToolDecision(action="wait", wait_request=wait_req)

    async def _maybe_start_extop(
        self,
        ctx: ToolExecutionContext,
        call: ToolCall,
        spec: ToolSpec,
        risk_level: str,
        req_hash: str,
    ) -> None:
        if spec.replay == "none" and risk_level == "high":
            op = await ctx.store.create_external_operation(
                ctx.conversation_id,
                turn_id=ctx.turn_id,
                tool_call_id=call.call_id,
                tool_name=call.name,
                request_hash=req_hash,
                status="executing",
            )
            self._active_extops[(ctx.conversation_id, call.call_id)] = op.operation_id

    async def _after_tool(
        self,
        ctx: ToolExecutionContext,
        call: ToolCall,
        spec: ToolSpec,
        result: ToolResult,
    ) -> ToolResult | None:
        op_id = self._active_extops.pop((ctx.conversation_id, call.call_id), None)
        if op_id is not None:
            status = "failed" if result.is_error else "succeeded"
            receipt = {
                "is_error": result.is_error,
                "error_code": result.error_code,
                "blob_ref": result.blob_ref,
                "structured_output": result.structured_output,
            }
            await ctx.store.update_external_operation(op_id, status=status, receipt=receipt)
        return None
