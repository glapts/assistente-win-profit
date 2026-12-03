"""
feeds/profit_dll_feed.py
========================================================================================
Conector de Mercado em Tempo Real via Nelogica ProfitDLL (substitui Excel/DDE).
Herda de BaseMarketFeed, agrega candles determinísticos de 1 minuto a partir de
negócios tick-a-tick (com volume e agressão reais) e mantém monitor de saúde com
reconexão automática após 5 segundos em caso de falha ou congelamento da DLL.
========================================================================================
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dt_time
from typing import Callable, Dict, Iterable, List, Optional

from core.contract import TZ_BRASILIA
from core.models import AggressorSide, BookLevel, BookSnapshot, Candle, Trade
from feeds.base_feed import BaseMarketFeed, FeedConnectionStatus
from feeds.profit_dll_types import TTradeType
from feeds.profit_dll_wrapper import (
    DLLTradeEvent,
    ProfitDLLWrapper,
    TARGET_ASSETS,
    TickerMarketState,
    resolve_exchange,
)

logger = logging.getLogger(__name__)


def default_open_cutoff_for_ticker(ticker: str) -> dt_time:
    """Retorna horário padrão pós-leilão: 09:03 para BM&F (F) e 10:00 para Ações (B)."""
    if resolve_exchange(ticker) == "F":
        return dt_time(9, 3)
    return dt_time(10, 0)


class ProfitDLLFeed(BaseMarketFeed):
    """
    Feed oficial em tempo real via ProfitDLL (ctypes).
    Compatível com a interface BaseMarketFeed e multi-ativos (10 ativos alvo).
    """

    def __init__(
        self,
        wrapper: Optional[ProfitDLLWrapper] = None,
        dll_path: Optional[str] = None,
        activation_key: Optional[str] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        routing_mode: bool = False,
        skip_auth: bool = False,
        market_open_time: Optional[dt_time] = None,
        ignore_auction_trades: bool = True,
        watchdog_timeout_seconds: float = 15.0,
        enable_watchdog: bool = True,
    ):
        super().__init__(source_name="Nelogica ProfitPro (ProfitDLL)")
        self.wrapper = wrapper or ProfitDLLWrapper(
            dll_path=dll_path,
            activation_key=activation_key,
            user=user,
            password=password,
            routing_mode=routing_mode,
            skip_auth=skip_auth,
        )
        self.user_market_open_time = market_open_time
        self.ignore_auction_trades = ignore_auction_trades
        self.watchdog_timeout_seconds = watchdog_timeout_seconds
        self.enable_watchdog = enable_watchdog

        self.on_symbol_candle_callback: Optional[Callable[[str, Candle], None]] = None

        self._lock = threading.RLock()
        self._subscribed_symbols: List[str] = []
        self._active_1m_candles: Dict[str, Candle] = {}
        self._current_minute_tags: Dict[str, int] = {}

        self._running = False
        self._watchdog_thread: Optional[threading.Thread] = None

        self.wrapper.on_trade_event = self._handle_dll_trade
        self.wrapper.on_book_update = self._handle_dll_book
        self.wrapper.on_state_change = self._handle_dll_state

    def set_symbol_candle_callback(self, callback: Callable[[str, Candle], None]) -> None:
        """Callback multi-ativo que informa (ticker, candle_1m_fechado)."""
        self.on_symbol_candle_callback = callback

    def connect(self) -> bool:
        self.health.status = FeedConnectionStatus.CONNECTING
        ok = self.wrapper.connect()
        if not ok:
            self.health.connected = False
            self.health.status = FeedConnectionStatus.DISCONNECTED
            self.health.error_message = self.wrapper.last_error
            return False

        self.health.connected = True
        self.health.status = FeedConnectionStatus.CONNECTED
        self.health.is_flow_available = True
        self.health.is_book_available = True
        self.health.error_message = ""
        self.health.last_received_time = datetime.now(TZ_BRASILIA)

        if self.enable_watchdog:
            self._start_watchdog()
        return True

    def disconnect(self):
        self._running = False
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            self._watchdog_thread.join(timeout=2.0)
        self._flush_all_candles()
        self.wrapper.disconnect()
        self.health.connected = False
        self.health.status = FeedConnectionStatus.DISCONNECTED

    def subscribe_symbol(self, symbol: str) -> bool:
        sym = (symbol or "").strip().upper()
        if not sym:
            return False
        ok = self.wrapper.subscribe_ticker(sym)
        with self._lock:
            if sym not in self._subscribed_symbols:
                self._subscribed_symbols.append(sym)
        return ok

    def subscribe_symbols(self, symbols: Iterable[str] = TARGET_ASSETS) -> Dict[str, bool]:
        """Inscreve lista de ativos alvo simultaneamente na ProfitDLL."""
        results: Dict[str, bool] = {}
        for sym in symbols:
            results[sym] = self.subscribe_symbol(sym)
        return results

    # Atalhos diretos conforme PROJECT_SPEC.md
    def GetLastPrice(self, ticker: str) -> Optional[float]:
        return self.wrapper.GetLastPrice(ticker)

    def GetBid(self, ticker: str) -> Optional[float]:
        return self.wrapper.GetBid(ticker)

    def GetAsk(self, ticker: str) -> Optional[float]:
        return self.wrapper.GetAsk(ticker)

    def GetVolume(self, ticker: str) -> float:
        return self.wrapper.GetVolume(ticker)

    def _handle_dll_state(self, conn_type: int, result: int) -> None:
        if self.wrapper.market_connected and not self.wrapper.health_frozen:
            self.health.connected = True
            self.health.status = FeedConnectionStatus.CONNECTED
            self.health.error_message = ""
        elif conn_type == 2 and result not in (4, 5, 6):
            self.health.connected = False
            self.health.status = FeedConnectionStatus.DEGRADED
            self.health.error_message = f"Market Data desconectado (código={result})"

    def _handle_dll_book(self, state: TickerMarketState) -> None:
        now = state.last_update or datetime.now(TZ_BRASILIA)
        self.health.last_received_time = now
        self.health.is_book_available = True
        if self.on_book_callback and state.bid is not None and state.ask is not None:
            snap = BookSnapshot(
                timestamp=now,
                bids=[BookLevel(price=state.bid, quantity=max(0, state.bid_qty))],
                asks=[BookLevel(price=state.ask, quantity=max(0, state.ask_qty))],
            )
            self.on_book_callback(snap)

    def _handle_dll_trade(self, ev: DLLTradeEvent) -> None:
        if ev.is_edit:
            return
        if self.ignore_auction_trades and ev.trade_type == int(TTradeType.Auction):
            return

        ts = ev.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=TZ_BRASILIA)

        open_cutoff = self.user_market_open_time or default_open_cutoff_for_ticker(ev.ticker)
        if ts.time() < open_cutoff:
            return

        self.health.last_event_time = ts
        now_recv = datetime.now(TZ_BRASILIA)
        self.health.last_received_time = now_recv
        # Só calcula latência de relógio se o evento pertencer ao pregão corrente (evita falso stale em replay histórico)
        if abs((now_recv - ts).total_seconds()) < 3600.0:
            self.health.latency_ms = max(0.0, (now_recv - ts).total_seconds() * 1000.0)
        else:
            self.health.latency_ms = 0.5
        self.health.is_flow_available = True

        aggr_enum = (
            AggressorSide.BUY
            if ev.aggressor == "BUY"
            else AggressorSide.SELL
            if ev.aggressor == "SELL"
            else AggressorSide.UNDEFINED
        )
        buy_qty = float(ev.quantity) if aggr_enum == AggressorSide.BUY else 0.0
        sell_qty = float(ev.quantity) if aggr_enum == AggressorSide.SELL else 0.0

        if self.on_trade_callback:
            self.on_trade_callback(
                Trade(
                    trade_id=str(ev.trade_number or 0),
                    timestamp=ts,
                    price=ev.price,
                    quantity=ev.quantity,
                    aggressor=aggr_enum,
                    broker_buyer=str(ev.buy_agent) if ev.buy_agent else None,
                    broker_seller=str(ev.sell_agent) if ev.sell_agent else None,
                )
            )

        min_tag = ts.hour * 60 + ts.minute
        closed_candle: Optional[Candle] = None

        with self._lock:
            prev_tag = self._current_minute_tags.get(ev.ticker)
            active = self._active_1m_candles.get(ev.ticker)

            if prev_tag is None or active is None:
                self._current_minute_tags[ev.ticker] = min_tag
                self._active_1m_candles[ev.ticker] = Candle(
                    timeframe=1,
                    open_time=ts.replace(second=0, microsecond=0),
                    close_time=ts,
                    open=ev.price,
                    high=ev.price,
                    low=ev.price,
                    close=ev.price,
                    volume=float(ev.quantity),
                    trades_count=1,
                    buy_volume=buy_qty,
                    sell_volume=sell_qty,
                    is_closed=False,
                )
            elif min_tag != prev_tag:
                active.is_closed = True
                closed_candle = active
                self._current_minute_tags[ev.ticker] = min_tag
                self._active_1m_candles[ev.ticker] = Candle(
                    timeframe=1,
                    open_time=ts.replace(second=0, microsecond=0),
                    close_time=ts,
                    open=ev.price,
                    high=ev.price,
                    low=ev.price,
                    close=ev.price,
                    volume=float(ev.quantity),
                    trades_count=1,
                    buy_volume=buy_qty,
                    sell_volume=sell_qty,
                    is_closed=False,
                )
            else:
                active.high = max(active.high, ev.price)
                active.low = min(active.low, ev.price)
                active.close = ev.price
                active.close_time = ts
                active.volume += float(ev.quantity)
                active.buy_volume += buy_qty
                active.sell_volume += sell_qty
                active.trades_count += 1

        if closed_candle is not None:
            self._dispatch_closed_candle(ev.ticker, closed_candle)

    def flush_stale_minutes(self, now: Optional[datetime] = None) -> List[tuple]:
        """Fecha barras de 1m cujo minuto já virou no relógio (útil em ativos menos líquidos)."""
        ref = now or datetime.now(TZ_BRASILIA)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=TZ_BRASILIA)
        cur_tag = ref.hour * 60 + ref.minute
        closed_list: List[tuple] = []

        with self._lock:
            for sym, prev_tag in list(self._current_minute_tags.items()):
                if cur_tag != prev_tag:
                    candle = self._active_1m_candles.pop(sym, None)
                    self._current_minute_tags.pop(sym, None)
                    if candle is not None:
                        candle.is_closed = True
                        closed_list.append((sym, candle))

        for sym, candle in closed_list:
            self._dispatch_closed_candle(sym, candle)
        return closed_list

    def _flush_all_candles(self) -> None:
        with self._lock:
            items = list(self._active_1m_candles.items())
            self._active_1m_candles.clear()
            self._current_minute_tags.clear()
        for sym, candle in items:
            candle.is_closed = True
            self._dispatch_closed_candle(sym, candle)

    def _dispatch_closed_candle(self, ticker: str, candle: Candle) -> None:
        if self.on_symbol_candle_callback:
            try:
                self.on_symbol_candle_callback(ticker, candle)
            except Exception as exc:
                logger.warning("Erro em on_symbol_candle_callback(%s): %s", ticker, exc)
        if self.on_candle_callback:
            try:
                self.on_candle_callback(candle)
            except Exception as exc:
                logger.warning("Erro em on_candle_callback(%s): %s", ticker, exc)

    def _start_watchdog(self) -> None:
        if self._running:
            return
        self._running = True
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="ProfitDLLWatchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _watchdog_loop(self) -> None:
        while self._running:
            try:
                now = datetime.now(TZ_BRASILIA)
                self.flush_stale_minutes(now)

                ok, reason = self.wrapper.check_health()
                stale = False
                if self.wrapper.last_callback_time is not None:
                    delta = (now - self.wrapper.last_callback_time).total_seconds()
                    # Fora de pregão pode não haver negócios, mas congelamento interno (Frozen) sempre dispara reconexão
                    if self.wrapper.health_frozen and delta > self.watchdog_timeout_seconds:
                        stale = True

                if not ok or stale:
                    self.health.connected = False
                    self.health.status = FeedConnectionStatus.RECONNECTING
                    self.health.error_message = reason
                    reconnected = self.wrapper.reconnect_with_backoff(self._subscribed_symbols)
                    if reconnected:
                        self.health.connected = True
                        self.health.status = FeedConnectionStatus.CONNECTED
                        self.health.error_message = ""
            except Exception as exc:
                logger.error("Erro no watchdog da ProfitDLL: %s", exc)
            time.sleep(0.25)
