from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _decimal_string(value: Any) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Snapshot value must be a valid decimal.") from exc
    if not number.is_finite():
        raise ValueError("Snapshot value must be finite.")
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class PortfolioSnapshotStore:
    """Atomic, per-user persistence for portfolio graph samples."""

    VERSION = 1

    def __init__(
        self,
        path: str | Path,
        *,
        minimum_interval_seconds: int = 60,
        maximum_points: int = 20_000,
    ) -> None:
        self.path = Path(path)
        self.minimum_interval_seconds = max(
            0,
            int(minimum_interval_seconds),
        )
        self.maximum_points = max(100, int(maximum_points))
        self._lock = threading.RLock()
        self._snapshots = self._load()

    def _load(self) -> list[dict[str, str]]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []

        rows = payload.get("snapshots", []) if isinstance(payload, dict) else []
        normalized: list[dict[str, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                timestamp = _parse_time(str(row["timestamp"])).isoformat(
                    timespec="seconds"
                )
                normalized.append(
                    {
                        "timestamp": timestamp,
                        "live_equity": _decimal_string(row["live_equity"]),
                        "live_yield_pct": _decimal_string(
                            row["live_yield_pct"]
                        ),
                        "unrealized_pnl": _decimal_string(
                            row["unrealized_pnl"]
                        ),
                        "realized_capital": _decimal_string(
                            row.get("realized_capital", row["live_equity"])
                        ),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue

        by_timestamp = {
            item["timestamp"]: item
            for item in normalized
        }
        return sorted(
            by_timestamp.values(),
            key=lambda item: item["timestamp"],
        )[-self.maximum_points :]

    def list(self) -> list[dict[str, str]]:
        with self._lock:
            return copy.deepcopy(self._snapshots)

    def timestamps(self) -> list[str]:
        with self._lock:
            return [item["timestamp"] for item in self._snapshots]

    def append(
        self,
        summary: dict[str, Any],
        *,
        timestamp: str | None = None,
        force: bool = False,
    ) -> bool:
        with self._lock:
            current_time = _parse_time(timestamp or _iso_now())
            current_iso = current_time.isoformat(timespec="seconds")

            if self._snapshots and not force:
                previous_time = _parse_time(
                    self._snapshots[-1]["timestamp"]
                )
                if (
                    current_time - previous_time
                ).total_seconds() < self.minimum_interval_seconds:
                    return False

            row = {
                "timestamp": current_iso,
                "live_equity": _decimal_string(summary["live_equity"]),
                "live_yield_pct": _decimal_string(
                    summary["live_yield_pct"]
                ),
                "unrealized_pnl": _decimal_string(
                    summary["unrealized_pnl"]
                ),
                "realized_capital": _decimal_string(
                    summary["realized_capital"]
                ),
            }

            if (
                self._snapshots
                and self._snapshots[-1]["timestamp"] == current_iso
            ):
                self._snapshots[-1] = row
            else:
                self._snapshots.append(row)

            self._snapshots = self._snapshots[-self.maximum_points :]
            self._save_locked()
            return True

    def delete_from(self, timestamp: str) -> int:
        """Delete portfolio samples at or after a timestamp."""
        threshold = _parse_time(timestamp)
        with self._lock:
            original_count = len(self._snapshots)
            self._snapshots = [
                item
                for item in self._snapshots
                if _parse_time(item["timestamp"]) < threshold
            ]
            removed = original_count - len(self._snapshots)
            if removed:
                self._save_locked()
            return removed

    def clear(self) -> None:
        with self._lock:
            self._snapshots = []
            self._save_locked()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.VERSION,
            "updated_at": _iso_now(),
            "snapshots": self._snapshots,
        }

        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_name = temporary.name
                json.dump(payload, temporary, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_name, self.path)
        finally:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)
