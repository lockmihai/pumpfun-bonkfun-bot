"""
Runs the Solana Copy-Trading Web Dashboard and Simulator.

Launches the multi-wallet copy trading simulator and hosts the web UI at http://localhost:8080
for monitoring real-time activity and dynamically adding/pausing/resuming/removing watched wallets.
"""

import asyncio
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import websockets
from dotenv import load_dotenv

# Ensure learning-examples/copy-trading/ directory is on sys.path for sibling imports
sys.path.insert(0, str(Path(__file__).parent))

# pyrefly: ignore [missing-import]
from simulate_copy_trading import (
    RECONNECT_DELAY,
    WEBSOCKET_MAX_MESSAGE_BYTES,
    SimulatedCopyTradingManager,
    TargetWalletConfig,
)

from dashboard.server import DashboardServer
from db.tracker_db import TrackerDB, WalletActivity

load_dotenv()

WSS_ENDPOINT = os.environ.get("SOLANA_NODE_WSS_ENDPOINT")


class WebSimulatedCopyTradingManager(SimulatedCopyTradingManager):
    """Subclass of SimulatedCopyTradingManager that broadcasts trade events to Web Dashboard."""

    def __init__(self, wss_endpoint: str, db: TrackerDB | None = None) -> None:
        super().__init__(wss_endpoint)
        self.db = db
        self.dashboard_server: DashboardServer | None = None

    async def handle_simulated_trade(
        self,
        target_address: str,
        wallet_cfg: TargetWalletConfig,
        signature: str,
        event: dict[str, Any],
    ) -> None:
        """Process simulated trade and broadcast to Dashboard WebSocket."""
        await super().handle_simulated_trade(
            target_address, wallet_cfg, signature, event
        )

        if self.db:
            sol_amt = event["sol_amount"] / 1_000_000_000
            tok_amt = event["token_amount"] / 1_000_000
            self.db.record_activity(
                WalletActivity(
                    wallet_address=target_address,
                    signature=signature,
                    platform="pumpfun",
                    trade_type="BUY" if event["is_buy"] else "SELL",
                    token_mint=event["mint"],
                    amount_sol=sol_amt,
                    amount_tokens=tok_amt,
                )
            )

        if self.dashboard_server:
            await self.dashboard_server.broadcast(
                {
                    "type": "trade_event",
                    "target_address": target_address,
                    "mint": event["mint"],
                    "is_buy": event["is_buy"],
                    "sol_amount": event["sol_amount"] / 1_000_000_000,
                    "signature": signature,
                }
            )


async def main() -> None:
    if not WSS_ENDPOINT:
        print("Error: SOLANA_NODE_WSS_ENDPOINT environment variable not set")
        sys.exit(1)

    print("=" * 70)
    print("🚀 Starting Solana Copy-Trading Bot & Web Dashboard")
    print(f"   WSS Host: {urlsplit(WSS_ENDPOINT).hostname or '<unset>'}")
    print("   Web Dashboard: http://localhost:8080")
    print("=" * 70)

    db = TrackerDB("data/dashboard_demo_tracker.db")
    manager = WebSimulatedCopyTradingManager(WSS_ENDPOINT, db=db)

    # Add initial demo target wallet
    manager.add_wallet(
        TargetWalletConfig(
            address="5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
            label="DEX",
            buy_amount_sol=0.002,
            max_positions=20
        )
    )

    server = DashboardServer(
        manager=manager,
        host="0.0.0.0",  # noqa: S104
        port=8080,
    )
    manager.dashboard_server = server

    await server.start()

    try:
        while True:
            try:
                async with websockets.connect(
                    WSS_ENDPOINT, max_size=WEBSOCKET_MAX_MESSAGE_BYTES
                ) as websocket:
                    manager.websocket = websocket
                    print(
                        "\n[WSS] Connected to Solana node. Monitoring target wallets..."
                    )

                    for addr in list(manager.target_wallets.keys()):
                        await manager.subscribe_wallet_wss(addr)

                    while True:
                        msg = await asyncio.wait_for(websocket.recv(), timeout=30)
                        await manager.process_incoming_message(msg)

            except TimeoutError:
                pass
            except websockets.exceptions.ConnectionClosed:
                print("[WSS] Connection closed. Reconnecting...")
                await asyncio.sleep(RECONNECT_DELAY)
            except Exception as e:  # noqa: BLE001
                print(f"[WSS] Connection error: {e}")
                await asyncio.sleep(RECONNECT_DELAY)
    finally:
        await manager.close_all_positions_and_cleanup()
        await server.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopping Copy Trading Dashboard & Bot...")
