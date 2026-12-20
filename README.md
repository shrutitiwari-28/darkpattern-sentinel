# DarkPattern Sentinel

[![CI](https://github.com/shrutitiwari-28/darkpattern-sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/shrutitiwari-28/darkpattern-sentinel/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**An AI that plans the test, code that proves the finding, a human who signs the fix.**

Sentinel checks an online store for three dark patterns named in India's CCPA 2023 guidelines (**basket sneaking**, **drip pricing**, **false urgency**), proves each one in three fresh browsers, drafts a fix, waits for a person to approve that exact diff, re-proves, and seals a tamper-evident receipt.

**Try it:** [Live app](<SENTINEL_ENGINE_URL>) · [Sample Store A](<STORE_A_URL>) · [Sample Store B](https://store-b-ocfrfqqjia-el.a.run.app) · [90-second demo](<DEMO_VIDEO_URL>)

> Findings are evidence of a pattern, not a legal opinion. This is a technical check, not legal advice.

---

## Why it's built this way

Most AI audit tools show a screenshot to an LLM and ask *"is this a dark pattern?"*. The answer is unrepeatable and can't be defended. Sentinel splits the work:

| Job | Who does it | Why |
| :--- | :--- | :--- |
| Plan the test (which selectors, which pages) | Gemini, with a scripted fallback | Flexible on pages it hasn't seen |
| Decide whether a pattern exists | Plain Playwright code, 3/3 agreement across fresh browser contexts | Repeatable, no model judgment |
| Draft the fix | Gemini or deterministic fixers (recorded as `patch_source`) | Engine builds the diff; only 3 files are allowed |
| Approve the fix | A human, by SHA-256 of the exact diff | A changed byte means a rejected approval (`403`) |
| Remember what happened | Hash-chained receipt ledger | Tampering is detectable |

If Gemini times out (20 s) or fails, the audit still completes with `planner_source: fallback` and a visible, redacted reason.

---

## 60-second walkthrough

1. Open the live app and pick **Store A**. Flip a pattern on under **Sample sandboxes**.
2. Click **Run Compliance Audit**. Watch the four stages with real millisecond timings.
3. Read the findings: the selector, the numbers (for example `$139.99 → $154.49`), a `3/3` pre-flight badge, and before/after screenshots.
4. Open **Forensics** and try the wrong-hash test. You get a `403` and the state doesn't move.
5. Click **Approve Fix & Re-Prove**. Three new browsers re-check the patched pages.
6. Read the sealed receipt, then run the tamper simulation. It shows the stored vs. recomputed hash and which later receipts become unlinked. Your real ledger is untouched.

---

## Architecture

```text
Dashboard
  └── sentinel-engine (FastAPI)
        ├── Planner: Gemini or fallback
        ├── Prover: Playwright × 3 fresh contexts
        ├── Store A / Store B
        ├── Draft diff + sandbox pre-flight
        ├── Human approves SHA-256
        ├── Re-prove patched sandbox × 3
        └── Hash-chained receipts (GCS create-only objects)
```

---

## Results (measured, not estimated)

| Metric | Result | Source |
| :--- | :--- | :--- |
| Median audit time (local, Store A, N=10) | 7.01 s (p95 8.34 s), 10/10 identical verdicts | `docs/benchmark.md` |
| Detection accuracy on both sample stores | 48/48 pattern calls, 16/16 exact matches, clean stores produce zero proposals | `docs/eval.md` |
| Live audit time (Cloud Run) | `<LIVE_MEDIAN>` | `docs/live-smoke.md` |
| Automated tests | 76 unit tests + 8 browser checks, run in CI | `.github/workflows/ci.yml` |

*The accuracy run uses sample stores built by the author, so treat it as a regression test of the detectors, not proof that they generalize to arbitrary sites.*

---

## Verify a receipt yourself

Every audit ends in a receipt that commits to the previous receipt, the plan, both proofs, and the approved diff.

```text
Store A   receipt_id: rcpt-23ee2b1a70ee   run: run-4879110708
          approved diff: 14d294ab…686745  receipt hash: 318e2fc7…00760e

Store B   receipt_id: rcpt-2267d8914af3   run: run-d3e1d1913f
          approved diff: 94d30340…aeafd2  receipt hash: 1ab3481e…ea3b0b
```

Check live: `<SENTINEL_ENGINE_URL>/verify-receipt/rcpt-23ee2b1a70ee` · `<SENTINEL_ENGINE_URL>/verify-receipt/rcpt-2267d8914af3`

Full receipts for both stores are in `docs/sample-receipts/`.

---

## Security model

- **Allowlist:** patches can only touch `templates/cart.html`, `templates/checkout.html`, and `static/store.js`, inside an isolated per-run sandbox.
- **Approval gate:** approval must carry the exact diff SHA-256 and a per-run nonce cookie (`HttpOnly`, `SameSite=Lax`). A stale awaiting run resets after 10 minutes.
- **No arbitrary-URL auditing:** deliberately excluded because fetching user-supplied URLs from a cloud service is a server-side request forgery (SSRF) risk. Only the sample stores and a pasted-HTML heuristic preview are supported.
- **Secrets:** the Gemini key lives in the environment or Secret Manager, never in git (history checked).

---

## Limitations

- It covers three patterns, and detection is tuned to the sample stores' page structure. A real store needs a new plan, and the planner is the part meant to adapt.
- The ledger is tamper-evident, not tamper-proof: without an external signature, someone who controls the whole box could rewrite it. Create-only GCS objects raise the bar. Signing receipts with a managed key is the next step.
- Screenshots illustrate; the proof is the DOM check.
- The demo runs one audit at a time.

---

## Run it locally

```bash
cp .env.example .env            # add GEMINI_API_KEY (optional: without it, the fallback planner is used)
pip install -r sentinel-engine/requirements.txt && playwright install chromium

# three terminals
cd store-service   && uvicorn app:app --port 8000
cd store-b         && uvicorn app:app --port 8002
cd sentinel-engine && uvicorn main:app --port 8001      # open [http://127.0.0.1:8001](http://127.0.0.1:8001)
```

**Docker (from the repo root):**

```bash
docker build -f sentinel-engine/Dockerfile -t sentinel-engine .
```

**Tests:**

```bash
ruff check . && pytest
```

---

## Repository layout

```text
sentinel-engine/  FastAPI orchestrator, planner, prover, patcher, receipts, dashboard (static/)
store-service/    Sample Store A (:8000)
store-b/          Sample Store B with different selectors (:8002)
scripts/          benchmark.py, run_eval.py, live_smoke.py
docs/             benchmark, eval, live-smoke results, sample receipts
tests/            76 unit tests (no browser needed)
```

---

## API

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/state` | Current state, proofs, proposal, receipt |
| `POST` | `/api/audit` | Plan, prove, draft; pauses at approval |
| `POST` | `/api/approve` | Needs the diff SHA-256 and nonce; re-proves and seals |
| `POST` | `/api/reject` | Reject the proposal |
| `POST` | `/api/reset` | Back to idle |
| `GET` | `/api/report/{run_id}` | JSON/print report |
| `GET` | `/verify-receipt/{id}` | Verify one receipt |
| `GET` | `/api/health/deep` | Store, browser, and storage health |

---

## License

MIT
```
