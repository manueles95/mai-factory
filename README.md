# Agent Sandbox Runner

Run a coding agent against a Git repository in its own Docker container. The dashboard follows provisioning, cloning, agent output, branch publication, and teardown. This first version is just the sandbox step; it does not plan projects or generate tickets.

## Quick start

Requires Python 3.10+, Git, and a local Docker Engine accessible to the current user. From the project root:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
docker build -f Dockerfile.sandbox -t agent-sandbox-base:latest .
.venv/bin/python -m uvicorn sandbox_runner.app:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

Open [http://localhost:8000](http://localhost:8000) and click **Launch Sandbox**. The default demo uses a real local bare Git repository, writes the task to `AGENT_NOTES.md`, runs the sample's unittest, pushes the branch to the bare repository, records a local PR and diff, and removes the container. No credentials or network access are needed after building the image.

### Run against another repository

- Enter a Git HTTPS URL and the repository's base branch. A public repo without a token produces a local PR record and diff only; nothing is pushed remotely.
- For a live GitHub PR, supply a token scoped to that repository with **Contents: Read and write** and **Pull requests: Read and write**. The backend uses it for clone, push and PR creation; it is not persisted or supplied to the agent command.
- **Demo Agent** records the prompt and runs Python unittest discovery where a test layout is present. To use your own coding tool or script, choose **Custom Command**. The command runs in `/workspace` and receives the task as `SANDBOX_TASK`. It must leave the run's branch checked out. The sandbox image contains Python, Git, Bash, curl, and jq, but no model client or API credentials.
- Leave **Auto-teardown** checked for disposable runs. Uncheck it to keep the container for debugging, then use **Tear Down** in the inspector. A no-change run does not create a PR. If GitHub rejects the PR after a successful push, the run records the branch and commit so you can recover it.

SQLite history and the demo bare repository live in `data/` by default. Set `SANDBOX_DATA_DIR` to override it. API clients can use `/openapi.json`.

## Trust boundary

Use a single runner process on a trusted workstation or disposable VM. The app is not a multi-tenant service: it accepts shell commands and stores prompts, logs, and diffs. Run only repositories and commands you trust, and never put secrets into prompts or commands. Demo sandboxes have no Docker network; remote sandboxes have standard Docker bridge networking. Containers run without root or Linux capabilities, have bounded writable tmpfs mounts, and do not receive the Docker socket.

Direct requests are accepted only from loopback. If using an authenticated local reverse proxy, set `SANDBOX_ALLOWED_HOSTS` to its external hostname, have it preserve the request Host, and keep Uvicorn's proxy header processing disabled. Do not publish this runner anonymously. A hard crash may leave an orphaned container: after restart, select the original run and use **Tear Down** where needed.

## Tests

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Integration tests use the real Docker daemon and the prebuilt sandbox image. They do not need a GitHub token.
