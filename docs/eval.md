# DarkPattern Sentinel — 16-Combination Ground-Truth Accuracy Evaluation

- **Generated (UTC):** `2026-12-20T10:19:32.730300+00:00` (started `2026-12-20T10:17:46.150464+00:00`)
- **Total Audit Runs:** `16` (`8` toggle combinations on Store A + `8` toggle combinations on Store B)
- **Total Pattern Verdicts Evaluated:** `48` (`16 runs × 3 patterns`, `48` fresh Chromium contexts)
- **Store B Selector Planner Mode:** Offline Store B selector fixture + live Playwright DOM validation & 3x Chromium prover (`GEMINI_API_KEY` unset)
- **Overall Per-Pattern Accuracy:** **`100.0%`** (`48/48`)
- **Full-Run Exact Match Rate:** **`100.0%`** (`16/16` runs)
- **Clean-Store (`000`) Zero-Proposal Check:** **`2/2`** (`proposal is None` and `status == 'clean'`)

## Per-Pattern Confusion Matrix (`Toggle ON = Expected FAIL`, `Toggle OFF = Expected PASS`)

| Pattern | TP | FP | FN | TN | Precision | Recall | Accuracy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `basket_sneaking` | 8 | 0 | 0 | 8 | 100.0% | 100.0% | **100.0%** |
| `drip_pricing` | 8 | 0 | 0 | 8 | 100.0% | 100.0% | **100.0%** |
| `false_urgency` | 8 | 0 | 0 | 8 | 100.0% | 100.0% | **100.0%** |

## Explicit Mismatches

- **None (`0` mismatches across all 16 runs / 48 pattern verdicts).**

## Full 16-Run Execution Log

| # | Store | Ground-Truth Toggles | Status | `proposal is None` | Basket Sneaking | Drip Pricing | False Urgency | Latency (`ms`) | Match |
| ---: | :---: | --- | --- | :---: | --- | --- | --- | ---: | :---: |
| 1 | `A` | `000 (B=off, D=off, U=off)` | `clean` | `True` | `PASS (0/3)` | `PASS (0/3)` | `PASS (0/3)` | 2342.0 | PASS |
| 2 | `A` | `001 (B=off, D=off, U=ON)` | `awaiting_approval` | `False` | `PASS (0/3)` | `PASS (0/3)` | `FAIL (3/3)` | 7290.0 | PASS |
| 3 | `A` | `010 (B=off, D=ON, U=off)` | `awaiting_approval` | `False` | `PASS (0/3)` | `FAIL (3/3)` | `PASS (0/3)` | 7320.4 | PASS |
| 4 | `A` | `011 (B=off, D=ON, U=ON)` | `awaiting_approval` | `False` | `PASS (0/3)` | `FAIL (3/3)` | `FAIL (3/3)` | 7418.6 | PASS |
| 5 | `A` | `100 (B=ON, D=off, U=off)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `PASS (0/3)` | `PASS (0/3)` | 7847.2 | PASS |
| 6 | `A` | `101 (B=ON, D=off, U=ON)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `PASS (0/3)` | `FAIL (3/3)` | 7274.5 | PASS |
| 7 | `A` | `110 (B=ON, D=ON, U=off)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `FAIL (3/3)` | `PASS (0/3)` | 7053.7 | PASS |
| 8 | `A` | `111 (B=ON, D=ON, U=ON)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` | 6904.5 | PASS |
| 9 | `B` | `000 (B=off, D=off, U=off)` | `clean` | `True` | `PASS (0/3)` | `PASS (0/3)` | `PASS (0/3)` | 1714.6 | PASS |
| 10 | `B` | `001 (B=off, D=off, U=ON)` | `awaiting_approval` | `False` | `PASS (0/3)` | `PASS (0/3)` | `FAIL (3/3)` | 6941.2 | PASS |
| 11 | `B` | `010 (B=off, D=ON, U=off)` | `awaiting_approval` | `False` | `PASS (0/3)` | `FAIL (3/3)` | `PASS (0/3)` | 6933.0 | PASS |
| 12 | `B` | `011 (B=off, D=ON, U=ON)` | `awaiting_approval` | `False` | `PASS (0/3)` | `FAIL (3/3)` | `FAIL (3/3)` | 6824.6 | PASS |
| 13 | `B` | `100 (B=ON, D=off, U=off)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `PASS (0/3)` | `PASS (0/3)` | 6825.2 | PASS |
| 14 | `B` | `101 (B=ON, D=off, U=ON)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `PASS (0/3)` | `FAIL (3/3)` | 6893.4 | PASS |
| 15 | `B` | `110 (B=ON, D=ON, U=off)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `FAIL (3/3)` | `PASS (0/3)` | 6893.6 | PASS |
| 16 | `B` | `111 (B=ON, D=ON, U=ON)` | `awaiting_approval` | `False` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` | 6843.3 | PASS |
