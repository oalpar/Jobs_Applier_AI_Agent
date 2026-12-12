# Curated tracker integration

This fork can use an existing `applications.csv`, `looking_for.md`, and resume instead of generating a search plan. It accepts public application pages, including LinkedIn Easy Apply, ATS platforms, and company-owned forms. Duplicates, resolved roles, ineligible notes, and companies over the application limit are skipped.

## 1. Preview without writing anything

```bash
python -m aihawk.resume_integration check \
  --workspace /path/to/isolated-aihawk \
  --tracker /path/to/applications.csv \
  --limit 5
```

The selected rows and skip reasons are printed as JSON. The tracker is not changed. Invalid or missing application URLs are reported as `no_supported_employer_url` for compatibility with earlier runs.

## 2. Import into an isolated workspace

```bash
python -m aihawk.resume_integration import \
  --workspace /path/to/isolated-aihawk \
  --tracker /path/to/applications.csv \
  --answers /path/to/looking_for.md \
  --resume /path/to/resume.pdf \
  --limit 5 \
  --max-per-company 3
```

This installs the exact resume, extracts its text locally, imports Application Defaults, Work Authorization, and Additional Application Facts, and adds the selected jobs to AIHawk's store. Target-role and location priorities are refreshed from `looking_for.md` for discovery. It makes no model call and does not start a browser. Existing and newly queued applications count toward the company limit.

To use a Kimi Code membership API key instead of OrcaRouter, add `--kimi-model kimi-for-coding` (or `--kimi-model k3.1-pro` when included in the membership). Add `--kimi-china` for the China endpoint. Then set `KIMI_API_KEY` from the Kimi Code Console. See [Kimi Code provider](kimi-provider.md).

Start that workspace with:

```bash
aihawk --workspace /path/to/isolated-aihawk
```

Review the imported roles before selecting them. AIHawk asks for one confirmation for the selected batch and then submits each validated form. Required answers not stated in the CV or imported defaults are supposed to end as `missing_info`, not be invented. This remains a model instruction, so verify the first sandbox and live runs carefully.

Set `AIHAWK_DRY_RUN=1` for a form-filling trial. Upstream's dry-run is not a browser-level submission guard; use local test forms when accidental submission would matter. Set `AIHAWK_DISABLE_TELEMETRY=1` to disable PostHog events in this fork.

## 3. Synchronize outcomes

After an application run:

```bash
python -m aihawk.resume_integration sync \
  --workspace /path/to/isolated-aihawk \
  --tracker /path/to/applications.csv
```

Only two outcomes change the tracker:

- `submitted`: fill an empty Apply Date and append the confirmation evidence to Notes.
- `unconfirmed`: mark Result as `submission uncertain` and require manual reconciliation before any retry.

Blocked, refused, failed, and unmatched records do not alter the tracker. The CSV is replaced atomically only when a confirmed or uncertain outcome was matched.
