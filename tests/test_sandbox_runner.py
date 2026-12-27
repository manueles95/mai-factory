import json
import sqlite3
import subprocess
import time
from threading import Event, Thread

import pytest
from fastapi.testclient import TestClient

from sandbox_runner import engine
from sandbox_runner.app import create_app
from sandbox_runner.engine import DEMO, LABEL, CommandError, SandboxRunner, github_repo, health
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


@pytest.mark.parametrize("auto_teardown", [False, True])
def test_runner_shutdown_respects_docker_auto_teardown(client, docker_ready, auto_teardown):
    response = client.post("/api/runs", json={
        "task_prompt": "Wait for shutdown.", "agent_mode": "custom_command",
        "custom_command": "echo agent-ready; sleep 20", "auto_teardown": auto_teardown,
    })
    assert response.status_code == 202
    run_id = response.json()["id"]
    try:
        run = wait_for(client, run_id, lambda current: "agent-ready" in current["logs"] or terminal(current))
        assert run["status"] == "running", run["logs"]
        assert container_ids(run_id)
        client.app.state.runner.shutdown()
        run = client.get(f"/api/runs/{run_id}").json()
        assert run["status"] == "cancelled"
        assert run["steps"]["teardown"]["status"] == ("succeeded" if auto_teardown else "pending")
        assert bool(container_ids(run_id)) is not auto_teardown
    finally:
        assert client.post(f"/api/runs/{run_id}/teardown").status_code == 200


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


@pytest.mark.parametrize("port", ["not-a-port", "65536", "0", ""])
def test_invalid_repo_port_is_rejected_before_launch(client, port):
    response = client.post("/api/runs", json={
        "repo_url": f"https://example.com:{port}/repo", "task_prompt": "A task",
    })
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "repo_url"]
    assert "port" in response.json()["detail"][0]["msg"]
    assert client.get("/api/runs").json() == []


def test_whitespace_only_fields_get_distinct_errors(client):
    response = client.post("/api/runs", json={key: " \n\t " for key in ("repo_url", "base_branch", "task_prompt")})
    assert response.status_code == 422
    assert {issue["loc"][-1]: issue["msg"] for issue in response.json()["detail"]} == {
        "repo_url": "Repo URL is required.",
        "base_branch": "Base Branch is required.",
        "task_prompt": "Task Prompt is required.",
    }
    assert client.get("/api/runs").json() == []


def test_clone_auth_failure_has_helpful_error_and_raw_logs(client, monkeypatch, docker_ready):
    git_output = "fatal: could not read Username for 'https://github.com': terminal prompts disabled"

    def failing_clone(self, run_id, *args, **kwargs):
        assert args[0] == "clone"
        raise CommandError(git_output)

    monkeypatch.setattr(SandboxRunner, "_git", failing_clone)
    response = client.post("/api/runs", json={
        "repo_url": " https://github.com/owner/project.git ", "base_branch": " main ",
        "task_prompt": " A task ", "github_token": "sample-token",
    })
    assert response.status_code == 202
    run = wait_for(client, response.json()["id"], terminal)
    assert (run["repo_url"], run["base_branch"], run["task_prompt"]) == (
        "https://github.com/owner/project.git", "main", "A task",
    )
    assert run["status"] == "failed" and run["steps"]["clone"]["status"] == "failed"
    assert run["error"] == "Git authentication failed. Check your GitHub token, or leave it blank for public repositories."
    assert git_output in run["logs"]
    assert not container_ids(run["id"])


def test_favicon_is_an_svg(client):
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    assert response.text.startswith("<svg")


