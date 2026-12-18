"""Unit tests for Batch 1D `af e2e init` scaffolding and shared JSON Schema / golden fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from agentforge.cli.app import app
from agentforge.e2e.scaffold import (
    DEFAULT_CORE_PACKAGE_NAME,
    DEFAULT_CORE_PACKAGE_SPEC,
    detect_package_manager,
    scaffold_e2e_repo,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_CORE_ROOT = REPO_ROOT / "packages" / "e2e-core"


def test_shared_json_schemas_and_golden_fixtures_are_consistent() -> None:
    report_schema = json.loads(
        (E2E_CORE_ROOT / "schemas" / "report-summary.v1.schema.json").read_text(encoding="utf-8")
    )
    manifest_schema = json.loads(
        (E2E_CORE_ROOT / "schemas" / "acceptance-manifest.v1.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert report_schema["properties"]["schema_version"]["const"] == "1.0"
    assert manifest_schema["properties"]["schema_version"]["const"] == "1.0"

    golden_dir = E2E_CORE_ROOT / "fixtures" / "golden"
    manifest = json.loads((golden_dir / "acceptance-manifest.v1.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "1.0"
    assert len(manifest["required_case_ids"]) >= 1

    for filename in ("summary-passed.v1.json", "summary-failed-retry.v1.json"):
        data = json.loads((golden_dir / filename).read_text(encoding="utf-8"))
        assert data["schema_version"] == "1.0"
        counts = data["counts"]
        assert counts["total"] == (
            counts["passed"] + counts["failed"] + counts["skipped"] + counts["error"]
        )


def test_detect_package_manager(tmp_path: Path) -> None:
    assert detect_package_manager(tmp_path) == "npm"
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    assert detect_package_manager(tmp_path) == "pnpm"
    (tmp_path / "yarn.lock").write_text("", encoding="utf-8")
    assert detect_package_manager(tmp_path) == "yarn"


def test_scaffold_dry_run_makes_zero_disk_changes(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo-web"}), encoding="utf-8")
    res = scaffold_e2e_repo(tmp_path, dry_run=True)
    assert res.dry_run is True
    assert not (tmp_path / "e2e").exists()
    pkg = json.loads((tmp_path / "package.json").read_text(encoding="utf-8"))
    assert "scripts" not in pkg


def test_scaffold_is_idempotent_and_preserves_custom_scripts_and_files(tmp_path: Path) -> None:
    (tmp_path / "yarn.lock").write_text("", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "demo-web",
                "scripts": {"test:e2e:req": "custom-e2e-cmd"},
            }
        ),
        encoding="utf-8",
    )

    first = scaffold_e2e_repo(tmp_path, core_spec=DEFAULT_CORE_PACKAGE_SPEC)
    assert first.package_manager == "yarn"
    assert (tmp_path / "e2e" / "nodes" / "index.mjs").exists()
    assert (tmp_path / "e2e" / "specs" / "regression" / "example.spec.yaml").exists()

    pkg = json.loads((tmp_path / "package.json").read_text(encoding="utf-8"))
    # Existing script must NOT be overwritten
    assert pkg["scripts"]["test:e2e:req"] == "custom-e2e-cmd"
    assert "test:e2e:p0" in pkg["scripts"]
    assert pkg["scripts"]["e2e:spec"] == "af-e2e spec --nodes-module e2e/nodes/index.mjs"
    assert pkg["devDependencies"][DEFAULT_CORE_PACKAGE_NAME] == DEFAULT_CORE_PACKAGE_SPEC

    # Modify a generated template file, then re-run without --force -> must skip
    readme = tmp_path / "e2e" / "README.md"
    readme.write_text("# Custom Team E2E Doc\n", encoding="utf-8")
    second = scaffold_e2e_repo(tmp_path, core_spec=DEFAULT_CORE_PACKAGE_SPEC)
    assert readme.read_text(encoding="utf-8") == "# Custom Team E2E Doc\n"
    assert all(act.action == "skip" for act in second.actions)

    # Re-run with --force -> overwrites template file, still preserves custom package.json script
    forced = scaffold_e2e_repo(tmp_path, force=True, core_spec=DEFAULT_CORE_PACKAGE_SPEC)
    assert any(act.path == "e2e/README.md" and act.action == "update" for act in forced.actions)
    assert json.loads((tmp_path / "package.json").read_text(encoding="utf-8"))["scripts"][
        "test:e2e:req"
    ] == "custom-e2e-cmd"


def test_scaffold_rejects_developer_machine_absolute_paths(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo-web"}), encoding="utf-8")
    for bad_spec in (
        "file:/Users/alice/AgentForge/packages/e2e-core",
        "link:/home/bob/AgentForge/packages/e2e-core",
        "/opt/AgentForge/packages/e2e-core",
        "file:C:\\Users\\alice\\AgentForge\\packages\\e2e-core",
    ):
        with pytest.raises(ValueError, match="absolute path"):
            scaffold_e2e_repo(tmp_path, core_spec=bad_spec)


def test_scaffold_protects_existing_project_e2e_in_agentforge_config(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo-web"}), encoding="utf-8")
    cfg_dir = tmp_path / ".agentforge"
    cfg_dir.mkdir()
    cfg_path = cfg_dir / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "project": {"e2e": ["yarn", "custom:stage3:e2e"]},
                "test_file_patterns": ["tests/**"],
            }
        ),
        encoding="utf-8",
    )

    res = scaffold_e2e_repo(tmp_path)
    assert any("project.e2e" in w for w in res.warnings)
    updated = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert updated["project"]["e2e"] == ["yarn", "custom:stage3:e2e"]
    assert "e2e/**" in updated["test_file_patterns"]


def test_cli_af_e2e_init_invocation(tmp_path: Path) -> None:
    package = tmp_path / "package.json"
    original = b'{ "name": "cli-demo" }\n'
    package.write_bytes(original)
    runner = CliRunner()
    args = ["e2e", "init", "--repo", str(tmp_path)]
    res = runner.invoke(app, args)
    assert res.exit_code == 0, res.output
    assert (tmp_path / "e2e" / "nodes" / "index.mjs").exists()
    assert package.read_bytes() == original

    res = runner.invoke(app, [*args, "--core-spec", "^0.2.0"])
    assert res.exit_code == 0, res.output
    assert json.loads(package.read_bytes())["devDependencies"][DEFAULT_CORE_PACKAGE_NAME] == "^0.2.0"


def test_default_scaffold_keeps_business_dependencies_unchanged(tmp_path: Path):
    package = tmp_path / "package.json"
    package.write_text('{"name": "business"}\n', encoding="utf-8")
    scaffold_e2e_repo(tmp_path)
    assert package.read_text(encoding="utf-8") == '{"name": "business"}\n'
    assert (tmp_path / "e2e" / "nodes" / "index.mjs").is_file()
