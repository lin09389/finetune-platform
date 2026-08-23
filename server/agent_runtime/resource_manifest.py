"""Strict, Python-authoritative resource facts for the Pi coding-agent host.

The manifest contains only redacted resource descriptors.  File contents are
read and hashed by this module before a private local-runtime binding is
created; the Electron loader repeats those checks immediately before SDK
composition.  No caller-provided digest, size, or host path is trusted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

RESOURCE_MANIFEST_SCHEMA_VERSION = "platform.resource-manifest.v1"
RESOURCE_KINDS = frozenset({"context", "append_prompt", "template", "skill"})
RESOURCE_TRUST_ORIGINS = frozenset({"workspace", "platform"})
MAX_RESOURCE_ENTRIES = 128
MAX_SINGLE_RESOURCE_BYTES = 8 * 1024
MAX_TOTAL_RESOURCE_BYTES = 32 * 1024
MAX_SINGLE_RESOURCE_TOKENS = MAX_SINGLE_RESOURCE_BYTES // 4
MAX_TOTAL_RESOURCE_TOKENS = MAX_TOTAL_RESOURCE_BYTES // 4
MAX_CANONICAL_REFERENCE_BYTES = 256
MAX_PRECEDENCE = 1_000_000
MAX_RESOURCE_DISCOVERY_DEPTH = 8
MAX_RESOURCE_DISCOVERY_DIRECTORIES = 512

_WORKSPACE_CONTEXT_PRECEDENCE = 0
_WORKSPACE_SKILL_PRECEDENCE = 10_000
_WORKSPACE_TEMPLATE_PRECEDENCE = 20_000
_WORKSPACE_APPEND_PRECEDENCE = 30_000
_PLATFORM_CONTEXT_PRECEDENCE = 100
_PLATFORM_SKILL_PRECEDENCE = 10_100
_PLATFORM_TEMPLATE_PRECEDENCE = 20_100
_PLATFORM_APPEND_PRECEDENCE = 30_100
_SKILL_SOURCE_ALIASES = frozenset(
    {"skills", "workspace", "project", "/skills/workspace/", "/skills/project/"}
)
_RESOURCE_SCAN_SKIP_DIRECTORIES = frozenset(
    {".git", ".pi", ".agents", ".deepagents", "node_modules", "dist", "build"}
)
_PLATFORM_CONTEXT_DIRECTORIES = ("context",)
_PLATFORM_TEMPLATE_DIRECTORIES = ("prompts", "templates")
_PLATFORM_APPEND_DIRECTORIES = ("append-prompts", "policies")
_WORKSPACE_TEMPLATE_DIRECTORIES = ("prompts", "templates")
_WORKSPACE_APPEND_DIRECTORIES = ("append-prompts", "policies")
_ROOT_APPEND_REFERENCES = ("append.md", "append-prompt.md", "policy.md")

_RESOURCE_DECLARATION_KEYS = frozenset(
    {"kind", "canonicalReference", "precedence", "trustOrigin"}
)
_RESOURCE_FACT_KEYS = frozenset({"schemaVersion", "resources"})
_SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "password",
        "provider_secret",
        "runtime_token",
        "secret",
        "secrets",
        "token",
    }
)
_CREDENTIAL_BASENAMES = frozenset(
    {
        "auth.json",
        "credentials.json",
        "credentials.yaml",
        "credentials.yml",
        "id_rsa",
        "id_ed25519",
        "known_hosts",
        "secrets.json",
    }
)
_EXECUTABLE_SUFFIXES = frozenset(
    {
        ".bat",
        ".cmd",
        ".com",
        ".dll",
        ".dylib",
        ".exe",
        ".msi",
        ".node",
        ".ps1",
        ".py",
        ".pyc",
        ".pyd",
        ".sh",
        ".so",
    }
)
_CREDENTIAL_SUFFIXES = frozenset({".key", ".p12", ".pem", ".pfx"})
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:")
_SKILL_REFERENCE = re.compile(
    r"(?:\]\(|(?:href|src)\s*=\s*[\"'])([^)\"']+)", re.IGNORECASE
)
_CREDENTIAL_CONTENT = re.compile(
    r"^\s*(?:api[_-]?key|authorization|bearer|password|provider[_-]?secret|runtime[_-]?token|secret|token)\s*[:=]",
    re.IGNORECASE | re.MULTILINE,
)


class ResourceManifestError(ValueError):
    """A resource declaration is not safe or does not match its facts."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class ResourceManifestEntry(_StrictModel):
    kind: Literal["context", "append_prompt", "template", "skill"]
    canonical_reference: str = Field(alias="canonicalReference")
    digest: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(alias="byteSize", ge=0)
    precedence: int = Field(ge=0, le=MAX_PRECEDENCE)
    trust_origin: Literal["workspace", "platform"] = Field(alias="trustOrigin")

    @model_validator(mode="after")
    def validate_digest(self) -> ResourceManifestEntry:
        if not re.fullmatch(r"[0-9a-f]{64}", self.digest):
            raise ValueError("resource digest is invalid")
        try:
            reference = _canonical_reference(self.canonical_reference)
            _check_reference_policy(reference)
        except (ResourceManifestError, UnicodeError) as exc:
            raise ValueError("resource reference is invalid") from exc
        if self.kind == "skill" and PurePosixPath(reference).name != "SKILL.md":
            raise ValueError("skill resource reference is invalid")
        return self


