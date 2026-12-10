from pathlib import Path

from agentforge.config.loader import CONFIG_REL_PATH, load_config
from agentforge.server.app import create_app
from tests.integration.helpers import api_client, create_run, init_sample_git_repo, mock_workflow
from tests.mocks.mock_adapter import MockResponse, clean_review


async def test_run_evaluation_requires_confirmation_and_rejects_stale_suggestions(
    tmp_path: Path,
) -> None:
    repo = init_sample_git_repo(tmp_path)
    attempts = 0

    def handler(delegation):
        nonlocal attempts
        if delegation.step_key == "S3-CR":
            attempts += 1
            if attempts == 1:
                return MockResponse(structured_output={"findings": "invalid"})
            return clean_review()
        return MockResponse()

    ctrl = mock_workflow(repo, handler)
    run = create_run(ctrl, "verify", "evaluate")
    path = repo / CONFIG_REL_PATH
    original = path.read_bytes()

    assert ctrl.get_status(run.run_id).evaluation is None
    await ctrl.execute_run(run.run_id)
    assert path.read_bytes() == original

    app = create_app(ctrl, session_token="tok")
    async with api_client(app, "tok") as client:
        endpoint = f"/api/runs/{run.run_id}"
        snapshot = (await client.get(endpoint)).json()
        review = snapshot["evaluation"]
        assert attempts == 2
        assert 0 <= review["score"] <= 100
        assert review["retries"] >= 1
        assert "verify/findings.yaml" in review["present_artifacts"]
        suggestion = next(
            item for item in review["suggestions"] if item["target"].endswith(".prompt")
        )
        stale_url = f"{endpoint}/optimizations/{suggestion['id']}/apply"

        path.write_bytes(original + b"\n# edited since review\n")
        assert (await client.post(stale_url)).status_code == 409
        assert path.read_bytes().endswith(b"# edited since review\n")

        fresh = (await client.get(endpoint)).json()["evaluation"]
        suggestion = next(
            item for item in fresh["suggestions"] if item["target"] == suggestion["target"]
        )
        url = f"{endpoint}/optimizations/{suggestion['id']}/apply"
        assert (await client.post(url)).status_code == 200
        role = suggestion["target"].split(".")[2]
        assert suggestion["addition"] in load_config(repo).agent.roles[role].prompt
        assert (await client.post(url)).status_code == 409
