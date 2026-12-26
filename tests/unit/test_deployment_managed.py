"""Managed deployment exercises real Git via an ephemeral, trusted TLS fixture."""

from __future__ import annotations

import json
import os
import shutil
import ssl
import subprocess
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agentforge.cli import requirements as cli
from agentforge.control.controller import WorkflowController
from agentforge.kernel import remote_git
from agentforge.requirements._managed_repos import ManagedRepoRequest, RepositoryConflict
from agentforge.requirements.controller import RequirementController
from agentforge.requirements.models import (
    BusinessProject,
    CandidateRequest,
    Repository,
    RequirementRequest,
)
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from agentforge.server.runtime import load_runtime_config


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
        stderr=subprocess.DEVNULL, text=True,
    ).strip()


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@pytest.fixture
def https_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # No production credentials, network hosts, auth bypass, or mocked Git transport.
    if not shutil.which("openssl"):
        pytest.skip("openssl required for local TLS Git fixture")
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-b", "main")
    git(seed, "commit", "--allow-empty", "-m", "initial")
    initial = git(seed, "rev-parse", "HEAD")
    web = tmp_path / "remote"
    web.mkdir()
    bare = web / "project.git"
    git(web, "clone", "--bare", str(seed), str(bare))
    git(bare, "update-server-info")
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
         "-keyout", str(key), "-out", str(cert)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    http = ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=str(web)))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    http.socket = tls.wrap_socket(http.socket, server_side=True)
    worker = threading.Thread(target=http.serve_forever, daemon=True)
    worker.start()
    host = f"127.0.0.1:{http.server_port}"
    monkeypatch.setenv("AGENTFORGE_GIT_ALLOWED_HOSTS", host)
    monkeypatch.setenv("GIT_SSL_CAINFO", str(cert))
    monkeypatch.setenv("AGENTFORGE_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("AGENTFORGE_REPO_ROOT", str(tmp_path / "managed-root"))
    monkeypatch.setenv("AGENTFORGE_ALLOWED_REPO_ROOTS", str(tmp_path))
    monkeypatch.setenv("AGENTFORGE_DEPLOY_MODE", "server")
    monkeypatch.setenv("AGENTFORGE_AUTH_MODE", "off")
    monkeypatch.setenv("AGENTFORGE_HUB", str(tmp_path / "hub"))
    store = RequirementStore(tmp_path / "hub")
    workflow = WorkflowController(seed, surface="web")
    ctrl = RequirementController(workflow, store)
    ctrl.save_project(BusinessProject(project_id="p", name="Fixture"))
    try:
        yield SimpleNamespace(
            url=f"https://{host}/project.git", git=bare, seed=seed,
            initial=initial, controller=ctrl, store=store, workflow=workflow,
        )
    finally:
        http.shutdown()
        http.server_close()
        worker.join(timeout=5)


def _wait_job(client: TestClient, response, *, status: str = "completed"):
    assert response.status_code == 202, response.text
    operation = response.json()["job"]["job_id"]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = client.get(f"/api/deployment/operations/{operation}").json()
        if job["status"] in ("failed", "completed"):
            assert job["status"] == status, repr(job)
            return job
        time.sleep(0.03)
    pytest.fail(f"operation {operation} did not finish")


def _body(remote, repo_id: str = "api", branch: str = "main"):
    return {"repo_id": repo_id, "remote": remote.url, "branch": branch}


def test_managed_http_cli_freeze_and_remote_drift(https_remote, monkeypatch):
    fixture = https_remote
    app = create_app(fixture.workflow, requirement_store=fixture.store, session_token="fixture-token",
                     runtime=load_runtime_config(hub_root=fixture.store.root))
    endpoint = "/api/business-projects/p/managed-repositories"
    with TestClient(app, headers={"x-af-token": "fixture-token"}) as client:
        created = client.post(endpoint, json=_body(fixture))
        _wait_job(client, created)
        managed_id = created.json()["managed_repo_id"]
        row = client.get(endpoint).json()["repositories"][0]
        assert row["status"] == "ready" and row["managed_repo_id"] == managed_id
        _wait_job(client, client.post(endpoint, json=_body(fixture)))
        assert len(client.get(endpoint).json()["repositories"]) == 1
        assert client.post(endpoint, json=_body(fixture, branch="other")).status_code == 409
        assert client.post(endpoint, json={"repo_id": "evil", "remote": "file:///tmp/evil"}).status_code == 422
        assert client.post(endpoint, json={"repo_id": "evil", "remote": fixture.url.replace("https://", "https://fake@")}).status_code == 422
        assert client.post(endpoint, json=_body(fixture, "other", "--upload-pack=x")).status_code == 422
        assert client.post(endpoint, json=_body(fixture, "bad"), headers={"x-af-token": "wrong"}).status_code == 403

        cli_runner = CliRunner()
        monkeypatch.setattr(cli, "_controller", lambda: app.state.requirements)
        result = cli_runner.invoke(cli.app, ["repo", "clone", "p", "cli", fixture.url])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["status"] == "ready"
        result = cli_runner.invoke(cli.app, ["repo", "branches", "p", "cli"])
        assert result.exit_code == 0 and json.loads(result.output)["main"] == fixture.initial
        result = cli_runner.invoke(cli.app, ["repo", "fetch", "p", "cli"])
        assert result.exit_code == 0 and json.loads(result.output)["sha"] == fixture.initial

        project = fixture.store.get_project("p")
        checkout = next(repo.path for repo in project.repositories if repo.repo_id == "api")
        assert git(checkout, "rev-parse", "HEAD") == fixture.initial
        assert client.get(endpoint + "/api/branches").json()["branches"]["main"] == fixture.initial
        request = RequirementRequest(
            project_id="p", title="Frozen delivery", description="Fixture requirement",
            candidates=[CandidateRequest(repo_id="api", role="write", base_ref="main", expected_base_commit_sha=fixture.initial)],
        )
        req_id = "req_" + "e" * 32
        form = {"spec": request.model_dump_json(), "requirement_id": req_id}
        _wait_job(client, client.post("/api/requirements", data=form))
        record = fixture.store.get(req_id)
        assert record.candidates[0].base_commit_sha == fixture.initial
        assert record.candidates[0].managed_repo_id == managed_id
        assert git(checkout, "rev-parse", f"refs/agentforge/pins/{req_id}/base") == fixture.initial
        assert client.post("/api/requirements", data=form).status_code == 200

        git(fixture.seed, "commit", "--allow-empty", "-m", "remote advanced")
        advanced = git(fixture.seed, "rev-parse", "HEAD")
        git(fixture.seed, "push", str(fixture.git), "main")
        git(fixture.git, "update-server-info")
        _wait_job(client, client.post(endpoint + "/api/fetch", json={"branch": "main"}))
        # Fetch changes only the explicit remote-tracking ref.
        assert git(checkout, "rev-parse", "refs/remotes/origin/main") == advanced
        assert git(checkout, "rev-parse", "HEAD") == fixture.initial
        assert fixture.store.get(req_id).candidates[0].base_commit_sha == fixture.initial
        rejected = "req_" + "f" * 16
        _wait_job(client, client.post("/api/requirements", data={**form, "requirement_id": rejected}), status="failed")
        with pytest.raises(KeyError):
            fixture.store.get(rejected)
        assert client.post("/api/requirements", data=form).status_code == 200

        current = request.model_copy(update={"candidates": [CandidateRequest(repo_id="api", role="write", base_ref="main")]})
        newer_id = "req_" + "a" * 16
        _wait_job(client, client.post("/api/requirements", data={"spec": current.model_dump_json(), "requirement_id": newer_id}))
        assert fixture.store.get(newer_id).candidates[0].base_commit_sha == advanced
        # Remote force-update cannot invalidate persisted immutable objects.
        git(fixture.git, "update-ref", "refs/heads/main", fixture.initial)
        git(fixture.git, "update-server-info")
        _wait_job(client, client.post(endpoint + "/api/fetch", json={"branch": "main"}))
        assert git(checkout, "rev-parse", f"refs/agentforge/pins/{newer_id}/base") == advanced

        git(fixture.git, "update-ref", "refs/heads/feature", fixture.initial)
        git(fixture.git, "update-server-info")
        _wait_job(client, client.post(endpoint + "/api/fetch", json={"branch": "feature"}))
        git(fixture.git, "update-ref", "-d", "refs/heads/feature")
        git(fixture.git, "update-server-info")
        _wait_job(client, client.post(endpoint + "/api/fetch", json={"branch": "feature"}), status="failed")
        assert git(checkout, "rev-parse", "refs/remotes/origin/feature") == fixture.initial
        feature = current.model_copy(update={"candidates": [CandidateRequest(repo_id="api", base_ref="feature")]})
        _wait_job(client, client.post("/api/requirements", data={"spec": feature.model_dump_json()}), status="failed")

        # Reject stale project overwrite and a path alias into the managed namespace.
        stale = project.model_copy(update={"repositories": []})
        assert client.put("/api/business-projects", json=stale.model_dump(mode="json")).status_code == 409
        with pytest.raises(RepositoryConflict):
            fixture.controller.save_project(BusinessProject(project_id="other", name="Other", repositories=[
                Repository(repo_id="alias", path=checkout, base_ref="main"),
            ]))


class _Crash(BaseException):
    pass


@pytest.mark.parametrize("when", ["before_rename", "after_rename"])
def test_managed_recovers_exact_checkout_after_interruption(https_remote, monkeypatch, when):
    fixture = https_remote
    ctrl = fixture.controller
    request = ManagedRepoRequest(**_body(fixture))
    reserved = ctrl.reserve_managed("p", request)
    target = ctrl._managed_path(reserved)
    before = Path.rename

    def rename(path, dest):
        if path == target.with_name(target.name + ".clone"):
            raise _Crash()
        return before(path, dest)

    with monkeypatch.context() as patch:
        if when == "before_rename":
            patch.setattr(Path, "rename", rename)
        else:
            patch.setattr(ctrl, "_complete_managed", lambda *_: (_ for _ in ()).throw(_Crash()))
        with pytest.raises(_Crash):
            ctrl.clone_managed("p", request)
    assert fixture.store.get_project("p").repositories == []
    assert ctrl._managed("p", "api").status == "provisioning"
    resumed = RequirementController(fixture.workflow, RequirementStore(fixture.store.root))
    resumed.recover_managed()
    assert resumed._managed("p", "api").status == "ready"
    assert resumed.store.get_project("p").repositories[0].path == target
    assert git(target, "rev-parse", "HEAD") == fixture.initial
    assert ctrl.clone_managed("p", request).managed_repo_id == reserved.managed_repo_id


def test_managed_cleanup_failure_low_storage_and_identity(https_remote, monkeypatch):
    fixture = https_remote
    ctrl = fixture.controller
    request = ManagedRepoRequest(**_body(fixture, branch="missing"))
    item = ctrl.reserve_managed("p", request)
    path = ctrl._managed_path(item).with_name(item.managed_repo_id + ".clone")
    # Deterministic failure after a real clone creates actual owned content.
    clone = remote_git.clone

    def fail_clone(remote, branch, target):
        clone(remote, "main", target)
        (target / "partial").write_text("incomplete fixture", encoding="utf-8")
        raise ValueError("fixture interruption")

    with monkeypatch.context() as patch:
        patch.setattr(remote_git, "clone", fail_clone)
        with pytest.raises(ValueError, match="fixture interruption"):
            ctrl.clone_managed("p", request)
    failed = ctrl._managed("p", "api")
    assert failed.status == "error" and failed.cleanup_identity
    assert path.exists()
    with pytest.raises(RepositoryConflict):
        ctrl.cleanup_managed("p", "api", "invalid")
    if os.name != "nt":  # standard Windows user may not hold symlink privileges
        link = path / "link"
        link.symlink_to(fixture.seed, target_is_directory=True)
        with pytest.raises(RepositoryConflict):
            ctrl.cleanup_managed("p", "api", failed.cleanup_identity)
        link.unlink()
        with pytest.raises(ValueError):
            ctrl.clone_managed("p", request)
        failed = ctrl._managed("p", "api")
    cleaned = ctrl.cleanup_managed("p", "api", failed.cleanup_identity)
    assert not path.exists() and not cleaned.cleanup_identity and fixture.seed.exists()
    assert not fixture.store.get_project("p").repositories
    assert ctrl.cleanup_managed("p", "api", failed.cleanup_identity).cleanup_identity is None
    with pytest.raises(RepositoryConflict):
        ctrl.cleanup_managed("p", "api", "invalid")
    with pytest.raises(RepositoryConflict):
        ctrl.withdraw_failed_clone("p", "api", "wrong", "fixture")
    ctrl.withdraw_failed_clone("p", "api", item.managed_repo_id, "fixture")
    replacement = ctrl.clone_managed("p", ManagedRepoRequest(**_body(fixture)))
    assert replacement.managed_repo_id != item.managed_repo_id
    with pytest.raises(RepositoryConflict):
        ctrl.withdraw_failed_clone("p", "api", replacement.managed_repo_id, "fixture")
    monkeypatch.setenv("AGENTFORGE_MIN_FREE_BYTES", str(2**63))
    app = create_app(fixture.workflow, requirement_store=fixture.store,
                     session_token="fixture-token", runtime=load_runtime_config(hub_root=fixture.store.root))
    with TestClient(app, headers={"x-af-token": "fixture-token"}) as client:
        assert not client.get("/api/deployment/storage").json()["hub"]["ready"]
        response = client.post("/api/business-projects/p/managed-repositories", json=_body(fixture, repo_id="fresh"))
        assert response.status_code == 507, response.text


def test_managed_multi_repo_pin_rollback_and_revision(https_remote):
    fixture = https_remote
    ctrl = fixture.controller
    managed = sorted(
        [ctrl.clone_managed("p", ManagedRepoRequest(**_body(fixture, name))) for name in ("a", "b")],
        key=lambda item: item.managed_repo_id,
    )
    first, last = managed
    req_id = "req_" + "b" * 16
    spec = RequirementRequest(
        project_id="p", title="Atomic requirement", description="Both repos",
        candidates=[
            CandidateRequest(repo_id=first.repo_id, role="write"),
            CandidateRequest(repo_id=last.repo_id, role="write", expected_base_commit_sha="0" * 40),
        ],
    )
    with pytest.raises(RepositoryConflict, match="after preview"):
        ctrl.create(spec, [], requirement_id=req_id)
    with pytest.raises(KeyError):
        fixture.store.get(req_id)
    for item in managed:
        assert not git(ctrl._managed_path(item), "for-each-ref", f"refs/agentforge/pins/{req_id}")

    (fixture.seed / "feature.txt").write_text("initial")
    git(fixture.seed, "add", "feature.txt")
    git(fixture.seed, "commit", "-m", "verify target")
    newer = git(fixture.seed, "rev-parse", "HEAD")
    git(fixture.seed, "push", str(fixture.git), "HEAD:feature")
    git(fixture.git, "update-server-info")
    request = RequirementRequest(
        project_id="p", title="Verify", entry_mode="verify",
        candidates=[CandidateRequest(repo_id=first.repo_id, role="write", base_ref="main", target_ref="feature")],
    )
    record = ctrl.create(request, [])
    target = ctrl._managed_path(first)
    candidate = record.candidates[0]
    assert candidate.base_commit_sha == fixture.initial and candidate.target_commit_sha == newer
    assert git(target, "rev-parse", f"refs/agentforge/pins/{record.requirement_id}/base") == fixture.initial
    assert git(target, "rev-parse", f"refs/agentforge/pins/{record.requirement_id}/target") == newer

    git(fixture.git, "update-ref", "refs/heads/main", newer)
    git(fixture.git, "update-server-info")
    with pytest.raises(ValueError, match="相同"):
        ctrl.revise(record.requirement_id)
    (fixture.seed / "feature.txt").write_text("revision")
    git(fixture.seed, "commit", "-am", "additional changes")
    git(fixture.seed, "push", str(fixture.git), "HEAD:feature")
    git(fixture.git, "update-server-info")
    revised = ctrl.revise(record.requirement_id)
    assert revised.previous_requirement_id == record.requirement_id
    assert revised.candidates[0].base_commit_sha == newer
    assert fixture.store.get(record.requirement_id).candidates[0].base_commit_sha == fixture.initial

    original_target = target.with_name(target.name + ".original")
    target.rename(original_target)
    target.mkdir()
    with pytest.raises(RepositoryConflict, match="identity changed"):
        ctrl.validate_frozen_checkout(ctrl._frozen_repositories(record)[first.repo_id])
    status = ctrl.status(record.requirement_id)
    assert status.repositories[0].status == "UNAVAILABLE"


def test_web_build_profile_freezes_fetched_inputs_and_commands(https_remote):
    fixture = https_remote
    ctrl = fixture.controller
    ctrl.clone_managed("p", ManagedRepoRequest(**_body(fixture)))
    app = create_app(fixture.workflow, requirement_store=fixture.store, session_token="fixture-token",
                     runtime=load_runtime_config(hub_root=fixture.store.root))
    root = "/api/business-projects/p/repositories/api"
    endpoint = root + "/build-profile"
    with TestClient(app, headers={"x-af-token": "fixture-token"}) as client:
        assert client.get(endpoint).json()["commit"] == fixture.initial
        config = fixture.seed / ".agentforge/config.yaml"
        config.parent.mkdir(exist_ok=True)
        config.write_text("project:\n  test: [python, -m, pytest]\n", encoding="utf-8")
        git(fixture.seed, "add", "-f", ".agentforge/config.yaml")
        git(fixture.seed, "commit", "-m", "new tests")
        git(fixture.seed, "push", str(fixture.git), "HEAD:main")
        git(fixture.git, "update-server-info")
        ctrl.fetch_managed("p", "api")
        info = client.get(endpoint).json()
        assert info["commit"] == git(fixture.seed, "rev-parse", "HEAD")
        assert info["profile"]["test"] == ["python", "-m", "pytest"]
        assert git(fixture.store.get_project("p").repositories[0].path, "rev-parse", "HEAD") == fixture.initial
        spec = RequirementRequest(project_id="p", title="Tests", description="test",
                                  candidates=[CandidateRequest(repo_id="api", role="write")])
        readonly = spec.model_copy(update={"candidates": [CandidateRequest(repo_id="api", role="reference")]})
        with pytest.raises(ValueError, match="只读参考仓"):
            ctrl.create(readonly, [])
        old = ctrl.create(spec, [])
        assert old.builds["api"].project.test == info["profile"]["test"]
        profile = {"test": ["python", "-m", "pytest", "with space"]}
        stale_project = fixture.store.get_project("p")
        change = {"previous": None, "commit": info["commit"], "profile": profile}
        for manager in ("npm", "pnpm", "yarn"):
            wrapper = {"test": [manager, "test"]}
            assert client.post(endpoint, json=wrapper).status_code == 422
            assert client.put(endpoint, json={**change, "profile": wrapper}).status_code == 422
            wrapper["test_report"] = {"format": "junit", "output_path": "reports/test.xml"}
            assert client.post(endpoint, json=wrapper).status_code == 200
        assert client.post(endpoint, json=profile).json()["checks"]
        assert client.put(endpoint, json=change).status_code == 200
        assert client.put(endpoint, json=change).status_code == 409
        with pytest.raises(RepositoryConflict):
            ctrl.save_project(stale_project)
        new = ctrl.create(spec, [])
        assert new.builds["api"].project.test == profile["test"]
        assert fixture.store.get(old.requirement_id).builds == old.builds
        assert client.post(root + "/verify-preview", json={"base_ref": "main", "target_ref": "main"}).status_code == 422
        git(fixture.seed, "commit", "--allow-empty", "-m", "empty")
        git(fixture.seed, "push", str(fixture.git), "HEAD:empty")
        git(fixture.git, "update-server-info")
        verify = RequirementRequest(project_id="p", title="Check", entry_mode="verify",
                                    candidates=[CandidateRequest(repo_id="api", role="write",
                                                                 base_ref="main", target_ref="empty")])
        with pytest.raises(ValueError, match="文件变更"):
            ctrl.create(verify, [])
