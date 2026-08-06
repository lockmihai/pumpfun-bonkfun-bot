"""Offline verification script for target wallet tracker database and analytics engine.

Verifies table creation, CRUD operations, activity recording, and exact math for PnL,
ROI %, Win Rate %, Profit Factor, holding times, and copy-trading leaderboard ranking.
Does not move any funds or make RPC requests.
"""

# ruff: noqa: S101, PLR2004, E402, S106

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

# Ensure src/ is on sys.path
sys_path_src = str(Path(__file__).resolve().parents[2] / "src")
if sys_path_src not in sys.path:
    sys.path.insert(0, sys_path_src)

from db.tracker_db import TrackedWallet, TrackerDB, WalletActivity


def verify_tracker_db() -> None:
    """Run comprehensive verification checks on TrackerDB."""
    print("--- Starting TrackerDB Verification ---")

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_tracker.db"
        db = TrackerDB(db_path)
        print(f"[1/5] Initialized test database at {db_path}")

        # 1. Test Wallet CRUD
        w1 = TrackedWallet(
            address="WhaleWallet1111111111111111111111111111111",
            label="Top Trader Alpha",
            enabled=True,
            buy_amount_sol=0.05,
            copy_buy_ratio=1.5,
            copy_sells=True,
            max_positions=3,
        )
        w2 = TrackedWallet(
            address="SniperWallet222222222222222222222222222222",
            label="Fast Sniper",
            enabled=True,
            buy_amount_sol=0.02,
        )

        db.add_wallet(w1)
        db.add_wallet(w2)

        wallets = db.get_all_wallets()
        assert len(wallets) == 2, f"Expected 2 wallets, got {len(wallets)}"
        fetched_w1 = db.get_wallet(w1.address)
        assert fetched_w1 is not None and fetched_w1.label == "Top Trader Alpha"
        print(" [PASS] Wallet CRUD operations verified.")

        # 2. Record Trade Activities for Wallet 1 (Profitable scenario)
        # Token A: Buy for 1.0 SOL, Sell for 2.0 SOL (Win: +1.0 SOL PnL, +100% ROI)
        act1 = WalletActivity(
            wallet_address=w1.address,
            signature="sig_buy_token_a",
            platform="pumpfun",
            trade_type="BUY",
            token_mint="MintTokenAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            amount_sol=1.0,
            amount_tokens=1_000_000.0,
            timestamp="2026-08-06T10:00:00+00:00",
        )
        act2 = WalletActivity(
            wallet_address=w1.address,
            signature="sig_sell_token_a",
            platform="pumpfun",
            trade_type="SELL",
            token_mint="MintTokenAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            amount_sol=2.0,
            amount_tokens=1_000_000.0,
            timestamp="2026-08-06T10:05:00+00:00",
        )

        # Token B: Buy for 1.0 SOL, Sell for 0.5 SOL (Loss: -0.5 SOL PnL, -50% ROI)
        act3 = WalletActivity(
            wallet_address=w1.address,
            signature="sig_buy_token_b",
            platform="pumpfun",
            trade_type="BUY",
            token_mint="MintTokenBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
            amount_sol=1.0,
            amount_tokens=500_000.0,
            timestamp="2026-08-06T11:00:00+00:00",
        )
        act4 = WalletActivity(
            wallet_address=w1.address,
            signature="sig_sell_token_b",
            platform="pumpfun",
            trade_type="SELL",
            token_mint="MintTokenBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
            amount_sol=0.5,
            amount_tokens=500_000.0,
            timestamp="2026-08-06T11:02:00+00:00",
        )

        for a in [act1, act2, act3, act4]:
            res = db.record_activity(a)
            assert res is not None, f"Failed to record activity {a.signature}"

        # 3. Duplicate signature protection test
        dup_res = db.record_activity(act1)
        assert dup_res is None, "Duplicate signature was not rejected!"
        print(" [PASS] Activity recording & duplicate prevention verified.")

        # 4. Verify Wallet Analytics Computations for Wallet 1
        stats1 = db.compute_wallet_stats(w1.address)
        assert stats1.total_trades == 4
        assert stats1.buy_count == 2
        assert stats1.sell_count == 2
        assert stats1.total_sol_spent == 2.0
        assert stats1.total_sol_received == 2.5
        assert abs(stats1.net_realized_pnl_sol - 0.5) < 1e-5, (
            f"PnL error: {stats1.net_realized_pnl_sol}"
        )
        assert stats1.completed_positions == 2
        assert stats1.win_count == 1
        assert stats1.loss_count == 1
        assert stats1.win_rate_pct == 50.0
        assert abs(stats1.avg_roi_pct - 25.0) < 1e-5, (
            f"Avg ROI error: {stats1.avg_roi_pct}"
        )
        assert abs(stats1.profit_factor - 2.0) < 1e-5, (
            f"Profit Factor error: {stats1.profit_factor}"
        )
        assert stats1.avg_holding_time_sec == 210.0  # (300s + 120s) / 2
        print(" [PASS] Wallet performance stats calculations verified.")

        # 5. Verify Leaderboard Generation
        leaderboard = db.get_leaderboard(min_trades=1, sort_by="score")
        assert len(leaderboard) == 1, (
            f"Expected 1 wallet in leaderboard, got {len(leaderboard)}"
        )
        top = leaderboard[0]
        assert top.wallet_address == w1.address
        assert top.rank == 1
        assert top.net_pnl_sol == 0.5
        print(" [PASS] Leaderboard generation and ranking verified.")

    print("--- All TrackerDB Verification Checks Passed Successfully! ---")


if __name__ == "__main__":
    verify_tracker_db()
