import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from sandbox_runner.app import create_app
from sandbox_runner.engine import DEMO, LABEL, github_repo, health
from sandbox_runner.store import STEPS


def shell(*args):
    return subprocess.check_output(args, text=True, timeout=15).strip()


def container_ids(run_id):
    return shell("docker", "ps", "-aq", "--filter", f"label={LABEL}", "--filter", f"label=run-id={run_id}")


@pytest.fixture(scope="session")
def docker_ready():
    readiness = health()
    assert readiness["docker_available"], "Start the Docker daemon before running integration tests."
    assert readiness["image_ready"], "Build agent-sandbox-base:latest before running integration tests."


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path)) as test_client:
        yield test_client


def wait_for(client, run_id, predicate):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        run = response.json()
        if predicate(run):
            return run
        time.sleep(0.05)
    pytest.fail(f"Timed out waiting for run: {run}")


def terminal(run):
    return run["status"] not in {"running", "queued"}


def test_health_index_and_empty_history(client, docker_ready):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["docker_available"] is True
    assert response.json()["image_ready"] is True
    assert response.json()["active_containers"] >= 0
    assert "Launch Sandbox" in client.get("/").text
    assert client.get("/api/runs").json() == []
    assert client.get("/api/runs/unknown").status_code == 404
    assert client.post("/api/runs/unknown/teardown").status_code == 404


def test_demo_run_commits_pushes_and_removes_sandbox(client, tmp_path, docker_ready):
    response = client.post("/api/runs", json={"repo_url": DEMO, "task_prompt": "Add a quick-start note."})
    assert response.status_code == 202
    run_id = response.json()["id"]
    run = wait_for(client, run_id, terminal)
    assert run["status"] == "succeeded", run["logs"]
    assert tuple(run["steps"]) == STEPS
    assert all(step["status"] == "succeeded" for step in run["steps"].values())
    assert len(run["container"]["id"]) == 64
    assert run["container"]["status"] == "torn_down"
    assert "Provisioned" in run["logs"]
    assert "Ran 1 test" in run["logs"]
    assert "Pushed agent/" + run_id in run["logs"]
    assert not container_ids(run_id)
    assert "+Add a quick-start note." in run["diff"]
    pr = run["pr"]
    assert pr["kind"] == "local"
    assert pr["url"] is None
    assert pr["branch"] == f"agent/{run_id}"
    git = ("git", f"--git-dir={tmp_path / 'demo-repo.git'}")
    assert shell(*git, "rev-parse", pr["branch"]) == pr["commit_sha"]
    assert "Add a quick-start note." in shell(*git, "show", f'{pr["branch"]}:AGENT_NOTES.md')
    assert client.get("/api/runs").json()[0]["id"] == run_id


def test_custom_command_no_changes_and_manual_teardown(client, docker_ready):
    response = client.post("/api/runs", json={
        "task_prompt": "Print the workspace.", "agent_mode": "custom_command",
        "custom_command": "pwd; printf '%s\\n' \"$SANDBOX_TASK\"", "auto_teardown": False,
    })
    assert response.status_code == 202
    run_id = response.json()["id"]
    try:
        run = wait_for(client, run_id, terminal)
        assert run["status"] == "succeeded", run["logs"]
        container_id = run["container"]["id"]
        running_id = container_ids(run_id)
        assert running_id and container_id.startswith(running_id)
        assert any(container["id"] == container_id for container in client.get("/api/containers").json())
        assert run["container"]["status"] == "running"
        assert run["pr"] is None and run["diff"] == ""
        assert "/workspace\nPrint the workspace." in run["logs"]
        assert "No changes to commit" in run["logs"]
    finally:
        response = client.post(f"/api/runs/{run_id}/teardown")
    assert response.status_code == 200
    assert response.json()["container"]["status"] == "torn_down"
    assert not container_ids(run_id)
    assert client.post(f"/api/runs/{run_id}/teardown").status_code == 200


def test_agent_error_still_tears_down_sandbox(client, docker_ready):
    response = client.post("/api/runs", json={
        "task_prompt": "Check failure reporting.", "agent_mode": "custom_command",
        "custom_command": "echo test-failure >&2; exit 7",
    })
    assert response.status_code == 202
    run_id = response.json()["id"]
    run = wait_for(client, run_id, terminal)
    assert run["status"] == "failed"
    assert run["error"] == "Agent exited with status 7."
    assert "test-failure" in run["logs"]
    assert run["steps"]["push_pr"]["status"] == "skipped"
    assert run["steps"]["teardown"]["status"] == "succeeded"
    assert run["pr"] is None and not container_ids(run_id)


def test_manual_teardown_stops_active_agent(client, docker_ready):
    response = client.post("/api/runs", json={
        "task_prompt": "Wait until stopped.", "agent_mode": "custom_command",
        "custom_command": "echo agent-ready; sleep 20",
    })
    assert response.status_code == 202
    run_id = response.json()["id"]
    try:
        run = wait_for(client, run_id, lambda current: "agent-ready" in current["logs"] or terminal(current))
        assert run["status"] == "running", run["logs"]
        assert run["steps"]["run_agent"]["status"] == "running"
    finally:
        assert client.post(f"/api/runs/{run_id}/teardown").status_code == 200
    assert wait_for(client, run_id, terminal)["status"] == "cancelled"
    assert not container_ids(run_id)


def test_launch_validation_and_cross_origin(client):
    marker = "test-token-not-for-logs"
    invalid = client.post("/api/runs", json={"task_prompt": "A task", "github_token": marker})
    assert invalid.status_code == 422
    assert marker not in invalid.text
    invalid_token = client.post("/api/runs", json={
        "repo_url": "https://github.com/owner/repo.git/", "task_prompt": "A task", "github_token": marker + "\n",
    })
    assert invalid_token.status_code == 422
    assert marker not in invalid_token.text
    assert client.post("/api/runs", json={"task_prompt": " "}).status_code == 422
    assert client.post("/api/runs", json={"task_prompt": "A task", "base_branch": "--help"}).status_code == 422
    assert client.post("/api/runs", json={"task_prompt": "A task", "agent_mode": "custom_command"}).status_code == 422
    assert client.post("/api/runs", json={"task_prompt": "A task"},
                       headers={"Origin": "https://another.example"}).status_code == 403
    assert client.get("/api/runs").json() == []


def test_github_repo_identification():
    assert github_repo("https://github.com/owner/project") == ("owner", "project")
    assert github_repo("https://github.com/owner/project.git/") == ("owner", "project")
    assert github_repo("https://github.com.example/owner/project") is None
