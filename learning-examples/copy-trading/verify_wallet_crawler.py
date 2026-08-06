"""Offline verification script for WalletCrawler and candidate filtering rules.

Verifies 24-hour time window filtering, 15-40 daily trade count boundaries, sniper bot rejection,
high win-rate checks, and auto-database ingestion without moving funds or executing RPC calls.
"""

# ruff: noqa: S101, PLR2004, E402, PLR0915

from __future__ import annotations

import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Ensure src/ is on sys.path
sys_path_src = str(Path(__file__).resolve().parents[2] / "src")
if sys_path_src not in sys.path:
    sys.path.insert(0, sys_path_src)

from analytics.wallet_crawler import CrawlerCriteria, WalletCrawler
from db.tracker_db import TrackerDB, WalletActivity


def verify_wallet_crawler() -> None:
    """Run verification checks on WalletCrawler logic and qualification rules."""
    print("--- Starting WalletCrawler Verification ---")

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "crawler_test.db"
        db = TrackerDB(db_path)
        crawler = WalletCrawler(db=db, criteria=CrawlerCriteria())

        now = datetime.now(UTC)

        # 1. Candidate A: Profitable manual day trader (20 trades, 80% Win Rate, +0.6 SOL PnL) -> SHOULD QUALIFY
        wallet_a = "TraderAlpha111111111111111111111111111111"
        activities_a: list[WalletActivity] = []
        for i in range(10):  # 10 buy-sell pairs = 20 total trades
            t_buy = now - timedelta(hours=i * 2, minutes=30)
            t_sell = t_buy + timedelta(minutes=15)
            mint = f"MintAlpha{i:02d}1111111111111111111111111111111"

            # 8 wins (+0.1 SOL each), 2 losses (-0.1 SOL each) -> Net +0.6 SOL
            is_win = i < 8
            buy_sol = 0.1
            sell_sol = 0.2 if is_win else 0.0

            activities_a.append(
                WalletActivity(
                    wallet_address=wallet_a,
                    signature=f"sig_buy_a_{i}",
                    platform="pumpfun",
                    trade_type="BUY",
                    token_mint=mint,
                    amount_sol=buy_sol,
                    amount_tokens=1000.0,
                    timestamp=t_buy.isoformat(),
                )
            )
            activities_a.append(
                WalletActivity(
                    wallet_address=wallet_a,
                    signature=f"sig_sell_a_{i}",
                    platform="pumpfun",
                    trade_type="SELL",
                    token_mint=mint,
                    amount_sol=sell_sol,
                    amount_tokens=1000.0,
                    timestamp=t_sell.isoformat(),
                )
            )

        eval_a = crawler.crawl_and_evaluate_wallet(
            wallet_a, activities_a, auto_add_to_db=True
        )
        assert eval_a.is_qualified, (
            f"Wallet A failed qualification: {eval_a.rejection_reasons}"
        )
        assert eval_a.total_trades == 20
        assert eval_a.win_rate_pct == 80.0
        assert abs(eval_a.net_pnl_sol - 0.6) < 1e-5
        saved_a = db.get_wallet(wallet_a)
        assert saved_a is not None, "Wallet A was not saved to DB!"
        assert saved_a.enabled is False, (
            "Wallet A should be disabled by default for manual review!"
        )
        print(
            " [PASS] Profitable target day trader qualification verified (disabled by default for review)."
        )

        # 2. Candidate B: High-frequency sniper bot (100 daily trades) -> SHOULD BE REJECTED
        wallet_b = "SniperBot22222222222222222222222222222222"
        activities_b: list[WalletActivity] = []
        for i in range(50):  # 50 buy-sell pairs = 100 trades
            t_buy = now - timedelta(minutes=i * 10)
            t_sell = t_buy + timedelta(seconds=2)
            mint = f"MintSniper{i:02d}222222222222222222222222222222"
            activities_b.append(
                WalletActivity(
                    wallet_address=wallet_b,
                    signature=f"sig_buy_b_{i}",
                    platform="pumpfun",
                    trade_type="BUY",
                    token_mint=mint,
                    amount_sol=0.05,
                    amount_tokens=500.0,
                    timestamp=t_buy.isoformat(),
                )
            )
            activities_b.append(
                WalletActivity(
                    wallet_address=wallet_b,
                    signature=f"sig_sell_b_{i}",
                    platform="pumpfun",
                    trade_type="SELL",
                    token_mint=mint,
                    amount_sol=0.06,
                    amount_tokens=500.0,
                    timestamp=t_sell.isoformat(),
                )
            )

        eval_b = crawler.crawl_and_evaluate_wallet(
            wallet_b, activities_b, auto_add_to_db=True
        )
        assert not eval_b.is_qualified, "Sniper Bot B was incorrectly qualified!"
        assert any("exceeds limit" in r for r in eval_b.rejection_reasons)
        assert db.get_wallet(wallet_b) is None, (
            "Sniper Bot B was incorrectly saved to DB!"
        )
        print(" [PASS] High-frequency sniper bot rejection verified.")

        # 3. Candidate C: Low activity wallet (4 daily trades) -> SHOULD BE REJECTED
        wallet_c = "LowActivity33333333333333333333333333333"
        activities_c = activities_a[:4]  # 4 trades
        eval_c = crawler.crawl_and_evaluate_wallet(
            wallet_c, activities_c, auto_add_to_db=True
        )
        assert not eval_c.is_qualified
        assert any("below minimum" in r for r in eval_c.rejection_reasons)
        print(" [PASS] Low trade frequency rejection verified.")

        # 4. Candidate D: Unprofitable wallet (20 trades, 20% Win Rate, -0.8 SOL PnL) -> SHOULD BE REJECTED
        wallet_d = "UnprofitableDegen4444444444444444444444"
        activities_d: list[WalletActivity] = []
        for i in range(10):
            t_buy = now - timedelta(hours=i * 2)
            t_sell = t_buy + timedelta(minutes=10)
            mint = f"MintDegen{i:02d}4444444444444444444444444444"
            is_win = i < 2  # 20% win rate
            activities_d.append(
                WalletActivity(
                    wallet_address=wallet_d,
                    signature=f"sig_buy_d_{i}",
                    platform="pumpfun",
                    trade_type="BUY",
                    token_mint=mint,
                    amount_sol=0.1,
                    amount_tokens=1000.0,
                    timestamp=t_buy.isoformat(),
                )
            )
            activities_d.append(
                WalletActivity(
                    wallet_address=wallet_d,
                    signature=f"sig_sell_d_{i}",
                    platform="pumpfun",
                    trade_type="SELL",
                    token_mint=mint,
                    amount_sol=0.12 if is_win else 0.01,
                    amount_tokens=1000.0,
                    timestamp=t_sell.isoformat(),
                )
            )

        eval_d = crawler.crawl_and_evaluate_wallet(
            wallet_d, activities_d, auto_add_to_db=True
        )
        assert not eval_d.is_qualified
        assert any(
            "Win rate" in r or "Net 24h PnL" in r for r in eval_d.rejection_reasons
        )
        print(" [PASS] Unprofitable wallet rejection verified.")

    print("--- All WalletCrawler Verification Checks Passed Successfully! ---")


if __name__ == "__main__":
    verify_wallet_crawler()
