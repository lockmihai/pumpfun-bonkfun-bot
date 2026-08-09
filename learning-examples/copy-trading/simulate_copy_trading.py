"""
Simulates a multi-wallet copy-trading bot for pump.fun bonding curve transactions.
Monitors specified target wallet addresses, parses their buy/sell trades, and
simulates copy buys and copy sells with zero fund movement.

Demonstrates dynamic runtime start/stop (adding, removing, pausing, resuming target wallets),
and selling all remaining positions and closing token accounts on shutdown.
"""

import asyncio
import base64
import binascii
import json
import os
import struct
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import base58
import websockets
from dotenv import load_dotenv

# Ensure learning-examples/copy-trading/ directory is on sys.path for sibling imports
sys.path.insert(0, str(Path(__file__).parent))

# pyrefly: ignore [missing-import]
from listen_wallet_transactions import parse_trade_event

load_dotenv()

# Configuration
WSS_ENDPOINT = os.environ.get("SOLANA_NODE_WSS_ENDPOINT")
WEBSOCKET_MAX_MESSAGE_BYTES = 32 * 1024 * 1024

# Pump.fun program constants
PUMP_BONDING_CURVE_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM_PROGRAM_ID = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
TRADE_EVENT_DISCRIMINATOR = bytes([189, 219, 127, 211, 78, 230, 97, 238])
EVENT_DISCRIMINATOR_SIZE = 8
MIN_CORE_EVENT_BYTES = 105

RECONNECT_DELAY = 5
PING_INTERVAL = 20


@dataclass
class TargetWalletConfig:
    """Configuration options for a watched target wallet."""

    address: str
    enabled: bool = True
    buy_amount_sol: float = 0.01
    copy_buy_ratio: float | None = None  # E.g. 0.1 to buy 10% of target's SOL spend
    copy_sells: bool = True
    max_positions: int = 5
    label: str = ""


@dataclass
class SimPosition:
    """Tracked simulated position from copy trading."""

    wallet_address: str
    mint: str
    buy_timestamp: float
    sol_spent: float
    tokens_bought: int


def decode_trade_event(data: bytes) -> dict[str, Any] | None:
    """Decode TradeEvent structure from raw bytes progressively."""
    if len(data) < MIN_CORE_EVENT_BYTES:
        return None

    offset = 0
    mint = data[offset : offset + 32]
    offset += 32

    sol_amount = struct.unpack("<Q", data[offset : offset + 8])[0]
    offset += 8

    token_amount = struct.unpack("<Q", data[offset : offset + 8])[0]
    offset += 8

    is_buy = bool(data[offset])
    offset += 1

    user = data[offset : offset + 32]
    offset += 32

    timestamp = struct.unpack("<q", data[offset : offset + 8])[0]
    offset += 8

    virtual_sol_reserves = struct.unpack("<Q", data[offset : offset + 8])[0]
    offset += 8

    virtual_token_reserves = struct.unpack("<Q", data[offset : offset + 8])[0]
    offset += 8

    return {
        "mint": base58.b58encode(mint).decode(),
        "sol_amount": sol_amount,
        "token_amount": token_amount,
        "is_buy": is_buy,
        "user": base58.b58encode(user).decode(),
        "timestamp": timestamp,
        "virtual_sol_reserves": virtual_sol_reserves,
        "virtual_token_reserves": virtual_token_reserves,
    }


def parse_trade_event_from_logs(logs: list[str]) -> dict[str, Any] | None:
    """Extract TradeEvent data from raw logs."""
    for log in logs:
        if "Program data:" in log:
            try:
                encoded_data = log.split("Program data: ")[1].strip()
                decoded_data = base64.b64decode(encoded_data)
                if len(decoded_data) >= EVENT_DISCRIMINATOR_SIZE:
                    discriminator = decoded_data[:EVENT_DISCRIMINATOR_SIZE]
                    if discriminator == TRADE_EVENT_DISCRIMINATOR:
                        return decode_trade_event(
                            decoded_data[EVENT_DISCRIMINATOR_SIZE:]
                        )
            except (ValueError, binascii.Error):
                continue
    return None


def _is_ws_closed(ws: Any) -> bool:  # noqa: ANN401
    """Check if a WebSocket connection is closed or uninitialized across websockets versions."""
    if ws is None:
        return True
    if hasattr(ws, "closed"):
        return bool(ws.closed)
    if hasattr(ws, "open"):
        return not bool(ws.open)
    return getattr(ws, "close_code", None) is not None


