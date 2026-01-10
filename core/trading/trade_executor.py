import asyncio
import logging
from typing import Dict, List
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType, PostOrdersArgs
from py_clob_client.order_builder.constants import BUY
from core.models import MarketInfo
from config.config_new_bot import DRY_RUN

logger = logging.getLogger("TradeExecutor")


class TradeExecutor:    
    def __init__(self, client: ClobClient):
        self.client = client
        logger.info(f"TradeExecutor инициализирован (DRY_RUN={DRY_RUN})")
    
    async def warmup_market(self, market: MarketInfo) -> None:
        """Предварительная подготовка клиента для рынка.

        Создает по одному "холостому" ордеру для каждой ноги, чтобы
        py-clob-client один раз сходил за tick-size / neg-risk / fee-rate
        и закешировал эти значения до первой реальной сделки.
        Ордеры НЕ отправляются на биржу, выполняется только create_order.
        """

        try:
            loop = asyncio.get_running_loop()

            dummy_up = OrderArgs(
                token_id=market.token_id_yes,
                price=0.5,
                size=1.0,
                side=BUY,
            )

            dummy_down = OrderArgs(
                token_id=market.token_id_no,
                price=0.5,
                size=1.0,
                side=BUY,
            )

            await asyncio.gather(
                loop.run_in_executor(None, self.client.create_order, dummy_up),
                loop.run_in_executor(None, self.client.create_order, dummy_down),
            )

            logger.info(
                "Предварительная инициализация рынка завершена (warmup), slug=%s",
                getattr(market, "slug", "unknown"),
            )

        except Exception as e:
            logger.warning(f"Ошибка warmup_market для рынка {getattr(market, 'slug', 'unknown')}: {e}")

    async def execute_balanced_trade(
        self, 
        market: MarketInfo, 
        opportunity: Dict
    ) -> bool:
    
        try:
            logger.debug(
                "OPPORTUNITY | market=%s | UP=%.3f DOWN=%.3f | UPx%d=$%.2f DOWNx%d=$%.2f | TOTAL=$%.2f",
                getattr(market, "slug", "unknown"),
                float(opportunity.get("up_price", 0.0)),
                float(opportunity.get("down_price", 0.0)),
                int(opportunity.get("contracts_up", 0)),
                float(opportunity.get("bet_up_usdc", 0.0)),
                int(opportunity.get("contracts_down", 0)),
                float(opportunity.get("bet_down_usdc", 0.0)),
                float(opportunity.get("total_bet", 0.0)),
            )
            
            if DRY_RUN:
                logger.info("ТЕСТОВЫЙ РЕЖИМ - сделки не выполняются")
                return True
            else:
                return await self._execute_real_trade(market, opportunity)
                
        except Exception as e:
            logger.error(f"Ошибка выполнения сделки: {e}")
            return False
    
    async def _execute_real_trade(
        self, 
        market: MarketInfo, 
        opportunity: Dict
    ) -> bool:
        
        try:
            loop = asyncio.get_running_loop()

            adj_up_price = float(opportunity['up_price'])
            adj_down_price = float(opportunity['down_price'])

            up_args = OrderArgs(
                token_id=market.token_id_yes,
                price=adj_up_price,
                size=float(opportunity['contracts_up']),
                side=BUY,
            )

            down_args = OrderArgs(
                token_id=market.token_id_no,
                price=adj_down_price,
                size=float(opportunity['contracts_down']),
                side=BUY,
            )

            up_signed, down_signed = await asyncio.gather(
                loop.run_in_executor(None, self.client.create_order, up_args),
                loop.run_in_executor(None, self.client.create_order, down_args)
            )

            batch_orders = [
                PostOrdersArgs(order=up_signed, orderType=OrderType.GTC),
                PostOrdersArgs(order=down_signed, orderType=OrderType.GTC),
            ]

            return await self._execute_batch_orders(
                batch_orders,
                market,
                opportunity,
            )
            
        except Exception as e:
            logger.error(f"Ошибка выполнения сделки: {e}")
            return False
    
    async def _execute_batch_orders(
        self,
        orders: List[PostOrdersArgs],
        market: MarketInfo,
        opportunity: Dict
    ) -> bool:
          
            
        try:
            loop = asyncio.get_running_loop()
            results = await loop.run_in_executor(None, self.client.post_orders, orders)

            if not isinstance(results, list) or len(results) != 2:
                logger.error(f"Ожидалось 2 результата, получено: {results}")
                return False

            def _get(obj, key, default=None):
                if isinstance(obj, dict):
                    return obj.get(key, default)
                return getattr(obj, key, default)

            def _is_success(resp) -> bool:
                status = str(_get(resp, "status", "")).lower()
                order_id = _get(resp, "orderID") or _get(resp, "order_id")
                if not order_id:
                    return False
                if status in ("error", "rejected", "cancelled"):
                    return False
                return True

            up_resp, down_resp = results[0], results[1]
            up_success = _is_success(up_resp)
            down_success = _is_success(down_resp)

            if up_success and down_success:
                logger.info("\u2713 \u041f\u0430\u0440\u043d\u044b\u0439 \u0432\u0445\u043e\u0434 \u0432\u044b\u043f\u043e\u043b\u043d\u0435\u043d \u0443\u0441\u043f\u0435\u0448\u043d\u043e (BATCH)")
                logger.info(
                    f"  UP: {opportunity['contracts_up']} контрактов по ${opportunity['up_price']:.3f}"
                )
                logger.info(
                    f"  DOWN: {opportunity['contracts_down']} контрактов по ${opportunity['down_price']:.3f}"
                )
                return True

            if up_success or down_success:
                logger.warning("Частичное исполнение batch-сделки - пробуем откатить ордера")
                await self._rollback_partial_fill(results)
            else:
                logger.warning("Неуспешное исполнение batch-сделки - оба ордера отклонены/отменены")

            return False
                
        except Exception as e:
            logger.error(f"Ошибка batch orders: {e}")
            return False

    async def _rollback_partial_fill(self, results: List) -> None:
        logger.info("Откатываем частично исполненные ордера...")

        for i, result in enumerate(results):
            if isinstance(result, dict):
                status = str(result.get("status", "")).lower()
                order_id = result.get("orderID") or result.get("order_id")
            else:
                status = str(getattr(result, "status", "")).lower()
                order_id = getattr(result, "orderID", None) or getattr(result, "order_id", None)

            if not order_id or status in ("cancelled", "error", "rejected"):
                continue

            side = "UP" if i == 0 else "DOWN"
            logger.info(f"Отменяем {side} ордер: {order_id}")
            await self._cancel_order(order_id)

    async def _cancel_order(self, order_id: str) -> bool:
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self.client.cancel, order_id)
            logger.info(f"Ордер {order_id} отменен")
            return True
        except Exception as e:
            logger.error(f"Ошибка отмены ордера {order_id}: {e}")
            return False
