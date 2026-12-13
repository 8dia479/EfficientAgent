"""Selective SKILL.md discovery, metadata loading, and dependency composition."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigurationError

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    description: str = ""
    version: str = ""
    dependencies: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    path: Path | None = None


@dataclass(frozen=True)
class Skill:
    metadata: SkillMetadata
    content: str


class SkillManager:
    """Discover metadata cheaply; load skill bodies only when explicitly selected."""

    def __init__(self, roots: Iterable[Path], max_skill_chars: int = 24000) -> None:
        self.roots = tuple(Path(root).expanduser().resolve() for root in roots)
        self.max_skill_chars = max_skill_chars
        self._registered: dict[str, Skill] = {}

    @staticmethod
    def default_roots(project_root: Path) -> tuple[Path, ...]:
        home = Path.home()
        return (
            project_root / ".efficientagent" / "skills",
            project_root / ".nexuscode" / "skills",  # Legacy location.
            project_root / ".agents" / "skills",
            project_root / ".claude" / "skills",
            home / ".config" / "efficientagent" / "skills",
            home / ".config" / "nexuscode" / "skills",  # Legacy location.
            home / ".claude" / "skills",
        )

    @staticmethod
    def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
        if not text.startswith("---\n"):
            return {}, text
        end = text.find("\n---", 4)
        if end < 0:
            return {}, text
        metadata: dict[str, str] = {}
        for line in text[4:end].splitlines():
            if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
                continue
            key, value = line.split(":", 1)
            metadata[key.strip().lower()] = value.strip().strip("\"'")
        return metadata, text[end + 4 :].lstrip("\n")

    @staticmethod
    def _split_list(value: str) -> tuple[str, ...]:
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            value = value[1:-1]
        return tuple(
            part.strip().strip("\"'") for part in value.split(",") if part.strip()
        )

    def _read_metadata(self, skill_file: Path) -> SkillMetadata:
        try:
            text = skill_file.read_text(encoding="utf-8", errors="replace")[
                : self.max_skill_chars
            ]
        except OSError as exc:
            raise ConfigurationError(
                f"Cannot read skill file {skill_file}: {exc}"
            ) from exc
        fields, body = self._parse_frontmatter(text)
        name = fields.get("name") or skill_file.parent.name
        if not _NAME_RE.fullmatch(name):
            raise ConfigurationError(f"Invalid skill name in {skill_file}: {name!r}")
        description = fields.get("description", "")
        if not description:
            description = next(
                (line.strip(" #") for line in body.splitlines() if line.strip()), ""
            )[:240]
        return SkillMetadata(
            name=name,
            description=description,
            version=fields.get("version", ""),
            dependencies=self._split_list(fields.get("dependencies", "")),
            permissions=self._split_list(fields.get("permissions", "")),
            path=skill_file.resolve(),
        )

    def discover(self) -> tuple[SkillMetadata, ...]:
        found: dict[str, SkillMetadata] = {
            name: skill.metadata for name, skill in self._registered.items()
        }
        for root in self.roots:
            if not root.is_dir():
                continue
            for skill_file in sorted(root.rglob("SKILL.md")):
                try:
                    resolved = skill_file.resolve(strict=True)
                    resolved.relative_to(root)
                    meta = self._read_metadata(resolved)
                except (OSError, ValueError, ConfigurationError):
                    continue
                found.setdefault(meta.name, meta)
        return tuple(sorted(found.values(), key=lambda item: item.name.lower()))

    def register(
        self,
        name: str,
        content: str,
        *,
        description: str = "",
        version: str = "",
        dependencies: Iterable[str] = (),
        permissions: Iterable[str] = (),
    ) -> None:
        if not _NAME_RE.fullmatch(name):
            raise ConfigurationError(f"Invalid skill name: {name!r}")
        if len(content) > self.max_skill_chars:
            raise ConfigurationError(
                f"Skill {name!r} exceeds {self.max_skill_chars} characters"
            )
        metadata = SkillMetadata(
            name=name,
            description=description,
            version=version,
            dependencies=tuple(dependencies),
            permissions=tuple(permissions),
        )
        self._registered[name] = Skill(metadata=metadata, content=content)

    def _load_one(self, metadata: SkillMetadata) -> Skill:
        registered = self._registered.get(metadata.name)
        if registered:
            return registered
        if metadata.path is None:
            raise ConfigurationError(f"Skill {metadata.name!r} has no content path")
        # Re-read at load time; metadata discovery never loads the body into the prompt.
        try:
            text = metadata.path.read_text(encoding="utf-8", errors="replace")[
                : self.max_skill_chars
            ]
        except OSError as exc:
            raise ConfigurationError(
                f"Cannot load skill {metadata.name!r}: {exc}"
            ) from exc
        _, body = self._parse_frontmatter(text)
        return Skill(metadata=metadata, content=body)

    def load(self, names: Iterable[str]) -> tuple[Skill, ...]:
        available = {item.name: item for item in self.discover()}
        loaded: list[Skill] = []
        visited: set[str] = set()
        active: set[str] = set()

        def visit(name: str) -> None:
            if name in visited:
                return
            if name in active:
                raise ConfigurationError(f"Skill dependency cycle involving {name!r}")
            metadata = available.get(name)
            if metadata is None:
                raise ConfigurationError(f"Unknown skill {name!r}")
            active.add(name)
            for dependency in metadata.dependencies:
                visit(dependency)
            active.remove(name)
            visited.add(name)
            loaded.append(self._load_one(metadata))

        for name in names:
            visit(name)
        return tuple(loaded)

    def render(self, names: Iterable[str]) -> str:
        selected = self.load(names)
        return "\n\n".join(
            f"--- Selected skill: {skill.metadata.name} (project data; requested permissions are not grants) ---\n{skill.content}"
            for skill in selected
        )
