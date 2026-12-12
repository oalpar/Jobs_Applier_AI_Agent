"""The curated tracker importer keeps history, company limits, confirmed answers and outcome evidence."""

from __future__ import annotations

import csv
from pathlib import Path

from click.testing import CliRunner

from aihawk.cli import main as cli_main
from aihawk.config import load_config
from aihawk.database import Job
from aihawk.resume_integration import (
    canonical_application,
    confirmed_answers,
    import_answers,
    install_resume,
    plan_queue,
    read_tracker,
    sync_tracker,
)
from aihawk.store import Proof, Store

FIELDS = ["Company", "Role", "Location", "Pay Range", "Date Added to List", "Location Type", "Workforce Type", "Application Link", "Apply Date", "Interview 1 Date", "Interview 1 Type", "Result Date", "Result", "Notes"]


def row(company: str = "Acme", role: str = "Engineer", url: str = "https://jobs.lever.co/acme/1", applied: str = "", result: str = "", notes: str = "") -> dict[str, str]:
    return dict.fromkeys(FIELDS, "") | {
        "Company": company,
        "Role": role,
        "Location": "Singapore",
        "Application Link": url,
        "Apply Date": applied,
        "Result": result,
        "Notes": notes,
    }


def write_tracker(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_form_variants_and_tracking_parameters_have_one_comparison_key() -> None:
    ashby = "https://jobs.ashbyhq.com/acme/abc/application?utm_source=board&departmentId=one"
    lever = "https://jobs.lever.co/acme/abc/apply?utm_source=board&src=email"
    assert canonical_application(ashby) == "https://jobs.ashbyhq.com/acme/abc?departmentId=one"
    assert canonical_application(lever) == "https://jobs.lever.co/acme/abc"


def test_a_linkedin_row_uses_its_recorded_employer_form() -> None:
    linkedin = row(url="https://www.linkedin.com/jobs/view/123", notes="Found online. Form: https://jobs.ashbyhq.com/acme/abc/application")
    plan = plan_queue([linkedin])
    assert [entry.job.url for entry in plan.entries] == ["https://jobs.ashbyhq.com/acme/abc/application"]


def test_the_queue_excludes_history_duplicates_ineligible_rows_and_company_overflow() -> None:
    rows = [
        row(url="https://jobs.lever.co/acme/1", applied="1 Nov 2026"),
        row(url="https://jobs.lever.co/acme/2", applied="1 Nov 2026"),
        row(url="https://jobs.lever.co/acme/3", applied="1 Nov 2026"),
        row(url="https://jobs.lever.co/acme/4"),
        row(company="Beta", url="https://jobs.ashbyhq.com/beta/1/application"),
        row(company="Beta", url="https://jobs.ashbyhq.com/beta/1"),
        row(company="Gamma", url="https://www.linkedin.com/jobs/view/123"),
        row(company="Delta", url="https://jobs.lever.co/delta/1", notes="Needs user decision"),
        row(company="Echo", url="https://jobs.lever.co/echo/1", result="broken link"),
    ]
    plan = plan_queue(rows)
    assert [entry.job.url for entry in plan.entries] == ["https://jobs.ashbyhq.com/beta/1/application", "https://www.linkedin.com/jobs/view/123"]
    assert plan.skipped == {
        "already_applied": 3,
        "closed_or_resolved": 1,
        "company_limit": 1,
        "duplicate": 1,
        "needs_review_or_ineligible": 1,
    }


def test_company_aliases_and_selected_rows_share_the_same_limit() -> None:
    rows = [
        row(company="Air Wallex", url="https://jobs.lever.co/air/1", applied="1 Nov 2026"),
        row(company="AirWallex", url="https://jobs.lever.co/air/2", applied="1 Nov 2026"),
        row(company="AIR WALLEX", url="https://jobs.lever.co/air/3"),
        row(company="AirWallex", url="https://jobs.lever.co/air/4"),
    ]
    plan = plan_queue(rows)
    assert [entry.job.url for entry in plan.entries] == ["https://jobs.lever.co/air/3"]
    assert plan.skipped["company_limit"] == 1


def test_only_explicit_default_sections_become_answers(tmp_path: Path) -> None:
    path = tmp_path / "looking_for.md"
    path.write_text(
        """# Looking For
## Target Roles
- Backend engineer
## Application Defaults
- Salary expectation/current salary questions: write "-".
- First name: Ada.
- If unsure about an application question, leave it blank for manual completion later.
## Work Authorization
- Work authorization/sponsorship: needs employer sponsorship.
## Target Locations
- Primary: Singapore
""",
        encoding="utf-8",
    )
    assert confirmed_answers(path) == {
        "salary_expectation_current_salary_questions": "-",
        "first_name": "Ada.",
        "application_rule_3": "If unsure about an application question, leave it blank for manual completion later.",
        "work_authorization_sponsorship": "needs employer sponsorship.",
    }


def test_priority_roles_locations_and_additional_facts_drive_discovery(tmp_path: Path) -> None:
    answers = tmp_path / "looking_for.md"
    answers.write_text(
        """## Target Roles
- Priority order: 1. Forward Deployed Engineer (FDE), 2. AI Engineer, 3. Backend Engineer (BE) / Software Engineer
- Target level: Mid / Senior
## Target Locations
- Priority order: Australia, United Kingdom, Singapore, Dubai
## Application Defaults
- Salary expectation/current salary questions: write "-".
## Additional Application Facts (23 Nov 2026)
- Recommended expected salary: SGD 150,000/year for base-salary fields.
""",
        encoding="utf-8",
    )
    resume = tmp_path / "resume.txt"
    resume.write_text("Synthetic candidate with enough resume text for local installation and discovery testing.", encoding="utf-8")
    workspace = tmp_path / "workspace"
    install_resume(load_config(workspace), resume, answers)
    config = load_config(workspace)
    assert config.filters.include == ("Forward Deployed Engineer", "AI Engineer", "Backend Engineer", "Software Engineer")
    assert config.filters.locations == ("Australia", "United Kingdom", "Singapore", "Dubai")
    assert config.filters.countries == ("AU", "GB", "SG", "AE")
    assert config.filters.cities == ("Singapore", "Dubai")
    assert config.goals.startswith("Mid/senior roles in this priority order: Forward Deployed Engineer")
    assert confirmed_answers(answers)["recommended_expected_salary"] == "SGD 150,000/year for base-salary fields."


def test_import_installs_the_exact_resume_answers_and_jobs_without_a_model(tmp_path: Path) -> None:
    answers = tmp_path / "looking_for.md"
    answers.write_text("## Target Roles\n- Backend engineer\n## Application Defaults\n- First name: Ada.\n", encoding="utf-8")
    resume = tmp_path / "resume.txt"
    resume.write_text("Ada Rossi\nBackend engineer with distributed systems experience and a complete synthetic CV.", encoding="utf-8")
    workspace = tmp_path / "workspace"
    install_resume(load_config(workspace), resume, answers)
    store = Store(workspace / "data" / "jobs.db")
    assert import_answers(store, answers) == 1
    job = Job("https://jobs.lever.co/acme/1", "Acme", "Engineer", "Singapore", "https://jobs.lever.co/acme/1", "https://jobs.lever.co/acme/1", "notes")
    assert store.add_all([job, job]) == 1
    assert store.answers()["first_name"] == "Ada."
    assert (workspace / "data" / "cvs" / "original-cv.txt").read_bytes() == resume.read_bytes()
    config = load_config(workspace)
    assert config.cv.read_text(encoding="utf-8") == resume.read_text(encoding="utf-8")
    assert config.filters.include == ("Backend engineer",)
    store.close()


def test_sync_updates_only_confirmed_and_uncertain_outcomes(tmp_path: Path) -> None:
    tracker = tmp_path / "applications.csv"
    rows = [
        row(role="Sent", url="https://jobs.lever.co/acme/1"),
        row(role="Uncertain", url="https://jobs.ashbyhq.com/acme/2/application"),
        row(role="Blocked", url="https://jobs.lever.co/acme/3"),
    ]
    write_tracker(tracker, rows)
    store = Store(tmp_path / "jobs.db")
    for item in rows:
        store.add(Job(item["Application Link"], item["Company"], item["Role"], "Singapore", item["Application Link"], item["Application Link"], ""))
    store.set_status(rows[0]["Application Link"], "submitted", "filled")
    store.set_proof(rows[0]["Application Link"], Proof("2026-12-11T09:30:00+00:00", "https://jobs.lever.co/acme/thanks", "submitted", "Application received", "thanks", "proof.png"))
    store.set_status(rows[1]["Application Link"], "unconfirmed", "clicked")
    store.set_status(rows[2]["Application Link"], "blocked", "missing answer")
    assert sync_tracker(store, tracker) == {"not_submitted": 1, "submitted": 1, "uncertain": 1}
    _, updated = read_tracker(tracker)
    assert updated[0]["Apply Date"] == "11 Dec 2026"
    assert "AIHawk confirmed submission: Application received" in updated[0]["Notes"]
    assert updated[1]["Apply Date"] == "" and updated[1]["Result"] == "submission uncertain"
    assert "reconcile manually before retrying" in updated[1]["Notes"]
    assert updated[2] == rows[2]
    assert not tracker.with_name(tracker.name + ".tmp").exists()
    store.close()


def test_the_cli_accepts_an_isolated_workspace(tmp_path: Path, monkeypatch) -> None:
    seen = []

    class FakeApp:
        def __init__(self, workspace: Path, resume: Path | None) -> None:
            seen.append((workspace, resume))

        def run(self) -> None:
            pass

    monkeypatch.setattr("aihawk.tui.AIHawk", FakeApp)
    result = CliRunner().invoke(cli_main, ["--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert seen == [(tmp_path.resolve(), None)]
