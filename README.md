# AI Job Discovery Intelligence Platform

Discover AI/ML job openings across **15+ ATS platforms** (Greenhouse, Ashby, Lever, SmartRecruiters, Workable, and more), aggregator APIs (Himalayas, Remotive, RemoteOK, Arbeitnow), direct company career pages, and optional scrapers (JobSpy, ATS-Scrapers) — all from a single local dashboard.

## Quick Start

### Windows

```powershell
git clone https://github.com/aishpatait/AI-Job-Discovery-Intelligence-Platform.git
cd AI-Job-Discovery-Intelligence-Platform
.\run.bat
```

### macOS / Linux

```sh
git clone https://github.com/aishpatait/AI-Job-Discovery-Intelligence-Platform.git
cd AI-Job-Discovery-Intelligence-Platform
bash run.sh
```

Both launchers automatically create a project-local `.venv`, install dependencies, open your browser to **http://127.0.0.1:8000**, and start the server.

## What's Inside

| Module | Description |
|---|---|
| `app.py` | FastAPI server, ATS crawlers, job filters, `.xlsx` export |
| `freehire_module.py` | Freehire API integration |
| `job_boards_module.py` | Himalayas + Remotive job board sync |
| `direct_careers_module.py` | Direct company career page discovery (YC, HN, .ai domains) |
| `extra_sources_module.py` | RemoteOK, Arbeitnow, JobSpy, ATS-Scrapers |
| `index.html` | Single-page dashboard UI |

## Requirements

- **Python 3.10+**
- Core packages are listed in `requirements.txt` and installed automatically.
- Optional heavy scrapers are in `requirements-optional.txt` and installed on a best-effort basis.

## Troubleshooting

| Problem | Fix |
|---|---|
| `run.bat` closes instantly | Right-click → **Run as administrator**, or run `.\run.bat` from PowerShell to see the error. |
| `.venv` blocked on Windows | Windows Smart App Control can block venv executables. The launcher falls back to global Python automatically. |
| Port 8000 in use | Set `PORT` in your shell before starting the app (for example, `PORT=9000 python app.py` on macOS/Linux or `$env:PORT = "9000"; python app.py` in PowerShell). |
| Optional scrapers fail | That's expected on many machines — the core app runs fine without them. |
