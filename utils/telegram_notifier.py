import asyncio
import aiohttp
import logging
from typing import Optional
from datetime import datetime

logger = logging.getLogger("TelegramNotifier")


class TelegramNotifier:    
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.enabled = bool(token and chat_id)
        self._queue = asyncio.Queue()
        self._task = None
        
        if not self.enabled:
            logger.warning("Telegram notifications disabled (no token/chat_id)")
    
    async def start(self):
        print(f"[TG] Starting notifier, enabled={self.enabled}")
        if self.enabled:
            self._task = asyncio.create_task(self._sender_loop())
            print("[TG] Telegram notifier started")
    
    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
    
    async def _sender_loop(self):
        while True:
            try:
                message = await self._queue.get()
                await self._send(message)
                await asyncio.sleep(0.5)  # Rate limiting
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Telegram sender error: {e}")
                await asyncio.sleep(5)
    
    async def _send(self, text: str) -> bool:
        if not self.enabled:
            return False
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{self.base_url}/sendMessage",
                    json={
                        "chat_id": self.chat_id,
                        "text": text,
                        "parse_mode": "HTML"
                    },
                    timeout=aiohttp.ClientTimeout(total=10)
                ) as resp:
                    if resp.status == 200:
                        return True
                    else:
                        logger.error(f"Telegram API error: {resp.status}")
                        return False
        except Exception as e:
            logger.error(f"Telegram send error: {e}")
            return False
    
    def notify(self, message: str):
        if self.enabled:
            self._queue.put_nowait(message)
        
    def notify_startup(self, mode: str, assets: list):
        self.notify(
            f"<b>Smart Gabagool Started</b>\n"
            f"Mode: {mode}\n"
            f"Assets: {', '.join(assets).upper()}"
        )
    
    def notify_new_market(self, slug: str, ttl_seconds: float):
        ttl_min = int(ttl_seconds // 60)
        ttl_sec = int(ttl_seconds % 60)
        self.notify(
            f"<b>New Market</b>\n"
            f"{slug}\n"
            f"TTL: {ttl_min}m {ttl_sec}s"
        )
    
    def notify_trade(self, side: str, price: float, qty: float, pair_cost: float, profit: float):
        self.notify(
            f"<b>Trade</b>: BUY {side}\n"
            f"Price: ${price:.4f}\n"
            f"Qty: {qty:.1f}\n"
            f"Pair cost: {pair_cost:.4f}\n"
            f"Locked profit: ${profit:.2f}"
        )
    
    def notify_market_end(self, slug: str, trades: int, profit: float, qty_yes: float, qty_no: float, 
                          btc_start: float = None, btc_end: float = None):
        btc_info = ""
        if btc_start and btc_end:
            change = ((btc_end - btc_start) / btc_start) * 100
            direction = "UP" if change > 0 else "DOWN"
            btc_info = f"\nBTC: ${btc_start:.0f} -> ${btc_end:.0f} ({direction} {abs(change):.2f}%)"
        
        self.notify(
            f"<b>Market Ended</b>\n"
            f"{slug}\n"
            f"Trades: {trades}\n"
            f"Position: YES={qty_yes:.1f}, NO={qty_no:.1f}{btc_info}\n"
            f"<b>Profit: ${profit:.2f}</b>"
        )
    
    def notify_error(self, error: str):
        self.notify(f"<b>ERROR</b>\n{error}")
    
    def notify_daily_summary(self, date: str, markets: int, trades: int, profit: float):
        self.notify(
            f"<b>Daily Summary - {date}</b>\n"
            f"Markets: {markets}\n"
            f"Trades: {trades}\n"
            f"<b>Total Profit: ${profit:.2f}</b>"
        )


_notifier: Optional[TelegramNotifier] = None


def init_notifier(token: str, chat_id: str) -> TelegramNotifier:
    global _notifier
    _notifier = TelegramNotifier(token, chat_id)
    return _notifier


def get_notifier() -> Optional[TelegramNotifier]:
    return _notifier
