"""The fleet coordinates durable claims and isolated workers without opening a browser."""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aihawk.fleet import Fleet
from aihawk.resume_integration import read_tracker
from aihawk.store import Store

FIELDS = ["Company", "Role", "Location", "Pay Range", "Date Added to List", "Location Type", "Workforce Type", "Application Link", "Apply Date", "Interview 1 Date", "Interview 1 Type", "Result Date", "Result", "Notes"]


def tracker_row(company: str, role: str, url: str, applied: str = "") -> dict[str, str]:
    return dict.fromkeys(FIELDS, "") | {
        "Company": company,
        "Role": role,
        "Location": "Singapore",
        "Application Link": url,
        "Apply Date": applied,
    }


def write_tracker(path: Path, rows: list[dict[str, str]] | None = None) -> None:
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows or [])


def job(number: int, company: str | None = None, url: str = "") -> dict[str, Any]:
    name = company or f"Company {number}"
    return {
        "company": name,
        "title": f"Engineer {number}",
        "location": "Singapore",
        "url": url or f"https://jobs.lever.co/example/{number}",
        "apply_url": url or f"https://jobs.lever.co/example/{number}/apply?utm_source=test",
        "description": "Synthetic distributed systems role.",
        "score": number / 1000,
    }


def write_discovery(path: Path, jobs: list[dict[str, Any]]) -> None:
    path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")


def make_template(path: Path) -> Path:
    path.mkdir()
    (path / "aihawk.yaml").write_text("model: synthetic\n", encoding="utf-8")
    (path / "cv.md").write_text("Synthetic CV\n", encoding="utf-8")
    (path / "answers.yaml").write_text("answers: {}\n", encoding="utf-8")
    (path / "data" / "cvs").mkdir(parents=True)
    (path / "data" / "cvs" / "original-cv.txt").write_text("Synthetic CV\n", encoding="utf-8")
    return path


def result(assignment: dict[str, Any], status: str = "submitted") -> dict[str, Any]:
    runtime = Path(assignment["runtime"])
    return {
        "assignment_id": assignment["assignment_id"],
        "job_key": assignment["job_key"],
        "worker_id": assignment["worker_id"],
        "status": status,
        "summary": "Synthetic outcome",
        "proof": {
            "at": "2026-12-11T09:30:00+00:00",
            "url": f"https://example.test/{assignment['assignment_id']}/confirmation",
            "verdict": status,
            "evidence": "Application received" if status == "submitted" else "No confirmation",
            "text": "Synthetic page",
            "screenshot": str(runtime / "data" / "proofs" / f"{assignment['assignment_id']}.png"),
        },
    }


def queue_rows(fleet: Fleet) -> list[sqlite3.Row]:
    return fleet._db.execute("SELECT * FROM jobs ORDER BY created_at, job_key").fetchall()


