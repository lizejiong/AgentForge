"""Start the packaged AgentForge server (single-machine Docker or standalone host)."""

import asyncio
import os
import sys
from pathlib import Path

import uvicorn

from agentforge.adapters.codex import CodexAdapter
from agentforge.control.controller import WorkflowController
from agentforge.kernel.sandbox import SandboxUnavailableError, resolve_sandbox_backend
from agentforge.kernel.store import SqliteStateStore
from agentforge.requirements.store import RequirementStore
from agentforge.server.app import create_app
from agentforge.server.runtime import load_runtime_config


def main() -> None:
    listen_port = int(os.environ.get("AGENTFORGE_LISTEN_PORT", "8767"))
    public_port = int(os.environ.get("AGENTFORGE_PORT", str(listen_port)))
    repo_root = Path(os.environ.get("AGENTFORGE_REPO_ROOT", str(Path.cwd()))).expanduser().resolve()

    req_store = RequirementStore()
    runtime = load_runtime_config(port=public_port, hub_root=req_store.root)

    try:
        sandbox = resolve_sandbox_backend()
        ok, detail = sandbox.probe()
        if not ok:
            print(f"[AgentForge] Sandbox warning: {detail}", file=sys.stderr)
    except SandboxUnavailableError as exc:
        print(f"[AgentForge] Fatal sandbox error: {exc}", file=sys.stderr)
        sys.exit(2)

    caps = asyncio.run(CodexAdapter().detect_capabilities())
    if caps.sandbox_error:
        print(caps.sandbox_error, file=sys.stderr)

    # Keep default standalone DB inside hub root when repo_root is a container directory (not a Git repo).
    use_hub_db = runtime.deploy_mode == "server" or not (repo_root / ".git").exists()
    default_store = SqliteStateStore(req_store.root / "standalone_state.db") if use_hub_db else None
    controller = WorkflowController(repo_root, store=default_store, surface="web")
    app = create_app(
        controller,
        port=public_port,
        requirement_store=req_store,
        runtime=runtime,
    )
    uvicorn.run(
        app,
        host=runtime.host,
        port=listen_port,
        proxy_headers=runtime.trust_proxy,
        forwarded_allow_ips="*" if runtime.trust_proxy else None,
    )


if __name__ == "__main__":
    main()
