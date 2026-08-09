"""
Multi-wallet copy-trading manager for Solana platforms.

Monitors target wallet activity in real-time and executes copy buys and copy sells
based on dynamic per-wallet configuration rules. Supports dynamic adding, removing,
pausing, and resuming of target wallets at runtime, as well as selling all holdings
and closing token accounts on exit.
"""

import asyncio
import base64
import binascii
import json
import struct
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import base58
import websockets
from solders.pubkey import Pubkey

from core.client import SolanaClient
from core.wallet import Wallet
from db.tracker_db import TrackedWallet, TrackerDB, WalletActivity
from interfaces.core import Platform, TokenInfo
from trading.platform_aware import PlatformAwareBuyer, PlatformAwareSeller
from trading.position import Position
from utils.logger import get_logger

logger = get_logger(__name__)

PUMP_BONDING_CURVE_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM_PROGRAM_ID = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
TRADE_EVENT_DISCRIMINATOR = bytes([189, 219, 127, 211, 78, 230, 97, 238])
EVENT_DISCRIMINATOR_SIZE = 8
WEBSOCKET_MAX_MESSAGE_BYTES = 32 * 1024 * 1024


@dataclass
class TargetWalletConfig:
    """Configuration settings for a watched target wallet."""

    address: str
    enabled: bool = True
    buy_amount_sol: float = 0.01
    copy_buy_ratio: float | None = None
    copy_sells: bool = True
    max_positions: int = 5
    label: str = ""


def _is_ws_closed(ws: Any) -> bool:  # noqa: ANN401
    """Check if a WebSocket connection is closed or uninitialized across websockets versions."""
    if ws is None:
        return True
    if hasattr(ws, "closed"):
        return bool(ws.closed)
    if hasattr(ws, "open"):
        return not bool(ws.open)
    return getattr(ws, "close_code", None) is not None


