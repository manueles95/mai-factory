import os
import re
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, ValidationInfo, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .engine import DEMO, DEVIN_API_BASE, CommandError, SandboxRunner, containers, github_repo, health
from .store import RunStore


ROOT = Path(__file__).resolve().parent
SECRET_FIELDS = {"github_token", "devin_api_key"}
AgentMode = Literal["devin", "demo_agent", "custom_command"]
REQUIRED_FIELDS = {
    "repo_url": "Repo URL",
    "base_branch": "Base Branch",
    "task_prompt": "Task Prompt",
}


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)


class RunConfig(InputModel):
    repo_url: str = Field(default=DEMO, min_length=1, max_length=2048)
    base_branch: str = Field(default="main", min_length=1, max_length=200)
    agent_mode: AgentMode = "demo_agent"
    custom_command: str = Field(default="", max_length=8000, validate_default=True)
    github_token: SecretStr | None = Field(default=None, max_length=512)
    devin_api_key: SecretStr | None = Field(default=None, max_length=512)
    devin_api_base: str = Field(default=DEVIN_API_BASE, max_length=2048)
    devin_playbook_id: str = ""
    devin_prompt_prefix: str = Field(default="", max_length=8000)
    cpu_limit: float = Field(default=1, ge=0.25, le=4)
    memory_mb: int = Field(default=512, ge=128, le=4096)
    auto_teardown: bool = True

    @field_validator("repo_url", "base_branch", "task_prompt", mode="before", check_fields=False)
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

    @field_validator("task_prompt", "custom_command", check_fields=False)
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

    @field_validator("github_token", "devin_api_key", mode="before")
    @classmethod
    def validate_token(cls, value, info: ValidationInfo):
        if isinstance(value, str) and value and not re.fullmatch(r"[!-~]+", value):
            credential = "GitHub token" if info.field_name == "github_token" else "Devin API key"
            raise ValueError(f"A {credential} cannot contain whitespace or control characters.")
        return value

    @field_validator("github_token")
    @classmethod
    def validate_token_repo(cls, value, info: ValidationInfo):
        if (value and info.data.get("agent_mode") != "devin"
                and "repo_url" in info.data and not github_repo(info.data["repo_url"])):
            raise ValueError("A GitHub token requires an https://github.com/OWNER/REPO URL.")
        return value

    @field_validator("devin_api_base")
    @classmethod
    def validate_devin_api_base(cls, url):
        message = "Use an HTTPS Devin API URL, or HTTP on localhost or 127.0.0.1 for local testing."
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise ValueError(message) from None
        local_http = parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1"}
        if (not (parts.scheme == "https" or local_http) or not parts.hostname
                or parts.username is not None or parts.password is not None or port == 0
                or parts.netloc.endswith(":") or re.search(r"[\s\\?#\x00-\x1f\x7f]", url)):
            raise ValueError(message)
        return url


class LaunchOptions(RunConfig):
    factory_id: str | None = None
    task_prompt: str = Field(min_length=1, max_length=8000)


class FactoryConfig(RunConfig):
    name: str = Field(min_length=1, max_length=200)
    repo_url: str = Field(min_length=1, max_length=2048)


class RunOverrides(InputModel):
    repo_url: str | None = None
    base_branch: str | None = None
    agent_mode: AgentMode | None = None
    custom_command: str | None = None
    github_token: SecretStr | None = None
    devin_api_key: SecretStr | None = None
    devin_api_base: str | None = None
    devin_playbook_id: str | None = None
    devin_prompt_prefix: str | None = Field(default=None, max_length=8000)
    cpu_limit: float | None = None
    memory_mb: int | None = None
    auto_teardown: bool | None = None


class FactoryUpdate(RunOverrides):
    name: str | None = None


class FactoryRunOptions(RunOverrides):
    task_prompt: str


def input_values(options, **kwargs):
    fields = options.model_dump(**kwargs)
    return {key: value.get_secret_value() if isinstance(value, SecretStr) else value
            for key, value in fields.items()}


def validate_options(model, values):
    try:
        return model.model_validate(values)
    except ValidationError as exc:
        raise RequestValidationError([dict(issue, loc=("body", *issue["loc"])) for issue in exc.errors()]) from None


