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

    def create(self, run_id, options):
        run = {
            **options,
            "id": run_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "queued",
            "steps": {step: {"status": "pending"} for step in STEPS},
            "logs": "",
            "diff": "",
            "pr": None,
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

    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT payload FROM runs ORDER BY rowid DESC").fetchall()
        fields = ("id", "created_at", "status", "repo_url", "task_prompt", "container")
        return [{key: run[key] for key in fields} for run in (json.loads(row[0]) for row in rows)]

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
