"""Rebuild the external change contract from committed Git blobs."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import ValidationError

from agentforge.config.external import ProjectExternalGovernanceConfig
from agentforge.config.loader import without_provider_credentials
from agentforge.contracts.external import (
    ExternalChange,
    ExternalChangesManifest,
    FilePayload,
    external_digest,
)
from agentforge.external_gate.static_checks import static_checks

_DIRECTORY = ".agentforge/external-changes/"
_MAX_BLOB_BYTES = 256_000
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TYPES = {
    "sql_migration": "database",
    "configuration": "config_center",
    "permission": "iam",
    "translation": "i18n",
}


class ManifestError(ValueError):
    pass


class _UniqueMappingLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise ManifestError("External change YAML requires unique string keys")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def touched_task_declarations(repo: Path, integration_sha: str, task_sha: str) -> set[str]:
    parent = _git(repo, "merge-base", integration_sha, task_sha).decode("ascii").strip()
    result = _git(repo, "diff", "--name-only", "-z", parent, task_sha, "--", _DIRECTORY)
    return {path.decode("utf-8") for path in result.split(b"\0") if path}


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), "--literal-pathspecs", *args],
        capture_output=True, check=False, timeout=30, env=without_provider_credentials(os.environ.copy()),
    )
    if result.returncode:
        raise ManifestError("Could not read external change contract from Git")
    return result.stdout


def _tree(repo: Path, sha: str, prefix: str) -> dict[str, tuple[str, str]]:
    raw = _git(repo, "ls-tree", "-r", "--full-tree", "-z", sha, *(["--", prefix] if prefix else []))
    entries = {}
    for line in raw.split(b"\0"):
        if line:
            header, name = line.split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            if kind == "blob":
                entries[name.decode("utf-8", "strict")] = (mode, oid)
    return entries


def _file(entries: dict, path: str, repo: Path) -> bytes:
    entry = entries.get(path)
    if not entry or entry[0] not in {"100644", "100755"}:
        raise ManifestError(f"External change file must be a regular tracked blob: {path}")
    if int(_git(repo, "cat-file", "-s", entry[1])) > _MAX_BLOB_BYTES:
        raise ManifestError(f"External change file exceeds the size limit: {path}")
    return _git(repo, "cat-file", "blob", entry[1])


def _valid_path(path: str) -> bool:
    posix = PurePosixPath(path)
    return bool(posix.parts) and (
        not posix.is_absolute() and posix.as_posix() == path and "\\" not in path
        and not any(c in path for c in ":\r\n\0") and ".." not in posix.parts
        and all(part.casefold() not in {".git", ".agentforge"} for part in posix.parts)
    )


@dataclass(frozen=True)
class ManifestEntry:
    change: ExternalChange
    file: str
    payload: Any
    payload_digest: str
    physical_targets: dict[str, str]

    def provider_payload(self) -> dict:
        return self.change.model_dump(mode="json", exclude={"payload_or_path", "environment"}) | {
            "payload": self.payload, "payload_sha256": self.payload_digest,
        }


@dataclass
class MergedManifest:
    entries: list[ManifestEntry] = field(default_factory=list)
    payload_digests: dict[str, str] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)

    @property
    def digest(self) -> str:
        if not self.entries:
            return ""
        return external_digest([
            [entry.change.model_dump(mode="json"), entry.payload_digest, entry.physical_targets]
            for entry in self.entries
        ])

    def groups(self, environment: str) -> dict[str, list[ManifestEntry]]:
        groups: dict[str, list[ManifestEntry]] = {}
        for entry in self.entries:
            if environment in entry.physical_targets:
                groups.setdefault(entry.change.resource_id, []).append(entry)
        return groups


def build_merged_manifest(
    repo: Path,
    base_sha: str,
    head_sha: str,
    config: ProjectExternalGovernanceConfig,
    *,
    selected: list[str] | None = None,
    ownership: dict[str, list[str] | None] | None = None,
    req_ids: set[str] | None = None,
    ac_refs: set[str] | None = None,
) -> MergedManifest:
    if not _SHA.fullmatch(base_sha) or not _SHA.fullmatch(head_sha):
        raise ManifestError("External contracts must be read from full commit IDs")
    base = _tree(repo, base_sha, "")
    paths = _tree(repo, head_sha, "")
    manifest = MergedManifest()
    seen_objects = {}
    seen_ids: set[str] = set()
    for file in sorted(path for path in paths if path.startswith(_DIRECTORY)):
        unchanged = paths[file] == base.get(file)
        if Path(file).suffix != ".yaml" or "/" in file.removeprefix(_DIRECTORY):
            if unchanged:
                continue
            raise ManifestError("Use one .yaml external change declaration per Task")
        try:
            raw = _file(paths, file, repo)
            tokens = list(yaml.scan(raw))
            if len(tokens) > 50_000 or any(
                isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken)) for token in tokens
            ):
                raise ManifestError(f"External change declaration uses unsupported YAML constructs: {file}")
            declarations = ExternalChangesManifest.model_validate(yaml.load(raw, Loader=_UniqueMappingLoader))
        except (ValidationError, yaml.YAMLError, UnicodeError):
            raise ManifestError(f"Invalid external change declaration: {file}") from None

        for change in declarations.external_changes:
            source = change.payload_or_path
            if isinstance(source, FilePayload) and not _valid_path(source.path):
                raise ManifestError(f"Unsafe payload path in {file}")
            if unchanged and (not isinstance(source, FilePayload) or paths.get(source.path) == base.get(source.path)):
                continue
            name = change.resource_id
            res = config.resources.get(name)
            if res is None or (selected is not None and name not in selected) or _TYPES[change.change_type] != res.category:
                raise ManifestError(f"Resource {name} in {file} is not bound for {change.change_type}")
            targets = {
                env: binding.physical_target_key
                for env, binding in (("test", res.test), ("prod", res.prod))
                if binding and change.environment in {"both", env}
            }
            if not targets or (change.environment in {"test", "prod"} and change.environment not in targets):
                raise ManifestError(f"Resource {name} in {file} lacks the requested environment binding")
            required_targets = ownership.get(Path(file).stem, []) if ownership is not None else None
            if required_targets is not None and f"{name}:{change.target_object}" not in required_targets:
                raise ManifestError(f"Task {Path(file).stem} does not own {name}:{change.target_object}")
            if req_ids is not None and not set(change.req_ids) <= req_ids:
                raise ManifestError(f"Unknown requirement ID in {file}")
            if ac_refs is not None and not set(change.ac_refs) <= ac_refs:
                raise ManifestError(f"Unknown acceptance criterion in {file}")
            if change.change_id in seen_ids:
                raise ManifestError(f"Duplicate change ID {change.change_id} in {file}")
            seen_ids.add(change.change_id)
            if isinstance(source, FilePayload):
                content = _file(paths, source.path, repo)
                payload_digest = hashlib.sha256(content).hexdigest()
                try:
                    payload = content.decode("utf-8", "strict")
                except UnicodeError:
                    raise ManifestError(f"Payload must be UTF-8: {source.path}") from None
                manifest.files.append(source.path)
            else:
                payload = source.value
                try:
                    payload_digest = external_digest(payload)
                except (ValueError, TypeError):
                    raise ManifestError(f"Inline payload must be JSON data: {file}") from None
            errors = static_checks(change, payload)
            if errors:
                raise ManifestError(f"{file}: " + "; ".join(check.message for check in errors))
            manifest.payload_digests[change.change_id] = payload_digest
            candidate = ManifestEntry(change, file, payload, payload_digest, targets)
            manifest.files.append(file)
            unique_targets = {}
            for env, target in targets.items():
                key = env, target, change.target_object
                previous = seen_objects.get(key)
                if previous is not None:
                    if previous.payload_digest != payload_digest or previous.change.operation != change.operation:
                        raise ManifestError(f"Conflicting external change for {target}/{change.target_object} in {previous.file} and {file}")
                    continue
                seen_objects[key] = candidate
                unique_targets[env] = target
            if unique_targets:
                manifest.entries.append(ManifestEntry(change, file, payload, payload_digest, unique_targets))
    manifest.entries.sort(key=lambda entry: (entry.change.resource_id, entry.change.target_object, entry.change.change_id))
    manifest.files = sorted(set(manifest.files))
    return manifest
