# AGENTS.md

Flask dashboard that monitors a DGX Spark cluster over SSH (paramiko) plus a DeepSeek vLLM service, with remote control (reboot/shutdown, vLLM start/stop) and hot-reloadable config. Frontend is vanilla JS + locally vendored ECharts (no build step). Code comments and README are written in Chinese — keep that convention when adding comments.

## Setup / run

- `pip install -r requirements.txt` (flask, requests, paramiko)
- `config.json` is **gitignored and holds secrets** (SSH passwords, vLLM API key). It does not exist fresh-checkout; copy from `config.example.json`. Never commit `config.json`, `data/`, or `.dgx-monitor.*`.
- Run: `python app.py [--host 0.0.0.0] [--port N] [--config PATH]`. Config path also overridable via `DGX_MONITOR_CONFIG` env var.
- Docker: `docker compose up -d --build`. `config.json` and `data/` (SQLite) are mounted volumes, never baked into the image; `docker-entrypoint.sh` fixes SSH file perms (Windows mounts default to 777, which OpenSSH rejects) and rewrites NVIDIA Sync SSH aliases into the container.

## Tests

```powershell
python -m pytest tests/          # 51 tests, all offline — no SSH/network needed
```

- Every fixture builds a temp `config.json` and calls `app_mod.create_app(path, start_loop=False)` so the background collect thread never starts; teardown resets the process-global runtime with `app_mod.set_runtime(None)`.
- New tests should follow the existing mock pattern: monkeypatch `app_mod.time.time` for a fake clock and `dgx_monitor.collector.ssh.run` to fake SSH results.
- No lint/typecheck config exists; pytest is the only verification.

## Architecture (the parts that are easy to get wrong)

- `app.py` is the only entrypoint. `create_app()` builds the Flask app and a `Runtime` (dgx_monitor/runtime.py) held in a process-global via `get_runtime()`/`set_runtime()`. `PUT /api/config` hot-applies by constructing a **new** `Runtime` and swapping it.
- Two metric stores run in parallel per sample: in-memory `MetricsStore` (ring buffer for realtime charts) and `SQLiteStore` (durable history). **SQLite timestamps are milliseconds internally; every query/API returns seconds.**
- `collector.py` builds a shell probe script per device; the probe differs by `role` — head queries `systemctl is-active dspark-vllm.service`, workers use a `roll-managed` marker (their vLLM is head-managed, never query systemd there). `parse_probe`/`parse_metrics` are the unit-tested parsers.
- SSH (`dgx_monitor/ssh.py`): paramiko when a device has `host` + `password`/`key_file`; otherwise falls back to system `ssh` with the NVIDIA Sync alias (`DGX-Spark0x`). Gotcha: paramiko `read(timeout)` treats the arg as a **byte count**, not a timeout — call `read()` with no args.
- vLLM status: direct LAN API first, SSH curl on the head node as fallback.

## Conventions / gotchas

- Metric whitelist for `/api/persist/*`: `KNOWN_METRICS` plus dynamic prefixes `net_*` and `disk_pct_*`. Disk metric names derive from mount points (`/` → `disk_pct_root`, `/srv` → `disk_pct_srv`). `cpu_temp` is the max acpitz thermal-zone value.
- `dashboard.charts`: key missing → all charts shown; explicit `[]` means "user deselected everything" and must be preserved as-is. `static/charts.js` chart ids must stay in sync with `DEFAULT_CHARTS` in app.py.
- Auth: when `auth.token` is set, every `/api/*` route requires `Authorization: Bearer <token>` (401 otherwise; static pages exempt). All write routes (POST/PUT/DELETE under `/api/`) reject non-JSON bodies with 415 (CSRF guard) — even in no-token mode.
- `PUT /api/config` semantics: secrets submitted blank keep their old values (`_keep_secrets`); derived fields (`_has_*`, `token_configured`) are stripped before writing to disk; `listen` is always preserved from the old config. `GET /api/config` never returns plaintext secrets — only `_has_*` flags.
