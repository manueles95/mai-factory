import base64
import codecs
import http.client
import json
import os
import re
import selectors
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from time import monotonic
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .store import STEPS


IMAGE = "agent-sandbox-base:latest"
LABEL = "managed-by=agent-sandbox-runner"
DEMO = "demo://sample-app"
DEVIN_API_BASE = "https://api.devin.ai/v1"
DEVIN_TERMINAL = {"finished", "blocked", "expired", "stopped", "suspend_requested"}
OWNER_REPO = re.compile(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")


class CommandError(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


def devin_request(api_base, api_key, method, path, payload=None, *, timeout=30):
    parts = urlsplit(api_base)
    connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    api = connection(parts.hostname, parts.port, timeout=timeout)
    try:
        api.request(method, f"{parts.path.rstrip('/')}{path}",
                    body=json.dumps(payload) if payload is not None else None,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                             "Accept": "application/json"})
        response = api.getresponse()
        if not 200 <= response.status < 300:
            raise CommandError(f"Devin API returned HTTP {response.status}.")
        result = json.loads(response.read(1_000_000))
        if not isinstance(result, dict):
            raise CommandError("Devin API returned an invalid response.")
        return result
    finally:
        api.close()


def command(args, *, env=None, timeout=30, binary=False):
    try:
        result = subprocess.run(
            args, capture_output=True, check=False, env=env, timeout=timeout,
            text=not binary, errors=None if binary else "replace",
        )
    except subprocess.TimeoutExpired:
        raise CommandError(f"{args[0]} timed out after {timeout} seconds.") from None
    except OSError as exc:
        raise CommandError(f"Could not start {args[0]}: {exc.strerror}") from None
    if result.returncode:
        error = result.stderr.decode(errors="replace") if binary else result.stderr
        raise CommandError(error.strip()[-4000:] or f"{args[0]} exited with status {result.returncode}.")
    return result.stdout if binary else result.stdout.strip()


def containers():
    output = command(["docker", "ps", "--no-trunc", "--filter", f"label={LABEL}", "--format", "{{json .}}"])
    return [
        {"id": row["ID"], "name": row["Names"], "status": row["Status"]}
        for line in output.splitlines()
        for row in [json.loads(line)]
    ]


def health():
    try:
        active = containers()
    except CommandError:
        return {"docker_available": False, "image_ready": False, "active_containers": 0}
    try:
        command(["docker", "image", "inspect", IMAGE])
        ready = True
    except CommandError:
        ready = False
    return {"docker_available": True, "image_ready": ready, "active_containers": len(active)}


def git_credentials(token):
    if not token:
        return {}
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
        "GIT_CONFIG_KEY_1": "http.followRedirects",
        "GIT_CONFIG_VALUE_1": "false",
    }


def github_repo(url):
    parts = urlsplit(url)
    if parts.netloc.lower() != "github.com":
        return None
    match = OWNER_REPO.fullmatch(parts.path.rstrip("/").removesuffix(".git"))
    return match.groups() if match else None


