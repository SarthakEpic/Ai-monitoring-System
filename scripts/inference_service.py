from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict

import joblib

from model_features import (
    build_prediction_payload_from_model,
    build_v3_prediction_from_payload,
    load_model_metadata,
)


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    temp_path.replace(path)


def _load_model(model_path: Path) -> tuple[object, Dict[str, Any], float]:
    model = joblib.load(model_path)
    if hasattr(model, "n_jobs"):
        model.n_jobs = 1
    metadata = load_model_metadata(str(model_path))
    return model, metadata, model_path.stat().st_mtime


def predict_payload(model: object, metadata: Dict[str, Any], runtime_payload: Dict[str, Any]) -> Dict[str, Any]:
    """One prediction from an in-memory runtime packet (shared by both modes)."""
    if isinstance(model, dict) and model.get("artifact_version") == "ai_model_v3":
        result = build_v3_prediction_from_payload(model, runtime_payload)
    else:
        # The legacy path is file-based; socket mode requires a v3 artifact.
        result = {"error": "socket mode requires an ai_model_v3 artifact"}
    if isinstance(result, dict):
        result["service"] = "persistent_python"
    return result


def serve_socket(model_path: Path, host: str, port: int, poll_seconds: float) -> None:
    """Line-delimited JSON request/response on loopback.

    Each connection sends one JSON runtime packet, receives one JSON
    prediction plus newline, and the connection closes.  The model hot-reloads
    on mtime change exactly like the file bridge.
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(4)
    server.settimeout(poll_seconds)
    print(f"socket inference listening on {host}:{port}", flush=True)

    while True:
        try:
            conn, address = server.accept()
        except socket.timeout:
            continue
        except OSError:
            return
        with conn:
            conn.settimeout(5.0)
            try:
                buffer = b""
                while not buffer.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buffer += chunk
                if not buffer.strip():
                    continue
                request = json.loads(buffer.decode("utf-8"))
                model, metadata, _ = _load_model(model_path)
                response = predict_payload(model, metadata, request)
            except Exception as exc:
                response = {"error": str(exc), "service": "persistent_python"}
            try:
                conn.sendall(json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n")
            except OSError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Persistent local inference service for PredictiveAutoHeal.")
    parser.add_argument("--input", help="Runtime features JSON written by the C++ app (file-bridge mode).")
    parser.add_argument("--output", help="Prediction JSON output path (file-bridge mode).")
    parser.add_argument("--model", required=True, help="Trained joblib model path.")
    parser.add_argument("--poll-ms", type=int, default=1000, help="Polling interval in milliseconds.")
    parser.add_argument("--socket-port", type=int, default=None, help="Serve predictions on 127.0.0.1:<port> (socket mode).")
    args = parser.parse_args()

    model_path = Path(args.model)
    poll_seconds = max(0.2, args.poll_ms / 1000.0)

    if args.socket_port is not None:
        serve_socket(model_path, "127.0.0.1", args.socket_port, poll_seconds)
        return 0

    if not args.input or not args.output:
        parser.error("--input and --output are required without --socket-port")
    input_path = Path(args.input)
    output_path = Path(args.output)

    model, metadata, model_mtime = _load_model(model_path)
    last_input_mtime = -1.0

    while True:
        try:
            if model_path.exists() and model_path.stat().st_mtime != model_mtime:
                model, metadata, model_mtime = _load_model(model_path)

            if input_path.exists():
                current_input_mtime = input_path.stat().st_mtime
                if current_input_mtime != last_input_mtime:
                    payload = build_prediction_payload_from_model(str(input_path), model, metadata)
                    payload["service"] = "persistent_python"
                    payload["service_ts"] = int(time.time())
                    _atomic_write_json(output_path, payload)
                    last_input_mtime = current_input_mtime
        except Exception as exc:
            _atomic_write_json(output_path, {
                "error": str(exc),
                "service": "persistent_python",
                "service_ts": int(time.time()),
            })

        time.sleep(poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
