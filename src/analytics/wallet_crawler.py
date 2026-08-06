"""Wallet crawler and 24-hour PnL scanner for target wallet discovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.client import SolanaClient

from db.tracker_db import TrackedWallet, TrackerDB, WalletActivity
from utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class CrawlerCriteria:
    """Filter criteria for identifying profitable target wallets to copy-trade."""

    min_daily_trades: int = 15  # Target ~20-30 trades per day
    max_daily_trades: int = 40  # Excludes high-frequency sniper bots
    min_win_rate_pct: float = 60.0  # Requires mostly winning trades (>60%)
    min_net_pnl_sol: float = 0.05  # Must be net profitable over past 24h
    min_avg_hold_sec: float = 5.0  # Excludes 0-second MEV / atomic sniper bots
    max_avg_hold_sec: float = 600.0  # Max 2 hour average hold time for day traders
    time_window_hours: int = 24  # 24-hour analysis window


@dataclass
class WalletEvaluation:
    """Evaluation result for a candidate wallet address."""

    wallet_address: str
    is_qualified: bool
    total_trades: int
    buy_count: int
    sell_count: int
    net_pnl_sol: float
    win_rate_pct: float
    avg_roi_pct: float
    profit_factor: float
    avg_holding_time_sec: float
    rejection_reasons: list[str] = field(default_factory=list)


class WalletCrawler:
    """Scans and evaluates candidate wallets over a 24-hour window for copy trading."""

    def __init__(
        self,
        client: SolanaClient | None = None,
        db: TrackerDB | None = None,
        criteria: CrawlerCriteria | None = None,
    ) -> None:
        """Initialize WalletCrawler.

        Args:
            client: Connected Solana RPC client (optional if evaluating local activities)
            db: TrackerDB instance to auto-save qualified target wallets
            criteria: CrawlerCriteria configuration rules
        """
        self.client = client
        self.db = db or TrackerDB()
        self.criteria = criteria or CrawlerCriteria()

    def evaluate_activities(  # noqa: C901, PLR0912, PLR0915
        self, wallet_address: str, activities: list[WalletActivity]
    ) -> WalletEvaluation:
        """Evaluate a wallet's past 24h activity log against criteria rules.

        Args:
            wallet_address: Target wallet address string
            activities: List of recorded WalletActivity items for this wallet

        Returns:
            WalletEvaluation object with metrics and qualification status
        """
        now = datetime.now(UTC)
        cutoff = now - timedelta(hours=self.criteria.time_window_hours)

        # Filter activities within past 24 hours
        recent_activities: list[WalletActivity] = []
        for act in activities:
            if act.timestamp:
                try:
                    ts = datetime.fromisoformat(act.timestamp)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    if ts >= cutoff:
                        recent_activities.append(act)
                except (ValueError, TypeError):
                    recent_activities.append(act)
            else:
                recent_activities.append(act)

        if not recent_activities:
            return WalletEvaluation(
                wallet_address=wallet_address,
                is_qualified=False,
                total_trades=0,
                buy_count=0,
                sell_count=0,
                net_pnl_sol=0.0,
                win_rate_pct=0.0,
                avg_roi_pct=0.0,
                profit_factor=0.0,
                avg_holding_time_sec=0.0,
                rejection_reasons=["No transaction activity found in past 24h"],
            )

        buy_count = 0
        sell_count = 0
        total_spent = 0.0
        total_received = 0.0

        positions_by_mint: dict[str, list[dict[str, Any]]] = {}
        for r in recent_activities:
            trade_type = r.trade_type.upper()
            if trade_type == "BUY":
                buy_count += 1
                total_spent += r.amount_sol
            elif trade_type == "SELL":
                sell_count += 1
                total_received += r.amount_sol

            mint = r.token_mint
            if mint not in positions_by_mint:
                positions_by_mint[mint] = []
            positions_by_mint[mint].append(
                {
                    "type": trade_type,
                    "sol": r.amount_sol,
                    "tokens": r.amount_tokens,
                    "time": r.timestamp,
                }
            )

        completed_positions = 0
        win_count = 0
        loss_count = 0
        gross_profit = 0.0
        gross_loss = 0.0
        roi_list: list[float] = []
        holding_times: list[float] = []

        for trades in positions_by_mint.values():
            buys = [t for t in trades if t["type"] == "BUY"]
            sells = [t for t in trades if t["type"] == "SELL"]

            if buys and sells:
                cost = sum(b["sol"] for b in buys)
                revenue = sum(s["sol"] for s in sells)
                pnl = revenue - cost
                roi = (pnl / cost * 100.0) if cost > 0 else 0.0

                completed_positions += 1
                roi_list.append(roi)

                if pnl > 0:
                    win_count += 1
                    gross_profit += pnl
                elif pnl < 0:
                    loss_count += 1
                    gross_loss += abs(pnl)

                try:
                    t_start = datetime.fromisoformat(buys[0]["time"])
                    t_end = datetime.fromisoformat(sells[-1]["time"])
                    if t_start.tzinfo is None:
                        t_start = t_start.replace(tzinfo=UTC)
                    if t_end.tzinfo is None:
                        t_end = t_end.replace(tzinfo=UTC)
                    sec = (t_end - t_start).total_seconds()
                    if sec >= 0:
                        holding_times.append(sec)
                except (ValueError, TypeError):
                    pass

        total_trades = len(recent_activities)
        net_pnl = total_received - total_spent
        win_rate = (
            (win_count / completed_positions * 100.0)
            if completed_positions > 0
            else 0.0
        )
        avg_roi = (sum(roi_list) / len(roi_list)) if roi_list else 0.0
        profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else gross_profit
        avg_hold = (sum(holding_times) / len(holding_times)) if holding_times else 0.0

        # Evaluate qualification rules
        rejection_reasons: list[str] = []

        if total_trades < self.criteria.min_daily_trades:
            rejection_reasons.append(
                f"Daily trade count ({total_trades}) below minimum requirement ({self.criteria.min_daily_trades})"
            )
        elif total_trades > self.criteria.max_daily_trades:
            rejection_reasons.append(
                f"Daily trade count ({total_trades}) exceeds limit ({self.criteria.max_daily_trades}) -> likely sniper bot"
            )

        if win_rate < self.criteria.min_win_rate_pct:
            rejection_reasons.append(
                f"Win rate ({win_rate:.1f}%) below minimum threshold ({self.criteria.min_win_rate_pct}%)"
            )

        if net_pnl < self.criteria.min_net_pnl_sol:
            rejection_reasons.append(
                f"Net 24h PnL ({net_pnl:+.4f} SOL) below profit threshold ({self.criteria.min_net_pnl_sol:+.4f} SOL)"
            )

        if holding_times:
            if avg_hold < self.criteria.min_avg_hold_sec:
                rejection_reasons.append(
                    f"Average hold time ({avg_hold:.1f}s) too fast -> likely 0-second MEV / sniper bot"
                )
            elif avg_hold > self.criteria.max_avg_hold_sec:
                rejection_reasons.append(
                    f"Average hold time ({avg_hold:.1f}s) too long for daily copy-trading strategy"
                )

        is_qualified = len(rejection_reasons) == 0

        return WalletEvaluation(
            wallet_address=wallet_address,
            is_qualified=is_qualified,
            total_trades=total_trades,
            buy_count=buy_count,
            sell_count=sell_count,
            net_pnl_sol=round(net_pnl, 6),
            win_rate_pct=round(win_rate, 2),
            avg_roi_pct=round(avg_roi, 2),
            profit_factor=round(profit_factor, 2),
            avg_holding_time_sec=round(avg_hold, 1),
            rejection_reasons=rejection_reasons,
        )

    def crawl_and_evaluate_wallet(
        self,
        wallet_address: str,
        activities: list[WalletActivity],
        auto_add_to_db: bool = True,  # noqa: FBT001, FBT002
    ) -> WalletEvaluation:
        """Evaluate wallet activity and auto-save if qualified.

        Args:
            wallet_address: Wallet address string
            activities: List of 24h trade activities for wallet
            auto_add_to_db: If True, saves qualified wallet to database

        Returns:
            WalletEvaluation result
        """
        eval_result = self.evaluate_activities(wallet_address, activities)

        if eval_result.is_qualified and auto_add_to_db and self.db:
            label = (
                f"Discovered Trader (24h PnL: {eval_result.net_pnl_sol:+.3f} SOL,"
                f" WR: {eval_result.win_rate_pct:.0f}%)"
            )
            # Set enabled=False by default as requested: user manually reviews & enables
            tracked_wallet = TrackedWallet(
                address=wallet_address,
                label=label,
                enabled=False,
                buy_amount_sol=0.02,
                notes=(
                    f"Auto-added by WalletCrawler on"
                    f" {datetime.now(UTC).strftime('%Y-%m-%d')}. Pending manual review."
                    f" 24h Trades: {eval_result.total_trades}, Win Rate:"
                    f" {eval_result.win_rate_pct:.1f}%"
                ),
            )
            self.db.add_wallet(tracked_wallet)

            # Record activities into DB for analytics
            for act in activities:
                self.db.record_activity(act)

            logger.info(
                f"✅ Saved qualified target wallet {wallet_address} to DB (Disabled by default for manual review | 24h PnL:"
                f" {eval_result.net_pnl_sol:+.3f} SOL)"
            )

        return eval_result

    def discover_candidates_from_activities(
        self, activities: list[WalletActivity]
    ) -> list[str]:
        """Extract unique candidate trader wallet addresses from recent trade log stream."""
        seen: set[str] = set()
        candidates: list[str] = []
        for act in activities:
            addr = act.wallet_address
            if addr and addr not in seen:
                seen.add(addr)
                candidates.append(addr)
        return candidates