def test_teardown_cancels_a_queued_run_without_starting_it(client, monkeypatch):
    runner = client.app.state.runner
    release = Event()
    drained = Event()
    entered = runner._run

    def track_worker(*args):
        try:
            entered(*args)
        finally:
            drained.set()

    monkeypatch.setattr(runner, "_run", track_worker)
    for _ in range(4):
        runner.pool.submit(release.wait)
    try:
        launched = client.post("/api/runs", json={"task_prompt": "Cancel before any container starts."})
        assert launched.status_code == 202
        run_id = launched.json()["id"]
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "queued"
        response = client.post(f"/api/runs/{run_id}/teardown")
        assert response.status_code == 200
        cancelled = response.json()
        assert cancelled["status"] == "cancelled"
        assert cancelled["container"] == {"id": None, "status": "torn_down"}
        assert cancelled["steps"] == {
            step: {"status": "succeeded" if step == "teardown" else "skipped"} for step in STEPS
        }
    finally:
        release.set()
    assert drained.wait(5)
    assert client.get(f"/api/runs/{run_id}").json() == cancelled
    assert client.post(f"/api/runs/{run_id}/teardown").json() == cancelled


def test_factory_lifecycle_and_scoped_devin_runs(client, tmp_path, monkeypatch):
    monkeypatch.delenv("DEVIN_API_KEY", raising=False)
    assert client.get("/api/factories").json() == []
    config = {
        "name": "Project", "repo_url": "https://github.com/team/project", "base_branch": "develop",
        "agent_mode": "devin", "devin_api_key": "first-devin-key", "github_token": "first-github-token",
        "devin_prompt_prefix": "Follow project conventions.", "devin_playbook_id": "playbook-one",
    }
    created = client.post("/api/factories", json=config)
    assert created.status_code == 201
    factory = created.json()
    factory_id = factory["id"]
    url = f"/api/factories/{factory_id}"
    assert factory["status"] == "running"
    assert factory["created_at"] == factory["updated_at"]
    assert factory["run_count"] == 0
    assert factory["has_devin_api_key"] and factory["has_github_token"]
    assert not {"devin_api_key", "github_token"} & factory.keys()
    assert client.get(url).json() == factory
    assert client.get("/api/factories").json() == [factory]

    cross_origin = {"Origin": "https://another.example"}
    assert client.patch(url, json={"name": "Not persisted"}, headers=cross_origin).status_code == 403
    assert client.delete(url, headers=cross_origin).status_code == 403
    rejected = client.patch(url, json={"agent_mode": "custom_command"})
    assert rejected.status_code == 422
    assert client.get(url).json() == factory
    assert client.post(f"{url}/stop").json()["status"] == "stopped"
    assert client.post(f"{url}/runs", json={"task_prompt": "Do work."}).status_code == 409
    assert client.post(f"{url}/start").json()["status"] == "running"

    patch = client.patch(url, json={"name": "Renamed", "devin_api_key": "next-devin-key", "github_token": None})
    assert patch.status_code == 200
    assert patch.json()["updated_at"] > factory["updated_at"]
    assert patch.json()["has_devin_api_key"] and not patch.json()["has_github_token"]

    calls = []

    class FakeConnection:
        def __init__(self, hostname, port, *, timeout):
            assert (hostname, port) == ("api.devin.ai", None)
            assert timeout > 0

        def request(self, method, path, *, body, headers):
            calls.append((method, path, json.loads(body) if body else None, headers["Authorization"]))

        def getresponse(self):
            class Response:
                status = 200

                def read(self, _):
                    if len(calls) == 1:
                        return b'{"session_id":"session/one","url":"https://app.devin.ai/sessions/one"}'
                    if len(calls) == 2:
                        return b'{"status_enum":"resuming"}'
                    return b'{"status_enum":"finished","pull_request":{"title":"Change","body":"Details","url":"https://github.com/team/project/pull/1"}}'

            return Response()

        def close(self):
            pass

    monkeypatch.setattr(engine.http.client, "HTTPSConnection", FakeConnection)
    client.app.state.runner.devin_poll_interval = 0.01
    assert client.post(f"{url}/runs", json={"task_prompt": " "}).status_code == 422
    response = client.post(f"{url}/runs", json={"task_prompt": "Do work.", "base_branch": "release"})
    assert response.status_code == 202
    run = wait_for(client, response.json()["id"], terminal)
    assert run["factory_id"] == factory_id and run["status"] == "succeeded"
    assert run["devin_session"] == {"id": "session/one", "url": "https://app.devin.ai/sessions/one", "status": "finished"}
    assert run["steps"] == {step: {"status": "succeeded"} for step in STEPS}
    assert run["container"]["status"] == "not_started"
    assert run["pr"] == {"title": "Change", "body": "Details", "branch": None,
                         "commit_sha": None, "url": "https://github.com/team/project/pull/1", "kind": "devin"}
    assert "Devin manages repository cloning in its own sandbox." in run["logs"]
    assert "Devin session status: resuming." in run["logs"]
    assert "Devin manages its own sandbox teardown." in run["logs"]
    assert calls == [
        ("POST", "/v1/sessions", {
            "prompt": "Follow project conventions.\n\nRepository: https://github.com/team/project (base branch: release)\n\nDo work.",
            "playbook_id": "playbook-one", "tags": ["mai-factory", "Renamed"],
        }, "Bearer next-devin-key"),
        ("GET", "/v1/sessions/session%2Fone", None, "Bearer next-devin-key"),
        ("GET", "/v1/sessions/session%2Fone", None, "Bearer next-devin-key"),
    ]
    summary, = client.get("/api/runs", params={"factory_id": factory_id}).json()
    assert summary["id"] == run["id"] and summary["agent_mode"] == "devin"
    assert summary["devin_session"] == run["devin_session"]
    assert client.get("/api/runs", params={"factory_id": "another"}).json() == []
    assert client.get(url).json()["run_count"] == 1
    assert client.get("/api/factories").json()[0]["run_count"] == 1

    cleared = client.patch(url, json={"devin_api_key": ""})
    assert cleared.status_code == 200 and not cleared.json()["has_devin_api_key"]
    monkeypatch.setenv("DEVIN_API_KEY", "environment-secret")
    assert client.get(url).json()["has_devin_api_key"]
    with sqlite3.connect(tmp_path / "runs.db") as db:
        records = db.execute("SELECT payload FROM factories UNION ALL SELECT payload FROM runs").fetchall()
    for secret in ("first-devin-key", "first-github-token", "next-devin-key", "environment-secret"):
        assert secret not in str(records)
        assert secret not in response.text
    assert client.delete(url).status_code == 204
    assert factory_id not in client.app.state.factory_secrets
    assert client.get(url).status_code == 404
    assert client.patch(url, json={}).status_code == 404
    assert client.delete(url).status_code == 404
    assert client.get("/api/factories").json() == []
    assert client.get(f"/api/runs/{run['id']}").status_code == 200


