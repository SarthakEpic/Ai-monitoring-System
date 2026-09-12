"""HTTP inference API for PredictiveAutoHeal.

Wraps the v3 research model in a small FastAPI service so the prediction
pipeline can run on a free cloud host while the Windows desktop app stays a
local download.  The API is prediction-only: nothing here can observe a real
system or authorize a healing action.

Run from the repository root:

    uvicorn server.api:app --host 0.0.0.0 --port 8000

Configuration (environment variables):
    MODEL_PATH   path to an ai_model_v3 joblib artifact (default models/demo)
    API_TOKEN    when set, /v1/predict requires an "X-API-Token" header
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict

import joblib
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from model_features import build_v3_prediction_from_payload, load_model_metadata  # noqa: E402

DEFAULT_MODEL_PATH = _REPO_ROOT / "models" / "demo" / "ai_model_v3.joblib"
MAX_BODY_BYTES = 1_000_000
VALID_CLASSES = {"NORMAL", "WARNING", "CRITICAL", "RECOVERY"}

# Minimal packets the dashboard would normally produce.  They are used by the
# demo page and the /v1/example endpoint; the desktop app sends the same shape.
SMOKE_PACKET = {
    "window": 8,
    "cpu_threshold": 80,
    "mem_threshold": 85,
    "disk_threshold": 10,
    "cpu_history": [44, 48, 52, 58, 63, 70, 76, 84],
    "mem_history": [82, 83, 83, 84, 85, 86, 88, 90],
    "disk_history": [10.1, 10.1, 10.0, 10.0, 9.9, 9.9, 9.8, 9.8],
    "net_history": [0, 0, 5, 120, 900, 3000, 8000, 20000],
    "process_history": [120, 122, 121, 125, 128, 130, 133, 136],
    "top_process_cpu_history": [2, 3, 5, 9, 14, 22, 31, 45],
    "top_process_mem_history": [90, 110, 140, 200, 300, 420, 560, 700],
}
CALM_PACKET = {
    "window": 8,
    "cpu_threshold": 80,
    "mem_threshold": 85,
    "disk_threshold": 10,
    "cpu_history": [9, 8, 10, 11, 9, 12, 10, 11],
    "mem_history": [41, 42, 41, 42, 43, 42, 41, 42],
    "disk_history": [63.0, 63.0, 62.8, 62.8, 62.9, 62.9, 62.8, 62.8],
    "net_history": [1000, 900, 1200, 800, 1100, 950, 1050, 900],
    "process_history": [118, 118, 119, 118, 120, 119, 118, 119],
    "top_process_cpu_history": [1, 2, 1, 1, 2, 1, 1, 2],
    "top_process_mem_history": [80, 82, 81, 83, 82, 81, 80, 82],
}
PRESETS: Dict[str, Dict[str, Any]] = {
    "calm": CALM_PACKET,
    "rising_pressure": SMOKE_PACKET,
    "memory_exhaustion": {
        "window": 8,
        "cpu_threshold": 80,
        "mem_threshold": 85,
        "disk_threshold": 10,
        "cpu_history": [30, 34, 38, 41, 45, 48, 52, 55],
        "mem_history": [72, 76, 80, 84, 88, 92, 95, 97],
        "disk_history": [55.0, 54.6, 54.2, 53.8, 53.3, 52.9, 52.5, 52.1],
        "net_history": [2000, 2500, 2200, 2600, 2400, 2800, 2500, 2700],
        "process_history": [140, 145, 152, 158, 166, 174, 182, 190],
        "top_process_cpu_history": [5, 7, 9, 10, 12, 14, 16, 18],
        "top_process_mem_history": [400, 550, 700, 850, 1000, 1150, 1300, 1450],
    },
}

app = FastAPI(
    title="PredictiveAutoHeal Inference API",
    description=(
        "Research demo of the PredictiveAutoHeal v3 pressure-event model. "
        "Prediction only - the API cannot observe a system or change one."
    ),
    version="3.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

_loaded: Dict[str, Any] = {"model": None, "mtime": -1.0, "path": None}


def _model_path() -> Path:
    configured = os.environ.get("MODEL_PATH", "").strip()
    if configured:
        return Path(configured)
    return DEFAULT_MODEL_PATH


def _get_model() -> Dict[str, Any]:
    """Load the artifact once and hot-reload it when the file changes on disk."""
    path = _model_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        _loaded.update(model=None, mtime=-1.0, path=str(path))
        raise HTTPException(
            status_code=503,
            detail=f"model artifact not found at {path}; set MODEL_PATH to an ai_model_v3 joblib artifact",
        )
    if _loaded["model"] is None or _loaded["mtime"] != mtime or _loaded["path"] != str(path):
        try:
            model = joblib.load(path)
        except Exception as exc:
            _loaded.update(model=None, mtime=-1.0, path=str(path))
            raise HTTPException(status_code=503, detail=f"failed to load model artifact: {exc}")
        if isinstance(model, dict) and model.get("artifact_version") == "ai_model_v3":
            inner = model.get("model")
            if hasattr(inner, "n_jobs"):
                inner.n_jobs = 1
        _loaded.update(model=model, mtime=mtime, path=str(path))
    return _loaded


def _predict(payload: Dict[str, Any]) -> Dict[str, Any]:
    bundle = _get_model()
    model = bundle["model"]
    if not (isinstance(model, dict) and model.get("artifact_version") == "ai_model_v3"):
        raise HTTPException(
            status_code=503,
            detail="MODEL_PATH must point to an ai_model_v3 artifact; the legacy model has no HTTP contract",
        )
    try:
        result = build_v3_prediction_from_payload(model, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"invalid runtime packet: {exc}")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"prediction failed: {exc}")
    reason = str(result.get("reason", ""))
    if reason.startswith("artifact_rejected:"):
        # The artifact refused the packet (too short, missing series, shape
        # mismatch). HTTP callers get a 400; the desktop socket path keeps its
        # fail-closed NORMAL payload instead.
        raise HTTPException(status_code=400, detail=f"invalid runtime packet: {reason.split(':', 1)[1].strip()}")
    result["service"] = "predictiveautoheal-api"
    result["service_ts"] = int(time.time())
    return result


async def _json_body(request: Request) -> Dict[str, Any]:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="request body too large")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="request body too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"body must be valid JSON: {exc}")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return payload


def _require_token(request: Request) -> None:
    expected = os.environ.get("API_TOKEN", "").strip()
    if not expected:
        return
    supplied = request.headers.get("x-api-token", "")
    if supplied != expected:
        raise HTTPException(status_code=401, detail="missing or invalid X-API-Token header")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> str:
    return DEMO_PAGE


@app.get("/health")
def health() -> Dict[str, Any]:
    path = _model_path()
    loaded = True
    readiness = None
    try:
        bundle = _get_model()
        meta = bundle["model"].get("metadata", {}) if isinstance(bundle["model"], dict) else {}
        readiness = meta.get("readiness", {}).get("status") if isinstance(meta, dict) else None
    except HTTPException:
        loaded = False
    return {
        "status": "ok",
        "model_loaded": loaded,
        "model_path": str(path),
        "model_readiness": readiness,
        "service": "predictiveautoheal-api",
    }


@app.get("/v1/model")
def model_info() -> Dict[str, Any]:
    bundle = _get_model()
    model = bundle["model"]
    meta = model.get("metadata", {}) if isinstance(model, dict) else {}
    file_meta = load_model_metadata(str(bundle["path"])) or {}
    if not isinstance(meta, dict):
        meta = {}
    return {
        "artifact_version": model.get("artifact_version") if isinstance(model, dict) else None,
        "contract": model.get("contract") if isinstance(model, dict) else None,
        "model_path": bundle["path"],
        "readiness": meta.get("readiness") or file_meta.get("readiness"),
        "window": meta.get("window") or file_meta.get("window"),
        "feature_count": meta.get("feature_count") or file_meta.get("feature_count"),
        "horizon_seconds": meta.get("horizon_seconds") or file_meta.get("horizon_seconds"),
        "decision_threshold": model.get("decision_threshold") if isinstance(model, dict) else None,
        "critical_threshold": model.get("critical_threshold") if isinstance(model, dict) else None,
        "generated_at": meta.get("generated_at") or file_meta.get("generated_at"),
    }


@app.get("/v1/example")
def example() -> Dict[str, Any]:
    return {"presets": PRESETS, "usage": "POST one packet as JSON to /v1/predict"}


@app.post("/v1/predict")
async def predict(request: Request) -> Dict[str, Any]:
    _require_token(request)
    payload = await _json_body(request)
    prediction = _predict(payload)
    prediction["class"] = prediction.get("class") or prediction.get("predicted_class")
    if prediction.get("class") not in VALID_CLASSES:
        prediction["class"] = "WARNING" if float(prediction.get("risk", 0.0)) >= 55.0 else "NORMAL"
    return JSONResponse(content=prediction)


DEMO_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PredictiveAutoHeal - research inference demo</title>
<style>
  :root { color-scheme: dark; --bg:#0d1117; --panel:#161b22; --line:#30363d;
          --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff; --ok:#3fb950; --warn:#d29922; --bad:#f85149; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:15px/1.6 "Segoe UI", system-ui, sans-serif; }
  .wrap { max-width: 880px; margin: 0 auto; padding: 32px 20px 64px; }
  h1 { font-size: 22px; margin: 0 0 4px; }
  .sub { color: var(--muted); margin-bottom: 16px; }
  .banner { border:1px solid var(--line); background:var(--panel); border-left:4px solid var(--warn);
            padding:10px 14px; border-radius:6px; margin-bottom:24px; font-size:14px; }
  .card { border:1px solid var(--line); background:var(--panel); border-radius:8px; padding:18px; margin-bottom:20px; }
  label { display:block; font-weight:600; margin-bottom:8px; }
  .presets { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px; }
  button { background:var(--line); color:var(--text); border:1px solid var(--line);
           border-radius:6px; padding:6px 14px; cursor:pointer; font-size:14px; }
  button:hover { border-color: var(--accent); }
  #predict { background:var(--accent); color:#0d1117; font-weight:700; border:none; padding:8px 22px; }
  textarea { width:100%; min-height:190px; background:var(--bg); color:var(--text);
             border:1px solid var(--line); border-radius:6px; padding:10px;
             font:13px/1.5 Consolas, monospace; resize:vertical; }
  .hidden { display:none; }
  .verdict { display:flex; gap:16px; flex-wrap:wrap; align-items:center; margin:6px 0 12px; }
  .badge { font-size:20px; font-weight:800; padding:4px 14px; border-radius:6px; }
  .badge.NORMAL { background:rgba(63,185,80,.18); color:var(--ok); }
  .badge.WARNING { background:rgba(210,153,34,.18); color:var(--warn); }
  .badge.CRITICAL { background:rgba(248,81,73,.18); color:var(--bad); }
  .badge.RECOVERY { background:rgba(88,166,255,.18); color:var(--accent); }
  .risk { font-size:30px; font-weight:800; }
  .flags { color:var(--muted); font-size:13px; }
  pre { background:var(--bg); border:1px solid var(--line); border-radius:6px;
        padding:12px; overflow:auto; font:12.5px/1.5 Consolas, monospace; max-height:340px; }
  .error { color:var(--bad); }
  code { background:var(--bg); border:1px solid var(--line); border-radius:4px; padding:1px 6px; }
  footer { color:var(--muted); font-size:13px; margin-top:28px; }
  a { color:var(--accent); }
</style>
</head>
<body>
<div class="wrap">
  <h1>PredictiveAutoHeal &mdash; v3 inference demo</h1>
  <div class="sub">POST a runtime telemetry packet, get a calibrated pressure-event probability.</div>

  <div class="banner">
    <strong>Research demo &mdash; monitor-only.</strong> This hosted model is labelled
    <code id="readiness">research_only</code> and predicts &ldquo;sustained pressure event within the
    next horizon&rdquo; from the packet you send. It can never observe your system or authorize a
    healing action; the Windows app enforces the same boundary locally.
  </div>

  <div class="card">
    <label for="packet">Runtime packet (JSON)</label>
    <div class="presets">
      <button data-preset="calm">Calm system</button>
      <button data-preset="rising_pressure">Rising pressure</button>
      <button data-preset="memory_exhaustion">Memory exhaustion</button>
      <a href="/v1/example" style="margin-left:auto; font-size:13px; align-self:center;">raw examples</a>
    </div>
    <textarea id="packet" spellcheck="false"></textarea>
    <div style="margin-top:12px;">
      <button id="predict">Predict</button>
      <span id="status" class="flags" style="margin-left:10px;"></span>
    </div>
  </div>

  <div class="card hidden" id="result">
    <div class="verdict">
      <span class="badge" id="cls">-</span>
      <span class="risk"><span id="risk">-</span><small style="color:var(--muted)">% risk</small></span>
      <span class="flags" id="flags"></span>
    </div>
    <div id="reason" class="flags" style="margin-bottom:10px;"></div>
    <pre id="raw"></pre>
  </div>

  <footer>
    Endpoints: <code>GET /health</code> &middot; <code>GET /v1/model</code> &middot;
    <code>GET /v1/example</code> &middot; <code>POST /v1/predict</code>
    &mdash; interactive schema at <a href="/docs">/docs</a>.
    Deploy your own instance free: see <code>docs/DEPLOYMENT.md</code>.
  </footer>
</div>
<script>
const presets = {};
const $ = id => document.getElementById(id);
fetch('/v1/example').then(r => r.json()).then(d => Object.assign(presets, d.presets))
  .then(() => pick('rising_pressure')).catch(() => {});

function pick(name) {
  if (presets[name]) $('packet').value = JSON.stringify(presets[name], null, 2);
}
document.querySelectorAll('button[data-preset]').forEach(b =>
  b.addEventListener('click', () => pick(b.dataset.preset)));

$('predict').addEventListener('click', async () => {
  $('status').textContent = 'predicting...';
  try {
    const res = await fetch('/v1/predict', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: $('packet').value,
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || JSON.stringify(data));
    $('result').classList.remove('hidden');
    $('cls').textContent = data.class || '-';
    $('cls').className = 'badge ' + (data.class || '');
    $('risk').textContent = (data.risk ?? 0).toFixed(1);
    $('reason').textContent = data.reason || '';
    $('flags').textContent = [
      data.conformal_abstain ? 'conformal abstain' : null,
      data.watch ? 'watch' : null,
      'readiness: ' + (data.model_readiness || 'unknown'),
      'horizon: ' + (data.horizon_seconds ?? '?') + 's',
    ].filter(Boolean).join(' | ');
    $('raw').textContent = JSON.stringify(data, null, 2);
    $('status').textContent = '';
  } catch (err) {
    $('status').textContent = err.message;
  }
});
</script>
</body>
</html>
"""
