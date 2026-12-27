import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationInfo, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .engine import DEMO, CommandError, SandboxRunner, containers, github_repo, health
from .store import RunStore


ROOT = Path(__file__).resolve().parent
REQUIRED_FIELDS = {
    "repo_url": "Repo URL",
    "base_branch": "Base Branch",
    "task_prompt": "Task Prompt",
}


class LaunchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)

    repo_url: str = Field(default=DEMO, min_length=1, max_length=2048)
    base_branch: str = Field(default="main", min_length=1, max_length=200)
    task_prompt: str = Field(min_length=1, max_length=8000)
    agent_mode: Literal["demo_agent", "custom_command"] = "demo_agent"
    custom_command: str = Field(default="", max_length=8000, validate_default=True)
    github_token: SecretStr | None = Field(default=None, max_length=512)
    cpu_limit: float = Field(default=1, ge=0.25, le=4)
    memory_mb: int = Field(default=512, ge=128, le=4096)
    auto_teardown: bool = True

    @field_validator("repo_url", "base_branch", "task_prompt", mode="before")
    @classmethod
    def trim_required(cls, value, info: ValidationInfo):
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError(f"{REQUIRED_FIELDS[info.field_name]} is required.")
        return value

    @field_validator("repo_url")
    @classmethod
    def validate_repo(cls, url):
        if url == DEMO:
            return url
        try:
            parts = urlsplit(url)
        except ValueError:
            raise ValueError("Enter a valid Git HTTPS URL.") from None
        try:
            port = parts.port
        except ValueError:
            raise ValueError("Repo URL port must be an integer from 1 to 65535.") from None
        if port == 0 or parts.netloc.endswith(":"):
            raise ValueError("Repo URL port must be an integer from 1 to 65535.")
        if (parts.scheme != "https" or not parts.hostname or not parts.path.strip("/")
                or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment or re.search(r"[\s\\\x00-\x1f]", url)):
            raise ValueError("Use demo://sample-app or a Git HTTPS URL without embedded credentials.")
        return url

    @field_validator("base_branch")
    @classmethod
    def validate_branch(cls, value):
        if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._/-]*", value)
                or ".." in value or value.endswith(".")
                or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))):
            raise ValueError("Enter a valid Git branch name.")
        return value

    @field_validator("task_prompt", "custom_command")
    @classmethod
    def reject_null_bytes(cls, value):
        if "\x00" in value:
            raise ValueError("Null bytes are not supported.")
        return value

    @field_validator("custom_command")
    @classmethod
    def validate_command(cls, value, info: ValidationInfo):
        if info.data.get("agent_mode") == "custom_command" and not value:
            raise ValueError("Enter a shell command for Custom Command mode.")
        return value

    @field_validator("github_token", mode="before")
    @classmethod
    def validate_token(cls, value):
        if isinstance(value, str) and value and not re.fullmatch(r"[!-~]+", value):
            raise ValueError("A GitHub token cannot contain whitespace or control characters.")
        return value

    @field_validator("github_token")
    @classmethod
    def validate_token_repo(cls, value, info: ValidationInfo):
        if value and "repo_url" in info.data and not github_repo(info.data["repo_url"]):
            raise ValueError("A GitHub token requires an https://github.com/OWNER/REPO URL.")
        return value


def create_app(data_dir=None):
    data_dir = Path(data_dir or os.environ.get("SANDBOX_DATA_DIR", ROOT.parent / "data"))

    @asynccontextmanager
    async def lifespan(app):
        app.state.store = RunStore(data_dir / "runs.db")
        app.state.runner = SandboxRunner(app.state.store, data_dir)
        try:
            yield
        finally:
            app.state.runner.pool.shutdown()

    app = FastAPI(title="Agent Sandbox Runner", lifespan=lifespan, docs_url=None, redoc_url=None)
    allowed_hosts = ["localhost", "127.0.0.1", "testserver", *os.environ.get("SANDBOX_ALLOWED_HOSTS", "").split(",")]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[host for host in allowed_hosts if host])

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        if request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            return JSONResponse({"detail": "Connect through a local or trusted authenticated proxy."}, status_code=403)
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and origin not in {
                f"http://{request.headers.get('host')}", f"https://{request.headers.get('host')}",
            }:
                return JSONResponse({"detail": "Cross-origin requests are not allowed."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "base-uri 'none'; object-src 'none'"
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse(
            {"detail": [{"loc": issue["loc"], "msg": issue["msg"].removeprefix("Value error, "),
                         "type": issue["type"]} for issue in exc.errors()]},
            status_code=422,
        )

    def find_run(run_id):
        run = app.state.store.get(run_id)
        if run is None:
            raise HTTPException(404, "Run not found.")
        return run

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(ROOT / "static" / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(ROOT / "static" / "favicon.svg", media_type="image/svg+xml")

    @app.get("/api/health")
    def get_health():
        return health()

    @app.get("/api/containers")
    def get_containers():
        try:
            return containers()
        except CommandError:
            raise HTTPException(503, "Docker is unavailable.") from None

    @app.get("/api/runs")
    def get_runs():
        return app.state.store.list()

    @app.post("/api/runs", status_code=202)
    def launch(options: LaunchOptions):
        values = options.model_dump(exclude={"github_token"})
        token = options.github_token.get_secret_value() if options.github_token else None
        return app.state.runner.start(values, token)

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        return find_run(run_id)

    @app.post("/api/runs/{run_id}/teardown")
    def teardown(run_id: str):
        find_run(run_id)
        try:
            return app.state.runner.teardown(run_id)
        except CommandError:
            raise HTTPException(503, "Docker could not verify teardown. Retry manually.") from None

    return app


app = create_app()