def test_factory_can_switch_to_devin_with_retained_github_token(client):
    created = client.post("/api/factories", json={
        "name": "Project", "repo_url": "https://github.com/team/project", "github_token": "test-token",
    })
    assert created.status_code == 201
    url = "/api/factories/" + created.json()["id"]
    assert created.json()["has_github_token"]

    repo_url = "https://gitlab.com/team/project"
    assert client.patch(url, json={"repo_url": repo_url}).status_code == 422
    switched = client.patch(url, json={"agent_mode": "devin", "repo_url": repo_url})
    assert switched.status_code == 200
    assert switched.json()["agent_mode"] == "devin"
    assert switched.json()["repo_url"] == repo_url
    assert switched.json()["has_github_token"]
    assert "test-token" not in switched.text
    assert client.patch(url, json={"agent_mode": "demo_agent"}).status_code == 422


@pytest.mark.parametrize("status", ["finished", "blocked", "expired", "stopped", "suspend_requested"])
def test_devin_terminal_status_without_docker(client, monkeypatch, status):
    monkeypatch.setenv("DEVIN_API_KEY", "environment-secret")
    monkeypatch.setattr(engine, "command", lambda *args, **kwargs: pytest.fail("Unexpected Docker command"))
    pull_request = {"url": "https://github.com/team/project/pull/2"} if status == "blocked" else None

    def request(base, key, method, path, payload, **kwargs):
        assert base == "http://127.0.0.1:9876/local"
        assert key == "environment-secret"
        if method == "POST":
            return {"session_id": "session-2", "url": "https://app.devin.ai/sessions/two"}
        assert path == "/sessions/session-2"
        return {"status_enum": status, "pull_request": pull_request}

    monkeypatch.setattr(engine, "devin_request", request)
    response = client.post("/api/runs", json={
        "task_prompt": "Do work.", "agent_mode": "devin", "devin_api_base": "http://127.0.0.1:9876/local",
    })
    assert response.status_code == 202
    run = wait_for(client, response.json()["id"], terminal)
    assert run["devin_session"]["url"] == "https://app.devin.ai/sessions/two"
    assert run["devin_session"]["status"] == status
    assert run["steps"]["teardown"]["status"] == "succeeded"
    if status == "finished":
        assert run["status"] == "succeeded" and run["error"] is None
        assert run["steps"]["push_pr"]["status"] == "succeeded"
        assert "Devin did not report a PR URL." in run["logs"]
    else:
        assert run["status"] == "failed" and status in run["error"]
        assert run["steps"]["run_agent"]["status"] == "failed"
    if pull_request:
        assert run["pr"]["url"] == pull_request["url"]
    else:
        assert run["pr"] is None


