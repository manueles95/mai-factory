import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from threading import Lock


STEPS = ("provision", "clone", "run_agent", "push_pr", "teardown")


class RunStore:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = Lock()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS factories (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")

    def create(self, run_id, options):
        run = {
            **{key: value for key, value in options.items() if key not in {"github_token", "devin_api_key"}},
            "id": run_id,
            "factory_id": options.get("factory_id"),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "queued",
            "steps": {step: {"status": "pending"} for step in STEPS},
            "logs": "",
            "diff": "",
            "pr": None,
            "devin_session": None,
            "error": None,
            "container": {"id": None, "status": "not_started"},
        }
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO runs VALUES (?, ?)", (run_id, json.dumps(run)))
        return run

    def get(self, run_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT payload FROM runs WHERE id = ?", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def list(self, factory_id=None):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT payload FROM runs ORDER BY rowid DESC").fetchall()
        fields = ("id", "created_at", "status", "repo_url", "task_prompt", "container",
                  "factory_id", "agent_mode", "devin_session")
        return [
            {key: run.get(key) for key in fields}
            for run in (json.loads(row[0]) for row in rows)
            if factory_id is None or run.get("factory_id") == factory_id
        ]

    def create_factory(self, factory_id, config):
        now = datetime.now(timezone.utc).isoformat()
        factory = {
            **{key: value for key, value in config.items() if key not in {"github_token", "devin_api_key"}},
            "id": factory_id,
            "created_at": now,
            "updated_at": now,
            "status": config.get("status", "running"),
        }
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO factories VALUES (?, ?)", (factory_id, json.dumps(factory)))
        return factory

    def get_factory(self, factory_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT payload FROM factories WHERE id = ?", (factory_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def list_factories(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT payload FROM factories ORDER BY rowid DESC").fetchall()
        return [json.loads(row[0]) for row in rows]

    def update_factory(self, factory_id, **fields):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("SELECT payload FROM factories WHERE id = ?", (factory_id,)).fetchone()
            if row is None:
                return None
            factory = json.loads(row[0])
            factory.update({key: value for key, value in fields.items()
                            if key not in {"id", "created_at", "github_token", "devin_api_key"}})
            factory["updated_at"] = datetime.now(timezone.utc).isoformat()
            db.execute("UPDATE factories SET payload = ? WHERE id = ?", (json.dumps(factory), factory_id))
        return factory

    def delete_factory(self, factory_id):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            return db.execute("DELETE FROM factories WHERE id = ?", (factory_id,)).rowcount > 0

    def update(self, run_id, *, step=None, log=None, **fields):
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            run = json.loads(db.execute("SELECT payload FROM runs WHERE id = ?", (run_id,)).fetchone()[0])
            run.update(fields)
            if step:
                name, status = step
                run["steps"][name] = {"status": status}
            if log:
                logs = run["logs"] + log
                if len(logs) > 120_000:
                    logs = "[Earlier logs truncated]\n" + logs[-119_970:]
                run["logs"] = logs
            db.execute("UPDATE runs SET payload = ? WHERE id = ?", (json.dumps(run), run_id))
        return run
