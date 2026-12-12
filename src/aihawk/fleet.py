"""A durable queue of isolated AIHawk application workers."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

from aihawk.database import Job
from aihawk.resume_integration import application_url, canonical_application, company_key, plan_queue, read_tracker

STATUSES = ("queued", "claimed", "submitted", "unconfirmed", "blocked", "refused", "failed", "submission_uncertain")
COUNTED_STATUSES = ("queued", "claimed", "submitted", "unconfirmed", "submission_uncertain")
RESULT_STATUSES = frozenset({"submitted", "unconfirmed", "blocked", "refused", "failed", "submission_uncertain"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_key TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    company_key TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT NOT NULL,
    url TEXT NOT NULL,
    apply_url TEXT NOT NULL,
    description TEXT NOT NULL,
    score REAL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claimed_at TEXT,
    lease_until TEXT,
    worker_id TEXT,
    assignment_id TEXT,
    result_at TEXT,
    result_path TEXT,
    result_json TEXT,
    summary TEXT,
    reason TEXT,
    error TEXT,
    proof_at TEXT,
    proof_url TEXT,
    proof_verdict TEXT,
    proof_evidence TEXT,
    proof_text TEXT,
    screenshot TEXT,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs (status, created_at, job_key);
CREATE INDEX IF NOT EXISTS jobs_company_status ON jobs (company_key, status);
CREATE INDEX IF NOT EXISTS jobs_status_lease ON jobs (status, lease_until);
"""
Executor = Callable[[dict[str, Any]], dict[str, Any]]


class FleetError(Exception):
    """The fleet cannot safely continue."""


