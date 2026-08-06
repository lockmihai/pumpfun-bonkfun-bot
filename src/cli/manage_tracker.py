"""Command-line utility for target wallet tracking database management and copy-trading analytics."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from analytics.wallet_crawler import CrawlerCriteria, WalletCrawler
from db.tracker_db import TrackedWallet, TrackerDB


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


def main() -> None:  # noqa: C901, PLR0912, PLR0915
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Target Wallet Tracker & Copy-Trading Analytics Manager"
    )
    parser.add_argument(
        "--db-path",
        default="data/wallet_tracker.db",
        help="Path to SQLite database file (default: data/wallet_tracker.db)",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # Add wallet
    add_parser = subparsers.add_parser("add", help="Add or update a target wallet")
    add_parser.add_argument("address", help="Target wallet public key address")
    add_parser.add_argument("--label", default="", help="Label / alias for wallet")
    add_parser.add_argument(
        "--sol", type=float, default=0.01, help="Default buy SOL amount"
    )
    add_parser.add_argument(
        "--ratio", type=float, default=None, help="Copy buy ratio multiplier"
    )
    add_parser.add_argument(
        "--no-sells", action="store_true", help="Disable copy sells for this wallet"
    )
    add_parser.add_argument(
        "--max-pos", type=int, default=5, help="Max open positions allowed"
    )
    add_parser.add_argument("--notes", default="", help="Optional notes")

    # Remove wallet
    rem_parser = subparsers.add_parser("remove", help="Remove a target wallet")
    rem_parser.add_argument("address", help="Target wallet public key address")

    # List wallets
    subparsers.add_parser("list", help="List all tracked wallets")

    # Stats for single wallet
    stats_parser = subparsers.add_parser(
        "stats", help="Display performance statistics for a wallet"
    )
    stats_parser.add_argument("address", help="Target wallet public key address")

    # Leaderboard
    lb_parser = subparsers.add_parser(
        "leaderboard", help="Display ranked copy-trading leaderboard"
    )
    lb_parser.add_argument(
        "--min-trades",
        type=int,
        default=1,
        help="Minimum required trades to qualify for leaderboard",
    )
    lb_parser.add_argument(
        "--sort",
        choices=["score", "pnl", "win_rate", "roi"],
        default="score",
        help="Metric to sort leaderboard by",
    )

    # Crawl subcommand
    crawl_parser = subparsers.add_parser(
        "crawl", help="Scan candidate wallets and evaluate 24h PnL performance"
    )
    crawl_parser.add_argument(
        "--file", help="File containing candidate wallet addresses (one per line)"
    )
    crawl_parser.add_argument(
        "--address", help="Single or comma-separated candidate wallet address(es)"
    )
    crawl_parser.add_argument(
        "--min-trades",
        type=int,
        default=15,
        help="Min daily trades required (default: 15)",
    )
    crawl_parser.add_argument(
        "--max-trades",
        type=int,
        default=40,
        help="Max daily trades limit (default: 40, excludes sniper bots)",
    )
    crawl_parser.add_argument(
        "--min-winrate",
        type=float,
        default=60.0,
        help="Min win rate %% required (default: 60.0)",
    )
    crawl_parser.add_argument(
        "--min-pnl",
        type=float,
        default=0.05,
        help="Min 24h net PnL SOL required (default: 0.05)",
    )
    crawl_parser.add_argument(
        "--no-auto-add",
        action="store_true",
        help="Do not auto-save qualified wallets to database",
    )

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    db = TrackerDB(args.db_path)

    if args.command == "add":
        wallet = TrackedWallet(
            address=args.address,
            label=args.label,
            enabled=True,
            buy_amount_sol=args.sol,
            copy_buy_ratio=args.ratio,
            copy_sells=not args.no_sells,
            max_positions=args.max_pos,
            notes=args.notes,
        )
        db.add_wallet(wallet)
        print(f"✅ Added target wallet {args.address} ({args.label or 'unlabeled'})")

    elif args.command == "remove":
        success = db.remove_wallet(args.address)
        if success:
            print(f"🗑️ Removed wallet {args.address}")
        else:
            print(f"⚠️ Wallet {args.address} not found in database")

    elif args.command == "list":
        wallets = db.get_all_wallets()
        if not wallets:
            print("No tracked wallets found in database.")
            return

        headers = [
            "Address",
            "Label",
            "Enabled",
            "Buy SOL",
            "Copy Ratio",
            "Copy Sells",
            "Max Pos",
        ]
        rows = [
            [
                w.address[:8] + "..." + w.address[-4:],
                w.label or "-",
                "Yes" if w.enabled else "No",
                f"{w.buy_amount_sol} SOL",
                f"{w.copy_buy_ratio}x" if w.copy_buy_ratio else "Fixed",
                "Yes" if w.copy_sells else "No",
                str(w.max_positions),
            ]
            for w in wallets
        ]
        print(format_table(headers, rows))

    elif args.command == "stats":
        stats = db.compute_wallet_stats(args.address)
        print(
            f"--- Wallet Statistics: {stats.wallet_address} ({stats.label or 'Unlabeled'}) ---"
        )
        print(
            f"Total Trades         : {stats.total_trades} (Buys: {stats.buy_count}, Sells: {stats.sell_count})"
        )
        print(
            f"Completed Positions  : {stats.completed_positions} (Wins: {stats.win_count}, Losses: {stats.loss_count})"
        )
        print(
            f"Total SOL Volume     : Spent {stats.total_sol_spent} SOL | Recv {stats.total_sol_received} SOL"
        )
        print(f"Net Realized PnL     : {stats.net_realized_pnl_sol:+.6f} SOL")
        print(f"Win Rate %           : {stats.win_rate_pct:.2f}%")
        print(f"Average ROI %        : {stats.avg_roi_pct:+.2f}%")
        print(f"Profit Factor        : {stats.profit_factor:.2f}")
        print(f"Avg Holding Time     : {stats.avg_holding_time_sec:.1f} s")
        print(f"Copy Rank Score      : {stats.score:.2f}")

    elif args.command == "leaderboard":
        lb = db.get_leaderboard(min_trades=args.min_trades, sort_by=args.sort)
        if not lb:
            print(
                f"No wallets with at least {args.min_trades} trades found for leaderboard."
            )
            return

        headers = [
            "Rank",
            "Address",
            "Label",
            "Trades",
            "Net PnL (SOL)",
            "Win Rate %",
            "Avg ROI %",
            "Profit Factor",
            "Score",
        ]
        rows = [
            [
                f"#{entry.rank}",
                entry.wallet_address[:8] + "..." + entry.wallet_address[-4:],
                entry.label or "-",
                str(entry.total_trades),
                f"{entry.net_pnl_sol:+.4f}",
                f"{entry.win_rate_pct:.1f}%",
                f"{entry.avg_roi_pct:+.1f}%",
                f"{entry.profit_factor:.2f}",
                f"{entry.score:.1f}",
            ]
            for entry in lb
        ]
        print(f"=== Copy-Trading Wallet Leaderboard (Sorted by: {args.sort}) ===")
        print(format_table(headers, rows))

    elif args.command == "crawl":
        candidates: list[str] = []
        if args.file:
            path = Path(args.file)
            if path.exists():
                with path.open() as f:
                    candidates.extend([line.strip() for line in f if line.strip()])
            else:
                print(f"⚠️ Candidate file not found: {args.file}")
                return
        if args.address:
            candidates.extend([a.strip() for a in args.address.split(",") if a.strip()])

        if not candidates:
            print("⚠️ No candidate addresses provided. Use --file or --address.")
            return

        criteria = CrawlerCriteria(
            min_daily_trades=args.min_trades,
            max_daily_trades=args.max_trades,
            min_win_rate_pct=args.min_winrate,
            min_net_pnl_sol=args.min_pnl,
        )
        crawler = WalletCrawler(db=db, criteria=criteria)
        print(
            f"🔍 Scanning {len(candidates)} candidate wallets with criteria:"
            f" {criteria.min_daily_trades}-{criteria.max_daily_trades} trades/day,"
            f" >{criteria.min_win_rate_pct}% win rate, >{criteria.min_net_pnl_sol} SOL PnL..."
        )

        qualified_count = 0
        for addr in candidates:
            # Query existing activities recorded for this address in DB or analyze
            activities = db.get_activities(wallet_address=addr, limit=500)
            res = crawler.crawl_and_evaluate_wallet(
                addr, activities, auto_add_to_db=not args.no_auto_add
            )

            status_str = "✅ QUALIFIED" if res.is_qualified else "❌ REJECTED"
            print(
                f"[{status_str}] {addr[:8]}... | Trades: {res.total_trades} | PnL:"
                f" {res.net_pnl_sol:+.4f} SOL | Win Rate: {res.win_rate_pct:.1f}%"
            )
            if not res.is_qualified:
                for reason in res.rejection_reasons:
                    print(f"   └─ {reason}")
            else:
                qualified_count += 1

        print(
            f"\nFinished crawling. {qualified_count}/{len(candidates)} wallets qualified"
            f" {'and saved to DB' if not args.no_auto_add else ''}."
        )


if __name__ == "__main__":
    main()