class SandboxRunner:
    def __init__(self, store, data_dir, *, devin_poll_interval=5.0, devin_timeout=1800):
        self.store = store
        self.data_dir = data_dir.resolve()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sandbox")
        self.gate = Lock()
        self.jobs = {}
        self.stopping = Event()
        self.demo_lock = Lock()
        self.devin_poll_interval = devin_poll_interval
        self.devin_timeout = devin_timeout

    def start(self, options, token=None, devin_api_key=None):
        run_id = uuid4().hex
        cancelled = Event()
        with self.gate:
            if self.stopping.is_set():
                raise RuntimeError("Sandbox runner is shutting down.")
            run = self.store.create(run_id, options)
            self.jobs[run_id] = cancelled
            if run["agent_mode"] == "devin":
                self.pool.submit(self._run_devin, run, devin_api_key, cancelled)
            else:
                self.pool.submit(self._run, run, token, cancelled)
        return run

    def shutdown(self):
        with self.gate:
            self.stopping.set()
            for cancelled in self.jobs.values():
                cancelled.set()
        self.pool.shutdown(wait=True)

    def log(self, run_id, message):
        self.store.update(run_id, log=message)

    @staticmethod
    def name(run_id):
        return f"agent-sandbox-{run_id}"

    def _demo_repo(self):
        with self.demo_lock:
            target = self.data_dir / "demo-repo.git"
            if target.exists():
                return target
            with TemporaryDirectory(dir=self.data_dir) as temporary:
                root = Path(temporary)
                seed = root / "sample-app"
                command(["git", "init", "-b", "main", str(seed)])
                (seed / "README.md").write_text("# Sample App\n\nRun `python -m unittest`.\n", encoding="utf-8")
                (seed / "sample.py").write_text("def greet(name):\n    return f'Hello, {name}!'\n", encoding="utf-8")
                (seed / "test_sample.py").write_text(
                    "import unittest\nfrom sample import greet\n\n\n"
                    "class TestGreeting(unittest.TestCase):\n"
                    "    def test_greet(self):\n"
                    "        self.assertEqual(greet('Sandbox'), 'Hello, Sandbox!')\n",
                    encoding="utf-8",
                )
                git = ["git", "-C", str(seed)]
                command([*git, "add", "--all"])
                command([*git, "-c", "user.name=Sandbox Runner", "-c", "user.email=sandbox@example.invalid",
                         "commit", "-m", "Seed sample app"])
                bare = root / "demo-repo.git"
                command(["git", "clone", "--bare", str(seed), str(bare)])
                bare.rename(target)
            return target

    def _docker_exec(self, run_id, *args, variables=None):
        env_args = [item for key in (variables or {}) for item in ("--env", key)]
        return ["docker", "exec", *env_args, self.name(run_id), *args]

    def _exec(self, run_id, *args, variables=None, binary=False):
        cli = self._docker_exec(run_id, *args, variables=variables)
        return command(cli, env={**os.environ, **(variables or {})}, timeout=120, binary=binary)

    def _git(self, run_id, *args, variables=None):
        return self._exec(run_id, "git", "-c", "core.hooksPath=/dev/null", *args, variables=variables)

    def _agent(self, run, cancelled):
        run_id = run["id"]
        if run["agent_mode"] == "demo_agent":
            args = ["python", "/usr/local/bin/demo-agent.py"]
        else:
            args = ["bash", "-o", "pipefail", "-c", run["custom_command"]]
        self.log(run_id, f"Starting {run['agent_mode']}.\n")
        variables = {"SANDBOX_TASK": run["task_prompt"]}
        cli = self._docker_exec(run_id, *args, variables=variables)
        deadline = monotonic() + 300
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        with subprocess.Popen(cli, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              env={**os.environ, **variables}) as process, selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            try:
                while True:
                    if cancelled.is_set():
                        raise Cancelled("Run stopped by manual teardown.")
                    if monotonic() >= deadline:
                        raise CommandError("Agent timed out after 300 seconds.")
                    if selector.select(0.25):
                        chunk = os.read(process.stdout.fileno(), 8192)
                        self.log(run_id, decoder.decode(chunk, final=not chunk))
                        if not chunk:
                            break
                if process.wait(timeout=max(0.1, deadline - monotonic())):
                    raise CommandError(f"Agent exited with status {process.returncode}.")
            finally:
                if process.poll() is None:
                    process.kill()

    def _publish(self, run, token, target, branch, base_commit, cancelled):
        run_id = run["id"]
        if self._git(run_id, "branch", "--show-current") != branch:
            raise CommandError(f"The agent must leave {branch} checked out.")
        self._git(run_id, "add", "--all")
        label = run["task_prompt"].splitlines()[0][:65].strip()
        title = f"Agent: {label}"
        if self._git(run_id, "status", "--porcelain"):
            self._git(run_id, "-c", "user.name=Sandbox Runner", "-c", "user.email=sandbox@example.invalid",
                      "commit", "-m", title)
        commit = self._git(run_id, "rev-parse", "HEAD")
        if commit == base_commit:
            self.log(run_id, "No changes to commit; no PR recorded.\n")
            return
        diff = self._exec(run_id, "git", "diff", "--no-ext-diff", "--no-textconv",
                          base_commit, "HEAD", "--", binary=True)
        patch = diff[:250_000].decode(errors="replace")
        if len(diff) > 250_000:
            patch += "\n[Diff truncated at 250 KB]\n"
        self.store.update(run_id, diff=patch)
        body = f"Task:\n\n{run['task_prompt']}\n\nSandbox run: `{run_id}`."
        pr = {"title": title, "body": body, "branch": branch, "commit_sha": commit, "url": None, "kind": "local"}
        if target or token:
            ref = f"refs/heads/{branch}"
            self._git(run_id, "bundle", "create", "/tmp/runner.bundle", ref)
            bundle = self._exec(run_id, "cat", "/tmp/runner.bundle", binary=True)
            git_env = {
                **os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0", **git_credentials(token),
            }
            with TemporaryDirectory(dir=self.data_dir) as temp:
                path = Path(temp)
                (path / "run.bundle").write_bytes(bundle)
                repo = path / "publish.git"
                command(["git", "init", "--bare", str(repo)], env=git_env)
                git = ["git", f"--git-dir={repo}", "-c", "core.hooksPath=/dev/null",
                       "-c", "fetch.fsckObjects=true"]
                command([*git, "fetch", "--no-tags", str(path / "run.bundle"), f"{ref}:{ref}"],
                        env=git_env, timeout=120)
                if cancelled.is_set():
                    raise Cancelled("Run stopped by manual teardown.")
                command([*git, "push", str(target or run["repo_url"]), f"{ref}:{ref}"], env=git_env, timeout=120)
            self.log(run_id, f"Pushed {branch} to origin.\n")
        self.store.update(run_id, pr=pr)
        if token:
            if cancelled.is_set():
                raise Cancelled("Run stopped by manual teardown.")
            owner, repo = github_repo(run["repo_url"])
            api = http.client.HTTPSConnection("api.github.com", timeout=30)
            try:
                api.request(
                    "POST", f"/repos/{owner}/{repo}/pulls",
                    body=json.dumps({"title": title, "body": body, "head": branch, "base": run["base_branch"]}),
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                             "Accept": "application/vnd.github+json", "User-Agent": "Agent-Sandbox-Runner"},
                )
                response = api.getresponse()
                if response.status != 201:
                    raise CommandError(f"GitHub PR creation returned HTTP {response.status}.")
                pr.update(kind="github", url=json.loads(response.read(1_000_000))["html_url"])
                self.store.update(run_id, pr=pr)
            finally:
                api.close()
        self.log(run_id, f"Recorded {pr['kind']} PR for commit {commit[:12]}.\n")

    def _teardown(self, run_id):
        run = self.store.get(run_id)
        if run["steps"]["teardown"]["status"] == "succeeded":
            return
        if run["agent_mode"] == "devin":
            self.store.update(run_id, step=("teardown", "succeeded"),
                              log="Devin manages its own sandbox teardown.\n")
            return
        self.store.update(run_id, step=("teardown", "running"))
        filters = ["--filter", f"label={LABEL}", "--filter", f"label=run-id={run_id}"]
        try:
            before = command(["docker", "ps", "-aq", "--no-trunc", *filters])
            if before:
                command(["docker", "rm", "-f", *before.splitlines()])
            if command(["docker", "ps", "-aq", *filters]):
                raise CommandError("Sandbox still exists after teardown.")
        except CommandError:
            self.store.update(run_id, step=("teardown", "failed"), log="Container teardown failed. Retry manually.\n")
            raise
        self.store.update(run_id, step=("teardown", "succeeded"),
                          container={"id": run["container"]["id"] or next(iter(before.splitlines()), None),
                                     "status": "torn_down"},
                          log="Verified that no sandbox container remains.\n")

    def _cancel_queued(self, run, message):
        run_id = run["id"]
        self.jobs.pop(run_id, None)
        log = f"{message}\n"
        if run["agent_mode"] == "devin":
            log += "Devin manages its own sandbox teardown.\n"
        return self.store.update(
            run_id, status="cancelled", error=message, log=log,
            steps={step: {"status": "succeeded" if step == "teardown" else "skipped"} for step in STEPS},
            container=(run["container"] if run["agent_mode"] == "devin"
                       else {"id": None, "status": "torn_down"}),
        )

    def _begin_run(self, run, cancelled, *, step=None):
        with self.gate:
            if self.stopping.is_set():
                if run["id"] in self.jobs:
                    self._cancel_queued(run, "Run cancelled before provisioning because the runner is shutting down.")
                return False
            if cancelled.is_set():
                return False
            self.store.update(run["id"], status="running", step=step)
        return True

    def teardown(self, run_id):
        with self.gate:
            if run_id in self.jobs:
                self.jobs[run_id].set()
            run = self.store.get(run_id)
            if run["status"] == "queued":
                return self._cancel_queued(run, "Run cancelled before provisioning.")
            self._teardown(run_id)
            if run["agent_mode"] == "devin" and run["status"] == "running":
                return self.store.update(run_id, status="cancelled", error="Run stopped by manual teardown.")
        return self.store.get(run_id)

    def _run_devin(self, run, devin_api_key, cancelled):
        run_id = run["id"]
        key = devin_api_key or os.environ.get("DEVIN_API_KEY")
        api_base = run.get("devin_api_base", DEVIN_API_BASE)
        deadline = monotonic() + self.devin_timeout
        stage = "provision"
        status = "succeeded"
        error = None
        pr = None

        def redact(value):
            if not isinstance(value, str):
                return None
            return value.replace(key, "[redacted]") if key else value

        def check_cancelled():
            if cancelled.is_set():
                raise Cancelled("Run stopped by manual teardown.")

        def request(method, path, payload=None):
            check_cancelled()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise CommandError(f"Devin session timed out after {self.devin_timeout} seconds.")
            return devin_request(api_base, key, method, path, payload, timeout=min(30, remaining))

        def reported_pr(response):
            details = response.get("pull_request")
            if isinstance(details, dict) and isinstance(details.get("url"), str) and details["url"]:
                return {"title": redact(details.get("title")), "body": redact(details.get("body")),
                        "branch": None, "commit_sha": None, "url": redact(details["url"]), "kind": "devin"}
            return None

        if not self._begin_run(run, cancelled, step=(stage, "running")):
            return
        try:
            if not key:
                raise CommandError("Devin API key is required. Set it in the factory config or DEVIN_API_KEY environment variable.")
            context = f"Repository: {run['repo_url']} (base branch: {run['base_branch']})"
            full_prompt = "\n\n".join(filter(None, (run.get("devin_prompt_prefix"), context, run["task_prompt"])))
            if len(full_prompt) > 30_000:
                raise CommandError("Devin prompt exceeds the 30,000-character limit.")
            payload = {"prompt": full_prompt}
            if run.get("devin_playbook_id"):
                payload["playbook_id"] = run["devin_playbook_id"]
            if run.get("factory_name"):
                payload["tags"] = ["mai-factory", run["factory_name"]]
            response = request("POST", "/sessions", payload)
            session_id = response.get("session_id") or response.get("id")
            if not isinstance(session_id, str) or not session_id:
                raise CommandError("Devin API did not return a session ID.")
            session = {"id": redact(session_id), "url": redact(response.get("url")), "status": "working"}
            self.store.update(run_id, step=(stage, "succeeded"), devin_session=session,
                              log=f"Started Devin session: {session['url'] or session['id']}\n")
            pr = reported_pr(response)
            stage = "clone"
            check_cancelled()
            self.store.update(run_id, step=(stage, "succeeded"),
                              log="Devin manages repository cloning in its own sandbox.\n")
            stage = "run_agent"
            self.store.update(run_id, step=(stage, "running"))
            while True:
                response = request("GET", f"/sessions/{quote(session_id, safe='')}")
                pr = reported_pr(response) or pr
                raw_status = response.get("status_enum") or response.get("status") or ""
                if not isinstance(raw_status, str) or not raw_status.strip():
                    raise CommandError("Devin API did not return a session status.")
                session_status = raw_status.strip().lower()
                safe_status = redact(session_status)
                if safe_status != session["status"]:
                    session["status"] = safe_status
                    self.store.update(run_id, devin_session=session, log=f"Devin session status: {safe_status}.\n")
                check_cancelled()
                if session_status in DEVIN_TERMINAL:
                    break
                cancelled.wait(min(self.devin_poll_interval, max(0, deadline - monotonic())))
            if session_status != "finished":
                raise CommandError(f"Devin session ended with status: {session_status}.")
            self.store.update(run_id, step=(stage, "succeeded"))
        except Exception as exc:
            status = "cancelled" if cancelled.is_set() else "failed"
            error = ("Run stopped because the runner is shutting down."
                     if status == "cancelled" and self.stopping.is_set() else redact(str(exc)))
            self.store.update(run_id, step=(stage, status), log=f"{error}\n")
            if stage == "provision":
                self.store.update(run_id, step=("clone", "skipped"))
            if stage != "run_agent":
                self.store.update(run_id, step=("run_agent", "skipped"))
        finally:
            if pr:
                self.store.update(run_id, step=("push_pr", "succeeded"), pr=pr,
                                  log=f"Recorded Devin PR: {pr['url']}\n")
            elif status == "succeeded":
                self.store.update(run_id, step=("push_pr", "succeeded"),
                                  log="Devin did not report a PR URL.\n")
            else:
                self.store.update(run_id, step=("push_pr", "skipped"))
            with self.gate:
                self._teardown(run_id)
                if cancelled.is_set() and status == "succeeded":
                    status = "cancelled"
                    error = ("Run stopped because the runner is shutting down."
                             if self.stopping.is_set() else "Run stopped by manual teardown.")
                self.store.update(run_id, status=status, error=error)
                self.jobs.pop(run_id, None)

    def _run(self, run, token, cancelled):
        run_id = run["id"]
        branch = f"agent/{run_id}"
        stage = "provision"
        error = None
        status = "succeeded"

        def begin(step):
            if cancelled.is_set():
                raise Cancelled("Run stopped by manual teardown.")
            self.store.update(run_id, step=(step, "running"))

        if not self._begin_run(run, cancelled):
            return
        try:
            begin(stage)
            target = self._demo_repo() if run["repo_url"] == DEMO else None
            args = [
                "docker", "run", "-d", "--pull=never", "--name", self.name(run_id),
                "--label", LABEL, "--label", f"run-id={run_id}",
                "--cpus", str(run["cpu_limit"]), "--memory", f"{run['memory_mb']}m", "--pids-limit", "128",
                "--security-opt", "no-new-privileges", "--cap-drop", "ALL", "--read-only", "--ulimit", "fsize=67108864",
                "--tmpfs", "/workspace:rw,exec,nosuid,nodev,size=512m,uid=10001,gid=10001,mode=0700",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m,uid=10001,gid=10001,mode=0700",
                "--log-driver", "none", "--network", "none" if target else "bridge",
            ]
            if target:
                args.extend(["--mount", f"type=bind,source={target},target=/demo-repo.git,readonly"])
            with self.gate:
                if cancelled.is_set():
                    raise Cancelled("Run stopped by manual teardown.")
                container_id = command([*args, IMAGE], timeout=60)
                self.store.update(run_id, container={"id": container_id, "status": "running"},
                                  step=(stage, "succeeded"), log=f"Provisioned {container_id[:12]}.\n")

            stage = "clone"
            begin(stage)
            if target:
                self._git(run_id, "config", "--global", "--add", "safe.directory", "/demo-repo.git")
            self._git(run_id, "clone", "--branch", run["base_branch"], "--no-local", "--",
                      "/demo-repo.git" if target else run["repo_url"], ".",
                      variables={"GIT_TERMINAL_PROMPT": "0", **git_credentials(token)})
            self._git(run_id, "checkout", "-b", branch)
            base_commit = self._git(run_id, "rev-parse", "HEAD")
            self.store.update(run_id, step=(stage, "succeeded"), log=f"Checked out {branch}.\n")

            stage = "run_agent"
            begin(stage)
            self._agent(run, cancelled)
            self.store.update(run_id, step=(stage, "succeeded"))

            stage = "push_pr"
            begin(stage)
            self._publish(run, token, target, branch, base_commit, cancelled)
            self.store.update(run_id, step=(stage, "succeeded"))
        except Exception as exc:
            status = "cancelled" if cancelled.is_set() else "failed"
            raw_error = str(exc)
            if token:
                for secret in (token, git_credentials(token)["GIT_CONFIG_VALUE_0"].split()[-1]):
                    raw_error = raw_error.replace(secret, "[redacted]")
            error = raw_error
            auth_markers = ("could not read username", "terminal prompts disabled", "authentication failed")
            if stage == "clone" and status == "failed" and isinstance(exc, CommandError) and any(
                marker in raw_error.lower() for marker in auth_markers
            ):
                error = "Git authentication failed. Check your GitHub token, or leave it blank for public repositories."
            self.store.update(run_id, step=(stage, status), log=f"{raw_error}\n")
            for step in STEPS[STEPS.index(stage) + 1:-1]:
                self.store.update(run_id, step=(step, "skipped"))
        finally:
            with self.gate:
                if run["auto_teardown"] or (cancelled.is_set() and not self.stopping.is_set()):
                    try:
                        self._teardown(run_id)
                    except CommandError:
                        status = "failed"
                        error = error or "Container teardown failed. Retry manually."
                if cancelled.is_set() and status == "succeeded":
                    status = "cancelled"
                self.store.update(run_id, status=status, error=error)
                self.jobs.pop(run_id, None)
