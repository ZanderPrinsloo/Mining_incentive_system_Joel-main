# Joel Stoping Bonus Dashboard

Flask dashboard for the Joel stoping incentive scheme (policy `JC_202505_STOPE_REV02` with the Notes for the
Record of 18 March 2025 and 29 April 2025, see [docs/policy_JC_REV02.md](docs/policy_JC_REV02.md)), reading the
bonus database `STPTM13000`. It is the same program as the Mponeng, Doornkop, Tshepong and Pakisa dashboards —
same tabs, screens, tables, colours and Audit Pack — with Joel's own data rules and policy.

## Setup

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

Create a `.env` in the project root (gitignored) to point at your database:

```
DB_SERVER=localhost\MSSQLSERVER01
DB_NAME=STPTM13000
# DB_TRUSTED=false
# DB_USER=...
# DB_PASSWORD=...
```

Defaults live in `config/config.yaml`; any value can be overridden from `.env`.

## Run

```
.venv\Scripts\python run_web.py
```

Then open http://127.0.0.1:5005 (or press F5 in VS Code). `/api/health` reports the database connection.
Ports: Doornkop 5000, Tshepong 5001, Pakisa 5002, Mponeng 5003, Moab 5004, Joel 5005.

Each loaded period is cached in `data/cache/` (gitignored), so a restart takes about 1 second instead of ~30.
A period is reloaded from SQL Server automatically when its payroll or snapshot tables change, or when the
month-loading code in `web/queries.py` changes. "Reload data" clears the cache and reloads everything.

## Verification

The data rules behind every number are in [docs/data_model.md](docs/data_model.md). Re-run after any data
refresh or query change:

```
.venv\Scripts\python scripts\verify_dashboard.py          # app totals vs raw SQL, to the cent (64/64 months)
.venv\Scripts\python scripts\verify_payroll_vs_calc.py 202610 202609   # payroll vs calc engine, per employee
.venv\Scripts\python scripts\verify_components.py         # calc parts add up on every record
.venv\Scripts\python scripts\verify_simulator.py          # each simulator lever vs the records
.venv\Scripts\python scripts\verify_policy_vs_system.py   # REV02 rules vs what the system applied
```

The Audit Pack button (top right of the dashboard) exports every value with SQL that reproduces it; the
program runs that SQL and shows "Matches?" per value.

## Layout

- `config/` — `config.yaml` defaults + `settings.py` (.env overrides)
- `web/app.py` — Flask routes; `web/queries.py` — all SQL; `web/audit.py` — Audit Pack; `web/templates/index.html` — the page
- `scripts/` — standalone exploration / verification scripts
- `docs/` — data model and policy reference
- `deploy/`, `run_service.py`, `DEPLOY.md` — Windows service on a company server
