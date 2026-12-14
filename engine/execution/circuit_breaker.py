from __future__ import annotations

from datetime import datetime, timezone

from engine.storage.db import StateDB


class CircuitBreaker:
    """
    Persistent daily drawdown (-3.0%) and consecutive-loss (3) kill-switch backed by SQLite.
    Survives process restarts; resets automatically on next UTC day rollover.
    """

    def __init__(
        self,
        db: StateDB,
        daily_dd_limit_pct: float = 3.0,
        max_consecutive_losses: int = 3,
        account_key: str = "default",
    ) -> None:
        self.db = db
        self.daily_dd_limit_pct = daily_dd_limit_pct
        self.max_consecutive_losses = max_consecutive_losses
        self.account_key = account_key

    def snapshot_config(self) -> tuple[float, int, str]:
        """Capture mutable configuration before a Tier-1 transaction so rollback can restore it."""
        return (self.daily_dd_limit_pct, self.max_consecutive_losses, self.account_key)

    def restore_config(self, snapshot: tuple[float, int, str]) -> None:
        """Restore configuration after an enclosing Tier-1 transaction rolls back."""
        dd_limit, max_losses, account_key = snapshot
        self.daily_dd_limit_pct = dd_limit
        self.max_consecutive_losses = max_losses
        self.account_key = account_key

    @staticmethod
    def utc_date(timestamp_ms: int) -> str:
        return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

    def is_locked(self, timestamp_ms: int, current_equity: float) -> tuple[bool, str | None]:
        date_utc = self.utc_date(timestamp_ms)
        state = self.db.get_or_init_daily_state(date_utc, current_equity, account_key=self.account_key)
        return bool(state["locked"]), state["lock_reason"]

    def record_trade_result(
        self, timestamp_ms: int, equity_before_trade: float, net_pnl_usdt: float
    ) -> tuple[bool, str | None]:
        date_utc = self.utc_date(timestamp_ms)
        state = self.db.get_or_init_daily_state(
            date_utc, equity_before_trade, account_key=self.account_key
        )

        realized_pnl = float(state["realized_pnl"]) + net_pnl_usdt
        streak = int(state["consecutive_losses"]) + 1 if net_pnl_usdt < 0 else 0
        start_eq = float(state["starting_equity"])
        dd_pct = (-realized_pnl / start_eq) * 100.0 if start_eq > 0 and realized_pnl < 0 else 0.0

        locked = bool(state["locked"])
        lock_reason = state["lock_reason"]

        if dd_pct >= self.daily_dd_limit_pct:
            locked = True
            lock_reason = f"DAILY_DD_LIMIT ({dd_pct:.2f}% >= {self.daily_dd_limit_pct:.2f}%)"
        elif streak >= self.max_consecutive_losses:
            locked = True
            lock_reason = f"CONSECUTIVE_LOSSES ({streak} >= {self.max_consecutive_losses})"

        self.db.update_daily_state(
            date_utc, realized_pnl, streak, locked, lock_reason, account_key=self.account_key
        )
        return locked, lock_reason
