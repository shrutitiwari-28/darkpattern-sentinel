# DarkPattern Sentinel v3

[![CI](https://github.com/shrutitiwari-28/darkpattern-sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/shrutitiwari-28/darkpattern-sentinel/actions/workflows/ci.yml)

> *"Gemini plans, code proves, human approves, the same script re-proves."*

## Architecture (Step 1 Skeleton)

- **`store-service/`**: Isolated mock Store A service (Cloud Run `--min-instances 1 --max-instances 1`).
- **`sentinel-engine/`**: FastAPI 6-state machine, Playwright 3x proof engine, allowlisted sandbox diff proposer, and GCS tamper-evident receipt verifier (Cloud Run `--min-instances 1 --max-instances 1`).
- **`deploy/`**: Environment template and PowerShell Cloud Run deployment script.

## Quick Local Health Verification (PowerShell)

```powershell
Set-Location "C:\Users\Sweety\.gemini\antigravity\scratch\darkpattern-sentinel"; if (-not (Test-Path .venv)) { python -m venv .venv; .\.venv\Scripts\pip install -q fastapi httpx uvicorn }; .\.venv\Scripts\python -c "import sys; sys.path[:0] = ['store-service', 'sentinel-engine']; import app as store_app, main as engine_app; from fastapi.testclient import TestClient; r1 = TestClient(store_app.app).get('/health'); r2 = TestClient(engine_app.app).get('/health'); assert r1.status_code == 200 and r2.status_code == 200; print('store-service:', r1.json()); print('sentinel-engine:', r2.json())"
```
