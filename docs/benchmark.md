# DarkPattern Sentinel — Store A End-to-End Audit Benchmark

- **Generated (UTC):** `2026-12-20T10:17:44.033605+00:00` (started `2026-12-20T10:16:30.743908+00:00`)
- **Runs Executed (`N`):** `10` sequential full `POST /api/audit?store=A` runs (`30` initial Chromium browser contexts + `30` sandbox preflight contexts)
- **Target Store:** Store A (`http://127.0.0.1:8000`, all 3 dark-pattern toggles `ON`)
- **Runtime Environment:** Python `3.12.10` on `Windows 11`

## Latency & Determinism Summary

| Metric | Measured Value |
| --- | --- |
| **Median End-to-End Latency (`p50`)** | **7014.4 ms** (`7.01 s`) |
| **p95 End-to-End Latency** | **8338.7 ms** (`8.34 s`) |
| Mean End-to-End Latency | `7273.7 ms` |
| Min / Max End-to-End Latency | `6900.4 ms` / `8998.5 ms` |
| Median Stage Breakdown (`plan` / `3x prove` / `draft+preflight`) | `709.5 ms` / `4971.5 ms` / `1327.0 ms` |
| **3x Browser Verdict Identical Across All 10 Runs?** | **YES (100% identical)** |
| **Unanimous `3/3` Context Agreement on Every Run?** | **YES** (`10/10` runs) |

## Per-Run Measurements

| # | Run ID | Total (`ms`) | Plan (`ms`) | 3x Prove (`ms`) | Draft + 3x Preflight (`ms`) | Planner / Patch | Basket | Drip | Urgency |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- | --- |
| 1 | `run-5a9cf8b8d5` | 8998.5 | 2673 | 5009 | 1307 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 2 | `run-0a5435a9fe` | 6913.2 | 686 | 4894 | 1326 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 3 | `run-96dd96e71d` | 6939.8 | 706 | 4909 | 1319 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 4 | `run-da7333abaa` | 7009.4 | 713 | 4972 | 1318 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 5 | `run-752923a477` | 6999.6 | 711 | 4954 | 1328 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 6 | `run-52f1d23328` | 7019.3 | 708 | 4971 | 1334 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 7 | `run-89993a1d60` | 6900.4 | 695 | 4908 | 1291 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 8 | `run-7972f1d239` | 7161.4 | 691 | 5045 | 1420 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 9 | `run-09040866e0` | 7263.2 | 824 | 5078 | 1353 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
| 10 | `run-d0abcff16f` | 7532.2 | 804 | 5142 | 1579 | `fallback` / `deterministic` | `FAIL (3/3)` | `FAIL (3/3)` | `FAIL (3/3)` |