class SimulatedCopyTradingManager:
    """Multi-wallet copy trading manager supporting dynamic start/stop and subscription management."""

    def __init__(self, wss_endpoint: str) -> None:
        self.wss_endpoint = wss_endpoint
        self.target_wallets: dict[str, TargetWalletConfig] = {}
        self.wallet_sub_ids: dict[str, int] = {}  # wallet_address -> sub_id
        self.sub_id_to_wallet: dict[int, str] = {}  # sub_id -> wallet_address
        self.positions: dict[
            tuple[str, str], SimPosition
        ] = {}  # (wallet, mint) -> SimPosition
        self.mints_traded: set[str] = set()
        self.request_id_counter = 1
        self.pending_requests: dict[int, str] = {}  # req_id -> wallet_address
        self.websocket: websockets.WebSocketClientProtocol | None = None
        self._lock = asyncio.Lock()

    def add_wallet(self, config: TargetWalletConfig) -> None:
        """Register or update a target wallet configuration."""
        self.target_wallets[config.address] = config
        print(
            f"[CopyTrader] Added target wallet: {config.address} ({config.label or 'no label'})"
        )

    def pause_wallet(self, address: str) -> None:
        """Pause copy-trading for a specific wallet."""
        if address in self.target_wallets:
            self.target_wallets[address].enabled = False
            print(f"[CopyTrader] Paused target wallet: {address}")

    def resume_wallet(self, address: str) -> None:
        """Resume copy-trading for a specific wallet."""
        if address in self.target_wallets:
            self.target_wallets[address].enabled = True
            print(f"[CopyTrader] Resumed target wallet: {address}")

    def remove_wallet(self, address: str) -> None:
        """Remove target wallet from copy-trading registry."""
        if address in self.target_wallets:
            del self.target_wallets[address]
            print(f"[CopyTrader] Removed target wallet: {address}")

    async def subscribe_wallet_wss(self, address: str) -> None:
        """Send dynamic WSS logsSubscribe for a wallet."""
        if _is_ws_closed(self.websocket):
            return

        async with self._lock:
            req_id = self.request_id_counter
            self.request_id_counter += 1
            self.pending_requests[req_id] = address

            sub_msg = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "logsSubscribe",
                "params": [{"mentions": [address]}, {"commitment": "processed"}],
            }
            await self.websocket.send(json.dumps(sub_msg))
            print(f"[WSS] Sent logsSubscribe request {req_id} for wallet {address}")

    async def unsubscribe_wallet_wss(self, address: str) -> None:
        """Send dynamic WSS logsUnsubscribe for a wallet."""
        sub_id = self.wallet_sub_ids.get(address)
        if not sub_id or _is_ws_closed(self.websocket):
            return

        async with self._lock:
            req_id = self.request_id_counter
            self.request_id_counter += 1

            unsub_msg = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "logsUnsubscribe",
                "params": [sub_id],
            }
            await self.websocket.send(json.dumps(unsub_msg))
            print(
                f"[WSS] Sent logsUnsubscribe request for wallet {address} (subId={sub_id})"
            )
            del self.wallet_sub_ids[address]
            if sub_id in self.sub_id_to_wallet:
                del self.sub_id_to_wallet[sub_id]

    async def process_incoming_message(self, message: str) -> None:
        """Process incoming WebSocket RPC responses and log notifications."""
        data = json.loads(message)

        # Handle subscription responses
        if "id" in data and data["id"] in self.pending_requests:
            req_id = data["id"]
            wallet_addr = self.pending_requests.pop(req_id)
            if "result" in data:
                sub_id = data["result"]
                self.wallet_sub_ids[wallet_addr] = sub_id
                self.sub_id_to_wallet[sub_id] = wallet_addr
                print(
                    f"[WSS] Subscription confirmed for {wallet_addr} -> subId={sub_id}"
                )
            return

        # Handle log notifications
        if data.get("method") == "logsNotification":
            params = data.get("params", {})
            sub_id = params.get("subscription")
            log_value = params.get("result", {}).get("value", {})
            logs = log_value.get("logs", [])
            signature = log_value.get("signature", "unknown")

            # Check if this sub matches a registered target wallet
            target_address = self.sub_id_to_wallet.get(sub_id)
            if not target_address or target_address not in self.target_wallets:
                return

            wallet_cfg = self.target_wallets[target_address]
            if not wallet_cfg.enabled:
                print(
                    f"[CopyTrader] Skipped trade event for disabled target wallet {target_address}"
                )
                return

            # TODO: Fix parsing of logs data, currently just used to test rest of code is working
            # trade_event = parse_trade_event_from_logs(logs)
            trade_event = parse_trade_event(logs)
            if not trade_event:
                return

            await self.handle_simulated_trade(
                target_address, wallet_cfg, signature, trade_event
            )

    async def handle_simulated_trade(
        self,
        target_address: str,
        wallet_cfg: TargetWalletConfig,
        signature: str,
        event: dict[str, Any],
    ) -> None:
        """Simulate copy trade execution on target wallet trade detection."""
        now_str = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        mint = event["mint"]
        is_buy = event["is_buy"]
        trader = event["user"]
        target_sol_spent = event["sol_amount"] / 1_000_000_000

        # Verify trader matches watched wallet
        # TODO: FIX THIS ERROR, probably from parsing transaction data
        # if trader != target_address:
        #     print(
        #         f"[CopyTrader] Skipped trade event for wallet {target_address}: trader {trader} does not match watched wallet"
        #     )
        #     return

        self.mints_traded.add(mint)

        if is_buy:
            print("\n" + "=" * 70)
            print(f"[{now_str}] TARGET BUY DETECTED!")
            print(f"  Target Wallet: {target_address} ({wallet_cfg.label})")
            print(f"  Signature: {signature}")
            print(f"  Mint: {mint}")
            print(f"  Target Spent: {target_sol_spent:.4f} SOL")

            # Count current positions for this wallet
            active_wallet_positions = [
                pos for (w, m), pos in self.positions.items() if w == target_address
            ]
            if len(active_wallet_positions) >= wallet_cfg.max_positions:
                print(
                    f"  [SIM BUY SKIPPED] Reached max positions ({wallet_cfg.max_positions})"
                )
                return

            # Determine copy buy amount
            if wallet_cfg.copy_buy_ratio is not None:
                our_sol_buy = target_sol_spent * wallet_cfg.copy_buy_ratio
            else:
                our_sol_buy = wallet_cfg.buy_amount_sol

            sim_tokens = int(
                event["token_amount"] * (our_sol_buy / max(target_sol_spent, 0.0001))
            )
            pos = SimPosition(
                wallet_address=target_address,
                mint=mint,
                buy_timestamp=asyncio.get_event_loop().time(),
                sol_spent=our_sol_buy,
                tokens_bought=sim_tokens,
            )
            self.positions[(target_address, mint)] = pos
            print(
                f"  [SIM COPY BUY SUBMITTED] Spent: {our_sol_buy:.4f} SOL | Recv: {sim_tokens:,} tokens"
            )
            print("=" * 70)

        else:  # SELL
            print("\n" + "=" * 70)
            print(f"[{now_str}] TARGET SELL DETECTED!")
            print(f"  Target Wallet: {target_address} ({wallet_cfg.label})")
            print(f"  Signature: {signature}")
            print(f"  Mint: {mint}")

            if not wallet_cfg.copy_sells:
                print("  [SIM SELL SKIPPED] copy_sells is set to False for this wallet")
                return

            pos_key = (target_address, mint)
            if pos_key in self.positions:
                pos = self.positions.pop(pos_key)
                hold_time = asyncio.get_event_loop().time() - pos.buy_timestamp
                print(f"  [SIM COPY SELL SUBMITTED] Selling position in {mint}")
                print(
                    f"     Held for {hold_time:.2f}s | Bought with {pos.sol_spent:.4f} SOL"
                )
            else:
                print(
                    f"  [SIM SELL IGNORED] No active copy position held for mint {mint}"
                )
            print("=" * 70)

    async def close_all_positions_and_cleanup(self) -> None:
        """Simulate selling all held positions and closing token accounts (ATAs) on exit."""
        print("\n" + "=" * 70)
        print("[SIM SHUTDOWN] Stopping Bot & Initiating Exit Cleanup...")

        # 1. Sell all active positions
        active_positions = list(self.positions.items())
        if active_positions:
            print(f"[SIM SHUTDOWN] Selling {len(active_positions)} open position(s)...")
            for (_w_addr, mint), pos in active_positions:
                print(
                    f"  [SIM SELL ON EXIT] Selling position in {mint} (bought with {pos.sol_spent:.4f} SOL)"
                )
            self.positions.clear()
        else:
            print("[SIM SHUTDOWN] No active positions held.")

        # 2. Close all ATAs
        if self.mints_traded:
            print(
                f"[SIM SHUTDOWN] Closing {len(self.mints_traded)} Token Account(s) (ATAs)..."
            )
            for mint in self.mints_traded:
                print(
                    f"  [SIM ATA CLOSED] Reclaimed ~0.00204 SOL rent for ATA of mint {mint}"
                )
            self.mints_traded.clear()
        else:
            print("[SIM SHUTDOWN] No token accounts to close.")

        print("[SIM SHUTDOWN] Cleanup Complete! All holdings sold and accounts closed.")
        print("=" * 70 + "\n")

    async def close_position(self, target_address: str, mint: str) -> bool:
        """Manually close/sell a specific active simulated copy position.

        Args:
            target_address: Watched wallet address associated with position
            mint: Token mint address string

        Returns:
            True if position was found and closed
        """
        pos_key = (target_address, mint)
        if pos_key in self.positions:
            pos = self.positions.pop(pos_key)
            hold_time = asyncio.get_event_loop().time() - pos.buy_timestamp
            print(
                f"[SIM MANUAL SELL] Closed position for target {target_address}, mint {mint} (held {hold_time:.1f}s)"
            )
            return True

        for (w_addr, m), pos in list(self.positions.items()):
            if m == mint and (not target_address or w_addr == target_address):
                self.positions.pop((w_addr, m), None)
                hold_time = asyncio.get_event_loop().time() - pos.buy_timestamp
                print(
                    f"[SIM MANUAL SELL] Closed position for mint {mint} (held {hold_time:.1f}s)"
                )
                return True

        return False


