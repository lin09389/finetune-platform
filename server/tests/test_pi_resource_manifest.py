from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

import pytest

from server.agent_runtime.contracts import MAX_INLINE_TEXT_BYTES
from server.agent_runtime.resource_manifest import (
    MAX_CANONICAL_REFERENCE_BYTES,
    MAX_RESOURCE_ENTRIES,
    MAX_SINGLE_RESOURCE_BYTES,
    MAX_SINGLE_RESOURCE_TOKENS,
    MAX_TOTAL_RESOURCE_BYTES,
    MAX_TOTAL_RESOURCE_TOKENS,
    RESOURCE_MANIFEST_SCHEMA_VERSION,
    ResourceManifest,
    ResourceManifestError,
    build_trusted_resource_manifest,
    estimate_resource_tokens,
    select_resource_declarations,
)


def _session(
    workspace: Path, declarations: list[dict[str, object]]
) -> dict[str, object]:
    return {
        "project_path": str(workspace),
        "metadata": {
            "pi_adapter_facts": {
                "resources": {
                    "schemaVersion": RESOURCE_MANIFEST_SCHEMA_VERSION,
                    "resources": declarations,
                }
            }
        },
    }


def _declaration(
    kind: str,
    reference: str,
    *,
    precedence: int = 0,
    trust_origin: str = "workspace",
) -> dict[str, object]:
    return {
        "kind": kind,
        "canonicalReference": reference,
        "precedence": precedence,
        "trustOrigin": trust_origin,
    }


def _write(path: Path, content: str = "trusted resource\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")


def _directory_escape_link(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        if os.name != "nt":
            return False
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
            text=True,
        )
        return result.returncode == 0


def _build(workspace: Path, declarations: list[dict[str, object]]):
    return build_trusted_resource_manifest(_session(workspace, declarations))


def _assert_rejected(workspace: Path, declarations: list[dict[str, object]]) -> None:
    with pytest.raises(ResourceManifestError) as caught:
        _build(workspace, declarations)

    message = str(caught.value)
    assert str(workspace) not in message
    assert "super-secret" not in message
    assert "api-key" not in message


def test_builds_strict_manifest_with_stable_order_and_digest(tmp_path: Path) -> None:
    _write(tmp_path / "context" / "AGENTS.md", "context\n")
    _write(tmp_path / "prompts" / "review.md", "review {input}\n")
    _write(
        tmp_path / "skills" / "review" / "SKILL.md",
        "---\nname: review\ndescription: Review code\n---\n",
    )

    declarations = [
        _declaration("skill", "skills/review/SKILL.md", precedence=20),
        _declaration("template", "prompts/review.md", precedence=10),
        _declaration("context", "context/AGENTS.md", precedence=0),
    ]
    binding = _build(tmp_path, declarations)
    reversed_binding = _build(tmp_path, list(reversed(declarations)))

    assert [item.kind for item in binding.manifest.resources] == [
        "context",
        "template",
        "skill",
    ]
    assert binding.manifest.model_dump(
        by_alias=True
    ) == reversed_binding.manifest.model_dump(by_alias=True)
    assert binding.manifest.manifest_digest == reversed_binding.manifest.manifest_digest
    assert binding.manifest.total_byte_size == sum(
        item.byte_size for item in binding.manifest.resources
    )
    assert len(binding.manifest.manifest_digest) == 64
    assert all(len(item.digest) == 64 for item in binding.manifest.resources)


def test_resource_order_is_utf8_byte_lexicographic_for_non_bmp_references(
    tmp_path: Path,
) -> None:
    private_use = "\ue000.md"
    supplementary = "😀.md"
    _write(tmp_path / private_use, "private-use\n")
    _write(tmp_path / supplementary, "supplementary\n")

    binding = _build(
        tmp_path,
        [
            _declaration("context", supplementary, precedence=0),
            _declaration("context", private_use, precedence=0),
        ],
    )

    assert [item.canonical_reference for item in binding.manifest.resources] == [
        private_use,
        supplementary,
    ]


