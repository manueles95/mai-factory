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
from urllib.parse import urlsplit
from uuid import uuid4

from .store import STEPS


IMAGE = "agent-sandbox-base:latest"
LABEL = "managed-by=agent-sandbox-runner"
DEMO = "demo://sample-app"
OWNER_REPO = re.compile(r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")


class CommandError(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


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
    def __init__(self, store, data_dir):
        self.store = store
        self.data_dir = data_dir.resolve()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sandbox")
        self.gate = Lock()
        self.jobs = {}
        self.demo_lock = Lock()

    def start(self, options, token):
        run_id = uuid4().hex
        cancelled = Event()
        with self.gate:
            run = self.store.create(run_id, options)
            self.jobs[run_id] = cancelled
            self.pool.submit(self._run, run, token, cancelled)
        return run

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

    def teardown(self, run_id):
        with self.gate:
            if run_id in self.jobs:
                self.jobs[run_id].set()
            run = self.store.get(run_id)
            if run["status"] == "queued":
                self.jobs.pop(run_id, None)
                message = "Run cancelled before provisioning."
                return self.store.update(
                    run_id, status="cancelled", error=message, log=f"{message}\n",
                    steps={step: {"status": "succeeded" if step == "teardown" else "skipped"} for step in STEPS},
                    container={"id": None, "status": "torn_down"},
                )
            self._teardown(run_id)
        return self.store.get(run_id)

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

        with self.gate:
            if cancelled.is_set():
                return
            self.store.update(run_id, status="running")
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
                if run["auto_teardown"] or cancelled.is_set():
                    try:
                        self._teardown(run_id)
                    except CommandError:
                        status = "failed"
                        error = error or "Container teardown failed. Retry manually."
                if cancelled.is_set() and status == "succeeded":
                    status = "cancelled"
                self.store.update(run_id, status=status, error=error)
                self.jobs.pop(run_id, None)
