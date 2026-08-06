"""Simulation script for daily wallet crawler and 24h PnL scanner.

Simulates crawling a candidate list of Solana wallets, evaluating their past 24-hour trading performance,
filtering for daily manual traders (20-30 trades/day with positive PnL and >60% win rate while excluding sniper bots),
and auto-ingesting qualified candidates directly into the bot's target database for daily copy-trading.

No funds are moved and no RPC calls are made.
"""

# ruff: noqa: S311, E402

from __future__ import annotations

import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Ensure src/ is on sys.path
sys_path_src = str(Path(__file__).resolve().parents[2] / "src")
if sys_path_src not in sys.path:
    sys.path.insert(0, sys_path_src)

from analytics.wallet_crawler import CrawlerCriteria, WalletCrawler
from db.tracker_db import TrackerDB, WalletActivity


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


def run_daily_crawler_simulation() -> None:
    """Run daily wallet crawler simulation."""
    sim_db_path = Path("data/wallet_tracker_crawler_sim.db")
    if sim_db_path.exists():
        sim_db_path.unlink()

    db = TrackerDB(sim_db_path)
    crawler = WalletCrawler(db=db, criteria=CrawlerCriteria())

    print("=== Solana Daily Target Wallet Crawler & Scanner Simulator ===")
    print(f"Initialized crawler database at {sim_db_path}\n")

    # Define candidate wallets to scan
    candidate_profiles = [
        {
            "address": "SmartManualTrader111111111111111111111",
            "name": "Smart Manual Day Trader #1",
            "positions": 12,  # 24 total trades (in 20-30 target range)
            "win_prob": 0.80,
            "mult_range": (1.3, 3.0),
            "hold_minutes_range": (5, 30),
        },
        {
            "address": "ConsistentScalper222222222222222222222",
            "name": "Consistent Scalper #2",
            "positions": 14,  # 28 total trades (in 20-30 target range)
            "win_prob": 0.75,
            "mult_range": (1.2, 2.5),
            "hold_minutes_range": (8, 45),
        },
        {
            "address": "HFT_SniperBot33333333333333333333333333",
            "name": "Ultra-Fast HFT Bot (Sniper)",
            "positions": 60,  # 120 total trades (exceeds max limit -> sniper bot)
            "win_prob": 0.90,
            "mult_range": (1.05, 1.15),
            "hold_minutes_range": (0.01, 0.05),
        },
        {
            "address": "UnprofitableDegen44444444444444444444",
            "name": "Unprofitable Degen",
            "positions": 13,  # 26 total trades, low win rate (20%)
            "win_prob": 0.20,
            "mult_range": (0.1, 0.5),
            "hold_minutes_range": (2, 20),
        },
        {
            "address": "InactiveHolder55555555555555555555555",
            "name": "Inactive Trader",
            "positions": 2,  # 4 total trades (below min limit)
            "win_prob": 0.50,
            "mult_range": (0.8, 1.5),
            "hold_minutes_range": (10, 60),
        },
    ]

    now = datetime.now(UTC)
    random.seed(123)

    summary_rows: list[list[str]] = []
    qualified_count = 0

    print("🔍 Scanning candidate wallets for past 24-hour trading performance...\n")

    for profile in candidate_profiles:
        address = profile["address"]
        num_pos = profile["positions"]
        win_prob = profile["win_prob"]
        mult_range = profile["mult_range"]
        hold_range = profile["hold_minutes_range"]

        activities: list[WalletActivity] = []
        for i in range(num_pos):
            t_buy = now - timedelta(minutes=random.randint(30, 1380))
            hold_sec = random.uniform(hold_range[0] * 60, hold_range[1] * 60)
            t_sell = t_buy + timedelta(seconds=hold_sec)
            mint = f"Mint{i:02d}{address[:10]}1111111111111111"

            sol_spent = round(random.uniform(0.1, 0.5), 3)
            tokens = sol_spent * 1_000_000

            is_win = random.random() < win_prob
            if is_win:
                mult = random.uniform(mult_range[0], mult_range[1])
            else:
                mult = random.uniform(0.1, 0.8)
            sol_recv = round(sol_spent * mult, 3)

            activities.append(
                WalletActivity(
                    wallet_address=address,
                    signature=f"sig_buy_{address[:4]}_{i}",
                    platform="pumpfun",
                    trade_type="BUY",
                    token_mint=mint,
                    amount_sol=sol_spent,
                    amount_tokens=tokens,
                    timestamp=t_buy.isoformat(),
                )
            )
            activities.append(
                WalletActivity(
                    wallet_address=address,
                    signature=f"sig_sell_{address[:4]}_{i}",
                    platform="pumpfun",
                    trade_type="SELL",
                    token_mint=mint,
                    amount_sol=sol_recv,
                    amount_tokens=tokens,
                    timestamp=t_sell.isoformat(),
                )
            )

        # Run crawler evaluation and auto-save
        eval_res = crawler.crawl_and_evaluate_wallet(
            address, activities, auto_add_to_db=True
        )

        status_str = "✅ QUALIFIED" if eval_res.is_qualified else "❌ REJECTED"
        if eval_res.is_qualified:
            qualified_count += 1

        reason = (
            "Qualified for Copy Trading"
            if eval_res.is_qualified
            else "; ".join(eval_res.rejection_reasons)
        )
        summary_rows.append(
            [
                status_str,
                profile["name"],
                f"{eval_res.total_trades} trades",
                f"{eval_res.net_pnl_sol:+.3f} SOL",
                f"{eval_res.win_rate_pct:.1f}%",
                reason,
            ]
        )

    headers = [
        "Status",
        "Candidate Profile",
        "24h Trades",
        "24h PnL",
        "Win Rate %",
        "Evaluation & Filter Result",
    ]
    print(format_table(headers, summary_rows))

    print(
        f"\n🎯 Daily Crawler Summary: Found {qualified_count} qualified trader(s) out of"
        f" {len(candidate_profiles)} scanned candidates."
    )

    # Verify saved target wallets in database
    saved_wallets = db.get_all_wallets()
    print(
        f"💾 Currently active target wallets saved in bot database ({len(saved_wallets)} total):"
    )
    for w in saved_wallets:
        status_label = "Enabled" if w.enabled else "Disabled (Pending Manual Review)"
        print(f"  • {w.address} | Status: {status_label} | Label: {w.label}")


if __name__ == "__main__":
    run_daily_crawler_simulation()