def _resource_tuple(value: object) -> object:
    return tuple(value) if isinstance(value, list) else value


class ResourceManifest(_StrictModel):
    schema_version: Literal["platform.resource-manifest.v1"] = Field(
        alias="schemaVersion"
    )
    resources: Annotated[
        tuple[ResourceManifestEntry, ...], BeforeValidator(_resource_tuple)
    ] = Field(default_factory=tuple)
    total_byte_size: int = Field(alias="totalByteSize", ge=0)
    manifest_digest: str = Field(alias="manifestDigest", min_length=64, max_length=64)

    @model_validator(mode="after")
    def validate_manifest(self) -> ResourceManifest:
        if len(self.resources) > MAX_RESOURCE_ENTRIES:
            raise ValueError("resource manifest has too many entries")
        if self.total_byte_size != sum(item.byte_size for item in self.resources):
            raise ValueError("resource manifest total size is invalid")
        if self.total_byte_size > MAX_TOTAL_RESOURCE_BYTES:
            raise ValueError("resource manifest is too large")
        if not re.fullmatch(r"[0-9a-f]{64}", self.manifest_digest):
            raise ValueError("resource manifest digest is invalid")
        seen: set[tuple[str, str]] = set()
        previous_order: tuple[int, str, str, bytes] | None = None
        for item in self.resources:
            if item.byte_size > MAX_SINGLE_RESOURCE_BYTES:
                raise ValueError("resource entry is too large")
            identity = (item.trust_origin, item.canonical_reference)
            if identity in seen:
                raise ValueError("resource manifest contains a duplicate resource")
            seen.add(identity)
            order = (
                item.precedence,
                item.trust_origin,
                item.kind,
                item.canonical_reference.encode("utf-8"),
            )
            if previous_order is not None and order < previous_order:
                raise ValueError("resource manifest order is invalid")
            previous_order = order
        if self.manifest_digest != compute_manifest_digest(self):
            raise ValueError("resource manifest digest does not match")
        return self


@dataclass(frozen=True, slots=True)
class TrustedResourceManifest:
    """Manifest plus private roots needed only by the authenticated Worker."""

    manifest: ResourceManifest
    workspace_root: Path
    platform_root: Path | None

    def to_safe_summary(self) -> dict[str, Any]:
        """Return the aggregate-only representation safe for durable output.

        Resource references, per-resource digests, sizes, and trust origins
        are private selection provenance.  The authenticated Worker receives
        the full manifest through :meth:`to_wire`, while journals and other
        durable/public projections receive only bounded aggregate facts.
        """
        kind_counts = {
            kind: sum(item.kind == kind for item in self.manifest.resources)
            for kind in ("context", "append_prompt", "template", "skill")
        }
        return {
            "schemaVersion": self.manifest.schema_version,
            "resourceCount": len(self.manifest.resources),
            "kindCounts": kind_counts,
            "totalByteSize": self.manifest.total_byte_size,
            "manifestDigest": self.manifest.manifest_digest,
        }

    def to_wire(self, *, include_private: bool) -> dict[str, Any]:
        if not include_private:
            return self.to_safe_summary()
        value = self.manifest.model_dump(mode="json", by_alias=True)
        # These fields are transported only in the authenticated local
        # Python -> Worker frame.  The provider persists a safe copy.
        if self.manifest.resources:
            value["workspaceRoot"] = str(self.workspace_root)
        if (
            self.manifest.resources
            and self.platform_root is not None
            and any(item.trust_origin == "platform" for item in self.manifest.resources)
        ):
            value["platformRoot"] = str(self.platform_root)
        return value


