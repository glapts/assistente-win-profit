"""
core/harness/scalper_dll_bridge.py
========================================================================================
Camada de integração (Bridge) entre ProfitDLLFeed, DataQualityFilter e ScalperGlaucio.

REGRA DE OURO:
  - NÃO altera a lógica interna de `core/smc/scalper_glaucio.py`.
  - Substitui apenas a coleta de dados DDE/Excel pela ProfitDLL.
  - Aplica filtros externos de qualidade de dados (Bid/Ask, Spread, Volume e
    Volatilidade) antes de confirmar/encaminhar o sinal ao GerenciadorDeOrdens.
========================================================================================
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, time as dt_time
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core.contract import TZ_BRASILIA
from core.harness.data_quality_filter import (
    DataQualityConfig,
    DataQualityDecision,
    DataQualityFilter,
)
from core.models import Candle
from core.smc.scalper_glaucio import ScalperGlaucio, ScalperSignal
from feeds.profit_dll_feed import ProfitDLLFeed
from feeds.profit_dll_wrapper import TARGET_ASSETS

logger = logging.getLogger(__name__)


@dataclass
class FilteredSignalResult:
    """Resultado completo do processamento de um sinal do ScalperGlaucio via DLL."""
    ticker: str
    signal: ScalperSignal
    candle: Candle
    quality: DataQualityDecision


class ScalperDLLBridge:
    """
    Orquestra a leitura em tempo real via ProfitDLL para os ativos alvo,
    alimenta instâncias intocadas de `ScalperGlaucio` no fechamento de 1m e
    aplica `DataQualityFilter` antes de acionar callbacks de execução/persistência.
    """

    def __init__(
        self,
        feed: ProfitDLLFeed,
        strategy_tickers: Iterable[str] = ("WINZ26",),
        watch_tickers: Iterable[str] = TARGET_ASSETS,
        quality_filter: Optional[DataQualityFilter] = None,
        filter_trend: bool = True,
        beep_on_signal: bool = False,
        market_open_time: Optional[dt_time] = dt_time(9, 3),
        on_approved_signal: Optional[Callable[[FilteredSignalResult], None]] = None,
        on_rejected_signal: Optional[Callable[[FilteredSignalResult], None]] = None,
    ):
        self.feed = feed
        self.strategy_tickers = tuple((t or "").strip().upper() for t in strategy_tickers if t)
        self.watch_tickers = tuple(dict.fromkeys([*(t.strip().upper() for t in watch_tickers if t), *self.strategy_tickers]))
        self.quality_filter = quality_filter or DataQualityFilter(DataQualityConfig())
        self.on_approved_signal = on_approved_signal
        self.on_rejected_signal = on_rejected_signal

        # Instâncias oficiais e intocadas de ScalperGlaucio (parâmetros originais 5.0 / 100.0 / 150.0)
        self.strategies: Dict[str, ScalperGlaucio] = {
            ticker: ScalperGlaucio(
                min_gap_pts=5.0,
                target_pts=100.0,
                stop_pts=150.0,
                filter_trend=filter_trend,
                beep_on_signal=beep_on_signal,
                on_signal_callback=None,
                market_open_time=market_open_time,
            )
            for ticker in self.strategy_tickers
        }

        self.approved_history: List[FilteredSignalResult] = []
        self.rejected_history: List[FilteredSignalResult] = []

        self.feed.set_symbol_candle_callback(self.on_symbol_candle_closed)

    def start(self) -> Dict[str, bool]:
        """Conecta na ProfitDLL e inscreve todos os ativos alvo."""
        if not self.feed.connect():
            raise ConnectionError(f"Falha ao conectar na ProfitDLL: {self.feed.health.error_message}")
        return self.feed.subscribe_symbols(self.watch_tickers)

    def stop(self) -> None:
        """Encerra conexão com a ProfitDLL."""
        self.feed.disconnect()

    def on_symbol_candle_closed(self, ticker: str, candle: Candle) -> List[FilteredSignalResult]:
        """
        Processa candle 1m fechado proveniente da ProfitDLL.
        1. Atualiza métricas de volatilidade (ATR) no DataQualityFilter.
        2. Alimenta o ScalperGlaucio sem alterar suas regras originais.
        3. Valida cada sinal emitido com Bid/Ask, Spread, Volume e Volatilidade da DLL.
        """
        sym = (ticker or "").strip().upper()
        self.quality_filter.update_candle(sym, candle)

        scalper = self.strategies.get(sym)
        if scalper is None:
            return []

        raw_signals = scalper.on_candle_closed(
            timestamp=candle.open_time,
            open_price=candle.open,
            high_price=candle.high,
            low_price=candle.low,
            close_price=candle.close,
            volume=candle.volume,
        )
        if not raw_signals:
            return []

        snap = self.feed.wrapper.get_quote_snapshot(sym)
        bid = snap.bid if snap else self.feed.GetBid(sym)
        ask = snap.ask if snap else self.feed.GetAsk(sym)
        session_vol = self.feed.GetVolume(sym)
        last_update = snap.last_update if snap else candle.close_time

        results: List[FilteredSignalResult] = []
        ref_now = max(candle.close_time, last_update) if last_update else candle.close_time
        for sig in raw_signals:
            decision = self.quality_filter.evaluate(
                ticker=sym,
                candle=candle,
                bid=bid,
                ask=ask,
                session_volume=session_vol,
                last_update=last_update,
                feed_health=self.feed.get_health(),
                now=ref_now,
            )
            item = FilteredSignalResult(ticker=sym, signal=sig, candle=candle, quality=decision)
            results.append(item)

            if decision.approved:
                self.approved_history.append(item)
                if self.on_approved_signal:
                    self.on_approved_signal(item)
            else:
                self.rejected_history.append(item)
                logger.info(
                    "[DLL_QUALITY_FILTER] Sinal bloqueado em %s (%s): %s",
                    sym,
                    sig.direction,
                    "; ".join(decision.reasons),
                )
                if self.on_rejected_signal:
                    self.on_rejected_signal(item)

        return results

    def get_quotes_table(self) -> Dict[str, Tuple[Optional[float], Optional[float], Optional[float], float]]:
        """Retorna mapa {ticker: (last, bid, ask, volume)} dos ativos monitorados."""
        return {
            sym: (
                self.feed.GetLastPrice(sym),
                self.feed.GetBid(sym),
                self.feed.GetAsk(sym),
                self.feed.GetVolume(sym),
            )
            for sym in self.watch_tickers
        }

    def run_forever(self, status_interval_seconds: float = 30.0) -> None:
        """Loop principal de leitura contínua via ProfitDLL substituindo Excel/DDE."""
        self.start()
        last_status = time.monotonic()
        try:
            while True:
                now_mono = time.monotonic()
                if now_mono - last_status >= status_interval_seconds:
                    health = self.feed.get_health()
                    logger.info(
                        "[ProfitDLL] Status=%s | Aprovados=%d | Filtrados=%d",
                        health.status.value,
                        len(self.approved_history),
                        len(self.rejected_history),
                    )
                    last_status = now_mono
                time.sleep(0.5)
        except KeyboardInterrupt:
            logger.info("Encerrando loop ProfitDLL por interrupção do usuário.")
        finally:
            self.stop()
