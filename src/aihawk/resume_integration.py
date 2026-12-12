"""Import a curated application tracker without weakening its eligibility and answer rules."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

from aihawk.config import CONFIG_FILE, Config, load_config
from aihawk.database import Job
from aihawk.profile import CV_NAME_FILE, read_resume
from aihawk.store import Store

ANSWER_SECTION_PREFIXES = ("application defaults", "work authorization", "additional application facts", "additional confirmed application facts")
COUNTRY_CODES = {
    "australia": "AU",
    "united kingdom": "GB",
    "germany": "DE",
    "finland": "FI",
    "singapore": "SG",
    "hong kong": "HK",
    "qatar": "QA",
    "dubai": "AE",
}
CITY_NAMES = {"singapore", "hong kong", "dubai"}
SKIP_RESULTS = {"broken", "broken link", "rejected", "submission uncertain", "submission_uncertain"}
SKIP_NOTES = (
    "needs user decision",
    "strictly disallow visa sponsorship",
    "does not sponsor",
    "cannot sponsor",
    "no visa sponsorship",
    "only hire candidates with valid work authorization",
)
IGNORED_QUERY = {"gh_src", "src", "ref", "source"}
REQUIRED_COLUMNS = {"Company", "Role", "Location", "Application Link", "Apply Date", "Result", "Notes"}


@dataclass(frozen=True)
class QueueEntry:
    row: int
    job: Job


@dataclass(frozen=True)
class QueuePlan:
    entries: tuple[QueueEntry, ...]
    skipped: dict[str, int]


def company_key(company: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", company.casefold())


def canonical_application(url: str) -> str:
    """One comparison key for a posting and its ATS application-form variants."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    path = re.sub(r"/+$", "", parts.path)
    if "ashbyhq.com" in host and path.endswith("/application"):
        path = path[: -len("/application")]
    if "lever.co" in host and path.endswith("/apply"):
        path = path[: -len("/apply")]
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in IGNORED_QUERY
    ]
    return urlunsplit((parts.scheme.lower() or "https", parts.netloc.lower(), path, urlencode(sorted(query)), ""))


def application_url(row: dict[str, str]) -> str:
    """Any public application page, including LinkedIn Easy Apply or an employer's own form."""
    candidates = [row.get("Application Link", "").strip()]
    match = re.search(r"\bForm:\s*(https?://[^\s]+)", row.get("Notes", ""))
    if match:
        candidates.insert(0, match.group(1).rstrip(".,;"))
    for url in candidates:
        parts = urlsplit(url)
        if parts.scheme.lower() in {"http", "https"} and parts.hostname:
            return url
    return ""


