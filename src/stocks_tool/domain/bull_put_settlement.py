"""One fill-backed Bull Put close, committed with its runtime and journal."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from stocks_tool.domain.models import BullPutSpread, BullPutStrategyRuntimeState, JournalEntry


@dataclass(frozen=True)
class BullPutSettlement:
    spread: BullPutSpread
    session_date: date
    realized_pnl: Decimal
    journal: JournalEntry

    def apply_runtime(self, current: BullPutStrategyRuntimeState | None) -> BullPutStrategyRuntimeState:
        spread = self.spread
        state = current or BullPutStrategyRuntimeState(
            external_account_id=spread.external_account_id, mode=spread.mode,
            strategy_id=spread.strategy_id,
        )
        # A late fill for an older session must not reset today's loss stop.
        if state.current_session_date and state.current_session_date > self.session_date:
            return state
        same_day = state.current_session_date == self.session_date
        return state.model_copy(update={
            "current_session_date": self.session_date,
            "daily_entry_count": state.daily_entry_count if same_day else 0,
            "daily_realized_pnl": (state.daily_realized_pnl if same_day else Decimal(0)) + self.realized_pnl,
            "last_action": f"Closed bull put spread for {spread.underlying_symbol} via {spread.exit_reason or 'manual_close'}.",
            "last_action_at": spread.closed_at,
            "last_error": None,
            "last_skip_reason": None,
        })