class CopyTradingManager:
    """Manages multi-wallet copy trading and dynamic subscriptions."""

    def __init__(  # noqa: PLR0913
        self,
        client: SolanaClient,
        wallet: Wallet,
        wss_endpoint: str,
        platform: Platform = Platform.PUMP_FUN,
        buy_slippage: float = 0.20,
        sell_slippage: float = 0.20,
        db: TrackerDB | None = None,
    ) -> None:
        """Initialize CopyTradingManager.

        Args:
            client: Connected Solana RPC client instance
            wallet: Local trader keypair / wallet
            wss_endpoint: WSS RPC endpoint URL
            platform: Platform target (pump.fun or letsbonk)
            buy_slippage: Max allowed slippage for buy trades
            sell_slippage: Max allowed slippage for sell trades
            db: Optional TrackerDB instance for activity logging & analytics
        """
        self.client = client
        self.wallet = wallet
        self.wss_endpoint = wss_endpoint
        self.platform = platform
        self.buy_slippage = buy_slippage
        self.sell_slippage = sell_slippage
        self.db = db

        self.buyer = PlatformAwareBuyer(client, wallet)
        self.seller = PlatformAwareSeller(client, wallet)

        self.target_wallets: dict[str, TargetWalletConfig] = {}
        self.wallet_sub_ids: dict[str, int] = {}
        self.sub_id_to_wallet: dict[int, str] = {}
        self.positions: dict[tuple[str, str], Position] = {}
        self.mints_traded: set[str] = set()

        self._websocket: websockets.WebSocketClientProtocol | None = None
        self._request_id_counter = 1
        self._pending_requests: dict[int, str] = {}
        self._lock = asyncio.Lock()
        self._background_tasks: set[asyncio.Task[Any]] = set()

        if self.db:
            db_wallets = self.db.get_all_wallets()
            for dw in db_wallets:
                self.target_wallets[dw.address] = TargetWalletConfig(
                    address=dw.address,
                    enabled=dw.enabled,
                    buy_amount_sol=dw.buy_amount_sol,
                    copy_buy_ratio=dw.copy_buy_ratio,
                    copy_sells=dw.copy_sells,
                    max_positions=dw.max_positions,
                    label=dw.label,
                )

    def _spawn_task(self, coro: Awaitable[Any]) -> None:
        """Spawn a background task and maintain reference until completion."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def add_wallet(self, config: TargetWalletConfig) -> bool:
        """Dynamically add or update a target wallet config.

        Args:
            config: TargetWalletConfig instance

        Returns:
            True if added successfully
        """
        self.target_wallets[config.address] = config
        logger.info(
            f"Added target wallet {config.address} ({config.label or 'unlabeled'})"
        )
        if self.db:
            self.db.add_wallet(
                TrackedWallet(
                    address=config.address,
                    label=config.label,
                    enabled=config.enabled,
                    buy_amount_sol=config.buy_amount_sol,
                    copy_buy_ratio=config.copy_buy_ratio,
                    copy_sells=config.copy_sells,
                    max_positions=config.max_positions,
                )
            )
        if not _is_ws_closed(self._websocket):
            self._spawn_task(self.subscribe_wallet_wss(config.address))
        return True

    def remove_wallet(self, address: str) -> bool:
        """Dynamically remove a target wallet from monitoring.

        Args:
            address: Target wallet address string

        Returns:
            True if removed
        """
        if address in self.target_wallets:
            del self.target_wallets[address]
            logger.info(f"Removed target wallet {address}")
            if self.db:
                self.db.remove_wallet(address)
            if not _is_ws_closed(self._websocket):
                self._spawn_task(self.unsubscribe_wallet_wss(address))
            return True
        return False

    def pause_wallet(self, address: str) -> bool:
        """Pause copy-trading for a specific wallet address.

        Args:
            address: Target wallet address string

        Returns:
            True if paused
        """
        if address in self.target_wallets:
            self.target_wallets[address].enabled = False
            logger.info(f"Paused target wallet {address}")
            if self.db:
                self.db.update_wallet_status(address, enabled=False)
            return True
        return False

    def resume_wallet(self, address: str) -> bool:
        """Resume copy-trading for a specific wallet address.

        Args:
            address: Target wallet address string

        Returns:
            True if resumed
        """
        if address in self.target_wallets:
            self.target_wallets[address].enabled = True
            logger.info(f"Resumed target wallet {address}")
            if self.db:
                self.db.update_wallet_status(address, enabled=True)
            return True
        return False

    async def close_position(self, target_address: str, mint_str: str) -> bool:
        """Manually close/sell a specific active copy position.

        Args:
            target_address: Watched wallet address associated with position
            mint_str: Token mint address string

        Returns:
            True if position was found and closed
        """
        pos_key = (target_address, mint_str)
        pos = self.positions.get(pos_key)
        if not pos:
            for (w_addr, m), p in list(self.positions.items()):
                if m == mint_str:
                    pos_key = (w_addr, m)
                    pos = p
                    break

        if pos:
            try:
                logger.info(
                    f"Manually selling position in mint {mint_str} (target {pos_key[0]})..."
                )
                token_info = TokenInfo(
                    name="CopyToken",
                    symbol="COPY",
                    uri="",
                    mint=Pubkey.from_string(mint_str),
                    platform=self.platform,
                )
                res = await self.seller.sell(
                    token_info, pos.token_amount, self.sell_slippage
                )
                if res.success:
                    logger.info(
                        f"Successfully sold position for mint {mint_str} (tx={res.tx_hash})"
                    )
                else:
                    logger.error(
                        f"Failed to sell position for mint {mint_str}: {res.error_message}"
                    )
            except Exception:
                logger.exception(f"Error selling position for mint {mint_str}")
            finally:
                self.positions.pop(pos_key, None)
            return True
        return False

    def get_active_wallets(self) -> dict[str, TargetWalletConfig]:
        """Get dictionary of all registered target wallet configurations."""
        return dict(self.target_wallets)

    async def subscribe_wallet_wss(self, address: str) -> None:
        """Send RPC logsSubscribe request for target wallet."""
        if _is_ws_closed(self._websocket):
            return

        async with self._lock:
            req_id = self._request_id_counter
            self._request_id_counter += 1
            self._pending_requests[req_id] = address

            msg = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "logsSubscribe",
                "params": [{"mentions": [address]}, {"commitment": "processed"}],
            }
            await self._websocket.send(json.dumps(msg))
            logger.info(f"Sent logsSubscribe for target wallet {address}")

    async def unsubscribe_wallet_wss(self, address: str) -> None:
        """Send RPC logsUnsubscribe request for target wallet."""
        sub_id = self.wallet_sub_ids.get(address)
        if not sub_id or _is_ws_closed(self._websocket):
            return

        async with self._lock:
            req_id = self._request_id_counter
            self._request_id_counter += 1

            msg = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "logsUnsubscribe",
                "params": [sub_id],
            }
            await self._websocket.send(json.dumps(msg))
            logger.info(
                f"Sent logsUnsubscribe for target wallet {address} (subId={sub_id})"
            )
            del self.wallet_sub_ids[address]
            if sub_id in self.sub_id_to_wallet:
                del self.sub_id_to_wallet[sub_id]

    async def handle_ws_message(self, raw_msg: str) -> None:
        """Parse incoming WebSocket message and route to handler.

        Args:
            raw_msg: Incoming JSON string message
        """
        try:
            data = json.loads(raw_msg)
        except json.JSONDecodeError:
            return

        if "id" in data and data["id"] in self._pending_requests:
            req_id = data["id"]
            wallet_addr = self._pending_requests.pop(req_id)
            if "result" in data:
                sub_id = data["result"]
                self.wallet_sub_ids[wallet_addr] = sub_id
                self.sub_id_to_wallet[sub_id] = wallet_addr
                logger.info(
                    f"Confirmed subscription subId={sub_id} for target wallet {wallet_addr}"
                )
            return

        if data.get("method") == "logsNotification":
            params = data.get("params", {})
            sub_id = params.get("subscription")
            target_addr = self.sub_id_to_wallet.get(sub_id)

            if not target_addr or target_addr not in self.target_wallets:
                return

            cfg = self.target_wallets[target_addr]
            if not cfg.enabled:
                return

            log_val = params.get("result", {}).get("value", {})
            logs = log_val.get("logs", [])
            signature = log_val.get("signature", "unknown")

            trade_event = self._parse_trade_event(logs)
            if trade_event:
                await self._process_target_trade(
                    target_addr, cfg, signature, trade_event
                )

    def _parse_trade_event(self, logs: list[str]) -> dict[str, Any] | None:
        """Extract TradeEvent structure from transaction log messages."""
        for log in logs:
            if "Program data:" in log:
                try:
                    b64_str = log.split("Program data: ")[1].strip()
                    raw = base64.b64decode(b64_str)
                    if len(raw) >= 105 + EVENT_DISCRIMINATOR_SIZE:
                        disc = raw[:EVENT_DISCRIMINATOR_SIZE]
                        if disc == TRADE_EVENT_DISCRIMINATOR:
                            data = raw[EVENT_DISCRIMINATOR_SIZE:]
                            mint = data[:32]
                            sol_amount = struct.unpack("<Q", data[32:40])[0]
                            token_amount = struct.unpack("<Q", data[40:48])[0]
                            is_buy = bool(data[48])
                            user = data[49:81]
                            return {
                                "mint": base58.b58encode(mint).decode(),
                                "sol_amount": sol_amount,
                                "token_amount": token_amount,
                                "is_buy": is_buy,
                                "user": base58.b58encode(user).decode(),
                            }
                except (ValueError, binascii.Error):
                    continue
        return None

    async def _process_target_trade(  # noqa: PLR0912
        self,
        target_address: str,
        wallet_cfg: TargetWalletConfig,
        signature: str,
        event: dict[str, Any],
    ) -> None:
        """Process detected target trade and initiate copy action.

        Args:
            target_address: Watched wallet address
            wallet_cfg: Configuration settings for watched wallet
            signature: Solana transaction signature
            event: Parsed trade event data dictionary
        """
        if event["user"] != target_address:
            return

        mint_str = event["mint"]
        is_buy = event["is_buy"]
        self.mints_traded.add(mint_str)

        copy_executed = False
        if is_buy:
            logger.info(
                f"Target BUY detected from {target_address} (sig={signature}) for mint {mint_str}"
            )
            active_for_wallet = [
                pos for (w, m), pos in self.positions.items() if w == target_address
            ]
            if len(active_for_wallet) >= wallet_cfg.max_positions:
                logger.warning(
                    f"Skipping copy buy: target wallet {target_address} reached max positions limit"
                )
            else:
                sol_amount = (
                    event["sol_amount"] / 1_000_000_000 * wallet_cfg.copy_buy_ratio
                    if wallet_cfg.copy_buy_ratio is not None
                    else wallet_cfg.buy_amount_sol
                )

                mint_pubkey = Pubkey.from_string(mint_str)
                token_info = TokenInfo(
                    name="CopyToken",
                    symbol="COPY",
                    uri="",
                    mint=mint_pubkey,
                    platform=self.platform,
                )

                res = await self.buyer.buy(token_info, sol_amount, self.buy_slippage)
                if res.success:
                    copy_executed = True
                    pos = Position(
                        mint=mint_str,
                        symbol="COPY",
                        entry_price=res.price,
                        quantity=res.token_amount,
                        entry_time=datetime.now(UTC),
                        buy_timestamp=asyncio.get_event_loop().time(),
                        sol_spent=sol_amount,
                    )
                    self.positions[(target_address, mint_str)] = pos
                    logger.info(
                        f"Successfully copy bought {mint_str} (tx={res.tx_hash})"
                    )
                else:
                    logger.error(f"Copy buy failed for {mint_str}: {res.error_message}")

        else:
            logger.info(
                f"Target SELL detected from {target_address} (sig={signature}) for mint {mint_str}"
            )
            if not wallet_cfg.copy_sells:
                logger.info(f"Copy sell disabled for target wallet {target_address}")
            else:
                pos_key = (target_address, mint_str)
                if pos_key in self.positions:
                    pos = self.positions.pop(pos_key)
                    token_info = TokenInfo(
                        name="CopyToken",
                        symbol="COPY",
                        uri="",
                        mint=Pubkey.from_string(mint_str),
                        platform=self.platform,
                    )
                    res = await self.seller.sell(
                        token_info, pos.token_amount, self.sell_slippage
                    )
                    if res.success:
                        copy_executed = True
                        logger.info(
                            f"Successfully copy sold {mint_str} (tx={res.tx_hash})"
                        )
                    else:
                        logger.error(
                            f"Copy sell failed for {mint_str}: {res.error_message}"
                        )
                else:
                    logger.info(f"No copy trading position active for mint {mint_str}")

        if self.db:
            raw_sol = event["sol_amount"] / 1_000_000_000
            raw_tokens = event["token_amount"] / 1_000_000
            price = raw_sol / raw_tokens if raw_tokens > 0 else 0.0
            platform_name = (
                self.platform.value
                if hasattr(self.platform, "value")
                else str(self.platform)
            )
            self.db.record_activity(
                WalletActivity(
                    wallet_address=target_address,
                    signature=signature,
                    platform=platform_name,
                    trade_type="BUY" if is_buy else "SELL",
                    token_mint=mint_str,
                    amount_sol=raw_sol,
                    amount_tokens=raw_tokens,
                    price_sol=price,
                    is_copy_executed=copy_executed,
                )
            )

    async def close_all_positions_and_cleanup(
        self,
        force_burn: bool = True,  # noqa: FBT001, FBT002
    ) -> None:
        """Sell all open positions held by the bot and close all token accounts (ATAs).

        Converts held tokens back into SOL and reclaims rent from closed accounts.

        Args:
            force_burn: If True, force burn any residual dust tokens before closing account
        """
        logger.info(
            "[Shutdown] Initiating bot exit cleanup: selling all open positions..."
        )

        # 1. Sell all active positions held by the bot
        active_positions = list(self.positions.items())
        for (target_address, mint_str), pos in active_positions:
            try:
                logger.info(
                    f"[Shutdown] Copy-selling remaining position in mint {mint_str} (target {target_address})..."
                )
                token_info = TokenInfo(
                    name="CopyToken",
                    symbol="COPY",
                    uri="",
                    mint=Pubkey.from_string(mint_str),
                    platform=self.platform,
                )
                res = await self.seller.sell(
                    token_info, pos.token_amount, self.sell_slippage
                )
                if res.success:
                    logger.info(
                        f"[Shutdown] Successfully sold position for mint {mint_str} (tx={res.tx_hash})"
                    )
                else:
                    logger.error(
                        f"[Shutdown] Failed to sell position for mint {mint_str}: {res.error_message}"
                    )
            except Exception:
                logger.exception(
                    f"[Shutdown] Error selling position for mint {mint_str}"
                )
            finally:
                self.positions.pop((target_address, mint_str), None)

        # 2. Close all ATAs for traded mints to recover SOL rent
        logger.info("[Shutdown] Closing token accounts to reclaim SOL rent...")
        from cleanup.manager import AccountCleanupManager  # noqa: PLC0415
        from core.priority_fee.manager import PriorityFeeManager  # noqa: PLC0415
        from core.pubkeys import SystemAddresses  # noqa: PLC0415

        priority_fee_mgr = PriorityFeeManager(self.client)
        cleanup_mgr = AccountCleanupManager(
            client=self.client,
            wallet=self.wallet,
            priority_fee_manager=priority_fee_mgr,
            use_priority_fee=True,
            force_burn=force_burn,
        )

        for mint_str in set(self.mints_traded):
            try:
                mint_pubkey = Pubkey.from_string(mint_str)
                logger.info(f"[Shutdown] Closing ATA for mint {mint_str}...")
                await cleanup_mgr.cleanup_ata(
                    mint_pubkey, SystemAddresses.TOKEN_2022_PROGRAM
                )
                await cleanup_mgr.cleanup_ata(
                    mint_pubkey, SystemAddresses.TOKEN_PROGRAM
                )
            except Exception:
                logger.exception(f"[Shutdown] Error closing ATA for mint {mint_str}")

        logger.info(
            "[Shutdown] All positions sold and token accounts closed successfully."
        )

    async def start(self) -> None:
        """Start copy trading monitoring loop with automatic cleanup on exit."""
        logger.info("Starting CopyTradingManager WSS listener...")
        try:
            while True:
                try:
                    async with websockets.connect(
                        self.wss_endpoint, max_size=WEBSOCKET_MAX_MESSAGE_BYTES
                    ) as ws:
                        self._websocket = ws
                        for address in list(self.target_wallets.keys()):
                            await self.subscribe_wallet_wss(address)

                        while True:
                            msg = await asyncio.wait_for(ws.recv(), timeout=30)
                            await self.handle_ws_message(msg)
                except TimeoutError:
                    pass
                except websockets.exceptions.ConnectionClosed:
                    logger.warning("WebSocket connection closed. Reconnecting...")
                    await asyncio.sleep(5)
                except Exception:
                    logger.exception("WebSocket error in CopyTradingManager")
                    await asyncio.sleep(5)
        finally:
            logger.info("Stopping CopyTradingManager. Triggering cleanup...")
            await self.close_all_positions_and_cleanup()
