# PredictiveAutoHeal

> A Windows desktop monitor for understanding system pressure before it disrupts active work.

[![Windows validation](https://github.com/SarthakEpic/Ai-monitoring-System/actions/workflows/ci.yml/badge.svg)](https://github.com/SarthakEpic/Ai-monitoring-System/actions/workflows/ci.yml)

PredictiveAutoHeal collects local system and process telemetry, explains likely causes of pressure, and presents conservative recommendations. It is built as a safety-first foundation for reversible resource optimisation: the application can observe, explain, simulate, and record evidence, but it does not autonomously change the system.

> **Status: local development release.** The application is `NOT_CERTIFIED` and starts in `MONITOR_ONLY`. Automatic healing, completed manual canaries, and certified operation are intentionally unavailable.

## What it does

- Monitors CPU, memory, disk space, network activity, process count, and top-process behaviour.
- Builds per-process context from CPU, memory, I/O, parent process, foreground state, category, safety score, and expected gain.
- Detects user activity and protects active, fullscreen, audio/video, shell, security, and other protected workloads.
- Produces a risk assessment, root-cause explanation, recommendation, safety-gate result, and blocked reason.
- Stores telemetry, decisions, plans, policy evaluations, runtime health, and local evidence in SQLite.
- Uses adaptive sampling and observer-effect limits to reduce monitoring overhead on lower-end PCs.
- Provides a Win32 dashboard, tray mode, dry-run planning, Quick Restore, and a local development package.

The optional local model is for research and experimentation only. The dashboard distinguishes model output from threshold fallback, and neither path can authorize an action.

## Run locally

### Prerequisites

- Windows 10 or Windows 11
- Visual Studio Build Tools with C++ desktop tools
- CMake 3.20 or newer
- Python 3.12 or newer

Install the Python dependencies once:

```powershell
python -m pip install -r requirements.txt
```

Build and start the dashboard:

```powershell
.\tools\run_development.ps1
```

The launcher creates or reuses `build`, builds the Debug application, stages any local research model found in `build\`, and starts the dashboard.

To validate without opening the window:

```powershell
.\tools\run_development.ps1 -NoLaunch
.\tools\run_all_checks.ps1 -Configuration Debug -BuildParallelism 1
```

## Local development package

Create a portable development package:

```powershell
.\package_release.ps1 -Configuration Debug -OutputDir build\package-final -DevelopmentDryRun
```

The output is `build\package-final\PredictiveAutoHeal.zip`. Extract it, install the Python dependencies if you want local model predictions, then run:

```powershell
.\run_development_package.ps1
```

The package manifest is labelled `development_unsigned_not_deployable`. It is suitable for your own development machines, not public distribution. On a `v*` tag, [.github/workflows/release.yml](.github/workflows/release.yml) builds, tests, and attaches the package to a draft GitHub Release automatically.

## Deploy the inference API online (free)

The prediction pipeline runs as a small HTTP service (`server/api.py`, FastAPI) that can be hosted for free while the desktop app stays a local download:

```powershell
python -m pip install -r requirements.txt
uvicorn server.api:app --host 127.0.0.1 --port 8000   # demo UI at http://127.0.0.1:8000
```

`POST /v1/predict` accepts the same runtime packet the C++ app sends over the socket bridge and returns the v3 payload (calibrated event probability, conformal abstention, readiness). A research demo artifact ships in `models/demo/`.

Free hosting: the repo includes a `Dockerfile` and a Render blueprint (`render.yaml`) — push to GitHub, and Render or a Hugging Face Space serves it with HTTPS in a few minutes. Step-by-step instructions, security notes, and how to serve your own retrained artifact are in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## How it is organised

```text
Windows counters and process telemetry
        │
        ▼
Adaptive sampling and local SQLite storage
        │
        ▼
Process context, user intent, and QoE signals
        │
        ▼
Research model or visible fallback assessment
        │
        ▼
Decision engine, safety policy, and dry-run planner
        │
        ▼
Win32 dashboard, local logs, and evidence history
```

The code is C++20 and Win32 with bundled SQLite. Python is used for training and local research inference. The native bundle validator and actuator service are present as safety-boundary work, but their end-to-end production paths are intentionally blocked.

### Repository layout

```text
src/               C++ sources and headers (application, service, browser host)
server/            FastAPI inference service for cloud deployment (docs/DEPLOYMENT.md)
models/demo/       Committed research demo artifact served by the hosted API
tests/             Native C++ test executables and Python unit tests
scripts/           Python training, inference, and telemetry summary scripts
third_party/sqlite Bundled SQLite amalgamation, compiled once for all targets
tools/             PowerShell development, verification, and packaging scripts
python/            Research evaluation package (calibration, drift, certification)
```

## Safety model

The project defaults to safe observation:

- `RUNTIME_MODE=MONITOR_ONLY`
- `ACTION_EXECUTION_ENABLED=0`
- `ACTION_GLOBAL_DISABLE=1`
- `ONLINE_POLICY_ENABLED=0`

A recommendation is not an action. The dashboard records why a target is protected or why an action is blocked. The actuator service validates bounded protocol messages, replay state, proof records, and canary rules, then rejects mutation until the missing signed proof and measured verification workflow exists.

See [the local release status](docs/LOCAL_RELEASE_STATUS.md) for the exact working scope and safety boundaries.

## Training a local research model

Run the application long enough to collect telemetry, then train the v3
outcome-event model:

```powershell
python scripts\train_model_v3.py `
  --db monitor.db `
  --model build\ai_model_v3.joblib `
  --meta build\ai_model_v3_meta.json `
  --report-json build\model_v3_report.json
```

The v3 pipeline predicts "sustained pressure event within the next N seconds"
from independent outcome evidence (hysteresis saturation, exhaustion, disk
floor — with a QoE hook for measured input latency and paging), builds
leakage-safe chronological splits with purge, calibrates probabilities,
fits a split-conformal abstention threshold, and only reports
`local_candidate` readiness when the model beats transparent baselines
(including the shipped heuristic rule) under explicit gates. The dashboard
serves the artifact as-is: v3 payloads carry `contract=ai_reliability_v3`,
a calibrated event probability, and a `conformal_abstain` flag, and the
model can still never authorize an action.

For a controlled-lab evaluation without touching the real system,
`scripts\generate_lab_data.py` synthesizes telemetry with known ground-truth
events. The legacy `scripts\train_model.py` remains for compatibility and is
permanently flagged research-only. See
[the AI roadmap](docs/design/AI_ROADMAP.md) for the audit behind this design
and the full quality roadmap.

Manual scenario labels can still be recorded while collecting telemetry:

```powershell
python scripts\set_training_label.py normal
python scripts\set_training_label.py warning
python scripts\set_training_label.py critical
python scripts\set_training_label.py recovery
```

## Verification

The repository includes native CTest targets and Python tests for runtime contracts, dataset checks, calibration/reliability controls, protocol validation, persistence, and Phase 4 certification rules.

```powershell
.\tools\run_all_checks.ps1 -Configuration Debug -BuildParallelism 1
```

The latest local release verification passed 26 native tests, 41 Python tests, a clean build from the moved repository path, development packaging, and a short application startup smoke test. These checks prove local behaviour; they do not prove real-world performance, safety, or reliability.

## Documentation

- [Local release status](docs/LOCAL_RELEASE_STATUS.md)
- [Architecture](ARCHITECTURE_V2.md)
- [Threat model](THREAT_MODEL.md)
- [Data collection guide](docs/design/DATA_COLLECTION.md)
- [Safety policy](docs/design/SAFETY_POLICY.md)
- [Failure behaviour](docs/design/FAILURE_CASES.md)

## Before a public release

The remaining work is concrete: signed native inference, a complete proof-to-canary-to-rollback path, independent locked certification data, public code signing, installer testing, hardware coverage, security review, and longer soak testing. Until those are complete, this repository should be described as a Windows monitoring and safe-optimisation research project.

## License

A public licence has not been selected yet. See [LICENSE_REQUIRED.md](docs/LICENSE_REQUIRED.md) before redistributing the project or accepting outside contributions.
