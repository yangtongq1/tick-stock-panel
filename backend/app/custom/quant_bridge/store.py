"""Append-only execution-state storage for the quant-system bridge.

The store keeps a compact run history plus the latest execution snapshot under
the user data directory. It never touches the core paper ledger: TSP paper
simulation and QMT actual execution remain separate sources of truth.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from app.services.fs_utils import atomic_write_text


class QuantBridgeStore:
    def __init__(self, data_dir: Path) -> None:
        self.base = Path(data_dir) / "user_data" / "quant_bridge"
        self.lock = threading.RLock()

    def _account_dir(self, account: str) -> Path:
        return self.base / account

    def _runs_path(self, account: str) -> Path:
        return self._account_dir(account) / "runs.jsonl"

    def _latest_path(self, account: str) -> Path:
        return self._account_dir(account) / "latest.json"

    def _read_runs(self, account: str) -> list[dict]:
        path = self._runs_path(account)
        if not path.exists():
            return []
        runs: list[dict] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                runs.append(item)
        return runs

    def append(self, payload: dict) -> tuple[dict, bool]:
        with self.lock:
            account = str(payload["account"])
            run_id = str(payload["run_id"])
            runs = self._read_runs(account)
            if any(r.get("run_id") == run_id for r in runs):
                return self.latest(account) or payload, True

            runs.append(payload)
            if len(runs) > 500:
                runs = runs[-500:]

            account_dir = self._account_dir(account)
            account_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self._runs_path(account),
                "\n".join(json.dumps(item, ensure_ascii=False, allow_nan=False) for item in runs) + "\n",
            )
            atomic_write_text(
                self._latest_path(account),
                json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2),
            )
            return payload, False

    def latest(self, account: str) -> dict | None:
        with self.lock:
            path = self._latest_path(account)
            if not path.exists():
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            return data if isinstance(data, dict) else None

    def runs(self, account: str, limit: int) -> list[dict]:
        with self.lock:
            runs = self._read_runs(account)
            return runs[-limit:][::-1]