def _canonical_manifest_payload(manifest: ResourceManifest) -> dict[str, Any]:
    return {
        "schemaVersion": manifest.schema_version,
        "resources": [
            {
                "kind": item.kind,
                "canonicalReference": item.canonical_reference,
                "digest": item.digest,
                "byteSize": item.byte_size,
                "precedence": item.precedence,
                "trustOrigin": item.trust_origin,
            }
            for item in manifest.resources
        ],
        "totalByteSize": manifest.total_byte_size,
    }


def compute_manifest_digest(manifest: ResourceManifest) -> str:
    encoded = json.dumps(
        _canonical_manifest_payload(manifest),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _safe_error() -> ResourceManifestError:
    # Do not include declarations, paths, or parser details in a persisted or
    # public error.  The caller can log only this stable, non-sensitive code.
    return ResourceManifestError("Pi resource manifest is not safe")


def _mapping(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _assert_no_secret_fields(value: object) -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in _SECRET_FIELD_NAMES:
                raise _safe_error()
            _assert_no_secret_fields(nested)
    elif isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        for nested in value:
            _assert_no_secret_fields(nested)


def _exact(record: Mapping[str, Any], keys: frozenset[str]) -> dict[str, Any]:
    _assert_no_secret_fields(record)
    if set(record) != keys:
        raise _safe_error()
    return {str(key): value for key, value in record.items()}


def _workspace_root(session: Mapping[str, Any]) -> Path:
    metadata = _mapping(session.get("metadata")) or {}
    workspace = _mapping(metadata.get("workspace")) or {}
    raw = session.get("project_path")
    if not isinstance(raw, str) or not raw.strip():
        raw = workspace.get("path")
    if not isinstance(raw, str) or not raw.strip():
        raise _safe_error()
    try:
        root = _root(raw)
        declared_path = workspace.get("path")
        if declared_path is not None:
            if not isinstance(declared_path, str) or not declared_path.strip():
                raise OSError
            if _root(declared_path) != root:
                raise OSError
        return root
    except (OSError, RuntimeError, ValueError) as exc:
        raise _safe_error() from exc


def _root(value: str | os.PathLike[str]) -> Path:
    try:
        root = Path(value).resolve(strict=True)
        if not root.is_dir() or not root.is_absolute():
            raise OSError
        return root
    except (OSError, RuntimeError, ValueError) as exc:
        raise _safe_error() from exc


def _canonical_reference(value: object) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise _safe_error()
    try:
        if len(value.encode("utf-8")) > MAX_CANONICAL_REFERENCE_BYTES:
            raise _safe_error()
    except UnicodeError as exc:
        raise _safe_error() from exc
    if "\\" in value or value.startswith("/") or _WINDOWS_ABSOLUTE.match(value):
        raise _safe_error()
    if value.startswith("//") or ":" in value:
        raise _safe_error()
    parts = value.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise _safe_error()
    if str(PurePosixPath(*parts)) != value:
        raise _safe_error()
    return value


def _check_reference_policy(reference: str) -> None:
    segments = reference.split("/")
    for raw_segment in segments:
        segment = raw_segment.lower()
        if raw_segment.startswith("."):
            raise _safe_error()
        if segment in _CREDENTIAL_BASENAMES:
            raise _safe_error()
        if segment.startswith(".env") or "api-key" in segment or "apikey" in segment:
            raise _safe_error()
        if "secret" in segment or "credential" in segment or "password" in segment:
            raise _safe_error()
        suffix = Path(segment).suffix
        if suffix in _EXECUTABLE_SUFFIXES or suffix in _CREDENTIAL_SUFFIXES:
            raise _safe_error()


def _inside(candidate: Path, root: Path) -> bool:
    try:
        return os.path.commonpath((str(candidate), str(root))) == str(root)
    except (OSError, ValueError):
        return False


def _read_checked(path: Path, root: Path) -> tuple[bytes, Path]:
    try:
        resolved = path.resolve(strict=True)
        if not _inside(resolved, root) or not resolved.is_file():
            raise OSError
        mode = resolved.stat().st_mode
        if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
            raise OSError
        with resolved.open("rb") as handle:
            before = resolved.resolve(strict=True)
            data = handle.read(MAX_SINGLE_RESOURCE_BYTES + 1)
            descriptor_size = os.fstat(handle.fileno()).st_size
            after = resolved.resolve(strict=True)
        if before != after or before != resolved or descriptor_size != len(data):
            raise OSError
        if len(data) > MAX_SINGLE_RESOURCE_BYTES:
            raise OSError
        if estimate_resource_tokens(data) > MAX_SINGLE_RESOURCE_TOKENS:
            raise OSError
        content = data.decode("utf-8", errors="strict")
        if _CREDENTIAL_CONTENT.search(content):
            raise _safe_error()
        return data, resolved
    except (OSError, UnicodeError, RuntimeError, ValueError) as exc:
        raise _safe_error() from exc


def estimate_resource_tokens(data: bytes) -> int:
    """Return a deterministic conservative token-budget estimate.

    The runtime intentionally does not add a tokenizer dependency to the
    control plane. Four UTF-8 bytes per token is a stable lower-bound estimate
    used only as an admission cap; the byte limits remain the authoritative
    wire safety bound.
    """

    return max(1, (len(data) + 3) // 4)


def _validate_skill_references(content: str, skill_path: Path, root: Path) -> None:
    for raw_reference in _SKILL_REFERENCE.findall(content):
        reference = raw_reference.split("#", 1)[0].split("?", 1)[0].strip()
        if (
            not reference
            or reference.startswith(("/", "\\"))
            or _WINDOWS_ABSOLUTE.match(reference)
            or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", reference)
        ):
            raise _safe_error()
        candidate = (skill_path.parent / Path(reference)).resolve()
        if not _inside(candidate, root):
            raise _safe_error()


def _relative_reference(root: Path, path: Path) -> str:
    try:
        reference = path.relative_to(root).as_posix()
    except ValueError as exc:
        raise _safe_error() from exc
    return _canonical_reference(reference)


def _visible_directory(path: Path) -> bool:
    return (
        path.name not in _RESOURCE_SCAN_SKIP_DIRECTORIES
        and not path.name.startswith(".")
    )


def _iter_workspace_agents(root: Path) -> tuple[tuple[str, int], ...]:
    """Find only explicitly named AGENTS.md files in the Workspace tree.

    This is a narrow hierarchy walk, not a default-directory/resource scan:
    hidden and generated directories are skipped, symlink/reparse entries are
    never followed, and both depth and directory count are bounded.
    """

    found: list[tuple[str, int]] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        visited += 1
        if visited > MAX_RESOURCE_DISCOVERY_DIRECTORIES:
            raise _safe_error()
        try:
            children = sorted(
                current.iterdir(),
                key=lambda child: child.name.encode("utf-8", errors="surrogatepass"),
                reverse=True,
            )
        except (OSError, UnicodeError) as exc:
            raise _safe_error() from exc
        for child in children:
            try:
                if child.is_symlink():
                    continue
                if child.is_file() and child.name == "AGENTS.md":
                    found.append((_relative_reference(root, child), depth))
                elif (
                    depth < MAX_RESOURCE_DISCOVERY_DEPTH
                    and child.is_dir()
                    and _visible_directory(child)
                ):
                    stack.append((child, depth + 1))
            except OSError as exc:
                raise _safe_error() from exc
    return tuple(sorted(found, key=lambda item: (item[1], item[0].encode("utf-8"))))


def _iter_direct_files(
    root: Path, directories: Sequence[str], *, suffix: str = ".md"
) -> tuple[str, ...]:
    references: list[str] = []
    for directory in directories:
        candidate_dir = root / directory
        try:
            if not candidate_dir.exists():
                continue
            if candidate_dir.is_symlink() or not candidate_dir.is_dir():
                raise _safe_error()
            children = sorted(
                candidate_dir.iterdir(),
                key=lambda child: child.name.encode("utf-8", errors="surrogatepass"),
            )
        except (OSError, UnicodeError) as exc:
            raise _safe_error() from exc
        for child in children:
            try:
                if child.is_symlink():
                    raise _safe_error()
                if child.is_file() and child.suffix.lower() == suffix:
                    references.append(_relative_reference(root, child))
            except OSError as exc:
                raise _safe_error() from exc
    return tuple(references)


def _iter_skill_files(root: Path, directory: str = "skills") -> tuple[str, ...]:
    source = root / directory
    try:
        if not source.exists():
            return ()
        if source.is_symlink() or not source.is_dir():
            raise _safe_error()
        children = sorted(
            source.iterdir(),
            key=lambda child: child.name.encode("utf-8", errors="surrogatepass"),
        )
    except (OSError, UnicodeError) as exc:
        raise _safe_error() from exc
    references: list[str] = []
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
                continue
            skill_file = child / "SKILL.md"
            if skill_file.is_symlink():
                raise _safe_error()
            if skill_file.is_file():
                references.append(_relative_reference(root, skill_file))
        except OSError as exc:
            raise _safe_error() from exc
    return tuple(references)


def _declaration(
    kind: str, reference: str, precedence: int, trust_origin: str
) -> dict[str, Any]:
    return {
        "kind": kind,
        "canonicalReference": reference,
        "precedence": precedence,
        "trustOrigin": trust_origin,
    }


def _append_declarations(
    declarations: list[dict[str, Any]],
    *,
    root: Path,
    trust_origin: str,
    context_precedence: int,
    skill_precedence: int,
    template_precedence: int,
    append_precedence: int,
    context_directories: Sequence[str],
    template_directories: Sequence[str],
    append_directories: Sequence[str],
    include_workspace_hierarchy: bool,
) -> None:
    if include_workspace_hierarchy:
        for reference, depth in _iter_workspace_agents(root):
            declarations.append(
                _declaration(
                    "context", reference, context_precedence + depth, trust_origin
                )
            )
    else:
        root_agents = root / "AGENTS.md"
        if root_agents.exists():
            declarations.append(
                _declaration("context", "AGENTS.md", context_precedence, trust_origin)
            )
        for reference in _iter_direct_files(root, context_directories):
            declarations.append(
                _declaration("context", reference, context_precedence + 1, trust_origin)
            )
    for reference in _iter_skill_files(root):
        declarations.append(
            _declaration("skill", reference, skill_precedence, trust_origin)
        )
    for reference in _iter_direct_files(root, template_directories):
        declarations.append(
            _declaration("template", reference, template_precedence, trust_origin)
        )
    root_append = {
        reference
        for reference in _ROOT_APPEND_REFERENCES
        if (root / reference).is_file() and not (root / reference).is_symlink()
    }
    for reference in sorted(root_append, key=lambda value: value.encode("utf-8")):
        declarations.append(
            _declaration("append_prompt", reference, append_precedence, trust_origin)
        )
    for reference in _iter_direct_files(root, append_directories):
        declarations.append(
            _declaration("append_prompt", reference, append_precedence, trust_origin)
        )


def _enabled_workspace_skill_source(metadata: Mapping[str, Any]) -> bool:
    value = metadata.get("enabled_skill_sources")
    if value is None:
        return True
    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        raise _safe_error()
    normalized = [str(item).strip() for item in value if str(item).strip()]
    if any(item not in _SKILL_SOURCE_ALIASES for item in normalized):
        raise _safe_error()
    return bool(normalized)


def select_resource_declarations(
    session: Mapping[str, Any],
    *,
    platform_root: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Select bounded resource declarations from server-owned policy.

    Workspace discovery is limited to the named AGENTS hierarchy and explicit
    `skills`, `prompts`/`templates`, and append-policy directories. Platform
    discovery occurs only under the process-owned `platform_root` and the
    same fixed names. No caller path or arbitrary default directory is used.
    """

    workspace_root = _workspace_root(session)
    metadata = _mapping(session.get("metadata")) or {}
    declarations: list[dict[str, Any]] = []
    _append_declarations(
        declarations,
        root=workspace_root,
        trust_origin="workspace",
        context_precedence=_WORKSPACE_CONTEXT_PRECEDENCE,
        skill_precedence=_WORKSPACE_SKILL_PRECEDENCE,
        template_precedence=_WORKSPACE_TEMPLATE_PRECEDENCE,
        append_precedence=_WORKSPACE_APPEND_PRECEDENCE,
        context_directories=(),
        template_directories=_WORKSPACE_TEMPLATE_DIRECTORIES,
        append_directories=_WORKSPACE_APPEND_DIRECTORIES,
        include_workspace_hierarchy=True,
    )
    if not _enabled_workspace_skill_source(metadata):
        declarations = [item for item in declarations if item["kind"] != "skill"]

    if platform_root is not None:
        platform = _root(platform_root)
        _append_declarations(
            declarations,
            root=platform,
            trust_origin="platform",
            context_precedence=_PLATFORM_CONTEXT_PRECEDENCE,
            skill_precedence=_PLATFORM_SKILL_PRECEDENCE,
            template_precedence=_PLATFORM_TEMPLATE_PRECEDENCE,
            append_precedence=_PLATFORM_APPEND_PRECEDENCE,
            context_directories=_PLATFORM_CONTEXT_DIRECTORIES,
            template_directories=_PLATFORM_TEMPLATE_DIRECTORIES,
            append_directories=_PLATFORM_APPEND_DIRECTORIES,
            include_workspace_hierarchy=False,
        )
    if len(declarations) > MAX_RESOURCE_ENTRIES:
        raise _safe_error()
    return tuple(
        sorted(
            declarations,
            key=lambda item: (
                item["precedence"],
                item["trustOrigin"],
                item["kind"],
                str(item["canonicalReference"]).encode("utf-8"),
            ),
        )
    )


def default_platform_resource_root() -> Path | None:
    """Return the fixed, code-owned platform resource root when installed."""

    candidate = Path(__file__).resolve().parent / "resources"
    try:
        return candidate if candidate.is_dir() and not candidate.is_symlink() else None
    except OSError:
        return None


def _declared_resources(
    session: Mapping[str, Any], declarations: Sequence[Mapping[str, Any]] | None
) -> tuple[dict[str, Any], ...]:
    if declarations is not None:
        raw = declarations
        if not isinstance(raw, Sequence) or isinstance(raw, str | bytes | bytearray):
            raise _safe_error()
    else:
        metadata = _mapping(session.get("metadata")) or {}
        facts = _mapping(metadata.get("pi_adapter_facts")) or {}
        resource_facts = _mapping(facts.get("resources"))
        if resource_facts is None:
            raise _safe_error()
        resource_facts = _exact(resource_facts, _RESOURCE_FACT_KEYS)
        if resource_facts["schemaVersion"] != RESOURCE_MANIFEST_SCHEMA_VERSION:
            raise _safe_error()
        raw = resource_facts["resources"]
        if not isinstance(raw, list | tuple):
            raise _safe_error()
    if len(raw) > MAX_RESOURCE_ENTRIES:
        raise _safe_error()
    result: list[dict[str, Any]] = []
    for declaration in raw:
        record = _mapping(declaration)
        if record is None:
            raise _safe_error()
        result.append(_exact(record, _RESOURCE_DECLARATION_KEYS))
    return tuple(result)


def build_trusted_resource_manifest(
    session: Mapping[str, Any],
    *,
    declarations: Sequence[Mapping[str, Any]] | None = None,
    platform_root: str | os.PathLike[str] | None = None,
) -> TrustedResourceManifest:
    """Compile persisted declarations into a redacted, verified manifest."""

    try:
        _assert_no_secret_fields(session)
        workspace_root = _workspace_root(session)
        raw_resources = _declared_resources(session, declarations)
        platform_root_path = _root(platform_root) if platform_root is not None else None
        seen: set[tuple[str, str]] = set()
        entries: list[ResourceManifestEntry] = []
        total_size = 0
        total_tokens = 0
        for raw in raw_resources:
            kind = raw["kind"]
            origin = raw["trustOrigin"]
            if not isinstance(kind, str) or kind not in RESOURCE_KINDS:
                raise _safe_error()
            if not isinstance(origin, str) or origin not in RESOURCE_TRUST_ORIGINS:
                raise _safe_error()
            reference = _canonical_reference(raw["canonicalReference"])
            _check_reference_policy(reference)
            precedence = raw["precedence"]
            if (
                not isinstance(precedence, int)
                or isinstance(precedence, bool)
                or not 0 <= precedence <= MAX_PRECEDENCE
            ):
                raise _safe_error()
            if origin == "platform" and platform_root_path is None:
                raise _safe_error()
            root = workspace_root if origin == "workspace" else platform_root_path
            if root is None:
                raise _safe_error()
            candidate = root.joinpath(*reference.split("/"))
            if not _inside(candidate, root):
                raise _safe_error()
            if kind == "skill" and PurePosixPath(reference).name != "SKILL.md":
                raise _safe_error()
            identity = (origin, reference)
            if identity in seen:
                raise _safe_error()
            seen.add(identity)
            data, resolved = _read_checked(candidate, root)
            if kind == "skill":
                _validate_skill_references(data.decode("utf-8"), resolved, root)
            total_size += len(data)
            if total_size > MAX_TOTAL_RESOURCE_BYTES:
                raise _safe_error()
            total_tokens += estimate_resource_tokens(data)
            if total_tokens > MAX_TOTAL_RESOURCE_TOKENS:
                raise _safe_error()
            entries.append(
                ResourceManifestEntry(
                    kind=kind,
                    canonicalReference=reference,
                    digest=hashlib.sha256(data).hexdigest(),
                    byteSize=len(data),
                    precedence=precedence,
                    trustOrigin=origin,
                )
            )
        entries.sort(
            key=lambda item: (
                item.precedence,
                item.trust_origin,
                item.kind,
                item.canonical_reference.encode("utf-8"),
            )
        )
        # Build the model once with a deterministic digest.  The model's
        # after-validator independently checks the digest and aggregate facts.
        provisional = ResourceManifest.model_construct(
            schema_version=RESOURCE_MANIFEST_SCHEMA_VERSION,
            resources=tuple(entries),
            total_byte_size=total_size,
            manifest_digest="0" * 64,
        )
        manifest_digest = compute_manifest_digest(provisional)
        manifest = ResourceManifest(
            schemaVersion=RESOURCE_MANIFEST_SCHEMA_VERSION,
            resources=tuple(entries),
            totalByteSize=total_size,
            manifestDigest=manifest_digest,
        )
        return TrustedResourceManifest(manifest, workspace_root, platform_root_path)
    except ResourceManifestError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed without path leakage
        raise _safe_error() from exc


__all__ = [
    "MAX_RESOURCE_ENTRIES",
    "MAX_SINGLE_RESOURCE_BYTES",
    "MAX_TOTAL_RESOURCE_BYTES",
    "MAX_SINGLE_RESOURCE_TOKENS",
    "MAX_TOTAL_RESOURCE_TOKENS",
    "MAX_CANONICAL_REFERENCE_BYTES",
    "RESOURCE_KINDS",
    "RESOURCE_MANIFEST_SCHEMA_VERSION",
    "RESOURCE_TRUST_ORIGINS",
    "ResourceManifest",
    "ResourceManifestEntry",
    "ResourceManifestError",
    "TrustedResourceManifest",
    "build_trusted_resource_manifest",
    "compute_manifest_digest",
    "default_platform_resource_root",
    "estimate_resource_tokens",
    "select_resource_declarations",
]
