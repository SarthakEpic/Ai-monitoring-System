"""Promotion evidence for the shadow-mode online policy (LinUCB bandit).

Reads the shadow decision log and action rewards from monitor.db, computes an
inverse-propensity-scored reward estimate with effective sample size, and
emits a promotion evidence file.  The evidence never flips the policy switch
itself: promotion stays an explicit operator action after this report and a
successful canary/rollback drill.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

MIN_REWARDS = 200
MIN_ESS = 50.0
MIN_IPS_REWARD = 0.30
MAX_REWARD_VARIANCE = 4.0


def _connect_readonly(db_path: str):
    from pathlib import Path as _Path

    return sqlite3.connect(f"{_Path(db_path).resolve().as_uri()}?mode=ro", uri=True)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return any(row[0] == name for row in rows)


def collect_rewards(conn: sqlite3.Connection) -> List[Dict[str, float]]:
    """Action rewards with the propensity of the logging policy, if logged."""
    if not _table_exists(conn, "action_rewards"):
        return []
    columns = {row[1] for row in conn.execute("PRAGMA table_info(action_rewards)")}
    selects = []
    for name in ("reward", "propensity", "shadow_reward", "predicted_reward"):
        if name in columns:
            selects.append(f"COALESCE({name}, 0) AS {name}")
    if not selects:
        return []
    rows = conn.execute(f"SELECT {', '.join(selects)} FROM action_rewards").fetchall()
    keys = [column for column in ("reward", "propensity", "shadow_reward", "predicted_reward") if column in columns]
    return [dict(zip(keys, row)) for row in rows]


def ips_estimate(records: List[Dict[str, float]]) -> Dict[str, float]:
    """Self-normalized IPS over logged rewards with clipping for stability."""
    rewards = [float(record.get("reward", 0.0)) for record in records]
    propensities = [float(record.get("propensity", 1.0)) for record in records]
    clipped = [max(0.05, min(1.0, value)) for value in propensities]
    weighted = [reward / propensity for reward, propensity in zip(rewards, clipped)]
    if not weighted:
        return {"samples": 0.0, "ips_reward": 0.0, "ess": 0.0, "variance": 0.0}
    weights = [1.0 / propensity for propensity in clipped]
    ess = (sum(weights) ** 2) / sum(weight * weight for weight in weights)
    mean = sum(weighted) / len(weighted)
    variance = sum((value - mean) ** 2 for value in weighted) / len(weighted)
    return {
        "samples": float(len(weighted)),
        "ips_reward": float(mean),
        "ess": float(ess),
        "variance": float(variance),
    }


def evaluate(db_path: str, log=lambda message: None) -> Dict[str, object]:
    conn = _connect_readonly(db_path)
    try:
        records = collect_rewards(conn)
    finally:
        conn.close()

    estimate = ips_estimate(records)
    failures: List[str] = []
    if estimate["samples"] < MIN_REWARDS:
        failures.append(f"need at least {MIN_REWARDS} logged rewards; found {int(estimate['samples'])}")
    if estimate["ess"] < MIN_ESS:
        failures.append(f"effective sample size {estimate['ess']:.1f} below {MIN_ESS}")
    if estimate["ips_reward"] < MIN_IPS_REWARD:
        failures.append(f"IPS reward {estimate['ips_reward']:.3f} below {MIN_IPS_REWARD}")
    if estimate["variance"] > MAX_REWARD_VARIANCE:
        failures.append(f"reward variance {estimate['variance']:.3f} above {MAX_REWARD_VARIANCE}")

    status = "PROMOTION_EVIDENCE_READY" if not failures else "INSUFFICIENT"
    log(f"promotion evidence: {status} ({int(estimate['samples'])} rewards, ESS={estimate['ess']:.1f})")
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "policy": {
            "min_rewards": MIN_REWARDS,
            "min_ess": MIN_ESS,
            "min_ips_reward": MIN_IPS_REWARD,
            "max_reward_variance": MAX_REWARD_VARIANCE,
        },
        "estimate": estimate,
        "failures": failures,
        "note": "Evidence does not promote the policy; an operator must run the canary and rollback drill after review.",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="monitor.db")
    parser.add_argument("--output", default="build/promotion_evidence.json")
    args = parser.parse_args()

    try:
        report = evaluate(args.db, log=lambda message: print(message))
    except (sqlite3.Error, OSError, ValueError) as error:
        print(f"promotion evidence failed: {error}")
        return 1
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"status: {report['status']}")
    return 0 if report["status"] == "PROMOTION_EVIDENCE_READY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
