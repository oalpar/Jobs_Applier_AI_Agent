# Durable application fleet

`python -m aihawk.fleet` coordinates a durable SQLite queue and isolated AIHawk subprocesses. It supports queues of thousands of roles without sharing a Firefox profile, a worker `jobs.db`, or worker `applied.csv`. Only the coordinator writes the main `applications.csv`.

The fleet accepts public HTTP(S) application pages, including LinkedIn Easy Apply, Ashby, Greenhouse, Lever, Workday, Workable, SmartRecruiters, and company-owned forms. Selection is based on qualifications and eligibility rather than the application platform. It does not automatically retry `unconfirmed` or `submission_uncertain` roles, because either can mean that submission completed before confirmation was lost.

## Discovery input

Pass one or more JSON files. Each file is either a list or an object with a `jobs` list (`roles`, `items`, `applications`, and `candidates` are also accepted):

```json
{
  "jobs": [
    {
      "company": "Example",
      "title": "Backend Engineer",
      "location": "Singapore",
      "url": "https://jobs.ashbyhq.com/example/posting-id",
      "apply_url": "https://jobs.ashbyhq.com/example/posting-id/application",
      "description": "Role description",
      "score": 0.91
    }
  ]
}
```

`title` can also be `role`; `apply_url` can be omitted when `url` is already the direct ATS form. Existing tracker history, eligible unapplied tracker rows, queued and claimed roles, confirmed submissions, and uncertain submissions all count toward the three-role company limit. Canonical ATS form variants and tracking-parameter duplicates count as one role. `--max-per-company` can lower the limit, but cannot raise it above three.

## Commands

Run these from the AIHawk project root. The template is the already configured single-runtime workspace containing `aihawk.yaml`, the CV, and application answers. Use a fleet root outside that template.

Enqueue discovery without starting a browser:

```bash
.venv/Scripts/python.exe -m aihawk.fleet enqueue \
  --fleet /path/to/fleet \
  --tracker /path/to/applications.csv \
  --discovery /path/to/discovery-1.json /path/to/discovery-2.json \
  --max-per-company 3
```

New roles are appended to the tracker atomically with blank Apply Date and discovery provenance in Notes. Enqueue does not mark a role applied.

Run the first 25-role live pilot with three workers:

```bash
.venv/Scripts/python.exe -m aihawk.fleet run \
  --fleet /path/to/fleet \
  --tracker /path/to/applications.csv \
  --template /path/to/configured-aihawk-workspace \
  --limit 25 \
  --workers 3 \
  --lease 3600
```

**This command fills and submits real applications.** It first recovers expired claims, then processes at most 25 new claims. A worker runtime is reused sequentially; one worker never has two assignments at once. Choose a lease longer than the slowest expected application. The default is 3600 seconds.

Inspect counts and the ten most recent outcomes:

```bash
.venv/Scripts/python.exe -m aihawk.fleet status \
  --fleet /path/to/fleet \
  --recent 10
```

Recover expired claims explicitly and reconcile the tracker:

```bash
.venv/Scripts/python.exe -m aihawk.fleet recover \
  --fleet /path/to/fleet \
  --tracker /path/to/applications.csv
```

Reconcile all durable queue outcomes after an interrupted coordinator, or restore a missing queue-owned tracker row:

```bash
.venv/Scripts/python.exe -m aihawk.fleet sync \
  --fleet /path/to/fleet \
  --tracker /path/to/applications.csv
```

`sync` is idempotent. Confirmed submissions fill only a blank Apply Date and append confirmation evidence once. Uncertain outcomes set Result to `submission uncertain` and leave Apply Date blank. Blocked, refused, and failed outcomes do not mark the tracker applied.

## Layout and durability

```text
fleet/
  queue.db                 # canonical job key, status, lease, attempts, result, proof, error
  assignments/             # one immutable assignment UUID per attempt
  results/                 # one unique result JSON per assignment
  worker-1/
    aihawk.yaml, cv.md, ...
    data/jobs.db
    data/proofs/
    browser-profile/
    applied.csv
  worker-2/ ...
  worker-3/ ...
```

Worker runtimes copy configuration, credentials, plugins, and the kept CV from the template. Template answers are imported into each worker's fresh store. The large job library, template jobs, old proofs, applied history, and browser profile are not copied. Each real assignment invokes `Session.apply(item, log)` in a separate Python process, so model spend accounting is process-local.

Claims use `BEGIN IMMEDIATE` and a conditional `queued -> claimed` update. Status/company/lease indexes keep claim, cap, and recovery lookups bounded as the queue grows. A run lock prevents concurrent runners; an operating-system tracker lock serializes CSV writers and is released if a coordinator crashes.

A worker that returns `blocked`, `refused`, or `failed` stays terminal until explicitly retried. A worker exception, missing result, mismatched result, or expired lease becomes `submission_uncertain`. A normal clicked-but-unconfirmed result remains `unconfirmed`. Both require manual employer-side reconciliation. Proof URLs, evidence, page text, and screenshot paths are retained in `queue.db`; proof files remain in the isolated worker runtime.

After supplying new answers, explicitly retry only non-submitted outcomes:

```bash
.venv/Scripts/python.exe -m aihawk.fleet retry \
  --fleet /path/to/fleet \
  --tracker /path/to/applications.csv \
  --template /path/to/configured-aihawk-workspace \
  --limit 25 --workers 3 --lease 3600
```

Retries preserve attempt counts and never requeue `submitted`, `unconfirmed`, or `submission_uncertain` roles. Worker answers are refreshed from the template before every run without deleting worker history, proofs, or browser profiles.
