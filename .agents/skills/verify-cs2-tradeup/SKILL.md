---
name: verify-cs2-tradeup
description: End-to-end verification skill for CS2 Trade-Up Forge Web UI and APIs (workbench auto-ladder, reverse wear ceilings, scanner, orders, dark mode, DB invariants). Reach for this skill after editing `src/cs2_tradeup/planner/`, `src/cs2_tradeup/web/server.py`, or `src/cs2_tradeup/web/static/{index.html,styles.css,app.js}`.
---

# Verify CS2 Trade-Up Forge

Scripted verification for the CS2 Trade-Up Forge web service (`http.server.ThreadingHTTPServer` + SQLite WAL + vanilla JS frontend).

## Launch

- **Production/user instance** (do not disturb if already running): `./run_web.sh forge.db 8765`.
- **Windows PowerShell**: ` .\run_web.cmd forge.db 8765` (launch an isolated copy with `.\run_web.cmd $verifyDb 8799`).
- **Isolated verification instance** (recommended — uses a copied temp DB on port `8799` so `forge.db` is untouched):

```bash
VERIFY_DIR=$(mktemp -d /tmp/cs2-verify-XXXXXX)
cp forge.db "$VERIFY_DIR/forge.db"
./run_web.sh "$VERIFY_DIR/forge.db" 8799 >"$VERIFY_DIR/server.log" 2>&1 &
VERIFY_PID=$!
echo "$VERIFY_PID" > "$VERIFY_DIR/server.pid"
```

- **Ready signal**: `$VERIFY_DIR/server.log` contains `CS2 Trade-Up Forge Web 已启动: http://127.0.0.1:8799` AND `GET /api/home/overview` returns HTTP `200` with `"counts"` JSON (`skus >= 15279`).

## Doctor

Read-only check confirming the instance is healthy and serving the current build:

```bash
PYTHONPATH=src .venv/bin/python .agents/skills/verify-cs2-tradeup/scripts/verify_smoke.py --port 8799 --mode doctor
```

Windows PowerShell equivalent:

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe .agents\skills\verify-cs2-tradeup\scripts\verify_smoke.py --port 8799 --mode doctor
```

Checks:
- HTTP `200` on `/`, `/app.js`, `/styles.css`, `/api/home/overview` (uses `http.client`, never `urllib` proxy).
- Static HTML includes `#wb-auto-card` and `#lad-target-input` and excludes removed `#view-analysis`.
- Reports `BUFF / UU / C5 / ECO` table counts honestly.

## Drive

1. **API & math contract smoke** (fast, deterministic checks against live HTTP endpoints):

```bash
PYTHONPATH=src .venv/bin/python .agents/skills/verify-cs2-tradeup/scripts/verify_smoke.py --port 8799 --mode full --evidence-dir .verification-evidence/latest
```

Windows PowerShell equivalent: replace the executable and environment assignment with the snippet above, and pass the same `--mode full --evidence-dir .verification-evidence/latest` arguments.

Exercises:
- `POST /api/workbench/auto-ladder` (`AK-47|普通|水栽竹` auto exterior, `M4A1 消音版|普通|紧迫危机` 崭新出厂) — verifies `ok=True`, no `¥-` double-minus, no exposed math jargon (`帕累托 / 仿射 / 贝尔曼 / τ / 下凸包络`), `peak_cash >= cash_cost` when `skip_buy=False`, deduplicated `alternatives`.
- `POST /api/workbench/reverse-ceilings` (2021 Vertigo 2-layer `< 0.0629`, safety pad `0.06289`, dynamic `is_carried=true` propagation from L1→L2).
- `POST /api/workbench/evaluate` (outcomes sorted by `net_payout` descending, warm-cache latency `< 50 ms`).
- `GET /api/planner/recipe-analysis` (`sourcing.rows` populated, not legacy `sourcing.comparison`).

2. **Browser UI drive** (Playwright / browser subagent against the running port):
- Open `http://127.0.0.1:<port>/` at `1440x900`.
- Verify `0` JS console errors and `0` horizontal overflow on `view-workbench`, `view-scanner`, `view-orders`.
- Follow the mapped journeys in [`features/README.md`](features/README.md).

## Evidence

- API proof artifacts are written to `.verification-evidence/latest/` (`doctor.json`, `smoke_report.json`, sample `auto_ladder_*.json`, `reverse_ceilings.json`).
- Proof standards:
  - Always hit real HTTP routes via `http.client.HTTPConnection("127.0.0.1", port)` (bypassing `HTTP_PROXY` 502).
  - Never mutate the user's real `forge.db` during verification; copy to `$VERIFY_DIR/forge.db`.
  - Never print or persist `CSQAQ_API_TOKEN` from `.env`.
  - Verify evidence files still exist after teardown.

## Cleanup

Kill only the PID you started (never `pkill python`):

```bash
kill "$(cat "$VERIFY_DIR/server.pid")" 2>/dev/null || true
rm -rf "$VERIFY_DIR"
```

Evidence under `.verification-evidence/` survives cleanup.

## Helpers

- [`.agents/skills/verify-cs2-tradeup/scripts/verify_smoke.py`](scripts/verify_smoke.py) — executable doctor + full API verification script (`--port`, `--mode doctor|full`, `--evidence-dir`).