@pytest.mark.parametrize("payload", [{"status": "finished"}, {"status_enum": None, "status": "Finished"}])
def test_devin_falls_back_to_status(client, monkeypatch, payload):
    def request(api_base, key, method, path, body, **kwargs):
        return {"session_id": "fallback-status"} if method == "POST" else payload

    monkeypatch.setattr(engine, "devin_request", request)
    response = client.post("/api/runs", json={
        "task_prompt": "Do work.", "agent_mode": "devin", "devin_api_key": "fake-key",
    })
    assert response.status_code == 202
    run = wait_for(client, response.json()["id"], terminal)
    assert run["status"] == "succeeded"
    assert run["devin_session"]["status"] == "finished"


@pytest.mark.parametrize("key", [None, "secret-developer-key"])
def test_devin_run_reports_missing_key_or_redacted_failure(client, monkeypatch, key):
    monkeypatch.delenv("DEVIN_API_KEY", raising=False)

    def failed_request(api_base, credential, *args, **kwargs):
        assert credential == key and key is not None
        raise engine.CommandError(f"Trouble with {credential}")

    monkeypatch.setattr(engine, "devin_request", failed_request)
    response = client.post("/api/runs", json={"task_prompt": "Do work.", "agent_mode": "devin", "devin_api_key": key})
    assert response.status_code == 202
    run = wait_for(client, response.json()["id"], terminal)
    assert run["status"] == "failed" and run["steps"]["provision"]["status"] == "failed"
    assert run["steps"]["teardown"]["status"] == "succeeded"
    assert run["devin_session"] is None
    if key:
        assert key not in json.dumps(run)
        assert run["error"] == "Trouble with [redacted]"
    else:
        assert run["error"] == (
            "Devin API key is required. Set it in the factory config or DEVIN_API_KEY environment variable."
        )


@pytest.mark.parametrize("base", ["http://remote.example/v1", "ftp://localhost/v1", "https://", "https://user@api.devin.ai"])
def test_invalid_devin_api_base(client, base):
    response = client.post("/api/runs", json={"task_prompt": "Do work.", "agent_mode": "devin", "devin_api_base": base})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "devin_api_base"]


def test_oversized_devin_prompt_prefix_is_rejected(client):
    factory = {
        "name": "Project", "repo_url": "https://github.com/team/project", "agent_mode": "devin",
        "devin_prompt_prefix": "a" * 8000,
    }
    created = client.post("/api/factories", json=factory)
    assert created.status_code == 201
    factory_url = "/api/factories/" + created.json()["id"]
    oversized = {"devin_prompt_prefix": "b" * 8001}
    for method, path, fields in (
        ("POST", "/api/runs", {"task_prompt": "Do work.", "agent_mode": "devin"}),
        ("POST", "/api/factories", factory),
        ("PATCH", factory_url, {}),
        ("POST", factory_url + "/runs", {"task_prompt": "Do work."}),
    ):
        response = client.request(method, path, json={**fields, **oversized})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "devin_prompt_prefix"]
    assert client.get(factory_url).json()["devin_prompt_prefix"] == factory["devin_prompt_prefix"]
    assert client.get("/api/runs").json() == []


