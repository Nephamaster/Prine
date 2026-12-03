from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..config.settings import FalcoSettings
from ..kernel.registry import ExtensionScope, PromptSection
from ..kernel.tool_runtime import ToolExecutionContext
from ..kernel.types import ToolResult, ToolSpec

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)


@dataclass(frozen=True)
class SkillPackage:
    name: str
    description: str
    content_hash: str
    source_dir: Path
    snapshot_dir: Path
    files: tuple[str, ...]


def _parse_skill_frontmatter(skill_md_text: str, fallback_name: str) -> tuple[str, str]:
    match = _FRONTMATTER_RE.match(skill_md_text)
    if match:
        try:
            meta = yaml.safe_load(match.group(1)) or {}
            if isinstance(meta, dict):
                name = str(meta.get("name") or fallback_name).strip()
                desc = str(meta.get("description") or "").strip().splitlines()[0] if meta.get("description") else ""
                if desc:
                    return name, desc[:180]
        except Exception:
            pass
    # Fallback: first non-heading non-empty line
    for line in skill_md_text.splitlines():
        s = line.strip().lstrip("#").strip()
        if s:
            return fallback_name, s[:180]
    return fallback_name, "Workspace skill package"


def _scan_and_hash_skill_dir(skill_dir: Path) -> tuple[str, list[tuple[str, Path]]]:
    """
    Recursively validate and hash a skill directory.
    Rejects ANY symlink inside the directory (security invariant T-M2-01).
    """
    if skill_dir.is_symlink():
        raise PermissionError(f"Skill root directory cannot be a symlink: {skill_dir}")

    collected: list[tuple[str, Path]] = []
    for root, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        root_path = Path(root)
        # Skip python cache dirs if any
        dirnames[:] = [d for d in sorted(dirnames) if d != "__pycache__"]
        for d in dirnames:
            dp = root_path / d
            if dp.is_symlink():
                raise PermissionError(f"Symlink directory rejected inside skill '{skill_dir.name}': {dp}")
        for fname in sorted(filenames):
            fp = root_path / fname
            if fp.is_symlink():
                raise PermissionError(f"Symlink file rejected inside skill '{skill_dir.name}': {fp}")
            rel = fp.relative_to(skill_dir).as_posix()
            collected.append((rel, fp))

    collected.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    for rel, fp in collected:
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(fp.read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest(), collected


def _materialize_readonly_snapshot(
    snapshot_root: Path,
    skill_name: str,
    content_hash: str,
    files: list[tuple[str, Path]],
) -> Path:
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", skill_name)
    snap_dir = (snapshot_root / content_hash[:16] / safe_name).resolve()
    if snap_dir.exists() and (snap_dir / "SKILL.md").exists():
        return snap_dir

    tmp_dir = (snapshot_root / f".tmp_{content_hash[:12]}_{os.getpid()}").resolve()
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        for rel, src in files:
            dst = tmp_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            # Lock file read-only (0o444)
            os.chmod(dst, 0o444)
        snap_dir.parent.mkdir(parents=True, exist_ok=True)
        if snap_dir.exists():
            # Another concurrent scan created it first
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return snap_dir
        os.replace(tmp_dir, snap_dir)
        return snap_dir
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


class SkillExtension:
    """
    Immutable content-hashed skill snapshots + progressive disclosure:
      - Scans public_root + user_roots on setup, rejecting symlinks
      - Locks snapshots read-only under .falco/skill-snapshots/<hash>/<name>
      - Injects ONLY a compact catalog table (name + 1-line description) into Static Frame
      - Discloses full SKILL.md body on-demand via `skill_load` / `use_skill`
      - Exposes deferred high-risk `skill_manage` for explicit administration
    """

    name = "skills"

    def __init__(self, settings: FalcoSettings) -> None:
        self.settings = settings
        self.packages: dict[str, SkillPackage] = {}
        self.rejected: dict[str, str] = {}

    def scan_skills(self) -> None:
        self.packages.clear()
        self.rejected.clear()
        snap_root = self.settings.runtime.skill_snapshots_dir
        snap_root.mkdir(parents=True, exist_ok=True)

        roots = [self.settings.skills.public_root, *self.settings.skills.user_roots]
        for root in roots:
            if not root.exists() or not root.is_dir():
                continue
            for child in sorted(root.iterdir(), key=lambda p: p.name):
                if child.name.startswith(".") or child.name.startswith("__"):
                    continue
                if child.is_symlink():
                    self.rejected[child.name] = f"Skill directory is a symlink: {child}"
                    continue
                if not child.is_dir():
                    continue
                skill_md = child / "SKILL.md"
                if not skill_md.exists():
                    continue
                try:
                    content_hash, files = _scan_and_hash_skill_dir(child)
                    md_text = skill_md.read_text(encoding="utf-8", errors="replace")
                    sname, sdesc = _parse_skill_frontmatter(md_text, child.name)
                    snap_dir = _materialize_readonly_snapshot(snap_root, sname, content_hash, files)
                    self.packages[sname] = SkillPackage(
                        name=sname,
                        description=sdesc,
                        content_hash=content_hash,
                        source_dir=child.resolve(),
                        snapshot_dir=snap_dir,
                        files=tuple(rel for rel, _ in files),
                    )
                except Exception as exc:
                    self.rejected[child.name] = str(exc)

    def build_catalog_markdown(self) -> str:
        if not self.packages:
            return "(No skills installed)"
        lines = [
            "Available skills (directory only; call `skill_load(name=...)` to read full instructions):"
        ]
        for sname in sorted(self.packages.keys()):
            pkg = self.packages[sname]
            lines.append(f"- `{pkg.name}`: {pkg.description}")
        return "\n".join(lines)

    async def setup(self, scope: ExtensionScope) -> None:
        self.scan_skills()

        scope.register_prompt_section(
            PromptSection(
                section_id="skills.catalog",
                title="Skill Catalog",
                content=self.build_catalog_markdown(),
                stability="static",
                order=40,
            )
        )

        scope.register_tool(
            ToolSpec(
                name="skill_load",
                category="search",
                description="Load SKILL.md (or a companion file) from an immutable read-only skill snapshot.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Skill name from the Skill Catalog"},
                        "file_path": {
                            "type": "string",
                            "default": "SKILL.md",
                            "description": "Relative file inside the skill package",
                        },
                    },
                    "required": ["name"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                source="builtin",
            ),
            self._handle_skill_load,
        )

        scope.register_tool(
            ToolSpec(
                name="use_skill",
                category="search",
                description="Activate a skill for the current task by loading its full snapshot instructions.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "task_hint": {"type": "string", "default": ""},
                    },
                    "required": ["name"],
                },
                risk_level="low",
                replay="safe",
                execution_mode="parallel",
                source="builtin",
            ),
            self._handle_use_skill,
        )

        scope.register_tool(
            ToolSpec(
                name="skill_manage",
                category="action",
                description="Manage user skills (list/refresh/create). High-risk action requiring explicit approval.",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "refresh", "create"]},
                        "name": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["action"],
                },
                risk_level="high",
                replay="none",
                execution_mode="sequential",
                deferred=True,
                source="builtin",
            ),
            self._handle_skill_manage,
        )

    def _read_snapshot_file(self, pkg: SkillPackage, rel_path: str) -> str:
        clean = (rel_path or "SKILL.md").strip().lstrip("/")
        target = (pkg.snapshot_dir / clean).resolve()
        try:
            target.relative_to(pkg.snapshot_dir)
        except ValueError as exc:
            raise PermissionError(f"Path '{rel_path}' escapes skill snapshot '{pkg.name}'") from exc
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"File '{rel_path}' not found in skill '{pkg.name}'")
        return target.read_text(encoding="utf-8", errors="replace")

    async def _handle_skill_load(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        name = str(args["name"]).strip()
        file_path = str(args.get("file_path") or "SKILL.md")
        pkg = self.packages.get(name)
        if pkg is None:
            return ToolResult(
                model_output=f"Skill '{name}' not found. Available: {sorted(self.packages.keys())}",
                is_error=True,
                error_code="SKILL_NOT_FOUND",
            )
        try:
            content = self._read_snapshot_file(pkg, file_path)
        except Exception as exc:
            return ToolResult(model_output=str(exc), is_error=True, error_code="SKILL_READ_ERROR")

        return ToolResult(
            model_output=f"[Skill Snapshot `{pkg.name}` ({pkg.content_hash[:12]}) — {file_path}]\n\n{content}",
            structured_output={
                "name": pkg.name,
                "file_path": file_path,
                "content_hash": pkg.content_hash,
                "files": list(pkg.files),
            },
        )

    async def _handle_use_skill(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        name = str(args["name"]).strip()
        task_hint = str(args.get("task_hint") or "").strip()
        loaded = await self._handle_skill_load(ctx, {"name": name, "file_path": "SKILL.md"})
        if loaded.is_error:
            return loaded
        prefix = f"Follow the loaded skill `{name}` strictly" + (f" for task: {task_hint}" if task_hint else "") + ".\n\n"
        loaded.model_output = prefix + loaded.model_output
        return loaded

    async def _handle_skill_manage(self, ctx: ToolExecutionContext, args: dict[str, Any]) -> ToolResult:
        action = str(args.get("action", "list"))
        if action == "list":
            return ToolResult(
                model_output=self.build_catalog_markdown(),
                structured_output={
                    "installed": sorted(self.packages.keys()),
                    "rejected": dict(self.rejected),
                },
            )
        if action == "refresh":
            self.scan_skills()
            return ToolResult(
                model_output=f"Rescanned skills: {len(self.packages)} loaded, {len(self.rejected)} rejected.",
                structured_output={"loaded": sorted(self.packages.keys()), "rejected": dict(self.rejected)},
            )
        if action == "create":
            sname = re.sub(r"[^a-zA-Z0-9._-]", "_", str(args.get("name", "")).strip())
            content = str(args.get("content", "")).strip()
            if not sname or not content:
                return ToolResult(
                    model_output="Both 'name' and 'content' are required to create a skill.",
                    is_error=True,
                    error_code="INVALID_ARGS",
                )
            user_root = self.settings.skills.user_roots[0]
            target_dir = user_root / sname
            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / "SKILL.md").write_text(content, encoding="utf-8")
            self.scan_skills()
            return ToolResult(
                model_output=f"Created user skill '{sname}' and locked read-only snapshot.",
                structured_output={"name": sname, "loaded": sname in self.packages},
            )
        return ToolResult(model_output=f"Unknown action: {action}", is_error=True, error_code="INVALID_ACTION")