def test_manifest_golden_payload_matches_ts_wire_contract(tmp_path: Path) -> None:
    _write(tmp_path / "AGENTS.md", "context\n")
    _write(tmp_path / "append.md", "append\n")
    _write(tmp_path / "prompts" / "review.md", "review\n")
    platform = tmp_path / "platform"
    platform.mkdir()
    _write(platform / "append.md", "platform\n")

    binding = build_trusted_resource_manifest(
        _session(
            tmp_path,
            [
                _declaration("context", "AGENTS.md", precedence=0),
                _declaration("template", "prompts/review.md", precedence=20_000),
                _declaration("append_prompt", "append.md", precedence=30_000),
                _declaration(
                    "append_prompt",
                    "append.md",
                    precedence=30_100,
                    trust_origin="platform",
                ),
            ],
        ),
        platform_root=platform,
    )

    assert binding.manifest.manifest_digest == (
        "ae0a09f1b51e5e6c097e5fc498913d119b9b1541aab99e4cdafad1e358dd463b"
    )
    assert "workspaceRoot" not in binding.to_wire(include_private=False)


def test_workspace_metadata_path_mismatch_fails_closed(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    other_workspace = tmp_path / "other-workspace"
    _write(workspace / "AGENTS.md", "workspace\n")
    other_workspace.mkdir()
    session = _session(workspace, [_declaration("context", "AGENTS.md")])
    session["metadata"]["workspace"] = {"path": str(other_workspace)}  # type: ignore[index]

    with pytest.raises(ResourceManifestError):
        select_resource_declarations(session)


def test_workspace_selection_and_manifest_digest_are_scope_isolated(
    tmp_path: Path,
) -> None:
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    _write(workspace_a / "AGENTS.md", "workspace A\n")
    _write(workspace_b / "AGENTS.md", "workspace B\n")

    declarations_a = select_resource_declarations({"project_path": str(workspace_a)})
    declarations_b = select_resource_declarations({"project_path": str(workspace_b)})
    manifest_a = build_trusted_resource_manifest(
        _session(workspace_a, list(declarations_a))
    )
    manifest_b = build_trusted_resource_manifest(
        _session(workspace_b, list(declarations_b))
    )

    assert manifest_a.manifest.manifest_digest != manifest_b.manifest.manifest_digest
    assert (
        manifest_a.manifest.resources[0].digest
        != manifest_b.manifest.resources[0].digest
    )
    assert str(workspace_a.resolve()) not in repr(
        manifest_a.to_wire(include_private=False)
    )
    assert str(workspace_b.resolve()) not in repr(
        manifest_b.to_wire(include_private=False)
    )

    _write(workspace_a / "skills" / "review" / "SKILL.md", "---\nname: A\n---\n")
    next_turn = select_resource_declarations({"project_path": str(workspace_a)})
    assert any(item["kind"] == "skill" for item in next_turn)


def test_resource_budgets_are_conservative_and_frozen_to_inline_wire() -> None:
    assert MAX_SINGLE_RESOURCE_BYTES == 8 * 1024
    assert MAX_TOTAL_RESOURCE_BYTES == 32 * 1024
    assert MAX_SINGLE_RESOURCE_BYTES < MAX_INLINE_TEXT_BYTES
    assert MAX_TOTAL_RESOURCE_BYTES < MAX_INLINE_TEXT_BYTES
    assert MAX_CANONICAL_REFERENCE_BYTES == 256


def test_empty_manifest_is_valid_and_has_deterministic_digest(tmp_path: Path) -> None:
    first = _build(tmp_path, [])
    second = _build(tmp_path, [])

    assert first.manifest.schema_version == RESOURCE_MANIFEST_SCHEMA_VERSION
    assert first.manifest.resources == ()
    assert first.manifest.total_byte_size == 0
    assert first.manifest.manifest_digest == second.manifest.manifest_digest
    assert "workspaceRoot" not in first.to_wire(include_private=False)
    assert "workspaceRoot" not in first.to_wire(include_private=True)


def test_persisted_metadata_cannot_supply_a_platform_root(tmp_path: Path) -> None:
    _write(tmp_path / "append.md", "platform declaration\n")
    session = _session(
        tmp_path, [_declaration("append_prompt", "append.md", trust_origin="platform")]
    )
    resource_facts = session["metadata"]["pi_adapter_facts"]["resources"]  # type: ignore[index]
    resource_facts["platformRoot"] = str(tmp_path)  # type: ignore[index]

    with pytest.raises(ResourceManifestError):
        build_trusted_resource_manifest(session)


def test_manifest_models_forbid_extra_fields() -> None:
    with pytest.raises(ValueError):
        ResourceManifest.model_validate(
            {
                "schemaVersion": RESOURCE_MANIFEST_SCHEMA_VERSION,
                "resources": [],
                "totalByteSize": 0,
                "manifestDigest": "0" * 64,
                "unexpected": "must be rejected",
            }
        )


@pytest.mark.parametrize(
    "reference",
    [
        "../outside.md",
        "nested/../../outside.md",
        "..\\outside.md",
        "C:/outside.md",
        "/outside.md",
        "",
    ],
)
def test_rejects_traversal_and_absolute_references(
    tmp_path: Path, reference: str
) -> None:
    _assert_rejected(tmp_path, [_declaration("context", reference)])


def test_rejects_symlink_escape(tmp_path: Path) -> None:
    outside = Path(
        tempfile.mkdtemp(prefix=f"{tmp_path.name}-outside-", dir=tmp_path.parent)
    )
    _write(outside / "secret.md", "super-secret\n")
    link = tmp_path / "linked"
    if not _directory_escape_link(link, outside):
        shutil.rmtree(outside, ignore_errors=True)
        pytest.skip("directory link creation is unavailable")

    try:
        _assert_rejected(tmp_path, [_declaration("context", "linked/secret.md")])
    finally:
        with suppress(OSError):
            link.rmdir()
        shutil.rmtree(outside, ignore_errors=True)


@pytest.mark.parametrize(
    "reference",
    [
        ".env",
        ".env.production",
        "credentials.json",
        "private/auth.json",
        "keys/server.pem",
        "id_ed25519",
        "api-key.md",
    ],
)
def test_rejects_hidden_credential_references(tmp_path: Path, reference: str) -> None:
    _write(tmp_path / reference, "super-secret\n")
    _assert_rejected(tmp_path, [_declaration("context", reference)])


@pytest.mark.parametrize(
    "reference", ["script.py", "tool.exe", "native.node", "run.sh"]
)
def test_rejects_executable_resources(tmp_path: Path, reference: str) -> None:
    _write(tmp_path / reference)
    _assert_rejected(tmp_path, [_declaration("context", reference)])


def test_rejects_executable_bit(tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    _write(target)
    target.chmod(target.stat().st_mode | 0o111)
    if not target.stat().st_mode & 0o111:
        pytest.skip("the current filesystem does not expose executable mode bits")

    _assert_rejected(tmp_path, [_declaration("context", "notes.md")])


def test_rejects_unknown_kind_and_schema_version(tmp_path: Path) -> None:
    _write(tmp_path / "resource.md")
    _assert_rejected(tmp_path, [_declaration("unknown", "resource.md")])

    bad_session = _session(tmp_path, [_declaration("context", "resource.md")])
    facts = bad_session["metadata"]["pi_adapter_facts"]  # type: ignore[index]
    facts["resources"]["schemaVersion"] = "platform.resource-manifest.v2"  # type: ignore[index]
    with pytest.raises(ResourceManifestError):
        build_trusted_resource_manifest(bad_session)


def test_rejects_duplicate_resource_identity(tmp_path: Path) -> None:
    _write(tmp_path / "resource.md")
    declarations = [
        _declaration("context", "resource.md", precedence=1),
        _declaration("context", "resource.md", precedence=2),
    ]
    _assert_rejected(tmp_path, declarations)


def test_rejects_invalid_utf8(tmp_path: Path) -> None:
    target = tmp_path / "invalid.md"
    target.write_bytes(b"valid prefix\xff")

    _assert_rejected(tmp_path, [_declaration("context", "invalid.md")])


def test_rejects_credential_content_even_in_a_markdown_resource(tmp_path: Path) -> None:
    _write(tmp_path / "notes.md", "api_key=super-secret\n")

    _assert_rejected(tmp_path, [_declaration("context", "notes.md")])


def test_rejects_single_file_size_limit(tmp_path: Path) -> None:
    target = tmp_path / "large.md"
    target.write_bytes(b"x" * (MAX_SINGLE_RESOURCE_BYTES + 1))

    _assert_rejected(tmp_path, [_declaration("context", "large.md")])


def test_rejects_total_size_limit(tmp_path: Path) -> None:
    per_file = min(MAX_SINGLE_RESOURCE_BYTES, MAX_TOTAL_RESOURCE_BYTES // 4 + 1)
    declarations: list[dict[str, object]] = []
    count = MAX_TOTAL_RESOURCE_BYTES // per_file + 1
    for index in range(count):
        reference = f"resources/{index}.md"
        (tmp_path / reference).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / reference).write_bytes(b"x" * per_file)
        declarations.append(_declaration("context", reference, precedence=index))

    _assert_rejected(tmp_path, declarations)


def test_canonical_reference_uses_utf8_byte_length_limit(tmp_path: Path) -> None:
    accepted = f"{'😀' * 60}.md"
    _write(tmp_path / accepted, "accepted\n")
    binding = _build(tmp_path, [_declaration("context", accepted)])
    assert binding.manifest.resources[0].canonical_reference == accepted
    assert len(accepted.encode("utf-8")) <= MAX_CANONICAL_REFERENCE_BYTES

    rejected = f"{'😀' * 70}.md"
    _write(tmp_path / rejected, "rejected\n")
    assert len(rejected.encode("utf-8")) > MAX_CANONICAL_REFERENCE_BYTES
    _assert_rejected(tmp_path, [_declaration("context", rejected)])


def test_rejects_entry_count_limit(tmp_path: Path) -> None:
    declarations: list[dict[str, object]] = []
    for index in range(MAX_RESOURCE_ENTRIES + 1):
        reference = f"resources/{index}.md"
        _write(tmp_path / reference, "x")
        declarations.append(_declaration("context", reference, precedence=index))

    _assert_rejected(tmp_path, declarations)


def test_rejects_declared_digest_or_size_and_preserves_safe_wire(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "resource.md", "content\n")
    declaration = _declaration("context", "resource.md")
    declaration["digest"] = "0" * 64
    declaration["byteSize"] = 999

    _assert_rejected(tmp_path, [declaration])

    binding = _build(tmp_path, [_declaration("context", "resource.md")])
    private_wire = binding.to_wire(include_private=True)
    safe_wire = binding.to_wire(include_private=False)
    assert private_wire["workspaceRoot"] == str(tmp_path.resolve())
    assert "workspaceRoot" not in safe_wire
    assert "platformRoot" not in safe_wire
    assert str(tmp_path.resolve()) not in repr(safe_wire)


def test_rejects_platform_root_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    platform = tmp_path / "platform"
    workspace.mkdir()
    platform.mkdir()
    outside = platform.parent / f"{platform.name}-outside"
    outside.mkdir()
    _write(outside / "outside.md", "outside\n")
    link = platform / "link"
    if not _directory_escape_link(link, outside):
        shutil.rmtree(outside, ignore_errors=True)
        pytest.skip("directory link creation is unavailable")

    session = _session(
        workspace,
        [_declaration("append_prompt", "link/outside.md", trust_origin="platform")],
    )
    try:
        with pytest.raises(ResourceManifestError):
            build_trusted_resource_manifest(session, platform_root=platform)
    finally:
        with suppress(OSError):
            link.rmdir()
        shutil.rmtree(outside, ignore_errors=True)


def test_rejects_skill_reference_escape(tmp_path: Path) -> None:
    skill = tmp_path / "skills" / "review" / "SKILL.md"
    _write(
        skill,
        "---\nname: review\ndescription: review\n---\n[outside](../../../super-secret.md)\n",
    )
    _assert_rejected(tmp_path, [_declaration("skill", "skills/review/SKILL.md")])


def test_rejects_noncanonical_backslash_and_dot_segments(tmp_path: Path) -> None:
    _write(tmp_path / "resource.md")
    for reference in ("./resource.md", "folder//resource.md", "folder/./resource.md"):
        _assert_rejected(tmp_path, [_declaration("context", reference)])


def test_population_selects_workspace_root_and_explicit_resource_directories(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "AGENTS.md", "root\n")
    _write(tmp_path / "src" / "AGENTS.md", "nested\n")
    _write(tmp_path / "skills" / "review" / "SKILL.md", "---\nname: review\n---\n")
    _write(tmp_path / "prompts" / "review.md", "---\ndescription: review\n---\n")
    _write(tmp_path / "append.md", "ordinary root append must not load\n")
    _write(tmp_path / "append-prompt.md", "ordinary root append-prompt must not load\n")
    _write(tmp_path / "policy.md", "ordinary root policy must not load\n")
    _write(tmp_path / "append-prompts" / "approved.md", "Use approved tools.\n")
    _write(tmp_path / "policies" / "rules.md", "Use only reviewed policies.\n")
    _write(tmp_path / "node_modules" / "AGENTS.md", "must not load\n")
    _write(tmp_path / ".git" / "AGENTS.md", "must not load\n")

    declarations = select_resource_declarations(
        {"project_path": str(tmp_path), "metadata": {}}
    )

    assert [
        (item["kind"], item["canonicalReference"], item["precedence"])
        for item in declarations
    ] == [
        ("context", "AGENTS.md", 0),
        ("skill", "skills/review/SKILL.md", 10_000),
        ("template", "prompts/review.md", 20_000),
        ("append_prompt", "append-prompts/approved.md", 30_000),
        ("append_prompt", "policies/rules.md", 30_000),
    ]


def test_population_platform_resources_are_fixed_root_and_directory_names(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    platform = tmp_path / "platform"
    workspace.mkdir()
    platform.mkdir()
    _write(workspace / "AGENTS.md", "workspace\n")
    _write(workspace / "policy.md", "ordinary root policy must not load\n")
    _write(platform / "context" / "safety.md", "platform context\n")
    _write(platform / "prompts" / "review.md", "---\ndescription: review\n---\n")
    _write(platform / "policy.md", "ordinary platform policy must not load\n")
    _write(platform / "append-prompts" / "policy.md", "platform policy\n")
    _write(
        platform / "skills" / "review" / "SKILL.md", "---\nname: platform-review\n---\n"
    )
    _write(platform / "unlisted" / "not-a-resource.md", "must not load\n")

    declarations = select_resource_declarations(
        {"project_path": str(workspace), "metadata": {"enabled_skill_sources": []}},
        platform_root=platform,
    )

    assert [
        (item["kind"], item["canonicalReference"], item["trustOrigin"])
        for item in declarations
    ] == [
        ("context", "AGENTS.md", "workspace"),
        ("context", "context/safety.md", "platform"),
        ("skill", "skills/review/SKILL.md", "platform"),
        ("template", "prompts/review.md", "platform"),
        ("append_prompt", "append-prompts/policy.md", "platform"),
    ]


def test_token_budget_uses_utf8_byte_count_as_a_safe_upper_bound(
    tmp_path: Path,
) -> None:
    assert estimate_resource_tokens(b"") == 0
    assert estimate_resource_tokens(b"x") == 1
    assert estimate_resource_tokens(b"x" * 4) == 4
    assert estimate_resource_tokens(b"x" * 5) == 5
    assert MAX_SINGLE_RESOURCE_TOKENS == 2_048
    assert MAX_TOTAL_RESOURCE_TOKENS == 8_192
    target = tmp_path / "high-entropy-ascii.md"
    target.write_bytes(b"0123456789abcdef" * ((MAX_SINGLE_RESOURCE_TOKENS // 16) + 1))
    assert estimate_resource_tokens(target.read_bytes()) > MAX_SINGLE_RESOURCE_TOKENS
    _assert_rejected(tmp_path, [_declaration("context", "high-entropy-ascii.md")])
