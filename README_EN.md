# Core-System Execution Chain Check

> The quality-control team drops a weekly batch of inpatient record lists into `inbox/batch/`; the system stitches each admission's core-system execution chain from the clause table and tells the reviewer exactly which link broke and which step is out of order. Every break carries its document ID, timestamp and the verbatim clause text so it links back to the check sheet, and once the reviewer confirms, a rectification ticket is generated and pushed to the Medical Affairs work-order system.

## 1. What It Is & Who It Is For

This is a departmental system for hospital quality-control staff in Chinese hospitals: it checks whether the mandatory core systems (pre-operative discussion, ward rounds, shift handover, critical-patient rescue, record keeping, …) were actually executed in the right order during one admission, rather than merely whether each document exists on its own. The three roles it serves are the quality-control specialist who audits a weekly list of admissions, the Medical Affairs quality post that screens new admissions and discharges, and the department director who receives a rectification item and needs to know which documents are involved and who closes the loop. Inputs arrive from three sources that all normalize to one internal structure (batch spreadsheets, HIS/EMR read-only views, and the hospital master-data service); the output is a ranked breakpoint list that a human confirms before anything is sent outward. No patient identity is stored, and the judgement kernel is fully deterministic — no model service is required, so it runs on an air-gapped hospital network.

## 2. Core Capabilities

- **One batch, every breakpoint at once** — reconstructing 60 admissions by hand takes 11.8–16.2 hours; this product produces the breakpoint list with its evidence in 0.28 seconds (calibration and per-case numbers in `reports/benchmark.md`).
- **Catches what manual review misses** — cross-system *out-of-order* execution, e.g. a pre-operative discussion note signed after the surgery order was issued. Each document looks compliant alone; only the chain shows the problem. Manual stepping missed 7 of these in the 60-case baseline; this product finds all of them.
- **Every break carries its basis** — clause number, verbatim quote, document ID and timestamp, so the answer to "on what grounds do you call this a violation?" points back to the source line.
- **One admission drawn as one execution chain** — time on the horizontal axis, core-system layers on the vertical; the inverted edge is highlighted with an alarm color and its arrow reversed, and steps that should have happened but did not are marked "not occurred" with a dashed placeholder.
- **Never guesses a missing field** — a missing emergency-exemption flag, consultation urgency, physician level or surgery grade always lands in "pending human judgement" with the missing item named; it is never silently treated as compliant.
- **Conditional rules only fire when they apply** — the 10-minute emergency consultation and 24-hour routine consultation deadlines, the grade-four surgery rule and bedside handover rule all trigger off their declared branches; an admission with no consultation at all is never queued.
- **Retrospective entries are flagged, never judged as violations**; when two timestamps are not comparable (the clause wants the order time but the source only has the note time, or only a date), the item goes to "pending human judgement" with the difference spelled out.
- **Idempotent rectification tickets** — re-confirming the same admission and clause produces one ticket only, with a receipt number; a failed outbound call goes to a pending-redelivery queue instead of vanishing. Four-role permissions are enforced server-side: an unauthorized write gets 403, the state does not change, and the attempt is audited.
- **Clause revisions never rewrite history** — the version is chosen by the time the record happened, so past admissions are still judged against the clause table that applied then; when no version matches, the item goes to "pending human judgement" with the reason.
- **Incremental re-judgement** — new data only re-judges the admissions it actually affects; re-delivering the same file neither re-judges nor opens duplicate tickets.
- **Broken channels never pretend to be fine** — six failure classes (renamed view columns, 401 from master data, renamed batch columns, outbound 429/5xx, …) can all be rehearsed, with one command producing a report with numbers.

## 3. Quick Start

```bash
cd core-system-chain-check
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
pip install -r requirements-dev.txt     # for running the tests

# one-command acceptance run (full chain, ~2 minutes or more)
bash scripts/verify.sh
```

Then start the resident service and open the browser page:

```bash
python -m csqc.service --port 8765
# open http://127.0.0.1:8765
```

The first screen is the breakpoint wall: the batch selector in the header, the summary bar (admissions / breakpoints / pending human judgement), the admission list on the left, the breakpoint list in the middle and the evidence drawer on the right. Credentials for the HIS/EMR view, the master-data service and the Medical Affairs ticket system are read from environment variables only (`.env.example`); `python -m csqc.cli doctor` reports which ones are missing.

## 4. Repository Layout

```text
core-system-chain-check/
├── src/csqc/            application code: rules, ingest adapters, graph & judge kernel, service, reports, web assets
├── tests/               unit and vertical-slice tests, tests/gold/ hand-labelled gold set, tests/stress/ synthetic stress set
├── docs/                CLI & API reference, interface spec, deployment, runbook, topic notes, output samples
├── reports/             judgement-quality evidence: gold matrix, manual baseline, failure drills
├── scripts/             sample generation, synthetic datasets, closure demo, failure drills, acceptance and screenshot scripts
├── design-system/       design tokens (tokens.json / tokens.css) — the single source of truth
├── deploy/              systemd / launchd resident units and environment templates
├── inbox/batch/         delivery directory for batch spreadsheets (the service watches it)
├── pyproject.toml       packaging and pytest configuration (src layout)
├── requirements.txt     production dependencies
└── requirements-dev.txt development and comparison-test dependencies
```

Full documentation: see README.md (Chinese)

---

## Follow Us

Scan the QR code to follow our official account for updates and community access:

![Follow Us](qrcode.jpg)