def test_one_thousand_roles_enqueue_with_deduplication_and_blank_apply_dates(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    write_tracker(tracker)
    jobs = [job(number, company=f"Company {number // 2}") for number in range(1000)]
    write_discovery(discovery, jobs)
    with Fleet(tmp_path / "fleet", tracker) as fleet:
        report = fleet.enqueue([discovery])
        assert report["enqueued"] == 1000
        assert fleet.status()["counts"]["queued"] == 1000
        repeated = fleet.enqueue([discovery])
        assert repeated["enqueued"] == 0
        assert repeated["skipped"] == {"duplicate": 1000}
        indexes = fleet._db.execute("PRAGMA index_list(jobs)").fetchall()
        assert len(indexes) >= 4
    _, rows = read_tracker(tracker)
    assert len(rows) == 1000
    assert all(row["Apply Date"] == "" and row["Result"] == "" for row in rows)
    assert all("fleet discovery: discovery.json" in row["Notes"] for row in rows)


def test_concurrent_enqueue_is_atomic_for_duplicates_history_and_company_limits(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    write_tracker(tracker, [tracker_row("Acme", "Historical", "https://jobs.lever.co/acme/old", "1 Dec 2026")])
    write_discovery(discovery, [job(number, "Acme", f"https://jobs.lever.co/acme/{number}") for number in range(6)])
    barrier = threading.Barrier(2)
    with Fleet(tmp_path / "fleet", tracker):
        pass

    def enqueue(_: int) -> dict[str, Any]:
        with Fleet(tmp_path / "fleet", tracker) as fleet:
            barrier.wait(timeout=5)
            return fleet.enqueue([discovery])

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(enqueue, range(2)))
    assert sum(report["enqueued"] for report in reports) == 2
    with Fleet(tmp_path / "fleet", tracker) as fleet:
        rows = queue_rows(fleet)
        assert len(rows) == 2
        assert len({row["job_key"] for row in rows}) == 2
        assert all(row["company_key"] == "acme" for row in rows)
    _, tracked = read_tracker(tracker)
    assert len(tracked) == 3


def test_duplicate_forms_and_active_queue_company_caps_are_enforced(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    write_tracker(tracker)
    write_discovery(first, [
        job(1, "Beta", "https://jobs.ashbyhq.com/beta/abc"),
        job(2, "Beta", "https://jobs.ashbyhq.com/beta/abc/application?utm_source=duplicate"),
        job(3, "Beta", "https://jobs.ashbyhq.com/beta/def"),
        job(7, "Beta", "https://jobs.ashbyhq.com/beta/third"),
    ])
    write_discovery(second, [
        job(4, "Beta", "https://jobs.ashbyhq.com/beta/ghi"),
        job(5, "Beta", "https://jobs.ashbyhq.com/beta/jkl"),
        job(8, "Beta", "https://jobs.ashbyhq.com/beta/def/application"),
        job(6, "Gamma", "https://myworkdayjobs.com/example/6"),
    ])
    with Fleet(tmp_path / "fleet", tracker) as fleet:
        report = fleet.enqueue([first])
        assert report["enqueued"] == 3
        assert report["skipped"] == {"duplicate": 1}
        report = fleet.enqueue([second])
        assert report["enqueued"] == 1
        assert report["skipped"] == {"company_limit": 2, "duplicate": 1}


def test_begin_immediate_claims_never_give_one_job_to_two_coordinators(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    write_tracker(tracker)
    write_discovery(discovery, [job(1)])
    root = tmp_path / "fleet"
    with Fleet(root, tracker) as fleet:
        fleet.enqueue([discovery])
    with Fleet(root, tracker) as first, Fleet(root, tracker) as second:
        claimed = first.claim("worker-1", 60)
        assert claimed is not None
        assert second.claim("worker-2", 60) is None
        row = first._db.execute("SELECT status, attempts, worker_id FROM jobs").fetchone()
        assert dict(row) == {"status": "claimed", "attempts": 1, "worker_id": "worker-1"}


class ParallelExecutor:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.maximum_active = 0
        self.active = 0
        self.active_workers: set[str] = set()
        self.lock = threading.Lock()

    def __call__(self, assignment: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            assert assignment["worker_id"] not in self.active_workers
            self.active += 1
            self.active_workers.add(assignment["worker_id"])
            self.maximum_active = max(self.maximum_active, self.active)
            self.calls.append(assignment)
        try:
            time.sleep(0.02)
            runtime = Path(assignment["runtime"])
            (runtime / "data" / "proofs").mkdir(parents=True, exist_ok=True)
            (runtime / "browser-profile").mkdir(exist_ok=True)
            (runtime / "data" / "jobs.db").touch()
            (runtime / "applied.csv").write_text(f"worker {assignment['worker_id']}\n", encoding="utf-8")
            return result(assignment)
        finally:
            with self.lock:
                self.active -= 1
                self.active_workers.remove(assignment["worker_id"])


def test_twenty_five_roles_run_on_three_isolated_reused_workers(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    (template / "data" / "library").mkdir()
    (template / "data" / "library" / "large.bin").write_bytes(b"not copied")
    (template / "browser-profile").mkdir()
    (template / "browser-profile" / "parent").write_text("not copied", encoding="utf-8")
    (template / "applied.csv").write_text("not copied", encoding="utf-8")
    write_tracker(tracker)
    write_discovery(discovery, [job(number) for number in range(25)])
    executor = ParallelExecutor()
    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        fleet.enqueue([discovery])
        report = fleet.run(limit=25, workers=3, lease_seconds=60, executor=executor)
        assert report == {"claimed": 25, "outcomes": {"submitted": 25}, "sync_errors": 0}
        assert fleet.status()["counts"]["submitted"] == 25
        stored = queue_rows(fleet)
        assert all(row["attempts"] == 1 and row["proof_url"] and row["screenshot"] for row in stored)
        assert len({row["result_path"] for row in stored}) == 25
        for worker_id in (1, 2, 3):
            runtime = tmp_path / "fleet" / f"worker-{worker_id}"
            assert (runtime / "cv.md").is_file()
            assert (runtime / "data" / "jobs.db").is_file()
            assert (runtime / "browser-profile").is_dir()
            assert not (runtime / "data" / "library").exists()
            assert not (runtime / "browser-profile" / "parent").exists()
            assert (runtime / "applied.csv").read_text(encoding="utf-8") == f"worker {worker_id}\n"
        assert {call["worker_id"] for call in executor.calls} == {"1", "2", "3"}
        assert executor.maximum_active == 3
        assert len({call["assignment_id"] for call in executor.calls}) == 25
    _, rows = read_tracker(tracker)
    assert len(rows) == 25
    assert all(row["Apply Date"] == "11 Dec 2026" for row in rows)
    assert all(row["Notes"].count("AIHawk confirmed submission") == 1 for row in rows)


def test_a_mismatched_result_cannot_update_another_assignment(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    write_discovery(discovery, [job(0), job(1)])

    def mismatched(assignment: dict[str, Any]) -> dict[str, Any]:
        returned = result(assignment)
        if assignment["title"] == "Engineer 1":
            returned["job_key"] = "https://jobs.lever.co/example/2"
        return returned

    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        fleet.enqueue([discovery])
        report = fleet.run(limit=2, workers=1, executor=mismatched)
        assert report["outcomes"] == {"submission_uncertain": 1, "submitted": 1}
        rows = {row["title"]: row for row in queue_rows(fleet)}
        assert rows["Engineer 0"]["status"] == "submitted"
        assert rows["Engineer 1"]["status"] == "submission_uncertain"
        assert "mismatched worker result" in rows["Engineer 1"]["error"]
    _, tracked = read_tracker(tracker)
    outcomes = {row["Role"]: row for row in tracked}
    assert outcomes["Engineer 0"]["Apply Date"] == "11 Dec 2026"
    assert outcomes["Engineer 1"]["Apply Date"] == ""
    assert outcomes["Engineer 1"]["Result"] == "submission uncertain"


def test_expired_claims_become_uncertain_and_are_never_retried(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    write_discovery(discovery, [job(1), job(2)])
    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        fleet.enqueue([discovery])
        claimed = fleet.claim("old-worker", 30)
        assert claimed is not None
        assert fleet.recover(datetime.now(UTC) + timedelta(seconds=31)) == {"recovered": 1}
        fleet.sync()
        recovered = fleet._db.execute("SELECT * FROM jobs WHERE job_key = ?", (claimed["job_key"],)).fetchone()
        assert recovered["status"] == "submission_uncertain"
        assert recovered["attempts"] == 1
        report = fleet.run(limit=25, workers=1, executor=lambda assignment: result(assignment))
        assert report["claimed"] == 1
        assert fleet.status()["counts"] == {
            "queued": 0,
            "claimed": 0,
            "submitted": 1,
            "unconfirmed": 0,
            "blocked": 0,
            "refused": 0,
            "failed": 0,
            "submission_uncertain": 1,
        }
        assert fleet._db.execute("SELECT attempts FROM jobs WHERE job_key = ?", (claimed["job_key"],)).fetchone()[0] == 1
    _, rows = read_tracker(tracker)
    uncertain = next(row for row in rows if row["Role"] == claimed["title"])
    assert uncertain["Apply Date"] == ""
    assert uncertain["Result"] == "submission uncertain"


def test_unconfirmed_and_crashed_workers_are_not_automatically_retried(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    write_discovery(discovery, [job(0), job(1)])

    def executor(assignment: dict[str, Any]) -> dict[str, Any]:
        if assignment["title"] == "Engineer 0":
            return result(assignment, "unconfirmed")
        raise RuntimeError("synthetic process crash")

    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        fleet.enqueue([discovery])
        first = fleet.run(limit=2, workers=2, executor=executor)
        assert first["outcomes"] == {"submission_uncertain": 1, "unconfirmed": 1}
        second = fleet.run(limit=25, workers=3, executor=lambda assignment: result(assignment))
        assert second["claimed"] == 0
        assert all(row["attempts"] == 1 for row in queue_rows(fleet))
    _, rows = read_tracker(tracker)
    assert all(row["Result"] == "submission uncertain" and row["Apply Date"] == "" for row in rows)


def test_tracker_reconciliation_is_idempotent_and_single_writer(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    write_discovery(discovery, [job(1)])
    root = tmp_path / "fleet"
    with Fleet(root, tracker, template) as fleet:
        fleet.enqueue([discovery])
        fleet.run(limit=1, workers=1, executor=lambda assignment: result(assignment))
    barrier = threading.Barrier(2)

    def sync(_: int) -> dict[str, int]:
        with Fleet(root, tracker) as fleet:
            barrier.wait(timeout=5)
            return fleet.sync()

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(sync, range(2)))
    assert all(report["submitted"] == 1 for report in reports)
    _, rows = read_tracker(tracker)
    assert len(rows) == 1
    assert rows[0]["Apply Date"] == "11 Dec 2026"
    assert rows[0]["Notes"].count("AIHawk confirmed submission") == 1


def test_worker_runtime_imports_answers_but_not_template_jobs_or_proofs(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    store = Store(template / "data" / "jobs.db")
    store.set_answer("synthetic_answer", "known")
    store.close()
    (template / "data" / "proofs").mkdir()
    (template / "data" / "proofs" / "old.png").write_bytes(b"old")
    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        runtime = fleet.prepare_worker(1)
        assert not (runtime / "data" / "proofs").exists()
        assert (runtime / "data" / "jobs.db").resolve() != (template / "data" / "jobs.db").resolve()
        worker = Store(runtime / "data" / "jobs.db")
        try:
            assert worker.answers()["synthetic_answer"] == "known"
            assert worker.all() == []
        finally:
            worker.close()



def test_explicit_retry_requeues_only_non_submitted_outcomes_and_preserves_attempts(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    write_discovery(discovery, [job(0), job(1), job(2)])

    def outcomes(assignment: dict[str, Any]) -> dict[str, Any]:
        status = {"Engineer 0": "blocked", "Engineer 1": "unconfirmed", "Engineer 2": "submitted"}[assignment["title"]]
        return result(assignment, status)

    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        fleet.enqueue([discovery])
        fleet.run(limit=3, workers=1, executor=outcomes)
        assert fleet.retry() == {"requeued": 1}
        assert fleet.retry() == {"requeued": 0}
        fleet.run(limit=1, workers=1, executor=lambda assignment: result(assignment))
        rows = {row["title"]: row for row in queue_rows(fleet)}
        assert rows["Engineer 0"]["status"] == "submitted" and rows["Engineer 0"]["attempts"] == 2
        assert rows["Engineer 1"]["status"] == "unconfirmed" and rows["Engineer 1"]["attempts"] == 1
        assert rows["Engineer 2"]["status"] == "submitted" and rows["Engineer 2"]["attempts"] == 1


def test_preparing_an_existing_worker_refreshes_answers_without_deleting_proofs(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    template = make_template(tmp_path / "template")
    store = Store(template / "data" / "jobs.db")
    store.set_answer("marketing", "No")
    store.close()
    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        runtime = fleet.prepare_worker(1)
        proof = runtime / "data" / "proofs" / "old.png"
        proof.parent.mkdir()
        proof.write_bytes(b"old")
        store = Store(template / "data" / "jobs.db")
        store.set_answer("marketing", "Yes")
        store.close()
        assert fleet.prepare_worker(1) == runtime
        worker = Store(runtime / "data" / "jobs.db")
        try:
            assert worker.answers()["marketing"] == "Yes"
        finally:
            worker.close()
        assert proof.read_bytes() == b"old"



def test_run_with_job_keys_processes_only_the_selected_retry_set(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    write_discovery(discovery, [job(0), job(1), job(2)])
    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        fleet.enqueue([discovery])
        report = fleet.run(limit=3, workers=2, executor=lambda assignment: result(assignment), job_keys=[job(0)["url"], job(2)["url"]])
        assert report["claimed"] == 2
        rows = {row["job_key"]: row["status"] for row in queue_rows(fleet)}
        assert rows[job(0)["url"]] == "submitted"
        assert rows[job(1)["url"]] == "queued"
        assert rows[job(2)["url"]] == "submitted"



def test_twenty_five_roles_run_on_ten_isolated_workers(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    discovery = tmp_path / "discovery.json"
    template = make_template(tmp_path / "template")
    write_tracker(tracker)
    write_discovery(discovery, [job(number) for number in range(25)])
    barrier = threading.Barrier(10)

    class BlockingParallelExecutor(ParallelExecutor):
        def __init__(self) -> None:
            super().__init__()
            self.started = 0

        def __call__(self, assignment: dict[str, Any]) -> dict[str, Any]:
            self.started += 1
            if self.started <= 10:
                barrier.wait(timeout=5)
            return super().__call__(assignment)

    executor = BlockingParallelExecutor()
    with Fleet(tmp_path / "fleet", tracker, template) as fleet:
        fleet.enqueue([discovery])
        report = fleet.run(limit=25, workers=10, lease_seconds=60, executor=executor)
        assert report == {"claimed": 25, "outcomes": {"submitted": 25}, "sync_errors": 0}
        assert executor.maximum_active == 10
        assert {call["worker_id"] for call in executor.calls} == {str(number) for number in range(1, 11)}
        assert len({call["runtime"] for call in executor.calls}) == 10
        assert len({call["assignment_id"] for call in executor.calls}) == 25
        assert fleet.status()["counts"]["submitted"] == 25