def read_tracker(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        fields = list(reader.fieldnames or [])
        missing = REQUIRED_COLUMNS - set(fields)
        if missing:
            raise ValueError(f"{path} is missing columns: {', '.join(sorted(missing))}")
        return fields, list(reader)


def plan_queue(rows: list[dict[str, str]], limit: int = 5, max_per_company: int = 3) -> QueuePlan:
    """Select direct, unapplied roles while counting history and the new queue against company limits."""
    if limit < 0 or max_per_company < 1:
        raise ValueError("limit must be nonnegative and max_per_company must be positive")
    used = Counter()
    seen = set()
    for row in rows:
        if row.get("Apply Date", "").strip() or row.get("Result", "").strip().lower() in {"submission uncertain", "submission_uncertain"}:
            used[company_key(row.get("Company", ""))] += 1
            url = application_url(row)
            if url:
                seen.add(canonical_application(url))
    entries: list[QueueEntry] = []
    skipped: Counter[str] = Counter()
    for number, row in enumerate(rows, 2):
        if len(entries) >= limit:
            skipped["over_batch_limit"] += 1
            continue
        company = company_key(row.get("Company", ""))
        result = row.get("Result", "").strip().lower()
        notes = row.get("Notes", "")
        url = application_url(row)
        reason = ""
        if row.get("Apply Date", "").strip():
            reason = "already_applied"
        elif result in SKIP_RESULTS or result:
            reason = "closed_or_resolved"
        elif not row.get("Company", "").strip() or not row.get("Role", "").strip():
            reason = "incomplete_row"
        elif any(phrase in notes.lower() for phrase in SKIP_NOTES):
            reason = "needs_review_or_ineligible"
        elif not url:
            reason = "no_supported_employer_url"
        elif canonical_application(url) in seen:
            reason = "duplicate"
        elif used[company] >= max_per_company:
            reason = "company_limit"
        if reason:
            skipped[reason] += 1
            continue
        key = canonical_application(url)
        seen.add(key)
        used[company] += 1
        job = Job(url, row["Company"].strip(), row["Role"].strip(), row.get("Location", "").strip(), url, url, notes)
        entries.append(QueueEntry(number, job))
    return QueuePlan(tuple(entries), dict(sorted(skipped.items())))


def _answer_name(text: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", text.casefold())).strip("_")


def confirmed_answers(path: Path) -> dict[str, str]:
    """Only explicit application defaults and work-authorization facts, not goals or inferred preferences."""
    answers: dict[str, str] = {}
    section = ""
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("## "):
            section = line[3:].strip().casefold()
            continue
        if not any(section.startswith(prefix) for prefix in ANSWER_SECTION_PREFIXES) or not line.startswith("- "):
            continue
        text = line[2:].strip()
        if not text:
            continue
        if ":" in text:
            name, value = text.split(":", 1)
        else:
            name, value = f"Application rule {len(answers) + 1}", text
        value = value.strip()
        if value.lower().startswith("write "):
            value = value[6:].strip()
        quoted = re.fullmatch(r'"(.*)"\.?', value)
        if quoted:
            value = quoted.group(1)
        key = _answer_name(name)
        if key and value:
            answers[key] = value
    return answers


def target_titles(path: Path) -> list[str]:
    titles: list[str] = []
    section = ""
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("## "):
            section = line[3:].strip().casefold()
            continue
        if section != "target roles" or not line.startswith("- "):
            continue
        text = line[2:].strip()
        if text.casefold().startswith("target level"):
            continue
        value = text.split(":", 1)[1] if ":" in text else text
        for part in value.split(","):
            title = re.sub(r"^\s*\d+\.\s*", "", part).strip()
            title = re.sub(r"\([^)]*\)", "", title).strip()
            for alternative in title.split("/"):
                alternative = alternative.strip()
                if alternative and alternative not in titles:
                    titles.append(alternative)
    return titles


def target_locations(path: Path) -> list[str]:
    section = ""
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("## "):
            section = line[3:].strip().casefold()
            continue
        if section == "target locations" and line.startswith("- ") and "priority order:" in line.casefold():
            return [place.strip() for place in line.split(":", 1)[1].split(",") if place.strip()]
    return []


def import_answers(store: Store, path: Path) -> int:
    answers = confirmed_answers(path)
    for name, value in answers.items():
        store.set_answer(name, value, source=path.name)
    return len(answers)


def install_resume(config: Config, resume: Path, answers: Path) -> None:
    """Install the exact CV without a model-generated search profile or contact extraction."""
    text = read_resume(resume)
    config.workspace.mkdir(parents=True, exist_ok=True)
    config.cv.write_text(text, encoding="utf-8")
    kept = config.data_dir / "cvs"
    kept.mkdir(parents=True, exist_ok=True)
    for old in kept.glob("original-cv.*"):
        old.unlink()
    shutil.copyfile(resume, kept / f"original-cv{resume.suffix.lower()}")
    (kept / CV_NAME_FILE).write_text(resume.name, encoding="utf-8")
    settings_path = config.workspace / CONFIG_FILE
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8-sig")) if settings_path.is_file() else {}
    settings = settings or {}
    filters = settings.setdefault("filters", {})
    titles = target_titles(answers)
    places = target_locations(answers)
    if titles:
        filters.pop("plan", None)
        filters["include"] = titles
    if places:
        filters["locations"] = places
        filters["countries"] = [COUNTRY_CODES[place.casefold()] for place in places if place.casefold() in COUNTRY_CODES]
        filters["cities"] = [place for place in places if place.casefold() in CITY_NAMES]
    if titles:
        settings["goals"] = (
            f"Mid/senior roles in this priority order: {', '.join(titles)}. "
            f"Target locations in this priority order: {', '.join(places)}. "
            "Employer sponsorship is required; skip postings that strictly disallow it. At most three applications per company."
        )
    else:
        settings.setdefault("goals", "Apply only to curated roles imported from the existing application tracker.")
    settings_path.write_text(yaml.safe_dump(settings, allow_unicode=True, sort_keys=False), encoding="utf-8")


def configure_kimi(workspace: Path, model: str, china: bool = False, open_platform: bool = False, key_env: str = "KIMI_API_KEY") -> None:
    """Use a Kimi Code or Kimi Open Platform key for every model call, including structured scoring."""
    path = workspace / CONFIG_FILE
    settings = yaml.safe_load(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    settings = settings or {}
    if open_platform:
        base_url = "https://api.moonshot.cn/v1" if china else "https://api.moonshot.ai/v1"
    else:
        base_url = "https://api.kimi.com/coding/v1" if china else "https://api.kimi.ai/coding/v1"
    settings.update({
        "base_url": base_url,
        "key_env": key_env,
        "key_url": "https://www.kimi.com/code/docs/en/",
        "model": model,
        "quick_model": model,
        "decision_model": model,
    })
    path.write_text(yaml.safe_dump(settings, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _tracker_date(value: str) -> str:
    parsed = datetime.fromisoformat(value)
    return f"{parsed.day} {parsed.strftime('%b %Y')}"


def _append_note(row: dict[str, str], note: str) -> None:
    notes = row.get("Notes", "").strip()
    if note not in notes:
        row["Notes"] = f"{notes} {note}".strip()


def sync_tracker(store: Store, path: Path) -> dict[str, int]:
    """Write only confirmed submissions and uncertain outcomes back to their exact tracker rows."""
    fields, rows = read_tracker(path)
    by_url = {}
    for row in rows:
        url = application_url(row)
        if url:
            by_url[canonical_application(url)] = row
    counts: Counter[str] = Counter()
    for item in store.sent():
        row = by_url.get(canonical_application(item.job.url)) or by_url.get(canonical_application(item.job.apply_url))
        if row is None:
            counts["unmatched"] += 1
            continue
        if item.status == "submitted":
            if not row.get("Apply Date", "").strip():
                row["Apply Date"] = _tracker_date(item.when)
            evidence = " ".join(item.proof.evidence.split()) or "confirmation recorded by AIHawk"
            _append_note(row, f"AIHawk confirmed submission: {evidence}")
            counts["submitted"] += 1
        elif item.status == "unconfirmed":
            row["Result"] = "submission uncertain"
            _append_note(row, "AIHawk clicked submit but found no confirmation; reconcile manually before retrying.")
            counts["uncertain"] += 1
        else:
            counts["not_submitted"] += 1
    if counts["submitted"] or counts["uncertain"]:
        temp = path.with_name(path.name + ".tmp")
        with temp.open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp, path)
    return dict(sorted(counts.items()))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "import", "sync"))
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--tracker", type=Path, required=True)
    parser.add_argument("--answers", type=Path)
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--max-per-company", type=int, default=3)
    parser.add_argument("--kimi-model", help="Configure Kimi Code with this model ID, such as kimi-for-coding or k3.1-pro")
    parser.add_argument("--kimi-china", action="store_true", help="Use the China endpoint instead of the overseas endpoint")
    parser.add_argument("--kimi-open-platform", action="store_true", help="Use the pay-as-you-go Kimi Open Platform instead of Kimi Code")
    parser.add_argument("--kimi-key-env", default="KIMI_API_KEY", help="Environment variable holding the Kimi key")
    args = parser.parse_args(argv)
    if args.command == "sync":
        store = Store(args.workspace.resolve() / "data" / "jobs.db")
        try:
            print(json.dumps(sync_tracker(store, args.tracker.resolve()), sort_keys=True))
        finally:
            store.close()
        return
    _, rows = read_tracker(args.tracker.resolve())
    plan = plan_queue(rows, args.limit, args.max_per_company)
    report = {
        "selected": [{"row": entry.row, "company": entry.job.company, "role": entry.job.title, "url": entry.job.url} for entry in plan.entries],
        "skipped": plan.skipped,
    }
    if args.command == "check":
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    if not args.answers or not args.resume:
        parser.error("import requires --answers and --resume")
    if (args.kimi_china or args.kimi_open_platform) and not args.kimi_model:
        parser.error("--kimi-china and --kimi-open-platform require --kimi-model")
    config = load_config(args.workspace.resolve())
    install_resume(config, args.resume.resolve(), args.answers.resolve())
    if args.kimi_model:
        configure_kimi(config.workspace, args.kimi_model, args.kimi_china, args.kimi_open_platform, args.kimi_key_env)
    store = Store(config.store_file)
    try:
        report["answers_imported"] = import_answers(store, args.answers.resolve())
        report["jobs_imported"] = store.add_all([entry.job for entry in plan.entries])
    finally:
        store.close()
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
