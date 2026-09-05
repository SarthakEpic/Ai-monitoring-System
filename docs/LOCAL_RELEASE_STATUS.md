# Aegis-99 Local Release Status

Updated: 2026-09-06

## What works locally

- Windows monitoring, local SQLite telemetry, dashboard views, system and process analysis, recommendation explanations, dry-run planning, and safety-policy reporting.
- A local Python inference worker can display **research-only** model predictions when `ai_model.joblib` is staged beside the application. The UI separates that model source from threshold fallback, and neither source can authorize an action.
- The native actuator service, proof ledger, bounded protocol validation, replay protection, guardian, canary, and rollback primitives build and have automated tests.
- The project has a fresh reproducible CMake build at this repository location. The prior moved-path build artifacts are preserved in `build-legacy-20260906`.

## Intentionally unavailable

- Automatic healing and restricted/certified automatic modes.
- A completed manual canary. The service rejects mutation because a signed native proof producer, service-owned target revalidation, durable rollback execution, and independent measured canary flow are not yet connected.
- Native signed inference. The verifier exists, but no native model bundle is supplied.
- Public installer, public code signing, independent certification, and hardware/soak evidence.

The application therefore remains `NOT_CERTIFIED` and defaults to `MONITOR_ONLY`.

## Latest local verification

- Fresh Debug CMake build succeeded after the repository move.
- 26 native CTest targets and 41 Python tests passed.
- Development packaging passed and records `development_unsigned_not_deployable`.
- A 15-second hidden startup smoke test started monitoring, the local inference worker, and runtime logging. It recorded only monitor-only/simulation behavior.
- The current locally trained model has 288 heuristic samples and 68.06% validation accuracy. It is explicitly `research_only`.

## Run it

```powershell
.\tools\run_development.ps1
```

The launcher builds the project, stages any locally trained model from `build\`, and starts the dashboard. The generated development package contains `run_development_package.ps1`; install the Python packages from `requirements.txt` before using its local model. To verify the build without opening the app:

```powershell
.\tools\run_development.ps1 -NoLaunch
.\tools\run_all_checks.ps1 -Configuration Debug -BuildParallelism 1
```

## Deferred work

1. Replace the development Python/joblib and JSON-file bridge with a signed native inference process and strict IPC.
2. Connect a signed proof producer, trusted service execution, measured canary, durable rollback, and dashboard approval into one end-to-end manual-canary workflow.
3. Collect independent locked QoE/action episodes and run certification without changing the frozen rules after viewing results.
4. Perform real multi-device, installer, recovery, security, and soak validation before any public release claim.