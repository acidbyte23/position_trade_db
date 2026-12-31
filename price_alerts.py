from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import uuid
from typing import Any

from sqlalchemy import delete, insert, select, update

from database import AppDatabase, price_alerts


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid number.") from exc
    if not result.is_finite() or result <= 0:
        raise ValueError(f"{field} must be greater than zero.")
    return result


def normalize_symbol(value: str) -> str:
    symbol = (
        str(value or "")
        .replace("/", "")
        .replace("-", "")
        .replace("_", "")
        .strip()
        .upper()
    )
    if not symbol or len(symbol) > 32:
        raise ValueError("Enter a valid ticker such as BTCUSDT.")
    return symbol


@dataclass(frozen=True)
class PriceAlertRecord:
    id: str
    user_id: str
    symbol: str
    direction: str
    target_price: Decimal
    created_price: Decimal
    note: str | None
    status: str
    created_at: str
    updated_at: str
    triggered_at: str | None
    triggered_price: Decimal | None
    trigger_source: str | None
    delivered_at: str | None
    attempts: int
    last_error: str | None

    @classmethod
    def from_row(cls, row: Any) -> "PriceAlertRecord":
        mapping = row._mapping if hasattr(row, "_mapping") else row
        return cls(
            id=str(mapping["id"]),
            user_id=str(mapping["user_id"]),
            symbol=str(mapping["symbol"]),
            direction=str(mapping["direction"]),
            target_price=Decimal(str(mapping["target_price"])),
            created_price=Decimal(str(mapping["created_price"])),
            note=(str(mapping["note"]) if mapping["note"] else None),
            status=str(mapping["status"]),
            created_at=str(mapping["created_at"]),
            updated_at=str(mapping["updated_at"]),
            triggered_at=(
                str(mapping["triggered_at"])
                if mapping["triggered_at"]
                else None
            ),
            triggered_price=(
                Decimal(str(mapping["triggered_price"]))
                if mapping["triggered_price"] is not None
                else None
            ),
            trigger_source=(
                str(mapping["trigger_source"])
                if mapping["trigger_source"]
                else None
            ),
            delivered_at=(
                str(mapping["delivered_at"])
                if mapping["delivered_at"]
                else None
            ),
            attempts=int(mapping["attempts"] or 0),
            last_error=(
                str(mapping["last_error"])
                if mapping["last_error"]
                else None
            ),
        )


