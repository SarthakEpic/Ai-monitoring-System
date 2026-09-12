# AI Quality Audit and 10/10 Roadmap

Status: living design document. Last updated 2026-09-07 alongside the v3
pipeline (`scripts/train_model_v3.py` and friends).

## 0. Execution status (2026-09-07)

Every engineering item below has been implemented and verified; the two
remaining gaps are real-world, not code: data volume (A2) and the operator
drill chain (D13's measured-action evidence).

| Item | Status | Where |
| --- | --- | --- |
| A1 QoE outcome labels | Done | `enrich_frame`/`build_samples` consume `qoe_samples` (measured input latency, page reads, dropped frames) as label-only evidence |
| A2 Multi-machine volume | Open (needs wall-clock collection) | Multi-device trainer ready (`--db` accepts several databases); device slices reported |
| A3 Per-process features | Done | `io` series summed from `process_samples`; `input_latency` mirrors the C++ proxy; runtime packet extended to 9 series |
| A4 Labeler ground-truth harness | Done | `tests/test_roadmap.py::LabelerGroundTruthTests` — injected events 100% detected, quiet scenarios 0% false events |
| B5 32-sample window | Done | `AI_WINDOW=32`, cache 48, artifact declares its window; old 8-sample artifacts keep serving (truncation) |
| B5b Long-context slow series | Done | Decimated slow cpu/mem history (stride 8, 48 slots ≈ 30 min context) + UTC diurnal features in the packet, builder, and trainer (180-feature contract) |
| B5c Lead-aware operating point | Done | Threshold selection prefers anticipatory operating points on validation; two-tier output (alert + watch) exposes the early-warning region |
| B6 Rolling recalibration + drift | Done | `scripts/recalibrate_model.py` (PSI vs 11-point train reference, drift_alert stamped into artifact → payload) |
| B7 Monotonic constraints | Done | `hist_gradient_boosting_monotonic` candidate (4th candidate) |
| B8 Slice reporting | Done | Device + hour-of-day slices in the report |
| C9 Socket bridge | Done (Python side; file bridge remains default) | `inference_service.py --socket-port`, round-trip test |
| C10 Native signed bundle path | Done | Exporter (`scripts/export_native_bundle.py`), `NativeFeatureEngine` (20-feature native scorer), `LoadBundle` validation wired into `main.cpp`; golden test pins features + score + schema hash |
| C11 Abstention consumed | Done | `conformal_abstain` parsed → `DecisionContext.modelAbstain` → ai weight capped at 0.15 |
| D12 Promotion evidence | Done | `scripts/promotion_evidence.py` (IPS + ESS gates; correctly INSUFFICIENT while the bandit is shadow-only) |
| D13 Certification package | Done | `scripts/build_certification_package.py` → frozen scorer honestly returns NOT_CERTIFIED under monitor-only (no committed actions) |
| D14 Model registry | Done | Trainer `--register-dir` writes `ModelManifest` manifests with artifact hashes |

Machine-relative event definitions were added during execution: entry
thresholds rise to the device's own 60th-percentile level plus a margin, so a
memory-constrained machine idling at 87% is not "an event 100% of the time".
Per-device effective thresholds are recorded in the artifact metadata.

Verification at the time of writing: full Python suite green (68 tests
including the new roadmap tests), 29/29 native CTest targets green. Lab
evaluation on the honest corpus (event onsets inside the locked test region):
test AUPRC 0.949 vs 0.757 for the shipped rule at precision 0.98, all
physical events caught. The lead-time/alert-rate tradeoff table now shows a
real anticipatory frontier: at a 50% alert budget the model warns ~298 s
(the full horizon) ahead at 0.77 precision; tighter budgets trade lead for
precision (0.97 precision at 10-20% budget). Readiness stays honestly
`research_only` — the val-selected operating point still transfers poorly
across distribution shift, which is exactly what rolling recalibration
(B6) and the watch tier are for.

## 1. Where the AI actually was (audit verdict)

An honest rating of the pre-v3 stack, component by component:

| Component | Rating | Why |
| --- | --- | --- |
| Labels | 2/10 | `labeling.py` derived class labels from the **same** weighted pressure formula (0.42/0.42/0.16) used by the runtime fallback and the feature builder. The model mostly re-learned hand-tuned thresholds; labels never referenced user-visible impact. |
| Features | 4/10 | 73 legacy features from an 8-sample window were reasonable raw statistics, but per-process telemetry (already collected!) was unused, and there was no normalization against a per-machine baseline in features. |
| Training | 3/10 | Single 75/25 chronological holdout, overlapping windows, accuracy as the headline metric, no baselines, no calibration, and a feature baseline computed from all rows (leakage). The trainer self-labeled its output `research_only`. |
| Serving | 3/10 | A JSON-file polling bridge with a hand-rolled parser; the native signed-bundle path was a validator with no producer and no loader; `recommended_action`/`safe_to_heal` from the model were parsed and then ignored. |
| Decision integration | 2/10 | `DecisionEngine.cpp` blends the model into a heuristic risk score, but the terminal gate is hard-coded `MODEL_CALIBRATION_REQUIRED` and `safeToHeal` is never set true anywhere. Runtime behavior equals the threshold heuristics. |
| Evaluation/certification scaffolding | 7/10 | `python/` already contained legitimate machinery: temperature/sigmoid calibration, split-conformal abstention, grouped temporal splits, drift monitor, exact Clopper-Pearson certification. None of it was connected to a training entrypoint. |
| Data | 2/10 | ~1,200 real rows from one machine over ~18 hours (with a 15-hour gap), and a v3 episode schema with essentially zero populated rows. |

Net: the deployed "AI" was a heuristic system with an advisory ML shell that
could not influence any decision and was trained on circular labels.

## 2. What was rebuilt (v3 pipeline, this iteration)

New components, all wired end to end and covered by `tests/test_train_v3.py`:

- **`scripts/labeling_v3.py`** — outcome-event labels: sustained CPU/memory
  saturation with hysteresis (2-of-3 samples), memory exhaustion, disk-floor
  breach, and a QoE-degradation hook for measured input latency / page reads.
  Independent of the legacy pressure formula. Provenance-tagged.
- **`scripts/feature_engineering_v3.py`** — one canonical feature builder for
  training *and* serving (train/serve skew eliminated): the 73 legacy
  features (parity-tested) plus 49 robust statistics — median/MAD robust
  z-scores, EWMA level and trend, quantiles, threshold-breach counts,
  headroom features. Non-finite inputs sanitized.
- **`scripts/train_model_v3.py`** — time-based horizons (irregular adaptive
  cadence cannot change the prediction task), segment splitting on telemetry
  gaps, chronological roles (train/validation/calibration/locked_test) cut on
  sample-time quantiles with purge of boundary-spanners, train-only feature
  baseline, three model candidates (logistic regression, random forest,
  histogram gradient boosting) selected on validation AUPRC, competition
  against three baselines (majority, persistence, the *shipped rule*),
  temperature/sigmoid calibration on a dedicated split, split-conformal
  abstention, alert-budget threshold selection, event-run lead-time
  evaluation, and eight explicit readiness gates.
- **`scripts/generate_lab_data.py`** — deterministic controlled-lab corpus
  with precursor ramps and injected ground-truth events, including
  false-alarm probes (network storms) and near-misses.
- **Serving** (`scripts/model_features.py`) — v3 artifacts are
  self-contained (model + calibration parameters + conformal threshold +
  thresholds + metadata) and produce `contract: ai_reliability_v3` payloads
  with calibrated event probability, abstention flag, and severity bands;
  the legacy v2 path is unchanged and still passes its contract tests.
  Extra payload keys are ignored by the existing C++ parser (verified).

Current honest numbers:

| Evaluation | Test AUPRC | Best baseline | Precision @ 30% alert budget | Physical events caught | Median lead |
| --- | --- | --- | --- | --- | --- |
| Controlled lab (6 h synthetic, 8,152 samples) | 0.944 | 0.918 (persistence) | 0.974 | 100% | ~5 s |
| Real `monitor.db` (18 h, 1 machine, 1,167 samples) | 0.911 | 0.889 (shipped rule) | 0.763 | 100% | ~22 s |

Readiness is `research_only` on both — correctly. The gates that fail
(AUPRC margin vs baseline, calibration error, lead time, test volume) are
exactly the gaps the roadmap must close.

## 3. The path to 10/10

### Phase A — Data is the product (biggest lever)

1. **Outcome labels from QoE, not thresholds.** The C++ QoE collector already
   measures input-response proxy, page reads/s, disk queue, dropped frames.
   Persist them into the v3 episode/outcome tables and let
   `labeling_v3.evaluate_horizon` consume them (the hook exists). Label
   provenance becomes `MEASURED_QOE`, which is the only provenance the
   certification runner accepts.
2. **Volume.** Target ≥ 4 weeks × ≥ 5 machines of continuous telemetry
   (thousands of events, not dozens). The certification policy needs enough
   episodes for a 0.99 correct-outcome lower bound at 95% confidence.
3. **Per-process features in the training table.** `process_samples` exists;
   the model must see the pressure *contributor* (top-process CPU/mem/IO
   trends), not just system aggregates — healing acts on processes.
4. **Labeler validation harness.** `generate_lab_data.py` ground truth
   provides a direct test: labeling_v3's derived labels must match injected
   events (tolerance ± hysteresis window). Automate this in CI.

### Phase B — Model capability

5. **Longer runtime window.** The C++ bridge sends 8 samples (~8–40 s).
   Anticipation needs minutes of context: extend `WriteRuntimeFeaturePacket`
   to 32–64 samples with the artifact declaring the window it was trained
   on. This is the single biggest lead-time lever; the lab data shows the
   8-sample window can rank risk but cannot see precursors far enough ahead.
6. **Rolling recalibration.** Real data is non-stationary (the real-data run
   failed the Brier/ECE gates for exactly this reason). Fit calibration on a
   trailing window and monitor drift (`python/drift_monitor.py` exists —
   wire it into serving: drift → widen conformal abstention → more
   `monitor_only`).
7. **Monotonic constraints.** Event probability must be monotone in breach
   counts and headroom features; enforce with monotone Cst in
   `HistGradientBoostingClassifier` so the model cannot learn absurdities
   from thin slices.
8. **Slice reporting.** Run `python/slice_report.py` per workload class,
   app family, and hardware tier; require minimum per-slice AUPRC before
   promoting artifacts.

### Phase C — Serving and integration

9. **Replace the JSON-file bridge** with a named-pipe (or SQLite) request/
   response so prediction latency and staleness are bounded and observable.
10. **Ship the native bundle path**: implement the missing exporter
    (`native_linear_v1` manifest + model file) for a distilled linear/GBM
    scorer, wire `NativeModelBundleValidator` into `main.cpp`'s
    `NATIVE_BUNDLE` branch, and make the Python service the fallback rather
    than the default.
11. **Consume the abstention flag.** `DecisionEngine` should widen its
    fallback weight when `conformal_abstain=true` and record abstentions in
    decision audits — abstain must be visible, not silent.

### Phase D — Closing the loop (from 8/10 to 10/10)

12. **Shadow-mode bandit promotion.** `ImpactLearning` (LinUCB) already runs
    in shadow; define the promotion evidence (offline IPS gate → canary →
    rollback drill) that flips `ONLINE_POLICY_PROMOTED` per environment.
13. **Locked certification with real episodes.** Feed `certification_runner`
    from measured episodes per §A; the policy (correct ≥ 0.99 lower bound,
    critical recall ≥ 0.97, severe harm ≤ 0.001) is already implemented and
    intentionally unforgiving.
14. **Model registry discipline.** Champion/challenger with
    `python/model_registry.py`, artifact hashes in release manifests,
    automatic rollback on drift/alarm-rate breach.

### Definition of 10/10 (measured, not asserted)

- `local_candidate` readiness gates all green on real data with ≥ 200 test
  events, then locked-certification `CERTIFIED_AUTOMATIC` on held-out
  measured episodes.
- Lead time: median ≥ 60 s before user-visible degradation at ≥ 0.7 precision
  and ≤ 0.3 alert budget, on data the model never saw.
- Beats the best transparent baseline by ≥ 0.05 AUPRC on every declared slice.
- Calibration: ECE ≤ 0.05 with drift-triggered recalibration proven by a
  fault-injection test.
- Safety: zero `protected_policy_violation`, severe-harm upper bound ≤ 0.001,
  and rollback success = 100% in injected-failure drills.
