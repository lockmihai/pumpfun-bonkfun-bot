"""SQLite database manager for target wallet tracking and copy-trading analytics."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from utils.logger import get_logger

logger = get_logger(__name__)


@dataclass
class TrackedWallet:
    """Configuration and metadata for a tracked target wallet."""

    address: str
    label: str = ""
    enabled: bool = True
    buy_amount_sol: float = 0.01
    copy_buy_ratio: float | None = None
    copy_sells: bool = True
    max_positions: int = 5
    added_at: str = ""
    notes: str = ""


@dataclass
class WalletActivity:
    """Record of an on-chain activity / trade by a target wallet."""

    wallet_address: str
    signature: str
    platform: str
    trade_type: str
    token_mint: str
    amount_sol: float
    amount_tokens: float
    price_sol: float = 0.0
    id: int | None = None
    timestamp: str = ""
    is_copy_executed: bool = False
    raw_logs: str | None = None


@dataclass
class WalletStats:
    """Summary performance metrics for a target wallet."""

    wallet_address: str
    label: str
    total_trades: int
    buy_count: int
    sell_count: int
    total_sol_spent: float
    total_sol_received: float
    net_realized_pnl_sol: float
    completed_positions: int
    win_count: int
    loss_count: int
    win_rate_pct: float
    avg_roi_pct: float
    profit_factor: float
    avg_holding_time_sec: float
    score: float


@dataclass
class LeaderboardEntry:
    """Ranked leaderboard entry for wallet evaluation."""

    rank: int
    wallet_address: str
    label: str
    total_trades: int
    net_pnl_sol: float
    win_rate_pct: float
    avg_roi_pct: float
    profit_factor: float
    score: float


class TrackerDB:
    """SQLite storage and analytics engine for target wallet tracking."""

    def __init__(self, db_path: str | Path = "data/wallet_tracker.db") -> None:
        """Initialize TrackerDB instance and ensure tables exist.

        Args:
            db_path: File path to SQLite database file.
        """
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        """Create a new database connection with WAL mode enabled."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        """Create necessary tables and indexes if they do not exist."""
        with self._get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tracked_wallets (
                    address TEXT PRIMARY KEY,
                    label TEXT DEFAULT '',
                    enabled INTEGER DEFAULT 1,
                    buy_amount_sol REAL DEFAULT 0.01,
                    copy_buy_ratio REAL NULL,
                    copy_sells INTEGER DEFAULT 1,
                    max_positions INTEGER DEFAULT 5,
                    added_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    notes TEXT DEFAULT ''
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS wallet_activities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wallet_address TEXT NOT NULL,
                    signature TEXT UNIQUE,
                    timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
                    platform TEXT NOT NULL,
                    trade_type TEXT NOT NULL,
                    token_mint TEXT NOT NULL,
                    amount_sol REAL NOT NULL,
                    amount_tokens REAL NOT NULL,
                    price_sol REAL NOT NULL,
                    is_copy_executed INTEGER DEFAULT 0,
                    raw_logs TEXT NULL,
                    FOREIGN KEY (wallet_address) REFERENCES tracked_wallets (address) ON DELETE CASCADE
                )
            """)

            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_activities_wallet ON"
                " wallet_activities(wallet_address)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_activities_mint ON"
                " wallet_activities(token_mint)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_activities_timestamp ON"
                " wallet_activities(timestamp)"
            )
            conn.commit()
            logger.info(f"Initialized WalletTracker database at {self.db_path}")

    def add_wallet(self, wallet: TrackedWallet) -> bool:
        """Add or update a target wallet in the database.

        Args:
            wallet: TrackedWallet instance

        Returns:
            True if operation succeeded
        """
        now_str = datetime.now(UTC).isoformat()
        added_at = wallet.added_at or now_str
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO tracked_wallets (
                    address, label, enabled, buy_amount_sol, copy_buy_ratio,
                    copy_sells, max_positions, added_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(address) DO UPDATE SET
                    label=excluded.label,
                    enabled=excluded.enabled,
                    buy_amount_sol=excluded.buy_amount_sol,
                    copy_buy_ratio=excluded.copy_buy_ratio,
                    copy_sells=excluded.copy_sells,
                    max_positions=excluded.max_positions,
                    notes=excluded.notes
                """,
                (
                    wallet.address,
                    wallet.label,
                    1 if wallet.enabled else 0,
                    wallet.buy_amount_sol,
                    wallet.copy_buy_ratio,
                    1 if wallet.copy_sells else 0,
                    wallet.max_positions,
                    added_at,
                    wallet.notes,
                ),
            )
            conn.commit()
            logger.info(f"Saved tracked wallet {wallet.address} ({wallet.label}) to DB")
            return True

    def remove_wallet(self, address: str) -> bool:
        """Remove a target wallet and its activities from the database.

        Args:
            address: Target wallet public key string

        Returns:
            True if wallet was removed
        """
        with self._get_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM tracked_wallets WHERE address = ?", (address,)
            )
            conn.commit()
            removed = cursor.rowcount > 0
            if removed:
                logger.info(f"Removed tracked wallet {address} from DB")
            return removed

    def update_wallet_status(
        self,
        address: str,
        enabled: bool,  # noqa: FBT001
    ) -> bool:
        """Enable or disable tracking for a specific wallet address."""
        with self._get_connection() as conn:
            cursor = conn.execute(
                "UPDATE tracked_wallets SET enabled = ? WHERE address = ?",
                (1 if enabled else 0, address),
            )
            conn.commit()
            return cursor.rowcount > 0

    def get_wallet(self, address: str) -> TrackedWallet | None:
        """Fetch details for a specific tracked wallet address."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM tracked_wallets WHERE address = ?", (address,)
            ).fetchone()
            if not row:
                return None
            return TrackedWallet(
                address=row["address"],
                label=row["label"],
                enabled=bool(row["enabled"]),
                buy_amount_sol=row["buy_amount_sol"],
                copy_buy_ratio=row["copy_buy_ratio"],
                copy_sells=bool(row["copy_sells"]),
                max_positions=row["max_positions"],
                added_at=row["added_at"],
                notes=row["notes"],
            )

    def get_all_wallets(
        self,
        enabled_only: bool = False,  # noqa: FBT001, FBT002
    ) -> list[TrackedWallet]:
        """Fetch all tracked wallets from the database."""
        with self._get_connection() as conn:
            query = "SELECT * FROM tracked_wallets"
            if enabled_only:
                query += " WHERE enabled = 1"
            query += " ORDER BY added_at DESC"
            rows = conn.execute(query).fetchall()
            return [
                TrackedWallet(
                    address=r["address"],
                    label=r["label"],
                    enabled=bool(r["enabled"]),
                    buy_amount_sol=r["buy_amount_sol"],
                    copy_buy_ratio=r["copy_buy_ratio"],
                    copy_sells=bool(r["copy_sells"]),
                    max_positions=r["max_positions"],
                    added_at=r["added_at"],
                    notes=r["notes"],
                )
                for r in rows
            ]

    def record_activity(self, activity: WalletActivity) -> int | None:
        """Log a target wallet trade activity into the database.

        Args:
            activity: WalletActivity instance to insert

        Returns:
            Inserted row ID or None if signature already exists
        """
        now_str = datetime.now(UTC).isoformat()
        ts = activity.timestamp or now_str
        price = activity.price_sol
        if price == 0.0 and activity.amount_tokens > 0:
            price = activity.amount_sol / activity.amount_tokens

        with self._get_connection() as conn:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO wallet_activities (
                        wallet_address, signature, timestamp, platform,
                        trade_type, token_mint, amount_sol, amount_tokens,
                        price_sol, is_copy_executed, raw_logs
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        activity.wallet_address,
                        activity.signature,
                        ts,
                        activity.platform,
                        activity.trade_type.upper(),
                        activity.token_mint,
                        activity.amount_sol,
                        activity.amount_tokens,
                        price,
                        1 if activity.is_copy_executed else 0,
                        activity.raw_logs,
                    ),
                )
                conn.commit()
                logger.debug(
                    f"Recorded {activity.trade_type} activity for {activity.wallet_address}"
                    f" ({activity.signature[:8]}...)"
                )
            except sqlite3.IntegrityError:
                logger.debug(
                    f"Activity signature {activity.signature} already recorded"
                )
                return None
            else:
                return cursor.lastrowid

    def get_activities(
        self,
        wallet_address: str | None = None,
        token_mint: str | None = None,
        limit: int = 100,
    ) -> list[WalletActivity]:
        """Query recorded activities with optional filtering."""
        with self._get_connection() as conn:
            conditions = []
            params: list[Any] = []
            if wallet_address:
                conditions.append("wallet_address = ?")
                params.append(wallet_address)
            if token_mint:
                conditions.append("token_mint = ?")
                params.append(token_mint)

            query = "SELECT * FROM wallet_activities"
            if conditions:
                query += " WHERE " + " AND ".join(conditions)
            query += " ORDER BY id DESC LIMIT ?"
            params.append(limit)

            rows = conn.execute(query, params).fetchall()
            return [
                WalletActivity(
                    id=r["id"],
                    wallet_address=r["wallet_address"],
                    signature=r["signature"],
                    timestamp=r["timestamp"],
                    platform=r["platform"],
                    trade_type=r["trade_type"],
                    token_mint=r["token_mint"],
                    amount_sol=r["amount_sol"],
                    amount_tokens=r["amount_tokens"],
                    price_sol=r["price_sol"],
                    is_copy_executed=bool(r["is_copy_executed"]),
                    raw_logs=r["raw_logs"],
                )
                for r in rows
            ]

    def compute_wallet_stats(  # noqa: C901, PLR0915
        self, wallet_address: str
    ) -> WalletStats:
        """Calculate performance statistics and metrics for a wallet address."""
        wallet = self.get_wallet(wallet_address)
        label = wallet.label if wallet else ""

        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM wallet_activities
                WHERE wallet_address = ?
                ORDER BY timestamp ASC, id ASC
                """,
                (wallet_address,),
            ).fetchall()

        if not rows:
            return WalletStats(
                wallet_address=wallet_address,
                label=label,
                total_trades=0,
                buy_count=0,
                sell_count=0,
                total_sol_spent=0.0,
                total_sol_received=0.0,
                net_realized_pnl_sol=0.0,
                completed_positions=0,
                win_count=0,
                loss_count=0,
                win_rate_pct=0.0,
                avg_roi_pct=0.0,
                profit_factor=0.0,
                avg_holding_time_sec=0.0,
                score=0.0,
            )

        buy_count = 0
        sell_count = 0
        total_spent = 0.0
        total_received = 0.0

        # Group by token mint to compute position PnL & holding times
        positions_by_mint: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            trade_type = r["trade_type"].upper()
            amt_sol = r["amount_sol"]
            amt_tokens = r["amount_tokens"]

            if trade_type == "BUY":
                buy_count += 1
                total_spent += amt_sol
            elif trade_type == "SELL":
                sell_count += 1
                total_received += amt_sol

            mint = r["token_mint"]
            if mint not in positions_by_mint:
                positions_by_mint[mint] = []
            positions_by_mint[mint].append(
                {
                    "type": trade_type,
                    "sol": amt_sol,
                    "tokens": amt_tokens,
                    "time": r["timestamp"],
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

                # Estimate holding time from first buy to last sell
                try:
                    t_start = datetime.fromisoformat(buys[0]["time"])
                    t_end = datetime.fromisoformat(sells[-1]["time"])
                    sec = (t_end - t_start).total_seconds()
                    if sec >= 0:
                        holding_times.append(sec)
                except (ValueError, TypeError):
                    pass

        net_pnl = total_received - total_spent
        win_rate = (
            (win_count / completed_positions * 100.0)
            if completed_positions > 0
            else 0.0
        )
        avg_roi = (sum(roi_list) / len(roi_list)) if roi_list else 0.0
        profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else gross_profit
        avg_hold = (sum(holding_times) / len(holding_times)) if holding_times else 0.0

        # Score formula: combines PnL, Win Rate, ROI %, and trade frequency
        score = (
            (net_pnl * 50.0)
            + (win_rate * 0.3)
            + (avg_roi * 0.2)
            + (completed_positions * 1.5)
        )

        return WalletStats(
            wallet_address=wallet_address,
            label=label,
            total_trades=len(rows),
            buy_count=buy_count,
            sell_count=sell_count,
            total_sol_spent=round(total_spent, 6),
            total_sol_received=round(total_received, 6),
            net_realized_pnl_sol=round(net_pnl, 6),
            completed_positions=completed_positions,
            win_count=win_count,
            loss_count=loss_count,
            win_rate_pct=round(win_rate, 2),
            avg_roi_pct=round(avg_roi, 2),
            profit_factor=round(profit_factor, 2),
            avg_holding_time_sec=round(avg_hold, 1),
            score=round(score, 2),
        )

    def get_leaderboard(
        self, min_trades: int = 1, sort_by: str = "score", limit: int = 50
    ) -> list[LeaderboardEntry]:
        """Generate ranked list of top target wallets by performance analytics.

        Args:
            min_trades: Minimum required trades to be ranked
            sort_by: Metric to sort by ('score', 'pnl', 'win_rate', 'roi')
            limit: Maximum entries to return

        Returns:
            List of LeaderboardEntry items sorted and ranked
        """
        wallets = self.get_all_wallets()
        stats_list: list[WalletStats] = []
        for w in wallets:
            stats = self.compute_wallet_stats(w.address)
            if stats.total_trades >= min_trades:
                stats_list.append(stats)

        if sort_by == "pnl":
            stats_list.sort(key=lambda s: s.net_realized_pnl_sol, reverse=True)
        elif sort_by == "win_rate":
            stats_list.sort(key=lambda s: s.win_rate_pct, reverse=True)
        elif sort_by == "roi":
            stats_list.sort(key=lambda s: s.avg_roi_pct, reverse=True)
        else:
            stats_list.sort(key=lambda s: s.score, reverse=True)

        leaderboard: list[LeaderboardEntry] = []
        for rank, s in enumerate(stats_list[:limit], start=1):
            leaderboard.append(
                LeaderboardEntry(
                    rank=rank,
                    wallet_address=s.wallet_address,
                    label=s.label,
                    total_trades=s.total_trades,
                    net_pnl_sol=s.net_realized_pnl_sol,
                    win_rate_pct=s.win_rate_pct,
                    avg_roi_pct=s.avg_roi_pct,
                    profit_factor=s.profit_factor,
                    score=s.score,
                )
            )
        return leaderboard