class PriceAlertStore:
    """Persistent one-shot price alerts for Telegram-connected users."""

    VALID_DIRECTIONS = {"above", "below"}

    def __init__(self, database: AppDatabase) -> None:
        self.database = database

    @staticmethod
    def validate_target(
        direction: str,
        target_price: Any,
        current_price: Any,
    ) -> tuple[str, Decimal, Decimal]:
        direction = str(direction or "").strip().lower()
        if direction not in PriceAlertStore.VALID_DIRECTIONS:
            raise ValueError("Direction must be 'above' or 'below'.")
        target = _decimal(target_price, "Target price")
        current = _decimal(current_price, "Current price")
        if direction == "above" and target <= current:
            raise ValueError(
                "An ABOVE alert must be set above the current market price."
            )
        if direction == "below" and target >= current:
            raise ValueError(
                "A BELOW alert must be set below the current market price."
            )
        return direction, target, current

    def create(
        self,
        *,
        user_id: str,
        symbol: str,
        direction: str,
        target_price: Any,
        current_price: Any,
        note: str | None = None,
    ) -> PriceAlertRecord:
        normalized = normalize_symbol(symbol)
        direction, target, current = self.validate_target(
            direction,
            target_price,
            current_price,
        )
        now = _utc_now_iso()
        alert_id = uuid.uuid4().hex
        clean_note = str(note or "").strip()[:255] or None
        with self.database.begin() as connection:
            connection.execute(
                insert(price_alerts).values(
                    id=alert_id,
                    user_id=str(user_id),
                    symbol=normalized,
                    direction=direction,
                    target_price=target,
                    created_price=current,
                    note=clean_note,
                    status="active",
                    created_at=now,
                    updated_at=now,
                    triggered_at=None,
                    triggered_price=None,
                    trigger_source=None,
                    delivered_at=None,
                    attempts=0,
                    last_error=None,
                )
            )
        result = self.get(str(user_id), alert_id)
        assert result is not None
        return result

    def get(self, user_id: str, alert_id: str) -> PriceAlertRecord | None:
        with self.database.connect() as connection:
            row = connection.execute(
                select(price_alerts).where(
                    (price_alerts.c.user_id == str(user_id))
                    & (price_alerts.c.id == str(alert_id))
                )
            ).mappings().first()
        return PriceAlertRecord.from_row(row) if row is not None else None

    def find_user_alert(
        self,
        user_id: str,
        alert_id_prefix: str,
    ) -> PriceAlertRecord | None:
        prefix = str(alert_id_prefix or "").strip().lower()
        if not prefix:
            return None
        matches = [
            item
            for item in self.list_user(user_id, limit=500)
            if item.id.lower().startswith(prefix)
        ]
        return matches[0] if len(matches) == 1 else None

    def list_user(
        self,
        user_id: str,
        *,
        limit: int = 200,
    ) -> list[PriceAlertRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(price_alerts)
                .where(price_alerts.c.user_id == str(user_id))
                .order_by(price_alerts.c.created_at.desc())
                .limit(max(1, int(limit)))
            ).mappings().all()
        return [PriceAlertRecord.from_row(row) for row in rows]

    def list_active(self, *, limit: int = 5000) -> list[PriceAlertRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(price_alerts)
                .where(price_alerts.c.status == "active")
                .order_by(price_alerts.c.created_at, price_alerts.c.id)
                .limit(max(1, int(limit)))
            ).mappings().all()
        return [PriceAlertRecord.from_row(row) for row in rows]

    def set_enabled(
        self,
        *,
        user_id: str,
        alert_id: str,
        enabled: bool,
        current_price: Any | None = None,
    ) -> bool:
        alert = self.get(user_id, alert_id)
        if alert is None:
            return False
        now = _utc_now_iso()
        if enabled:
            if current_price is None:
                raise ValueError("Current price is required to re-arm an alert.")
            _, _, current = self.validate_target(
                alert.direction,
                alert.target_price,
                current_price,
            )
            values = {
                "status": "active",
                "created_price": current,
                "created_at": now,
                "updated_at": now,
                "triggered_at": None,
                "triggered_price": None,
                "trigger_source": None,
                "delivered_at": None,
                "attempts": 0,
                "last_error": None,
            }
        else:
            values = {
                "status": "disabled",
                "updated_at": now,
            }
        with self.database.begin() as connection:
            result = connection.execute(
                update(price_alerts)
                .where(
                    (price_alerts.c.user_id == str(user_id))
                    & (price_alerts.c.id == str(alert_id))
                )
                .values(**values)
            )
        return bool(result.rowcount)

    def delete(self, *, user_id: str, alert_id: str) -> bool:
        with self.database.begin() as connection:
            result = connection.execute(
                delete(price_alerts).where(
                    (price_alerts.c.user_id == str(user_id))
                    & (price_alerts.c.id == str(alert_id))
                )
            )
        return bool(result.rowcount)

    def trigger_if_active(
        self,
        *,
        alert_id: str,
        trigger_price: Any,
        trigger_source: str,
    ) -> bool:
        price = _decimal(trigger_price, "Trigger price")
        now = _utc_now_iso()
        with self.database.begin() as connection:
            result = connection.execute(
                update(price_alerts)
                .where(
                    (price_alerts.c.id == str(alert_id))
                    & (price_alerts.c.status == "active")
                )
                .values(
                    status="triggered",
                    triggered_at=now,
                    triggered_price=price,
                    trigger_source=str(trigger_source)[:32],
                    updated_at=now,
                    delivered_at=None,
                    attempts=0,
                    last_error=None,
                )
            )
        return bool(result.rowcount)

    def list_pending_delivery(
        self,
        *,
        limit: int = 200,
    ) -> list[PriceAlertRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                select(price_alerts)
                .where(
                    (price_alerts.c.status == "triggered")
                    & (price_alerts.c.delivered_at.is_(None))
                )
                .order_by(price_alerts.c.triggered_at, price_alerts.c.id)
                .limit(max(1, int(limit)))
            ).mappings().all()
        return [PriceAlertRecord.from_row(row) for row in rows]

    def mark_delivered(self, alert_id: str) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(price_alerts)
                .where(price_alerts.c.id == str(alert_id))
                .values(
                    delivered_at=_utc_now_iso(),
                    attempts=price_alerts.c.attempts + 1,
                    last_error=None,
                    updated_at=_utc_now_iso(),
                )
            )

    def mark_failed(self, alert_id: str, error: str) -> None:
        with self.database.begin() as connection:
            connection.execute(
                update(price_alerts)
                .where(price_alerts.c.id == str(alert_id))
                .values(
                    attempts=price_alerts.c.attempts + 1,
                    last_error=str(error)[:2000],
                    updated_at=_utc_now_iso(),
                )
            )
