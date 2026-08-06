"""Simulation script for target wallet activity tracking, database persistence, and copy-trading analytics.

Simulates multiple target wallets with varying trading strategies (high win-rate scalpers,
whales, loss-heavy degens), logs their trades into a local SQLite tracker database, computes
performance metrics (PnL, ROI %, Win Rate %, Profit Factor, holding time), and displays a ranked
leaderboard to find the best target wallets to copy-trade.

No funds are moved and no RPC calls are made.
"""

# ruff: noqa: S311, PLR0915, E402

from __future__ import annotations

import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Ensure src/ is on sys.path
sys_path_src = str(Path(__file__).resolve().parents[2] / "src")
if sys_path_src not in sys.path:
    sys.path.insert(0, sys_path_src)

from db.tracker_db import TrackedWallet, TrackerDB, WalletActivity


def format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Format headers and rows into an aligned ASCII table string."""
    col_widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if idx < len(col_widths):
                col_widths[idx] = max(col_widths[idx], len(str(cell)))

    header_str = " | ".join(h.ljust(col_widths[i]) for i, h in enumerate(headers))
    separator = "-+-".join("-" * w for w in col_widths)

    row_strs = [
        " | ".join(str(cell).ljust(col_widths[i]) for i, cell in enumerate(row))
        for row in rows
    ]

    return "\n".join([header_str, separator, *row_strs])


def run_tracker_simulation() -> None:
    """Run wallet tracker simulation and print performance leaderboard."""
    sim_db_path = Path("data/wallet_tracker_sim.db")
    if sim_db_path.exists():
        sim_db_path.unlink()

    db = TrackerDB(sim_db_path)
    print("=== Solana Target Wallet Tracker & Analytics Simulator ===")
    print(f"Initialized simulation database at {sim_db_path}\n")

    # Define 4 simulated target wallets with different profiles
    target_wallets = [
        TrackedWallet(
            address="AlphaWhale11111111111111111111111111111111",
            label="Smart Alpha Whale",
            enabled=True,
            buy_amount_sol=0.1,
            copy_buy_ratio=1.5,
        ),
        TrackedWallet(
            address="ScalperSniper22222222222222222222222222222",
            label="Micro Scalper",
            enabled=True,
            buy_amount_sol=0.02,
        ),
        TrackedWallet(
            address="LuckyDegen3333333333333333333333333333333",
            label="High-Risk Degen",
            enabled=True,
            buy_amount_sol=0.05,
        ),
        TrackedWallet(
            address="PaperHand44444444444444444444444444444444",
            label="Paper Hands",
            enabled=True,
            buy_amount_sol=0.01,
        ),
    ]

    for tw in target_wallets:
        db.add_wallet(tw)

    # Generate simulated trade histories over the past 24 hours
    now = datetime.now(UTC)
    random.seed(42)  # Deterministic seed for reproducible simulation results

    token_mints = [
        f"SimMint{i:02d}TokenPubkey1111111111111111111111" for i in range(1, 15)
    ]

    trade_count = 0
    # Simulate trades for each wallet
    for tw in target_wallets:
        num_positions = random.randint(4, 8)
        selected_mints = random.sample(token_mints, num_positions)

        for mint in selected_mints:
            # Random entry time in past 24 hours
            entry_offset = random.randint(60, 1400)  # minutes ago
            t_buy = now - timedelta(minutes=entry_offset)

            # Buy amount SOL
            if tw.label == "Smart Alpha Whale":
                sol_spent = round(random.uniform(0.5, 2.0), 3)
                win_prob = 0.85
                mult_range = (1.5, 4.0)
            elif tw.label == "Micro Scalper":
                sol_spent = round(random.uniform(0.05, 0.2), 3)
                win_prob = 0.70
                mult_range = (1.15, 1.40)
            elif tw.label == "High-Risk Degen":
                sol_spent = round(random.uniform(0.2, 1.0), 3)
                win_prob = 0.40
                mult_range = (0.2, 5.0)
            else:
                sol_spent = round(random.uniform(0.01, 0.05), 3)
                win_prob = 0.25
                mult_range = (0.3, 0.9)

            tokens_bought = sol_spent * 1_000_000

            # Record BUY activity
            sig_buy = f"sig_buy_{tw.address[:5]}_{trade_count}"
            db.record_activity(
                WalletActivity(
                    wallet_address=tw.address,
                    signature=sig_buy,
                    platform="pumpfun",
                    trade_type="BUY",
                    token_mint=mint,
                    amount_sol=sol_spent,
                    amount_tokens=tokens_bought,
                    price_sol=sol_spent / tokens_bought,
                    timestamp=t_buy.isoformat(),
                )
            )
            trade_count += 1

            # Simulate SELL after holding time
            hold_minutes = random.randint(2, 45)
            t_sell = t_buy + timedelta(minutes=hold_minutes)

            is_win = random.random() < win_prob
            if is_win:
                multiplier = random.uniform(mult_range[0], mult_range[1])
            else:
                multiplier = random.uniform(0.1, 0.8)

            sol_received = round(sol_spent * multiplier, 3)
            sig_sell = f"sig_sell_{tw.address[:5]}_{trade_count}"

            db.record_activity(
                WalletActivity(
                    wallet_address=tw.address,
                    signature=sig_sell,
                    platform="pumpfun",
                    trade_type="SELL",
                    token_mint=mint,
                    amount_sol=sol_received,
                    amount_tokens=tokens_bought,
                    price_sol=sol_received / tokens_bought,
                    timestamp=t_sell.isoformat(),
                )
            )
            trade_count += 1

    print(
        f"Recorded {trade_count} simulated trade activities across 4 target wallets.\n"
    )

    # Display Leaderboard
    leaderboard = db.get_leaderboard(min_trades=1, sort_by="score")
    headers = [
        "Rank",
        "Label / Address",
        "Trades",
        "Spent SOL",
        "Recv SOL",
        "Net PnL (SOL)",
        "Win Rate %",
        "Avg ROI %",
        "Profit Factor",
        "Score",
    ]

    rows = []
    for entry in leaderboard:
        stats = db.compute_wallet_stats(entry.wallet_address)
        rows.append(
            [
                f"#{entry.rank}",
                f"{entry.label} ({entry.wallet_address[:6]}...)",
                str(entry.total_trades),
                f"{stats.total_sol_spent:.3f}",
                f"{stats.total_sol_received:.3f}",
                f"{entry.net_pnl_sol:+.3f}",
                f"{entry.win_rate_pct:.1f}%",
                f"{entry.avg_roi_pct:+.1f}%",
                f"{entry.profit_factor:.2f}",
                f"{entry.score:.1f}",
            ]
        )

    print("🏆 === COPY-TRADING TARGET WALLET LEADERBOARD ===")
    print(format_table(headers, rows))
    print(
        "\n💡 Recommendation: Wallet '#1' ("
        f"{leaderboard[0].label}) shows the strongest overall score with "
        f"{leaderboard[0].net_pnl_sol:+.3f} SOL net PnL and {leaderboard[0].win_rate_pct:.1f}% win rate."
    )


if __name__ == "__main__":
    run_tracker_simulation()
