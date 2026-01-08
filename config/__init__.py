"""
Конфигурация для сбалансированного арбитражного бота.
"""

from .config_new_bot import *

__all__ = [
    'BALANCE_PERCENT_PER_TRADE',
    'MIN_ARBITRAGE_THRESHOLD',
    'MAX_POSITIONS_SIMULTANEOUSLY',
    'SCAN_INTERVAL_SECONDS',
    'MONITORING_DURATION_MINUTES'
]
