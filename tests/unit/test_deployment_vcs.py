"""Deployment phase 2: verify Git objects and PR identity, not command exit alone."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentforge.kernel import remote_git
from agentforge.requirements._repo_delivery import RequirementRepoDeliveryMixin
from agentforge.requirements._vcs import GitHubProvider, capability_for, verified_report_head

REMOTE = "https://github.com/example/project.git"


def _git(path: Path, *argv: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *argv],
        text=True, stderr=subprocess.DEVNULL,
    ).strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENTFORGE_GIT_ALLOWED_HOSTS", "github.com")
    monkeypatch.setenv("AGENTFORGE_MIN_FREE_BYTES", "0")
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "commit", "--allow-empty", "-m", "base")
    _git(path, "remote", "add", "origin", REMOTE)
    return path


def test_remote_policy_config_override_and_credential_scope(repo: Path, monkeypatch: pytest.MonkeyPatch):
    assert remote_git.canonical_remote("git@GitHub.com:example/project.git") == "ssh://git@github.com/example/project.git"
    assert remote_git.canonical_remote("https://GitHub.com:443/example/project.git") == REMOTE
    for url in ("file:///tmp/repo", "ext::sh -c x", "https://token@github.com/example/project",
                "https://github.com/example/project?token=x", "https://github.com:22/example/project",
                "https://gitHub.com.evil/example/project", "https://git\nhub.com/example/project"):
        with pytest.raises(ValueError):
            remote_git.canonical_remote(url)
    for branch in ("--force", "refs/../main", "main:other", "main.lock", "space bad"):
        with pytest.raises(ValueError):
            remote_git.branch_ref(branch)
    monkeypatch.setenv("GH_TOKEN", "fixture-value")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-model-value")
    assert "GH_TOKEN" not in remote_git._environment()
    authenticated = remote_git._environment(github_auth=True)
    assert authenticated["GH_TOKEN"] == "fixture-value" and "OPENAI_API_KEY" not in authenticated
    remote_git.validate_checkout(repo, REMOTE)
    for key, value in (
        ("remote.origin.pushurl", "https://elsewhere.invalid/project"),
        ("url.https://elsewhere.invalid/.insteadOf", "https://github.com/"),
        ("include.path", "malicious.conf"),
        ("core.sshCommand", "malicious"),
        ("http.proxy", "http://unknown.invalid"),
    ):
        _git(repo, "config", key, value)
        with pytest.raises(ValueError, match="unsafe local transport"):
            remote_git.validate_checkout(repo, REMOTE)
        # Avoid applying an injected include during normal fixture cleanup.
        subprocess.run(["git", "config", "--file", str(repo / ".git/config"), "--unset-all", key], check=True)
    _git(repo, "config", "--add", "remote.origin.url", REMOTE)
    with pytest.raises(ValueError, match="identity"):
        remote_git.validate_checkout(repo, REMOTE)


def test_pins_and_report_archive_proof_use_real_commits(repo: Path):
    verified = _git(repo, "rev-parse", "HEAD")
    report = repo / ".agentforge/runs/my-run/verify/acceptance-report.md"
    report.parent.mkdir(parents=True)
    report.write_text("Verified", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "archive", "-m", "AgentForge-Commit-Kind: report-archive")
    archived = _git(repo, "rev-parse", "HEAD")
    assert verified_report_head(repo, "my-run", verified, archived)
    assert not verified_report_head(repo, "other-run", verified, archived)
    remote_git.pin(repo, "req_1", "base", verified)
    assert _git(repo, "rev-parse", "refs/agentforge/pins/req_1/base") == verified
    with pytest.raises(ValueError):
        remote_git.pin(repo, "req_1", "base", archived)
    with pytest.raises(ValueError):
        remote_git.unpin(repo, "req_1", "base", archived)
    remote_git.unpin(repo, "req_1", "base", verified)

    # Even when a subsequent commit reverses a code change, the intermediate
    # archive changed real files and must not qualify.
    (repo / "app.py").write_text("unverified = True", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "bad archive", "-m", "AgentForge-Commit-Kind: report-archive")
    _git(repo, "rm", "app.py")
    _git(repo, "commit", "-m", "reversal", "-m", "AgentForge-Commit-Kind: report-archive")
    assert not verified_report_head(repo, "my-run", verified, _git(repo, "rev-parse", "HEAD"))


def _pr(head: str, *, state="OPEN", draft=False, source="af/run", marker="<!-- af:intent -->") -> dict:
    return {
        "number": 1, "url": "https://github.com/example/project/pull/1", "state": state,
        "isDraft": draft, "isCrossRepository": False, "headRefName": source, "headRefOid": head,
        "baseRefName": "main", "mergeCommit": {"oid": "b" * 40} if state == "MERGED" else None, "body": marker,
    }


def test_provider_reconciles_response_loss_and_refuses_wrong_pr(repo: Path, monkeypatch: pytest.MonkeyPatch):
    head = _git(repo, "rev-parse", "HEAD")
    provider = GitHubProvider(REMOTE)
    intent = dict(source="af/run", target="main", head=head, draft=False, marker="<!-- af:intent -->")
    row = _pr(head)
    remote_rows = []
    creates = 0

    def gh(_path, *args):
        nonlocal creates
        if args[1] == "list":
            return json.dumps(remote_rows)
        if args[1] == "create":
            creates += 1
            remote_rows.append(row)
            raise ValueError("response lost")
        return json.dumps(row)

    monkeypatch.setattr(provider, "_gh", gh)
    receipt = provider.create_or_find_pr(repo, title="title", body="summary", **intent)
    assert receipt.head == head and creates == 1
    assert provider.create_or_find_pr(repo, title="title", body="summary", **intent) == receipt
    assert creates == 1
    row["headRefOid"] = "a" * 40
    with pytest.raises(ValueError, match="STALE_HEAD"):
        provider.find_pr(repo, **intent)
    row["headRefOid"] = head
    row["isCrossRepository"] = True
    with pytest.raises(ValueError, match="REMOTE_MISMATCH"):
        provider.find_pr(repo, **intent)
    with pytest.raises(ValueError, match="REMOTE_MISMATCH"):
        provider.get_pr(repo, "https://github.com/other/project/pull/1")
    assert capability_for(REMOTE)["create_pr"]
    assert not capability_for("https://example.invalid/team/project")["create_pr"]


def test_delivery_retry_after_merge_does_not_recreate_remote_branch(repo: Path, monkeypatch: pytest.MonkeyPatch):
    verified = _git(repo, "rev-parse", "HEAD")
    run_slug = "my-run"
    worktree = repo / ".agentforge/worktrees" / run_slug / "integration"
    worktree.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-b", "af/run", str(worktree), verified)
    record = SimpleNamespace(
        approved_at="now", plan=SimpleNamespace(goal="Ship tested change"),
        requirement_id="req_1", version=1, title="Change", project_id="project",
        run_ids={"project": "run_1"}, pending_deliveries={}, deliveries={},
        candidates=[SimpleNamespace(repo_id="project", base_ref="main")],
    )
    snap = SimpleNamespace(status="COMPLETED", report_valid=True, verified_commit_sha=verified,
                           integration_branch="af/run", orig_branch="main", run_slug=run_slug,
                           lock=SimpleNamespace(locked=False))
    repository = SimpleNamespace(source_mode="local", path=repo)
    service = RequirementRepoDeliveryMixin()
    service.store = SimpleNamespace(
        root=repo / "hub", get=lambda _: record,
        update=lambda _id, fn: fn(record),
    )
    service._frozen_repositories = lambda _: {"project": repository}
    service._controller = lambda _: SimpleNamespace(get_status=lambda _: snap)
    service.acceptance_overview = lambda _: {}
    service.status = lambda _: record
    service._event_log = lambda _: SimpleNamespace(append=lambda *args, **kwargs: None)
    marker = f"<!-- agentforge:req_1:project:{verified} -->"
    monkeypatch.setattr(GitHubProvider, "_gh", lambda *_: json.dumps([_pr(verified, state="MERGED", marker=marker)]))
    monkeypatch.setattr(remote_git, "push", lambda *_args, **_kwargs: pytest.fail("already merged PR must not push"))
    result = service.create_repository_pr("req_1", "project")
    assert not result.pending_deliveries
    assert result.deliveries["project"].state == "MERGED"
    assert result.deliveries["project"].head_commit_sha == verified
