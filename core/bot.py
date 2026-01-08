import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

import aiohttp
from config.config_new_bot import (
    ASSETS,
    BALANCE_PERCENT_PER_TRADE,
    CLOB_API,
    DRY_RUN,
    MIN_ARBITRAGE_THRESHOLD,
    MIN_CONTRACTS,
    MIN_SUM_PROBABILITY,
    MONITORING_DURATION_MINUTES,
    POLYGON,
    POLYMARKET_PROXY,
    PRIVATE_KEY,
    SCAN_INTERVAL_SECONDS
)
from core.data.price_fetcher import PriceFetcher
from core.market import MarketDiscovery, MarketSessionRunner
from core.trading.arbitrage_calculator import ArbitrageCalculator
from core.trading.state_manager import StateManager
from core.trading.trade_logger import TradeLogger
from core.trading.balance_watcher import BalanceWatcher, fetch_effective_balance_sync
from utils.telegram_notifier import init_notifier, get_notifier
from core.trading.trade_executor import TradeExecutor
from py_clob_client import ClobClient

try:  # Web3 опционален, бот работает и без него
    from web3 import Web3
except ImportError:  # pragma: no cover
    Web3 = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("BalancedArbitrageBot")


class BalancedArbitrageBot:
    def __init__(self):
        self.client: Optional[ClobClient] = None
        self.market_discovery = MarketDiscovery(ASSETS)
        self.price_fetcher = PriceFetcher()
        
        # В тестовом режиме всегда используем бумажный баланс,
        # в реальном — пробуем прочитать on-chain USDC с fallback на PAPER_BALANCE
        balance = self._init_starting_balance()
        self.calculator = ArbitrageCalculator(
            deposit_balance=balance,
            balance_percent_per_trade=float(BALANCE_PERCENT_PER_TRADE),
            min_arbitrage_threshold=float(MIN_ARBITRAGE_THRESHOLD),
            min_sum_probability=float(MIN_SUM_PROBABILITY),
            min_contracts=int(MIN_CONTRACTS),
        )
        self.state_manager = StateManager(balance)
        self.trade_logger = TradeLogger()
        # Executor создаём только после инициализации клиента
        self.executor: Optional[TradeExecutor] = None
        # Вотчер баланса (в реальном режиме)
        self.balance_watcher: Optional[BalanceWatcher] = None
        
        telegram_token = os.getenv('TELEGRAM_BOT_TOKEN', '')
        telegram_chat_id = os.getenv('TELEGRAM_CHAT_ID', '')
        self.notifier = init_notifier(telegram_token, telegram_chat_id)
        
    def _init_starting_balance(self) -> float:
        balance = fetch_effective_balance_sync()
        logger.info(f"Стартовый баланс: ${balance:.2f}")
        return balance
    
    async def initialize_client(self) -> bool:
        try:
            if DRY_RUN:
                logger.info("ТЕСТОВЫЙ РЕЖИМ - клиент Polymarket не создается")
                self.client = None
                return True
            
            if not PRIVATE_KEY or not POLYMARKET_PROXY:
                logger.error("Не найдены PRIVATE_KEY или POLYMARKET_PROXY")
                return False
            
            self.client = ClobClient(
                host=CLOB_API,
                key=PRIVATE_KEY,
                chain_id=POLYGON,
                signature_type=2,
                funder=POLYMARKET_PROXY
            )
            
            try:
                if hasattr(self.client, "create_or_derive_api_creds"):
                    creds = self.client.create_or_derive_api_creds()
                else:
                    try:
                        creds = self.client.create_api_key()
                    except Exception:
                        creds = self.client.derive_api_key()
                self.client.set_api_creds(creds)
            except Exception as e:
                logger.error(f"Ошибка инициализации API credentials: {e}")
                return False
            
            # Инициализируем executor только когда есть рабочий client
            self.executor = TradeExecutor(self.client)
            return True
            
        except Exception as e:
            logger.error(f"Ошибка инициализации клиента: {e}")
            return False
    
    async def run(self):
        try:
            # Запуск Telegram notifier
            if self.notifier:
                await self.notifier.start()
                self.notifier.notify_startup(
                    mode="ТЕСТОВЫЙ" if DRY_RUN else "РЕАЛЬНЫЙ",
                    assets=ASSETS
                )
            
            if not await self.initialize_client():
                logger.error("Не удалось инициализировать клиент")
                return
            
            # В реальном режиме запускаем асинхронный вотчер баланса
            if not DRY_RUN:
                self.balance_watcher = BalanceWatcher(
                    state_manager=self.state_manager,
                    calculator=self.calculator,
                )
                asyncio.create_task(self.balance_watcher.run())
            
            logger.info("=" * 80)
            logger.info("БОТ ЗАПУЩЕН")
            logger.info(f"Режим: {'ТЕСТОВЫЙ' if DRY_RUN else 'РЕАЛЬНЫЙ'}")
            logger.info(f"Депозит: ${self.state_manager.balance:.2f}")
            logger.info(f"Активы: {', '.join(ASSETS)}")
            logger.info("=" * 80)
            
            while True:
                try:
                    market = await self.market_discovery.find_active_market()
                    
                    if market:
                        logger.info(f"\n{'=' * 80}")
                        logger.info(f"НАЙДЕН РЫНОК: {market.question}")
                        logger.info(f"{'=' * 80}")
                        
                        # Уведомление о новом рынке
                        if self.notifier:
                            ttl = MONITORING_DURATION_MINUTES * 60
                            self.notifier.notify_new_market(market.slug, ttl)
                        
                        # Перед каждой новой 15-минуткой в реальном режиме обновляем баланс с ончейна
                        if not DRY_RUN:
                            self._refresh_balance_before_market()

                        # Мониторинг и торговля по рынку в отдельном помощнике
                        session_runner = MarketSessionRunner(
                            state_manager=self.state_manager,
                            price_fetcher=self.price_fetcher,
                            calculator=self.calculator,
                            trade_logger=self.trade_logger,
                            notifier=self.notifier,
                            executor=self.executor,
                        )
                        await session_runner.run(market)
                    else:
                        logger.info("Активный рынок не найден, ожидание...")
                        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
                
                except KeyboardInterrupt:
                    logger.info("\nОстановка бота...")
                    break
                except Exception as e:
                    logger.error(f"Ошибка в главном цикле: {e}")
                    if self.notifier:
                        self.notifier.notify_error(str(e))
                    await asyncio.sleep(10)
        
        finally:
            if self.notifier:
                await self.notifier.stop()

    def _refresh_balance_before_market(self) -> None:
        if DRY_RUN:
            return

        new_balance = fetch_effective_balance_sync()
        self.state_manager.initial_balance = new_balance
        self.state_manager.balance = new_balance

        self.calculator.deposit_balance = new_balance

        logger.info(f"Обновлён стартовый баланс перед новой сессией: ${new_balance:.2f}")
