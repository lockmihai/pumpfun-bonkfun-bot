"""
Dashboard web server for copy-trading bot monitoring and wallet control.
Built with aiohttp HTTP server and WebSockets.
"""

import asyncio
import json
from collections.abc import Awaitable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from utils.logger import get_logger

logger = get_logger(__name__)


class DashboardServer:
    """HTTP & WebSocket server for the copy-trading dashboard."""

    def __init__(
        self,
        manager: Any,  # noqa: ANN401
        host: str = "0.0.0.0",  # noqa: S104
        port: int = 8080,
    ) -> None:
        """Initialize DashboardServer.

        Args:
            manager: CopyTradingManager or SimulatedCopyTradingManager instance
            host: Host IP to bind server
            port: Port to bind server
        """
        self.manager = manager
        self.host = host
        self.port = port
        self.app = web.Application()
        self.ws_clients: set[web.WebSocketResponse] = set()
        self.runner: web.AppRunner | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()

        self._setup_routes()

    def _spawn_task(self, coro: Awaitable[Any]) -> None:
        """Spawn a background task and maintain reference until completion."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _setup_routes(self) -> None:
        """Register HTTP and WebSocket route handlers."""
        self.app.router.add_get("/", self.handle_index)
        self.app.router.add_get("/api/wallets", self.handle_get_wallets)
        self.app.router.add_post("/api/wallets", self.handle_add_wallet)
        self.app.router.add_post(
            "/api/wallets/{address}/pause", self.handle_pause_wallet
        )
        self.app.router.add_post(
            "/api/wallets/{address}/resume", self.handle_resume_wallet
        )
        self.app.router.add_post(
            "/api/wallets/{address}/toggle", self.handle_toggle_wallet
        )
        self.app.router.add_delete("/api/wallets/{address}", self.handle_remove_wallet)
        self.app.router.add_get("/api/positions", self.handle_get_positions)
        self.app.router.add_post("/api/positions/close", self.handle_close_position)
        self.app.router.add_get("/api/leaderboard", self.handle_get_leaderboard)
        self.app.router.add_post("/api/shutdown", self.handle_shutdown)
        self.app.router.add_get("/ws", self.handle_websocket)

    async def handle_index(self, _request: web.Request) -> web.Response:
        """Serve index.html dashboard single page application."""
        html_path = Path(__file__).parent / "index.html"
        if html_path.exists():
            return web.FileResponse(html_path)
        return web.Response(text="Dashboard index.html not found", status=404)

    async def handle_get_wallets(self, _request: web.Request) -> web.Response:
        """Return list of monitored target wallets enriched with performance stats."""
        wallets = []
        db = getattr(self.manager, "db", None)

        for addr, cfg in self.manager.target_wallets.items():
            item = {
                "address": addr,
                "enabled": cfg.enabled,
                "buy_amount_sol": cfg.buy_amount_sol,
                "copy_buy_ratio": cfg.copy_buy_ratio,
                "copy_sells": cfg.copy_sells,
                "max_positions": cfg.max_positions,
                "label": cfg.label,
                "net_pnl_sol": 0.0,
                "win_rate_pct": 0.0,
                "total_trades": 0,
                "win_count": 0,
                "loss_count": 0,
                "avg_roi_pct": 0.0,
                "profit_factor": 0.0,
                "avg_holding_time_sec": 0.0,
                "score": 0.0,
            }

            if db:
                stats = db.compute_wallet_stats(addr)
                item["net_pnl_sol"] = stats.net_realized_pnl_sol
                item["win_rate_pct"] = stats.win_rate_pct
                item["total_trades"] = stats.total_trades
                item["win_count"] = stats.win_count
                item["loss_count"] = stats.loss_count
                item["avg_roi_pct"] = stats.avg_roi_pct
                item["profit_factor"] = stats.profit_factor
                item["avg_holding_time_sec"] = stats.avg_holding_time_sec
                item["score"] = stats.score

            wallets.append(item)

        return web.json_response({"wallets": wallets})

    async def handle_add_wallet(self, request: web.Request) -> web.Response:
        """Add a new target wallet to watch."""
        try:
            data = await request.json()
            address = data.get("address")
            if not address:
                return web.json_response(
                    {"error": "Missing wallet address"}, status=400
                )

            from trading.copy_trader import TargetWalletConfig  # noqa: PLC0415

            cfg = TargetWalletConfig(
                address=address,
                enabled=data.get("enabled", True),
                buy_amount_sol=float(data.get("buy_amount_sol", 0.01)),
                copy_buy_ratio=(
                    float(data["copy_buy_ratio"])
                    if data.get("copy_buy_ratio") is not None
                    else None
                ),
                copy_sells=data.get("copy_sells", True),
                max_positions=int(data.get("max_positions", 5)),
                label=data.get("label", ""),
            )

            self.manager.add_wallet(cfg)
            if hasattr(self.manager, "subscribe_wallet_wss"):
                self._spawn_task(self.manager.subscribe_wallet_wss(address))

            await self.broadcast(
                {"type": "wallet_update", "action": "add", "address": address}
            )
            return web.json_response({"status": "success", "address": address})

        except Exception as e:  # noqa: BLE001
            return web.json_response({"error": str(e)}, status=500)

    async def handle_pause_wallet(self, request: web.Request) -> web.Response:
        """Pause copy trading for target wallet."""
        address = request.match_info["address"]
        self.manager.pause_wallet(address)
        await self.broadcast(
            {"type": "wallet_update", "action": "pause", "address": address}
        )
        return web.json_response({"status": "paused", "address": address})

    async def handle_resume_wallet(self, request: web.Request) -> web.Response:
        """Resume copy trading for target wallet."""
        address = request.match_info["address"]
        self.manager.resume_wallet(address)
        await self.broadcast(
            {"type": "wallet_update", "action": "resume", "address": address}
        )
        return web.json_response({"status": "resumed", "address": address})

    async def handle_toggle_wallet(self, request: web.Request) -> web.Response:
        """Toggle copy-trading state for target wallet."""
        address = request.match_info["address"]
        if address in self.manager.target_wallets:
            cfg = self.manager.target_wallets[address]
            new_state = not cfg.enabled
            if new_state:
                self.manager.resume_wallet(address)
            else:
                self.manager.pause_wallet(address)

            await self.broadcast(
                {
                    "type": "wallet_update",
                    "action": "toggle",
                    "address": address,
                    "enabled": new_state,
                }
            )
            return web.json_response(
                {"status": "toggled", "address": address, "enabled": new_state}
            )
        return web.json_response({"error": "Wallet not found"}, status=404)

    async def handle_get_leaderboard(self, _request: web.Request) -> web.Response:
        """Return ranked leaderboard entries from TrackerDB."""
        db = getattr(self.manager, "db", None)
        if not db:
            return web.json_response({"leaderboard": []})

        entries = db.get_leaderboard(min_trades=1, sort_by="score")
        payload = [
            {
                "rank": e.rank,
                "address": e.wallet_address,
                "label": e.label,
                "total_trades": e.total_trades,
                "net_pnl_sol": e.net_pnl_sol,
                "win_rate_pct": e.win_rate_pct,
                "avg_roi_pct": e.avg_roi_pct,
                "profit_factor": e.profit_factor,
                "score": e.score,
                "enabled": (
                    self.manager.target_wallets[e.wallet_address].enabled
                    if e.wallet_address in self.manager.target_wallets
                    else False
                ),
            }
            for e in entries
        ]
        return web.json_response({"leaderboard": payload})

    async def handle_remove_wallet(self, request: web.Request) -> web.Response:
        """Remove target wallet from monitoring."""
        address = request.match_info["address"]
        self.manager.remove_wallet(address)
        await self.broadcast(
            {"type": "wallet_update", "action": "remove", "address": address}
        )
        return web.json_response({"status": "removed", "address": address})

    async def handle_get_positions(self, _request: web.Request) -> web.Response:
        """Return list of active copy positions currently held by our wallet."""
        positions = []
        now_ts = asyncio.get_event_loop().time()

        for (w_addr, mint), pos in self.manager.positions.items():
            buy_ts = getattr(pos, "buy_timestamp", None)
            entry_time = getattr(pos, "entry_time", None)

            holding_sec = 0.0
            if buy_ts is not None:
                holding_sec = max(0.0, now_ts - buy_ts)
            elif isinstance(entry_time, datetime):
                try:
                    holding_sec = max(
                        0.0,
                        (
                            datetime.now(UTC)
                            - (
                                entry_time.replace(tzinfo=UTC)
                                if entry_time.tzinfo is None
                                else entry_time
                            )
                        ).total_seconds(),
                    )
                except Exception as err:  # noqa: BLE001
                    logger.warning(f"Error calculating position holding time: {err}")

            target_cfg = getattr(self.manager, "target_wallets", {}).get(w_addr)
            target_label = target_cfg.label if target_cfg else ""

            sol_spent = getattr(pos, "sol_spent", 0.0)
            tokens_bought = getattr(
                pos,
                "tokens_bought",
                getattr(pos, "token_amount", getattr(pos, "quantity", 0)),
            )

            positions.append(
                {
                    "target_address": w_addr,
                    "target_label": target_label,
                    "mint": str(mint),
                    "sol_spent": float(sol_spent),
                    "tokens_bought": float(tokens_bought),
                    "holding_time_sec": round(holding_sec, 1),
                }
            )
        return web.json_response({"positions": positions})

    async def handle_close_position(self, request: web.Request) -> web.Response:
        """Close/sell an active copy position held by our wallet."""
        try:
            data = await request.json()
            target_address = data.get("target_address", "")
            mint = data.get("mint", "")
            if not mint:
                return web.json_response(
                    {"error": "Missing token mint address"}, status=400
                )

            closed = False
            if hasattr(self.manager, "close_position"):
                closed = await self.manager.close_position(target_address, mint)
            else:
                pos_key = (target_address, mint)
                if pos_key in self.manager.positions:
                    self.manager.positions.pop(pos_key, None)
                    closed = True
                else:
                    for w, m in list(self.manager.positions.keys()):
                        if m == mint:
                            self.manager.positions.pop((w, m), None)
                            closed = True
                            break

            if closed:
                await self.broadcast(
                    {
                        "type": "position_update",
                        "action": "close",
                        "target_address": target_address,
                        "mint": mint,
                    }
                )
                return web.json_response(
                    {"status": "closed", "target_address": target_address, "mint": mint}
                )
            return web.json_response({"error": "Position not found"}, status=404)
        except Exception as e:  # noqa: BLE001
            return web.json_response({"error": str(e)}, status=500)

    async def handle_shutdown(self, _request: web.Request) -> web.Response:
        """Trigger emergency exit cleanup (sell positions and close token accounts)."""
        logger.info("[Dashboard] Shutdown endpoint invoked via web UI.")
        await self.broadcast(
            {
                "type": "log",
                "level": "system",
                "message": "Emergency exit cleanup triggered from Web UI...",
            }
        )
        if hasattr(self.manager, "close_all_positions_and_cleanup"):
            self._spawn_task(self.manager.close_all_positions_and_cleanup())
        return web.json_response({"status": "cleaning_up"})

    async def handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        """Handle incoming browser WebSocket connections for live log streaming."""
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        self.ws_clients.add(ws)
        logger.info("New WebSocket client connected to Dashboard")

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    pass
                elif msg.type == WSMsgType.ERROR:
                    logger.warning(
                        f"WebSocket connection closed with exception {ws.exception()}"
                    )
        finally:
            self.ws_clients.remove(ws)
            logger.info("WebSocket client disconnected from Dashboard")

        return ws

    async def broadcast(self, data: dict[str, Any]) -> None:
        """Broadcast a message payload to all active WebSocket browser clients.

        Args:
            data: Message dictionary to send
        """
        if not self.ws_clients:
            return

        payload = json.dumps(data)
        closed_clients = set()

        for ws in self.ws_clients:
            try:
                await ws.send_str(payload)
            except Exception:  # noqa: BLE001
                closed_clients.add(ws)

        self.ws_clients.difference_update(closed_clients)

    async def start(self) -> None:
        """Start the Dashboard web server."""
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.host, self.port)
        await site.start()
        logger.info(f"Dashboard Web UI running at http://localhost:{self.port}")

    async def stop(self) -> None:
        """Stop the Dashboard web server."""
        if self.runner:
            await self.runner.cleanup()
            logger.info("Dashboard Web UI stopped.")
