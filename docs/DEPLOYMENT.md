# Deploying PredictiveAutoHeal online (free)

There are two distributable pieces, and they deploy differently:

| Piece | Where it can run | How to distribute |
| --- | --- | --- |
| Windows desktop app (`src/`, Win32) | Only on Windows, only locally — it reads live performance counters and a local SQLite store, so no free Linux cloud host can run it | GitHub Releases zip (`.github/workflows/release.yml` builds and attaches it on a `v*` tag) |
| Inference API (`server/api.py`) | Anywhere Python runs — this is the piece that goes online | Docker / Render / Hugging Face Spaces, all free |

The API is **prediction-only**: it serves the v3 pressure-event model over HTTP and can never observe a real system or authorize a healing action. The default artifact (`models/demo/ai_model_v3.joblib`) is trained on real telemetry and reports `readiness: research_only` in every response — the API surfaces that flag rather than hiding it.

## Quick start locally

```powershell
python -m pip install -r requirements.txt
uvicorn server.api:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` for the interactive demo page, or:

```shell
curl http://127.0.0.1:8000/health
curl -X POST http://127.0.0.1:8000/v1/predict -H "Content-Type: application/json" -d "{\"cpu_history\":[44,48,52,58,63,70,76,84],\"mem_history\":[82,83,83,84,85,86,88,90],\"disk_history\":[10.1,10.1,10,10,9.9,9.9,9.8,9.8]}"
```

## Endpoints

- `GET /health` — liveness plus model load state (used by every host's health check).
- `GET /` — browser demo page with preset packets.
- `GET /v1/model` — artifact transparency: version, readiness, thresholds, horizon, training date.
- `GET /v1/example` — valid sample packets (the same shape the C++ app streams over the socket bridge).
- `POST /v1/predict` — one runtime packet in, one v3 prediction out (`contract=ai_reliability_v3`, calibrated `event_probability`, `conformal_abstain`).

A packet needs at least 4 samples each of `cpu_history`, `mem_history`, and `disk_history`; packets with the extended series (input latency, I/O, slow windows, hour, category) use the richer feature set when the artifact supports it. Malformed packets fail closed with HTTP 400.

## Option 1 — Render (recommended: push-to-deploy)

Render's free web service gives you an HTTPS URL, auto-deploys on every push, and needs no credit card. The repo ships a blueprint.

1. Push this repository to GitHub.
2. In the [Render dashboard](https://dashboard.render.com), **New + → Blueprint**, select the repo. Render reads `render.yaml` and creates the service.
3. Wait for the build, then use your URL: `https://predictiveautoheal-api.onrender.com`.

Free-plan behaviour: sleeps after 15 minutes idle; the next request wakes it in about a minute (the `/health` endpoint is exempt-friendly — use an uptime pinger if you need it warm). 512 MB RAM / shared CPU, which is ample for this model.

Optional hardening: set `API_TOKEN` in the Render dashboard to require an `X-API-Token` header on `/v1/predict`.

## Option 2 — Hugging Face Spaces (best for ML demos)

Free CPU container, permanent URL, no card, and the ML community can find it.

1. Create a new Space → SDK: **Docker** → app port `8000` (the Space README needs this frontmatter):
   ```yaml
   ---
   title: PredictiveAutoHeal API
   emoji: 🩺
   sdk: docker
   app_port: 8000
   ---
   ```
2. Push the repo (at minimum: `Dockerfile`, `requirements.txt`, `scripts/`, `server/`, `models/`) to the Space's git remote. The root `Dockerfile` works as-is.
3. Your API goes live at `https://huggingface.co/spaces/<user>/predictiveautoheal-api` (direct calls: `https://<user>-predictiveautoheal-api.hf.space`).

Free Spaces sleep after ~48 hours of inactivity and restart on the next visit.

## Option 3 — Docker anywhere

```bash
docker build -t predictiveautoheal-api .
docker run -p 8000:8000 -e MODEL_PATH=/app/models/demo/ai_model_v3.joblib predictiveautoheal-api
```

The image is `python:3.12-slim`, runs as a non-root user, and contains only the inference path — no Windows code, no actuator, no telemetry upload. It runs on any container host; Koyeb has a always-free instance, Fly.io and Railway are now pay/trial-only. You can also publish your image to `ghcr.io` (free for public repos) and point any host at it.

## Using your own model

The demo artifact is a stand-in; retrain on your own telemetry and point the service at it:

```powershell
python scripts\train_model_v3.py --db monitor.db --model build\ai_model_v3.joblib --meta build\ai_model_v3_meta.json --report-json build\model_v3_report.json
```

Then set `MODEL_PATH` to the new artifact (every host supports env vars; in Docker, mount the file and pass `-e MODEL_PATH=/models/ai_model_v3.joblib`). The artifact hot-reloads on file change, and `/v1/model` reports the new readiness verbatim — a model that failed its certification gates says so in every response.

## Security notes

- The API accepts untrusted JSON and fails closed: size cap (1 MB), type checks, and the artifact's own minimum-window validation.
- Set `API_TOKEN` on any public instance you do not want strangers exercising; the demo page degrades gracefully (direct `/v1/predict` calls return 401 with a clear message).
- Do not point `MODEL_PATH` at a file written by untrusted users; joblib artifacts execute on load.
- The hosted service never receives system telemetry from your machine — packets only reach it when you explicitly POST them.
