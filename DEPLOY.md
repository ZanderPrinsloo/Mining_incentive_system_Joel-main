# Deploying the Joel Dashboard to a company server

The app is a Flask dashboard served by **Waitress** that reads the bonus database **STPTM13000** on SQL Server.
This guide installs it as a **Windows service** that starts automatically on boot and is reachable on the intranet
at `http://<server>:5005` (Doornkop 5000, Tshepong 5001, Pakisa 5002, Mponeng 5003, Moab 5004, Joel 5005).

---

## Before you start

You need on the server:

1. **Python 3.12+, installed "for all users"** (e.g. `C:\Program Files\Python312`). The service runs the real
   `python.exe` behind the `.venv`, so the service account must be able to read that Python folder — a per-user install
   under someone's `AppData` usually fails for a service account.
2. **ODBC Driver 17 for SQL Server** (the driver named in `config\config.yaml`). Check with:
   ```bat
   reg query "HKLM\SOFTWARE\ODBC\ODBCINST.INI\ODBC Driver 17 for SQL Server"
   ```
   If missing, install it from
   https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server (ask IT if needed).
3. **Network access** from the server to the SQL Server that holds STPTM13000.
4. The **`.env` file** (not in git). Create it in the project folder on the server:
   ```
   DB_SERVER=<sql-server>\<instance>
   DB_NAME=STPTM13000
   ```
   Joel uses **Windows authentication**: the account the service runs as must have read access to STPTM13000.
   If that account cannot reach the SQL Server, add a SQL login instead (`DB_USERNAME=<sql login>` and
   `DB_PASSWORD=<password>`); it is then used automatically. `logs\service.log` shows which one is in use.
   No stored procedures or extra database objects are needed — the dashboard only reads.

---

## Deployment steps

Copy the whole project folder to the server (e.g. `C:\inetpub\joel`). Then, on the server:

### 1. One-time setup (elevated Command Prompt)

```bat
cd C:\<path-to-project>
deploy\setup.bat
```

Creates the virtual environment, installs `requirements.txt` (incl. Waitress) + `pywin32`, and opens firewall
port 5005. Needs internet for pip.

### 2. Install and start the service

```bat
deploy\install_service.bat DOMAIN\serviceaccount password
```

Because the app uses Windows authentication, run the service as an account that can read STPTM13000 (LocalSystem
usually cannot). Without arguments it installs as LocalSystem.

### 3. Verify

On the server: `http://localhost:5005`. From another PC: `http://<server-name>:5005`.

To uninstall: `deploy\uninstall_service.bat`.

---

## Day-to-day operations

| Task | Command |
|---|---|
| Start service | `deploy\start_service.bat` (or `.venv\Scripts\python.exe run_service.py start`) |
| Stop service | `deploy\stop_service.bat` (or `.venv\Scripts\python.exe run_service.py stop`) |
| Restart service | `.venv\Scripts\python.exe run_service.py restart` |
| Run in the foreground (test) | `.venv\Scripts\python.exe run_server.py` (Ctrl+C to stop) |
| On your own PC | press **F5** in VS Code (also Waitress; uses the next free port if 5005 is taken) |

The service is **`iCalcJoelDashboard`** — shown as **"iCalc Joel Stoping Analysis Dashboard"** in services.msc
(search for "iCalc"). Every .bat file and every `run_service.py` command checks for administrator rights first.

The first start after an update can take a minute while each month's data is cached (`data\cache`); after that
screens load in under a second. **Reload data** in the dashboard clears the cache.

---

## Updating to a new version

```bat
cd C:\<path-to-project>
git pull
deploy\setup.bat
.venv\Scripts\python.exe run_service.py restart
```

---

## Troubleshooting

- **Works on the server but not from other PCs** — firewall: re-run `deploy\setup.bat` elevated, or ask IT to
  open TCP 5005.
- **Pages load but show "Could not load data"** — the service account cannot reach or read STPTM13000, or the ODBC
  driver differs from `config\config.yaml`.
- **Service won't start / error 1053** — read `logs\service.log` first, then Event Viewer → Application log (source
  `iCalcJoelDashboard`). The service reports "running" immediately and loads the dashboard afterwards, so 1053 now
  points to Python itself not starting: check the Python install is "for all users" and that `deploy\setup.bat` ran
  (it installs pywin32). Reinstall after moving the folder: `uninstall_service.bat` then `install_service.bat`.
- **Port already used** — set `PORT=<other>` as a system environment variable for the service (and open that port).