def test_runner_rejects_oversized_full_prompt_before_posting(client, monkeypatch):
    def unexpected_request(*args, **kwargs):
        pytest.fail("An oversized prompt must not be sent to Devin.")

    monkeypatch.setattr(engine, "devin_request", unexpected_request)
    run = client.app.state.runner.start({
        "agent_mode": "devin", "repo_url": "https://github.com/team/project",
        "base_branch": "main", "task_prompt": "Do work.", "devin_prompt_prefix": "a" * 30_000,
    }, devin_api_key="fake-key")
    result = wait_for(client, run["id"], terminal)
    assert result["status"] == "failed"
    assert result["steps"]["provision"]["status"] == "failed"
    assert result["error"] == "Devin prompt exceeds the 30,000-character limit."


def test_devin_manual_teardown_cancels_polling_without_docker(client, monkeypatch):
    polled = Event()
    monkeypatch.setattr(engine, "command", lambda *args, **kwargs: pytest.fail("Unexpected Docker command"))
    client.app.state.runner.devin_poll_interval = 60

    def request(api_base, key, method, path, payload, **kwargs):
        if method == "POST":
            return {"session_id": "long-running"}
        polled.set()
        return {"status_enum": "working"}

    monkeypatch.setattr(engine, "devin_request", request)
    response = client.post("/api/runs", json={
        "task_prompt": "Keep working.", "agent_mode": "devin", "devin_api_key": "fake-key",
        "auto_teardown": False,
    })
    assert response.status_code == 202 and polled.wait(5)
    run_id = response.json()["id"]
    stopped = client.post(f"/api/runs/{run_id}/teardown")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "cancelled"
    assert stopped.json()["steps"]["teardown"]["status"] == "succeeded"
    run = wait_for(client, run_id, lambda row: row["steps"]["run_agent"]["status"] == "cancelled")
    assert run["devin_session"]["id"] == "long-running"


def test_runner_shutdown_interrupts_devin_poll(client, monkeypatch):
    polling = Event()
    runner = client.app.state.runner
    runner.devin_poll_interval = 4

    class PollEvent(Event):
        def wait(self, timeout=None):
            polling.set()
            return super().wait(timeout)

    def request(api_base, key, method, path, payload, **kwargs):
        if method == "POST":
            return {"session_id": "shutdown-session"}
        return {"status_enum": "finished" if polling.is_set() else "working"}

    monkeypatch.setattr(engine, "Event", PollEvent)
    monkeypatch.setattr(engine, "devin_request", request)
    response = client.post("/api/runs", json={
        "task_prompt": "Wait for shutdown.", "agent_mode": "devin", "devin_api_key": "fake-key",
    })
    assert response.status_code == 202 and polling.wait(5)
    started_at = time.monotonic()
    runner.shutdown()
    assert time.monotonic() - started_at < 2
    run = client.get(f"/api/runs/{response.json()['id']}").json()
    assert run["status"] == "cancelled"
    assert run["steps"]["teardown"]["status"] == "succeeded"


def test_runner_shutdown_does_not_start_queued_runs(client, monkeypatch):
    runner = client.app.state.runner
    release = Event()
    for _ in range(4):
        runner.pool.submit(release.wait)
    calls = []

    def unexpected_call(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Queued runs must not start during shutdown.")

    monkeypatch.setattr(engine, "devin_request", unexpected_call)
    monkeypatch.setattr(engine, "command", unexpected_call)
    shutdown = Thread(target=runner.shutdown)
    try:
        run_ids = []
        for mode in ("devin", "demo_agent"):
            response = client.post("/api/runs", json={
                "task_prompt": "Stay queued.", "agent_mode": mode, "devin_api_key": "fake-key",
            })
            assert response.status_code == 202
            run_id = response.json()["id"]
            assert runner.store.get(run_id)["status"] == "queued"
            run_ids.append(run_id)
        shutdown.start()
        assert runner.stopping.wait(5)
    finally:
        release.set()
        if shutdown.ident is not None:
            shutdown.join(5)
    assert not shutdown.is_alive()
    assert not calls
    for run_id in run_ids:
        assert runner.store.get(run_id)["status"] == "cancelled"