@dataclass(frozen=True)
class Candidate:
    job: Job
    score: float | None
    source: str
    provenance: str


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def _write_tracker(path: Path, fields: list[str], rows: list[dict[str, str]]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


@contextmanager
def _file_lock(path: Path, blocking: bool = True) -> Iterator[None]:
    """An operating-system lock, released even if its owner crashes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(lock.fileno(), mode, 1)
            except OSError as error:
                raise FleetError(f"Another coordinator holds {path.name}.") from error
        else:
            import fcntl

            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except OSError as error:
                raise FleetError(f"Another coordinator holds {path.name}.") from error
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _discovery_entries(path: Path) -> list[Any]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for name in ("jobs", "roles", "items", "applications", "candidates"):
            entries = payload.get(name)
            if isinstance(entries, list):
                return entries
        if any(name in payload for name in ("url", "apply_url", "Application Link")):
            return [payload]
    raise ValueError(f"{path} must be a job list or an object containing a jobs list")


def _text(item: dict[str, Any], *names: str) -> str:
    for name in names:
        value = item.get(name)
        if value is not None:
            return str(value).strip()
    return ""


def _candidate(item: Any, path: Path, number: int) -> tuple[Candidate | None, str]:
    if not isinstance(item, dict):
        return None, "invalid"
    row = {
        "Company": _text(item, "company", "Company"),
        "Role": _text(item, "title", "role", "Role", "job_title"),
        "Location": _text(item, "location", "Location"),
        "Application Link": _text(item, "apply_url", "application_url", "Application Link", "url", "job_url"),
        "Apply Date": "",
        "Result": "",
        "Notes": _text(item, "notes", "Notes"),
    }
    plan = plan_queue([row], limit=1)
    if not plan.entries:
        return None, next(iter(plan.skipped), "invalid")
    form = application_url(row)
    key = canonical_application(form)
    original_url = _text(item, "url", "job_url") or form
    description = _text(item, "description", "summary")
    score: float | None = None
    if item.get("score") is not None and not isinstance(item["score"], bool):
        try:
            score = float(item["score"])
        except (TypeError, ValueError):
            return None, "invalid_score"
    job = Job(key, row["Company"], row["Role"], row["Location"], original_url, form, description)
    source = json.dumps({"file": str(path.resolve()), "entry": number}, ensure_ascii=False)
    provenance = f"AIHawk fleet discovery: {path.name} entry {number}."
    if row["Notes"]:
        provenance = f"{provenance} {row['Notes']}"
    return Candidate(job, score, source, provenance), ""


class Fleet:
    """One coordinator-owned queue, tracker, and collection of isolated runtimes."""

    def __init__(self, root: Path, tracker: Path | None = None, template: Path | None = None) -> None:
        self.root = root.resolve()
        self.tracker = tracker.resolve() if tracker else None
        self.template = template.resolve() if template else None
        self.root.mkdir(parents=True, exist_ok=True)
        self.assignments = self.root / "assignments"
        self.results = self.root / "results"
        self.assignments.mkdir(exist_ok=True)
        self.results.mkdir(exist_ok=True)
        self._db = sqlite3.connect(self.root / "queue.db", timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("PRAGMA busy_timeout = 30000")
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _tracker_path(self) -> Path:
        if self.tracker is None:
            raise FleetError("This command requires --tracker.")
        return self.tracker

    @contextmanager
    def _tracker_lock(self) -> Iterator[None]:
        with _file_lock(self.root / "tracker.lock"):
            yield

    def enqueue(self, discoveries: list[Path], max_per_company: int = 3) -> dict[str, Any]:
        """Add new public application pages and atomically add their unapplied tracker rows."""
        if not 1 <= max_per_company <= 3:
            raise ValueError("max_per_company must be between 1 and 3")
        candidates: list[Candidate] = []
        skipped: Counter[str] = Counter()
        for path in discoveries:
            for number, item in enumerate(_discovery_entries(path), 1):
                candidate, reason = _candidate(item, path, number)
                if candidate:
                    candidates.append(candidate)
                else:
                    skipped[reason] += 1
        added: list[dict[str, Any]] = []
        with self._tracker_lock():
            tracker = self._tracker_path()
            fields, rows = read_tracker(tracker)
            used, seen = self._history(rows, max_per_company)
            self._db.execute("BEGIN IMMEDIATE")
            wrote = False
            try:
                queue_rows = self._db.execute("SELECT job_key, company_key, status FROM jobs").fetchall()
                queue_keys = {row["job_key"] for row in queue_rows}
                for row in queue_rows:
                    if row["status"] in COUNTED_STATUSES and row["job_key"] not in seen:
                        used[row["company_key"]] += 1
                        seen.add(row["job_key"])
                now = _iso(_now())
                new_rows = []
                for candidate in candidates:
                    job = candidate.job
                    if job.id in seen or job.id in queue_keys:
                        skipped["duplicate"] += 1
                        continue
                    if used[company_key(job.company)] >= max_per_company:
                        skipped["company_limit"] += 1
                        continue
                    self._db.execute(
                        """INSERT INTO jobs
                        (job_key, company, company_key, title, location, url, apply_url, description, score,
                         status, created_at, updated_at, source)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
                        (
                            job.id, job.company, company_key(job.company), job.title, job.location, job.url, job.apply_url,
                            job.description, candidate.score, now, now, candidate.source,
                        ),
                    )
                    seen.add(job.id)
                    queue_keys.add(job.id)
                    used[company_key(job.company)] += 1
                    new_rows.append(self._new_row(fields, job, candidate.provenance))
                    added.append({"job_key": job.id, "company": job.company, "title": job.title})
                if new_rows:
                    _write_tracker(tracker, fields, [*rows, *new_rows])
                    wrote = True
                self._db.commit()
            except Exception:
                self._db.rollback()
                if wrote:
                    _write_tracker(tracker, fields, rows)
                raise
        return {"enqueued": len(added), "jobs": added, "skipped": dict(sorted(skipped.items()))}

    @staticmethod
    def _history(rows: list[dict[str, str]], maximum: int) -> tuple[Counter[str], set[str]]:
        used: Counter[str] = Counter()
        seen: set[str] = set()
        for row in rows:
            result = row.get("Result", "").strip().lower()
            if row.get("Apply Date", "").strip() or result in {"submission uncertain", "submission_uncertain"}:
                used[company_key(row.get("Company", ""))] += 1
                if url := application_url(row):
                    seen.add(canonical_application(url))
        plan = plan_queue(rows, limit=len(rows), max_per_company=maximum)
        for entry in plan.entries:
            used[company_key(entry.job.company)] += 1
            seen.add(canonical_application(entry.job.apply_url))
        return used, seen

    @staticmethod
    def _new_row(fields: list[str], job: Job, provenance: str) -> dict[str, str]:
        values = {
            "Company": job.company,
            "Role": job.title,
            "Location": job.location,
            "Application Link": job.apply_url,
            "Apply Date": "",
            "Result": "",
            "Notes": provenance,
        }
        return {field: values.get(field, "") for field in fields}

    def prepare_worker(self, worker_id: int) -> Path:
        """Copy configuration and the CV, never the template's jobs, proofs, library, or browser profile."""
        if self.template is None:
            raise FleetError("This command requires --template.")
        if not self.template.is_dir():
            raise FleetError(f"Worker template does not exist: {self.template}")
        runtime = self.root / f"worker-{worker_id}"
        marker = runtime / ".fleet-ready"
        if marker.is_file():
            self._refresh_answers(runtime)
            return runtime
        if runtime.exists():
            shutil.rmtree(runtime)
        runtime.mkdir(parents=True)
        for item in self.template.iterdir():
            if item.name in {"data", "browser-profile", "applied.csv", "__pycache__"} or item.resolve() == self.root:
                continue
            destination = runtime / item.name
            if item.is_dir():
                shutil.copytree(item, destination, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(item, destination)
        (runtime / "data").mkdir()
        cvs = self.template / "data" / "cvs"
        if cvs.is_dir():
            shutil.copytree(cvs, runtime / "data" / "cvs")
        self._refresh_answers(runtime)
        marker.write_text("ready\n", encoding="utf-8")
        return runtime

    def _refresh_answers(self, runtime: Path) -> None:
        """Refresh confirmed answers without touching worker history, proofs, or browser state."""
        if self.template is None:
            return
        template_db = self.template / "data" / "jobs.db"
        if not template_db.is_file():
            return
        from aihawk.store import Store

        source = Store(template_db)
        try:
            answers = source.answers()
        finally:
            source.close()
        if not answers:
            return
        target = Store(runtime / "data" / "jobs.db")
        try:
            for name, value in answers.items():
                target.set_answer(name, value, source="fleet template")
        finally:
            target.close()

    def retry(self, job_keys: list[str] | None = None) -> dict[str, int]:
        """Explicitly requeue only roles known not to have been submitted."""
        allowed = ("blocked", "refused", "failed")
        if job_keys:
            marks = ",".join("?" for _ in job_keys)
            rows = self._db.execute(f"SELECT job_key, status FROM jobs WHERE job_key IN ({marks})", job_keys).fetchall()
        else:
            rows = self._db.execute(f"SELECT job_key, status FROM jobs WHERE status IN {allowed}").fetchall()
        eligible = [row["job_key"] for row in rows if row["status"] in allowed]
        if not eligible:
            return {"requeued": 0}
        now = _iso(_now())
        self._db.execute("BEGIN IMMEDIATE")
        self._db.executemany(
            """UPDATE jobs SET status = 'queued', updated_at = ?, claimed_at = NULL, lease_until = NULL,
               worker_id = NULL, assignment_id = NULL, result_at = NULL, result_path = NULL,
               summary = NULL, reason = NULL, error = NULL, proof_at = NULL, proof_url = NULL,
               proof_verdict = NULL, proof_evidence = NULL, proof_text = NULL, screenshot = NULL
               WHERE job_key = ? AND status IN ('blocked', 'refused', 'failed')""",
            [(now, job_key) for job_key in eligible],
        )
        self._db.commit()
        return {"requeued": len(eligible)}

    def recover(self, now: datetime | None = None) -> dict[str, int]:
        """Expired claims may have clicked submit, so none can return to the runnable queue."""
        at = _iso(now or _now())
        self._db.execute("BEGIN IMMEDIATE")
        rows = self._db.execute("SELECT job_key FROM jobs WHERE status = 'claimed' AND lease_until <= ?", (at,)).fetchall()
        self._db.execute(
            """UPDATE jobs SET status = 'submission_uncertain', updated_at = ?, result_at = ?,
               error = 'Worker lease expired; submission could have completed. Manual reconciliation is required.'
               WHERE status = 'claimed' AND lease_until <= ?""",
            (at, at, at),
        )
        self._db.commit()
        return {"recovered": len(rows)}

    def claim(self, worker_id: str, lease_seconds: float, assignment_id: str | None = None, job_key: str | None = None) -> dict[str, Any] | None:
        """Atomically claim one queued role; terminal and uncertain statuses are never selected."""
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        assignment = assignment_id or uuid.uuid4().hex
        now = _now()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            if job_key:
                row = self._db.execute("SELECT * FROM jobs WHERE job_key = ? AND status = 'queued'", (job_key,)).fetchone()
            else:
                row = self._db.execute(
                    """SELECT * FROM jobs WHERE status = 'queued'
                       ORDER BY score IS NULL, score DESC, created_at, job_key LIMIT 1"""
                ).fetchone()
            if row is None:
                self._db.rollback()
                return None
            claimed = self._db.execute(
                """UPDATE jobs SET status = 'claimed', attempts = attempts + 1, claimed_at = ?, lease_until = ?,
                   updated_at = ?, worker_id = ?, assignment_id = ?, error = NULL
                   WHERE job_key = ? AND status = 'queued'""",
                (_iso(now), _iso(now + timedelta(seconds=lease_seconds)), _iso(now), worker_id, assignment, row["job_key"]),
            )
            if claimed.rowcount != 1:
                self._db.rollback()
                return None
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return self._job(self._db.execute("SELECT * FROM jobs WHERE job_key = ?", (row["job_key"],)).fetchone()) | {
            "worker_id": worker_id,
            "assignment_id": assignment,
        }

    def _assignment(self, worker_id: int, lease_seconds: float, job_key: str | None = None) -> dict[str, Any] | None:
        claimed = self.claim(str(worker_id), lease_seconds, job_key=job_key)
        if claimed is None:
            return None
        assignment_id = claimed["assignment_id"]
        runtime = self.prepare_worker(worker_id)
        result_path = self.results / f"{assignment_id}.json"
        assignment = claimed | {
            "runtime": str(runtime),
            "assignment_path": str(self.assignments / f"{assignment_id}.json"),
            "result_path": str(result_path),
        }
        _write_json(Path(assignment["assignment_path"]), assignment)
        return assignment

    def run(
        self,
        limit: int = 25,
        workers: int = 3,
        lease_seconds: float = 3600,
        executor: Executor | None = None,
        job_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run at most limit new claims, with only the coordinator consuming worker results."""
        if limit < 0:
            raise ValueError("limit must be nonnegative")
        if not 1 <= workers <= 64:
            raise ValueError("workers must be between 1 and 64")
        execute = executor or subprocess_executor
        outcomes: Counter[str] = Counter()
        sync_errors = 0
        remaining = list(job_keys) if job_keys is not None else None
        with _file_lock(self.root / "run.lock", blocking=False):
            self.recover()
            for worker_id in range(1, workers + 1):
                self.prepare_worker(worker_id)
            available = list(range(1, workers + 1))
            pending: dict[Future[dict[str, Any]], dict[str, Any]] = {}
            claimed = 0
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fleet") as pool:
                while available or pending:
                    while available and claimed < limit and (remaining is None or remaining):
                        worker_id = available.pop(0)
                        job_key = remaining.pop(0) if remaining is not None else None
                        assignment = self._assignment(worker_id, lease_seconds, job_key)
                        if assignment is None:
                            available.append(worker_id)
                            break
                        claimed += 1
                        pending[pool.submit(execute, assignment)] = assignment
                    if not pending:
                        break
                    done, _ = wait(tuple(pending), return_when="FIRST_COMPLETED")
                    for future in done:
                        assignment = pending.pop(future)
                        try:
                            result = future.result()
                        except Exception as error:  # noqa: BLE001  An executor crash has no safe submission verdict.
                            result = self._crash_result(assignment, f"{type(error).__name__}: {error}")
                        outcome = self._consume_result(assignment, result)
                        outcomes[outcome] += 1
                        available.append(int(assignment["worker_id"]))
                        try:
                            self._sync_from_queue([assignment["job_key"]])
                        except (OSError, ValueError, FleetError):
                            sync_errors += 1
            try:
                self._sync_from_queue()
            except (OSError, ValueError, FleetError):
                sync_errors += 1
        return {"claimed": claimed, "outcomes": dict(sorted(outcomes.items())), "sync_errors": sync_errors}

    @staticmethod
    def _crash_result(assignment: dict[str, Any], error: str) -> dict[str, Any]:
        return {
            "assignment_id": assignment["assignment_id"],
            "job_key": assignment["job_key"],
            "worker_id": assignment["worker_id"],
            "status": "submission_uncertain",
            "summary": "The worker ended without a reliable outcome; do not retry automatically.",
            "error": error,
            "proof": {},
        }

    def _consume_result(self, assignment: dict[str, Any], result: dict[str, Any]) -> str:
        expected = (assignment["assignment_id"], assignment["job_key"], str(assignment["worker_id"]))
        if not isinstance(result, dict) or (result.get("assignment_id"), result.get("job_key"), str(result.get("worker_id"))) != expected:
            result = self._crash_result(assignment, "Missing, malformed, or mismatched worker result.")
        status = result.get("status")
        if status not in RESULT_STATUSES:
            result = self._crash_result(assignment, f"Invalid worker status: {status!r}")
            status = "submission_uncertain"
        result_path = Path(assignment["result_path"])
        _write_json(result_path, result)
        proof = result.get("proof") if isinstance(result.get("proof"), dict) else {}
        now = _iso(_now())
        updated = self._db.execute(
            """UPDATE jobs SET status = ?, updated_at = ?, result_at = ?, result_path = ?, result_json = ?,
               summary = ?, reason = ?, error = ?, proof_at = ?, proof_url = ?, proof_verdict = ?, proof_evidence = ?,
               proof_text = ?, screenshot = ?, lease_until = NULL
               WHERE job_key = ? AND status = 'claimed' AND assignment_id = ?""",
            (
                status, now, now, str(result_path), json.dumps(result, ensure_ascii=False), str(result.get("summary") or ""),
                str(result.get("reason") or ""), str(result.get("error") or ""), str(proof.get("at") or ""),
                str(proof.get("url") or ""), str(proof.get("verdict") or ""), str(proof.get("evidence") or ""),
                str(proof.get("text") or ""), str(proof.get("screenshot") or ""), assignment["job_key"], assignment["assignment_id"],
            ),
        )
        self._db.commit()
        return status if updated.rowcount == 1 else "stale_result"

    def sync(self) -> dict[str, int]:
        return self._sync_from_queue()

    def _sync_from_queue(self, job_keys: list[str] | None = None) -> dict[str, int]:
        """The sole tracker writer; safe to repeat after any interrupted coordinator run."""
        tracker = self._tracker_path()
        counts: Counter[str] = Counter()
        with self._tracker_lock():
            fields, rows = read_tracker(tracker)
            by_url = {}
            for row in rows:
                if url := application_url(row):
                    by_url[canonical_application(url)] = row
            if job_keys:
                marks = ",".join("?" for _ in job_keys)
                stored = self._db.execute(f"SELECT * FROM jobs WHERE job_key IN ({marks})", job_keys).fetchall()
            else:
                stored = self._db.execute("SELECT * FROM jobs ORDER BY created_at, job_key").fetchall()
            changed = False
            for item in stored:
                job = Job(
                    item["job_key"], item["company"], item["title"], item["location"], item["url"], item["apply_url"],
                    item["description"],
                )
                row = by_url.get(job.id)
                if row is None:
                    source = "AIHawk fleet discovery; tracker row restored during reconciliation."
                    row = self._new_row(fields, job, source)
                    rows.append(row)
                    by_url[job.id] = row
                    counts["added"] += 1
                    changed = True
                if item["status"] == "submitted":
                    if not row.get("Apply Date", "").strip():
                        row["Apply Date"] = self._tracker_date(item["proof_at"] or item["result_at"] or item["updated_at"])
                    evidence = " ".join((item["proof_evidence"] or "").split()) or "confirmation recorded by AIHawk"
                    changed |= self._append_note(row, f"AIHawk confirmed submission: {evidence}")
                    counts["submitted"] += 1
                elif item["status"] in {"unconfirmed", "submission_uncertain"}:
                    if row.get("Result") != "submission uncertain":
                        row["Result"] = "submission uncertain"
                        changed = True
                    changed |= self._append_note(
                        row, "AIHawk clicked submit or the worker stopped after claiming; reconcile manually before retrying."
                    )
                    counts["uncertain"] += 1
                else:
                    counts["not_submitted"] += 1
            if changed:
                _write_tracker(tracker, fields, rows)
        return dict(sorted(counts.items()))

    @staticmethod
    def _append_note(row: dict[str, str], note: str) -> bool:
        notes = row.get("Notes", "").strip()
        if note in notes:
            return False
        row["Notes"] = f"{notes} {note}".strip()
        return True

    @staticmethod
    def _tracker_date(value: str) -> str:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = _now()
        return f"{parsed.day} {parsed.strftime('%b %Y')}"

    @staticmethod
    def _job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_key": row["job_key"],
            "company": row["company"],
            "title": row["title"],
            "location": row["location"],
            "url": row["url"],
            "apply_url": row["apply_url"],
            "description": row["description"],
            "score": row["score"],
        }

    def status(self, recent: int = 10) -> dict[str, Any]:
        counts = {row["status"]: row["number"] for row in self._db.execute("SELECT status, count(*) AS number FROM jobs GROUP BY status")}
        rows = self._db.execute(
            """SELECT job_key, company, title, status, attempts, worker_id, result_at, proof_url, screenshot, error
               FROM jobs WHERE status != 'queued' ORDER BY updated_at DESC, job_key LIMIT ?""",
            (recent,),
        ).fetchall()
        return {
            "total": sum(counts.values()),
            "counts": {status: counts.get(status, 0) for status in STATUSES},
            "recent": [dict(row) for row in rows],
        }


def subprocess_executor(assignment: dict[str, Any]) -> dict[str, Any]:
    """Run one real application in its own Python process and read its unique result file."""
    result_path = Path(assignment["result_path"])
    completed = subprocess.run(
        [sys.executable, "-m", "aihawk.fleet", "_worker", "--assignment", assignment["assignment_path"]],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if result_path.is_file():
        return json.loads(result_path.read_text(encoding="utf-8"))
    detail = (completed.stderr or completed.stdout).strip()[-4000:]
    raise FleetError(f"Worker exited {completed.returncode} without a result. {detail}")


def run_worker(assignment_path: Path) -> None:
    """The subprocess entry point: one sequential Session.apply in an isolated runtime."""
    assignment = json.loads(assignment_path.read_text(encoding="utf-8"))
    result_path = Path(assignment["result_path"])
    result = Fleet._crash_result(assignment, "Worker did not start.")
    try:
        from aihawk.session import Session

        job = Job(
            assignment["job_key"], assignment["company"], assignment["title"], assignment["location"], assignment["url"],
            assignment["apply_url"], assignment["description"],
        )
        session = Session(Path(assignment["runtime"]))
        try:
            session.store.add(job)
            item = session.store.get(job.id)
            if item is None:
                raise FleetError("The worker could not store its assignment.")
            messages: list[str] = []
            outcome = asyncio.run(session.apply(item, messages.append))
            result = {
                "assignment_id": assignment["assignment_id"],
                "job_key": assignment["job_key"],
                "worker_id": assignment["worker_id"],
                "status": outcome.status,
                "summary": outcome.summary,
                "reason": outcome.reason,
                "proof": asdict(outcome.proof),
                "log": messages,
            }
        finally:
            session.close()
    except Exception as error:  # noqa: BLE001  The process must leave a durable, conservative result.
        result["error"] = f"{type(error).__name__}: {error}"
        result["summary"] = "The worker failed; the submission state is unknown and requires manual reconciliation."
    _write_json(result_path, result)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    enqueue = commands.add_parser("enqueue", help="Enqueue one or more discovery JSON files")
    enqueue.add_argument("--fleet", type=Path, required=True)
    enqueue.add_argument("--tracker", type=Path, required=True)
    enqueue.add_argument("--discovery", type=Path, nargs="+", required=True)
    enqueue.add_argument("--max-per-company", type=int, default=3)
    run = commands.add_parser("run", help="Claim and apply queued roles")
    run.add_argument("--fleet", type=Path, required=True)
    run.add_argument("--tracker", type=Path, required=True)
    run.add_argument("--template", type=Path, required=True)
    run.add_argument("--limit", type=int, default=25)
    run.add_argument("--workers", type=int, default=3)
    run.add_argument("--lease", type=float, default=3600, dest="lease_seconds")
    retry = commands.add_parser("retry", help="Explicitly retry blocked, refused, or failed roles with refreshed answers")
    retry.add_argument("--fleet", type=Path, required=True)
    retry.add_argument("--tracker", type=Path, required=True)
    retry.add_argument("--template", type=Path, required=True)
    retry.add_argument("--limit", type=int, default=25)
    retry.add_argument("--workers", type=int, default=3)
    retry.add_argument("--lease", type=float, default=3600, dest="lease_seconds")
    status = commands.add_parser("status", help="Show queue counts and recent outcomes")
    status.add_argument("--fleet", type=Path, required=True)
    status.add_argument("--recent", type=int, default=10)
    recover = commands.add_parser("recover", help="Expire stale claims into submission_uncertain")
    recover.add_argument("--fleet", type=Path, required=True)
    recover.add_argument("--tracker", type=Path, required=True)
    sync = commands.add_parser("sync", help="Reconcile durable queue outcomes into the tracker")
    sync.add_argument("--fleet", type=Path, required=True)
    sync.add_argument("--tracker", type=Path, required=True)
    worker = commands.add_parser("_worker")
    worker.add_argument("--assignment", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "_worker":
        run_worker(args.assignment.resolve())
        return
    template = args.template if hasattr(args, "template") else None
    tracker = args.tracker if hasattr(args, "tracker") else None
    try:
        with Fleet(args.fleet, tracker, template) as fleet:
            if args.command == "enqueue":
                report = fleet.enqueue(args.discovery, args.max_per_company)
            elif args.command == "run":
                report = fleet.run(args.limit, args.workers, args.lease_seconds)
            elif args.command == "retry":
                retry_keys = [row["job_key"] for row in fleet._db.execute("SELECT job_key FROM jobs WHERE status IN ('blocked', 'refused', 'failed')").fetchall()]
                report = {"retry": fleet.retry(retry_keys), "run": fleet.run(args.limit, args.workers, args.lease_seconds, job_keys=retry_keys)}
            elif args.command == "status":
                report = fleet.status(args.recent)
            elif args.command == "recover":
                report = fleet.recover()
                report["sync"] = fleet.sync()
            else:
                report = fleet.sync()
        print(json.dumps(report, indent=2, ensure_ascii=False))
    except (FleetError, OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"fleet: {error}\n")


if __name__ == "__main__":
    main()
