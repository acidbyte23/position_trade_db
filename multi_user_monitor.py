from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any

from auth_store import AuthStore
from market_data import BinanceSpotMarketData
from shared_market_data import SharedMarketData
from monitor import TradeMonitor
from portfolio_history import PortfolioHistoryService
from user_workspace import UserWorkspaceManager


class MultiUserMonitorService:
    """Runs automatic candle-exit checks for every registered user."""

    def __init__(
        self,
        auth_store: AuthStore,
        workspaces: UserWorkspaceManager,
        market: BinanceSpotMarketData | SharedMarketData,
        *,
        poll_seconds: float = 10.0,
        portfolio_history: PortfolioHistoryService | None = None,
    ) -> None:
        self.auth_store = auth_store
        self.workspaces = workspaces
        self.market = market
        self.poll_seconds = poll_seconds
        self.portfolio_history = portfolio_history or PortfolioHistoryService(
            market,
            max_points_per_run=max(
                1,
                int(
                    os.getenv(
                        "PORTFOLIO_BACKFILL_POINTS_PER_CYCLE",
                        "2000",
                    )
                ),
            ),
            logger=lambda message: print(message, flush=True),
        )
        self._task: asyncio.Task | None = None
        self._states: dict[str, dict[str, Any]] = {}

    def state_for(self, user_id: str) -> dict[str, Any]:
        return self._states.setdefault(
            user_id,
            {
                "last_check": None,
                "last_error": None,
                "last_closed_count": 0,
                "last_filled_count": 0,
                "last_portfolio_sync": None,
                "last_portfolio_error": None,
                "portfolio_points_written": 0,
                "portfolio_points_remaining": 0,
            },
        )

    async def check_user_once(
        self,
        user_id: str,
        email: str,
        *,
        now_ms: int | None = None,
    ) -> list[dict]:
        if not self.workspaces.is_initialized(user_id):
            return []
        workspace = self.workspaces.get(user_id, email)
        monitor = TradeMonitor(
            workspace.db,
            self.market,
            logger=lambda message: print(f"[{email}] {message}", flush=True),
        )
        state = self.state_for(user_id)
        try:
            if now_ms is None:
                current_ms = int(
                    datetime.now(timezone.utc).timestamp() * 1000
                )
                effective_now_ms = (
                    current_ms // 60_000
                ) * 60_000 - 1
            else:
                effective_now_ms = int(now_ms)
            closed = await asyncio.to_thread(
                monitor.check_once,
                now_ms=effective_now_ms,
            )
            state["last_check"] = datetime.now().strftime("%H:%M:%S")
            state["last_error"] = None
            state["last_closed_count"] = len(closed)
            state["last_filled_count"] = len(monitor.last_filled)
        except Exception as exc:
            state["last_error"] = str(exc)
            print(f"Monitor error for {email}: {exc}", flush=True)
            return []

        try:
            result = await asyncio.to_thread(
                self.portfolio_history.sync_user,
                workspace,
                completed_until_ms=effective_now_ms,
                force_timestamps=[
                    str(item["closed_at"])
                    for item in closed
                    if item.get("closed_at")
                ],
            )
            state["last_portfolio_sync"] = datetime.now().strftime(
                "%H:%M:%S"
            )
            state["last_portfolio_error"] = None
            state["portfolio_points_written"] = result.written_points
            state["portfolio_points_remaining"] = result.remaining_points
        except Exception as exc:
            state["last_portfolio_error"] = str(exc)
            print(
                f"Portfolio history error for {email}: {exc}",
                flush=True,
            )
        return closed

    @staticmethod
    def _trade_start_ms(trade: dict[str, Any]) -> int:
        checkpoint = trade.get(
            "last_monitored_candle_close_time_ms"
        )
        if checkpoint not in (None, ""):
            return int(checkpoint) + 1

        opened = datetime.fromisoformat(trade["opened_at"])
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        return int(opened.timestamp() * 1000)

    async def check_all_once(self) -> None:
        users = self.auth_store.list_users()

        # Use one exact completed-minute endpoint for the complete cycle. This
        # prevents tiny per-user timestamp differences from causing duplicate
        # candle requests.
        current_ms = int(
            datetime.now(timezone.utc).timestamp() * 1000
        )
        now_ms = (current_ms // 60_000) * 60_000 - 1

        initialized_users = []
        earliest_by_symbol: dict[str, int] = {}
        for user in users:
            if not self.workspaces.is_initialized(user.id):
                continue
            workspace = self.workspaces.get(user.id, user.email)
            initialized_users.append(user)
            for trade in workspace.db.list_trades():
                if trade.get("status") not in {"pending", "open"}:
                    continue
                symbol = self.market.normalize_symbol(
                    trade["symbol"]
                )
                start_ms = self._trade_start_ms(trade)
                previous = earliest_by_symbol.get(symbol)
                if previous is None or start_ms < previous:
                    earliest_by_symbol[symbol] = start_ms

        # One logical historical fetch per unique ticker. The shared market
        # hub paginates long ranges when Binance's 1000-candle limit requires
        # it, then every user's monitor reads from the same cached range.
        prefetch_tasks = []
        if hasattr(self.market, "prefetch_candles_between"):
            for symbol, start_ms in earliest_by_symbol.items():
                prefetch_tasks.append(
                    asyncio.to_thread(
                        self.market.prefetch_candles_between,
                        symbol,
                        "1m",
                        start_time_ms=start_ms,
                        end_time_ms=now_ms,
                    )
                )
        if prefetch_tasks:
            results = await asyncio.gather(
                *prefetch_tasks,
                return_exceptions=True,
            )
            for symbol, result in zip(
                earliest_by_symbol,
                results,
            ):
                if isinstance(result, Exception):
                    print(
                        f"Shared market prefetch error for {symbol}: "
                        f"{result}",
                        flush=True,
                    )

        for user in initialized_users:
            await self.check_user_once(
                user.id,
                user.email,
                now_ms=now_ms,
            )

    async def _run(self) -> None:
        while True:
            await self.check_all_once()
            await asyncio.sleep(self.poll_seconds)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