def create_app(data_dir=None):
    data_dir = Path(data_dir or os.environ.get("SANDBOX_DATA_DIR", ROOT.parent / "data"))

    @asynccontextmanager
    async def lifespan(app):
        app.state.store = RunStore(data_dir / "runs.db")
        app.state.runner = SandboxRunner(app.state.store, data_dir)
        app.state.factory_secrets = {}
        try:
            yield
        finally:
            app.state.runner.shutdown()

    app = FastAPI(title="Agent Sandbox Runner", lifespan=lifespan, docs_url=None, redoc_url=None)
    factory_gate = Lock()
    allowed_hosts = ["localhost", "127.0.0.1", "testserver", *os.environ.get("SANDBOX_ALLOWED_HOSTS", "").split(",")]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[host for host in allowed_hosts if host])

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        if request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            return JSONResponse({"detail": "Connect through a local or trusted authenticated proxy."}, status_code=403)
        if request.method in {"POST", "PATCH", "DELETE"}:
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

    def find_factory(factory_id):
        factory = app.state.store.get_factory(factory_id)
        if factory is None:
            raise HTTPException(404, "Factory not found.")
        return factory

    def factory_response(factory, run_count=None):
        factory_id = factory["id"]
        secrets = app.state.factory_secrets.get(factory_id, {})
        return {
            **factory,
            "has_devin_api_key": bool(secrets.get("devin_api_key") or os.environ.get("DEVIN_API_KEY")),
            "has_github_token": bool(secrets.get("github_token")),
            "run_count": len(app.state.store.list(factory_id)) if run_count is None else run_count,
        }

    def set_factory_secrets(factory_id, options):
        secrets = input_values(options, include=SECRET_FIELDS)
        app.state.factory_secrets[factory_id] = {name: value for name, value in secrets.items() if value}

    def start_run(options, factory_name=None):
        values = options.model_dump(exclude=SECRET_FIELDS)
        if factory_name is not None:
            values["factory_name"] = factory_name
        secrets = input_values(options, include=SECRET_FIELDS)
        return app.state.runner.start(values, secrets["github_token"], secrets["devin_api_key"])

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
    def get_runs(factory_id: str | None = None):
        return app.state.store.list(factory_id)

    @app.post("/api/runs", status_code=202)
    def launch(options: LaunchOptions):
        return start_run(options)

    @app.get("/api/factories")
    def get_factories():
        with factory_gate:
            counts = Counter(run["factory_id"] for run in app.state.store.list())
            return [factory_response(factory, counts[factory["id"]]) for factory in app.state.store.list_factories()]

    @app.post("/api/factories", status_code=201)
    def create_factory(options: FactoryConfig):
        with factory_gate:
            factory_id = uuid4().hex
            factory = app.state.store.create_factory(factory_id, options.model_dump(exclude=SECRET_FIELDS))
            set_factory_secrets(factory_id, options)
            return factory_response(factory, 0)

    @app.get("/api/factories/{factory_id}")
    def get_factory(factory_id: str):
        with factory_gate:
            return factory_response(find_factory(factory_id))

    @app.patch("/api/factories/{factory_id}")
    def update_factory(factory_id: str, patch: FactoryUpdate):
        with factory_gate:
            factory = find_factory(factory_id)
            values = {key: factory[key] for key in FactoryConfig.model_fields if key in factory}
            values.update(app.state.factory_secrets.get(factory_id, {}))
            values.update(input_values(patch, exclude_unset=True))
            options = validate_options(FactoryConfig, values)
            factory = app.state.store.update_factory(factory_id, **options.model_dump(exclude=SECRET_FIELDS))
            set_factory_secrets(factory_id, options)
            return factory_response(factory)

    @app.delete("/api/factories/{factory_id}", status_code=204)
    def delete_factory(factory_id: str):
        with factory_gate:
            if not app.state.store.delete_factory(factory_id):
                raise HTTPException(404, "Factory not found.")
            app.state.factory_secrets.pop(factory_id, None)

    def set_factory_status(factory_id, status):
        with factory_gate:
            factory = app.state.store.update_factory(factory_id, status=status)
            if factory is None:
                raise HTTPException(404, "Factory not found.")
            return factory_response(factory)

    @app.post("/api/factories/{factory_id}/start")
    def start_factory(factory_id: str):
        return set_factory_status(factory_id, "running")

    @app.post("/api/factories/{factory_id}/stop")
    def stop_factory(factory_id: str):
        return set_factory_status(factory_id, "stopped")

    @app.post("/api/factories/{factory_id}/runs", status_code=202)
    def launch_factory_run(factory_id: str, overrides: FactoryRunOptions):
        with factory_gate:
            factory = find_factory(factory_id)
            if factory["status"] == "stopped":
                raise HTTPException(409, "Factory is stopped. Start it before launching a run.")
            values = {key: factory[key] for key in RunConfig.model_fields if key in factory}
            values.update(app.state.factory_secrets.get(factory_id, {}))
            values.update(input_values(overrides, exclude_unset=True))
            options = validate_options(LaunchOptions, dict(values, factory_id=factory_id))
            return start_run(options, factory["name"])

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
