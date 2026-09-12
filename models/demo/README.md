# Demo inference artifact

`ai_model_v3.joblib` + `ai_model_v3_meta.json` is the v3 outcome-event model
trained on real collected telemetry (`scripts/train_model_v3.py --db monitor.db`)
and committed so a fresh deployment of `server/api.py` works out of the box.

Its certification readiness is `research_only`: it passed the event-recall and
precision gates but failed calibration and data-volume gates (see
`/v1/model` on a running instance, or `ai_model_v3_meta.json`). Serve a
retrained artifact instead by pointing `MODEL_PATH` at it — the API reports
whatever readiness the artifact carries, verbatim.

This artifact predicts pressure events and can never authorize a healing
action; that boundary lives in the C++ safety policy, not in the model.
