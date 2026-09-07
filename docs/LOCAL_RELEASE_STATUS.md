# PredictiveAutoHeal Local Release Status

Updated: 2026-09-07

## What works locally

- Windows monitoring, local SQLite telemetry, dashboard views, system and process analysis, recommendation explanations, dry-run planning, and safety-policy reporting.
- A local Python inference worker can display **research-only** model predictions when `ai_model.joblib` is staged beside the application. The UI separates that model source from threshold fallback, and neither source can authorize an action.
- The native actuator service, proof ledger, bounded protocol validation, replay protection, guardian, canary, and rollback primitives build and have automated tests.
- The actuator pipe server uses bounded overlapped I/O: a stalled or half-open local client can delay one request by at most the I/O deadline and can no longer wedge the service. Service failures surface through a nonzero SCM exit code, a best-effort event log entry, and `%PROGRAMDATA%\Aegis99\service_last_error.txt`.
- Reliability hardening for long-running low-end machines: `runtime_events.jsonl` rotates by size, all `monitor.db` audit and metric tables have a retention sweep (`AUDIT_RETENTION_DAYS`, default 30), every SQLite opener sets an identical WAL mode and busy timeout, and the metrics pipeline bounds its queue and retries busy writes before dropping counted batches.
- The application records its CMake-generated version into session rows and the startup log, and `PredictiveAutoHeal.exe --smoke-test` runs a real hidden 15-second startup that CI verifies.

## Repository layout (2026-09-07 restructure)

Sources, tests, and helper scripts now live in dedicated directories: `src/` for C++ code, `tests/` for native and Python tests, `scripts/` for Python training and summary tools, and `third_party/sqlite` for the single bundled SQLite amalgamation. The amalgamation compiles once as a static library instead of once per target. No runtime behaviour changed; the safety configuration is untouched. Regenerable artifacts and the pre-restructure legacy build have been removed; `tools/clean_workspace.ps1` clears them again on demand.

## Intentionally unavailable

- Automatic healing and restricted/certified automatic modes.
- A completed manual canary. The service rejects mutation because a signed native proof producer, service-owned target revalidation, durable rollback execution, and independent measured canary flow are not yet connected.
- Native signed inference. The verifier exists, but no native model bundle is supplied.
- Public installer, public code signing, independent certification, and hardware/soak evidence.

The application therefore remains `NOT_CERTIFIED` and defaults to `MONITOR_ONLY`.

## Latest local verification

- Fresh Debug CMake build succeeded after the repository restructure.
- 27 native CTest targets (including the new ChaosRecoveryTests) and 41 Python tests passed.
- Development packaging passed and records `development_unsigned_not_deployable`.

## Chaos and recovery coverage

`ChaosRecoveryTests` verifies the threat-model guarantees that the happy-path suites do not: a corrupt action journal or telemetry database fails closed, a failed pre-action journal write blocks execution, hostile or malformed configuration values resolve to safe defaults, and a target exiting mid-action is handled without crashing.

## Run it

```powershell
.\tools\run_development.ps1
```

The launcher builds the project, stages any locally trained model from `build\`, and starts the dashboard. The generated development package contains `run_development_package.ps1`; install the Python packages from `requirements.txt` before using its local model. To verify the build without opening the app:

```powershell
.\tools\run_development.ps1 -NoLaunch
.\tools\run_all_checks.ps1 -Configuration Debug -BuildParallelism 1
```
