"""Start the packaged console behind a loopback-only Docker port mapping."""

import asyncio
import os
import sys
from pathlib import Path

import uvicorn

from agentforge.adapters.codex import CodexAdapter
from agentforge.control.controller import WorkflowController
from agentforge.server.app import create_app


def main() -> None:
    public_port = int(os.environ.get("AGENTFORGE_PORT", "8767"))
    repo_root = Path(os.environ.get("AGENTFORGE_REPO_ROOT", str(Path.cwd())))
    caps = asyncio.run(CodexAdapter().detect_capabilities())
    if caps.sandbox_error:
        print(caps.sandbox_error, file=sys.stderr)
    controller = WorkflowController(repo_root, surface="web")
    uvicorn.run(create_app(controller, port=public_port), host="0.0.0.0", port=8767)


if __name__ == "__main__":
    main()
