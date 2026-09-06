# PredictiveAutoHeal Local Release Status

Updated: 2026-09-07

## What works locally

- Windows monitoring, local SQLite telemetry, dashboard views, system and process analysis, recommendation explanations, dry-run planning, and safety-policy reporting.
- A local Python inference worker can display **research-only** model predictions when `ai_model.joblib` is staged beside the application. The UI separates that model source from threshold fallback, and neither source can authorize an action.
- The native actuator service, proof ledger, bounded protocol validation, replay protection, guardian, canary, and rollback primitives build and have automated tests.
- The project has a fresh reproducible CMake build at this repository location. The prior moved-path build artifacts are preserved in `build-legacy-20260906`.

## Repository layout (2026-09-07 restructure)

Sources, tests, and helper scripts now live in dedicated directories: `src/` for C++ code, `tests/` for native and Python tests, `scripts/` for Python training and summary tools, and `third_party/sqlite` for the single bundled SQLite amalgamation. The amalgamation compiles once as a static library instead of once per target. No runtime behaviour changed; the safety configuration is untouched.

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