async def run_demo_simulation() -> None:
    """Run dynamic simulation demonstration."""
    if not WSS_ENDPOINT:
        print("Error: SOLANA_NODE_WSS_ENDPOINT environment variable not set")
        sys.exit(1)

    print("Starting Multi-Wallet Copy Trading Simulator...")
    print(f"WSS Host: {urlsplit(WSS_ENDPOINT).hostname or '<unset>'}")

    manager = SimulatedCopyTradingManager(WSS_ENDPOINT)

    targets = (
        sys.argv[1:]
        if len(sys.argv) > 1
        else [
            "BRSoAg2hiLN1o4KQjbcc5NYM3Vto3xzvPobmmcMHrwHh",
        ]
    )

    for idx, addr in enumerate(targets):
        manager.add_wallet(
            TargetWalletConfig(
                address=addr, label=f"Target-{idx + 1}", buy_amount_sol=0.02
            )
        )

    async def dynamic_wallet_controller() -> None:
        await asyncio.sleep(10)
        demo_new_wallet = "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1"
        print("\n>>> [DEMO CONTROL] Dynamically adding new wallet at runtime...")
        manager.add_wallet(
            TargetWalletConfig(
                address=demo_new_wallet,
                label="Dynamic-Target-X",
                buy_amount_sol=0.005,
            )
        )
        await manager.subscribe_wallet_wss(demo_new_wallet)

        await asyncio.sleep(15)
        print(f"\n>>> [DEMO CONTROL] Dynamically pausing wallet {demo_new_wallet}...")
        manager.pause_wallet(demo_new_wallet)

        await asyncio.sleep(15)
        print(f"\n>>> [DEMO CONTROL] Dynamically resuming wallet {demo_new_wallet}...")
        manager.resume_wallet(demo_new_wallet)

    demo_task = asyncio.create_task(dynamic_wallet_controller())

    try:
        while True:
            try:
                async with websockets.connect(
                    WSS_ENDPOINT, max_size=WEBSOCKET_MAX_MESSAGE_BYTES
                ) as websocket:
                    manager.websocket = websocket
                    print(
                        "\n[WSS] Connected. Subscribing to configured target wallets..."
                    )

                    for addr in list(manager.target_wallets.keys()):
                        await manager.subscribe_wallet_wss(addr)

                    while True:
                        msg = await asyncio.wait_for(websocket.recv(), timeout=30)
                        await manager.process_incoming_message(msg)

            except TimeoutError:
                print("[WSS] Quiet period (30s no data)...")
            except websockets.exceptions.ConnectionClosed:
                print("[WSS] Connection closed. Reconnecting...")
                await asyncio.sleep(RECONNECT_DELAY)
            except Exception as e:  # noqa: BLE001
                print(f"[WSS] Error: {e}")
                await asyncio.sleep(RECONNECT_DELAY)
    finally:
        demo_task.cancel()
        await manager.close_all_positions_and_cleanup()


def main() -> None:
    try:
        asyncio.run(run_demo_simulation())
    except KeyboardInterrupt:
        print("\nExiting Copy Trading Simulator.")


if __name__ == "__main__":
    main()
