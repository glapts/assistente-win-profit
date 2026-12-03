"""
feeds/profit_dll_wrapper.py
========================================================================================
Wrapper Python (ctypes) para integração direta com a ProfitDLL (Nelogica).
Implementa resolução automática da DLL, inicialização Market Data / Login,
inscrição de ativos B3/BMF, cache thread-safe de cotações e interface compatível
com PROJECT_SPEC.md:
  - GetLastPrice(ticker)
  - GetBid(ticker)
  - GetAsk(ticker)
  - GetVolume(ticker)
Inclui tratamento de falhas e reconexão automática após 5 segundos.
========================================================================================
"""

from __future__ import annotations

import logging
import os
import platform
import threading
import time
from ctypes import POINTER, WinDLL, byref, c_int, c_int64, c_double, c_size_t, c_ubyte, c_uint, c_wchar_p, cast
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from core.contract import TZ_BRASILIA
from feeds.profit_dll_types import (
    NL_OK,
    SystemTime,
    TC_IS_EDIT,
    TC_LAST_PACKET,
    TConnectorAssetIdentifier,
    TConnectorPriceGroup,
    TConnectorTrade,
    TConnectorTradeCallback,
    THealthCallback,
    TInvalidTickerCallback,
    TNewDailyCallback,
    TNewTradeCallback,
    TProgressCallback,
    TStateCallback,
    TSystemHealthState,
    TTinyBookCallback,
    TTradeType,
    nresult_to_string,
)

logger = logging.getLogger(__name__)

# Ativos alvo declarados em PROJECT_SPEC.md
TARGET_ASSETS: Tuple[str, ...] = (
    "DI1F29",
    "DI1F31",
    "ITUB4",
    "PETR4",
    "VALE3",
    "WDOFUT",
    "WDOZ26",
    "WINFUT",
    "WINZ26",
    "WSPZ26",
)

# Prefixos de derivativos/futuros negociados na BM&F ("F") na ProfitDLL
BMF_PREFIXES = ("WIN", "WDO", "IND", "DOL", "WSP", "ISP", "DI1", "BGI", "CCM", "ICF", "BIT")


def resolve_exchange(ticker: str) -> str:
    """
    Retorna o código de bolsa exigido pela ProfitDLL ('F' para BM&F/Futuros, 'B' para Bovespa/Ações).
    Baseado nas constantes oficiais do manual: gc_bvBovespa='B', gc_bvBMF='F'.
    """
    sym = (ticker or "").strip().upper()
    if sym.startswith(BMF_PREFIXES):
        return "F"
    return "B"


def find_profit_dll(explicit_path: Optional[str] = None) -> Optional[str]:
    """Localiza o binário ProfitDLL.dll / profit.dll compatível com a arquitetura Python."""
    candidates: List[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))

    env_path = os.environ.get("PROFIT_DLL_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path))

    is_64 = platform.architecture()[0] == "64bit"
    arch_dir = "Win64" if is_64 else "Win32"
    project_root = Path(__file__).resolve().parent.parent
    user_home = Path.home()

    for name in ("ProfitDLL.dll", "profit.dll", "ProfitDLL64.dll"):
        candidates.extend([
            project_root / name,
            project_root / "bin" / name,
            project_root / "dlls" / name,
            project_root / "dlls" / arch_dir / name,
            project_root / "ProfitDLL_package_inspect" / "DLLs" / arch_dir / name,
            project_root / "ProfitDLL_package_inspect" / "bin" / arch_dir / "Example" / name,
            user_home / "Downloads" / "ProfitDLL_package_inspect" / "DLLs" / arch_dir / name,
            user_home / "Downloads" / "ProfitDLL_package_inspect" / "bin" / arch_dir / "Example" / name,
            user_home / "Downloads" / "ProfitDLL" / "DLLs" / arch_dir / name,
            user_home / "AppData" / "Roaming" / "Nelogica" / "Profit" / name,
        ])

    for p in candidates:
        if p.is_file():
            return str(p)
    return None


@dataclass
class TickerMarketState:
    """Estado em memória em tempo real mantido pelos callbacks da ProfitDLL."""
    ticker: str
    exchange: str
    last_price: Optional[float] = None
    bid: Optional[float] = None
    bid_qty: int = 0
    ask: Optional[float] = None
    ask_qty: int = 0
    session_volume: float = 0.0
    session_qty: int = 0
    day_open: Optional[float] = None
    day_high: Optional[float] = None
    day_low: Optional[float] = None
    last_trade_qty: int = 0
    last_aggressor: str = "UNDEFINED"
    last_update: Optional[datetime] = None
    daily_update: Optional[datetime] = None


@dataclass
class DLLTradeEvent:
    """Evento normalizado de negócio recebido via ProfitDLL."""
    ticker: str
    exchange: str
    timestamp: datetime
    price: float
    quantity: int
    volume: float
    trade_type: int
    aggressor: str
    buy_agent: int = 0
    sell_agent: int = 0
    trade_number: int = 0
    is_edit: bool = False


class ProfitDLLWrapper:
    """
    Wrapper Python (ctypes) de alta confiabilidade para a Nelogica ProfitDLL.

    Mantém referências fortes dos callbacks WINFUNCTYPE para impedir coleta pelo GC,
    protege leituras concorrentes com RLock e implementa reconexão automática com
    backoff de 5 segundos quando a DLL não responde ou perde conexão.
    """

    RECONNECT_DELAY_SECONDS = 5.0

    def __init__(
        self,
        dll_path: Optional[str] = None,
        activation_key: Optional[str] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        routing_mode: bool = False,
        skip_auth: bool = False,
        dll_loader: Optional[Callable[[str], object]] = None,
    ):
        self.dll_path = dll_path or find_profit_dll()
        self.activation_key = activation_key if activation_key is not None else os.environ.get("PROFIT_ACTIVATION_KEY", "")
        self.user = user if user is not None else os.environ.get("PROFIT_USER", "")
        self.password = password if password is not None else os.environ.get("PROFIT_PASSWORD", "")
        self.routing_mode = routing_mode
        self.skip_auth = skip_auth
        self._dll_loader = dll_loader

        self._dll = None
        self.dll_loaded = False
        self._dll_dir_handle = None
        self._lock = threading.RLock()

        # Estados de conexão atualizados por StateCallback
        self.login_connected = False
        self.market_connected = False
        self.activation_ok = False
        self.broker_connected = False
        self.initialized = False
        self.health_frozen = False
        self.last_error: str = ""
        self.last_callback_time: Optional[datetime] = None
        self._last_reconnect_attempt: float = 0.0
        self._last_state_codes: Dict[int, int] = {}

        self._states: Dict[str, TickerMarketState] = {}
        self._subscribed: Dict[str, str] = {}

        # Hooks opcionais consumidos pelo ProfitDLLFeed
        self.on_trade_event: Optional[Callable[[DLLTradeEvent], None]] = None
        self.on_book_update: Optional[Callable[[TickerMarketState], None]] = None
        self.on_state_change: Optional[Callable[[int, int], None]] = None

        # Eventos de histórico (GetHistoryTrades / SetHistoryTradeCallbackV2)
        self._history_lock = threading.RLock()
        self._history_events: List[DLLTradeEvent] = []
        self._history_done = threading.Event()
        self._history_progress: int = 0

        # Referências fortes aos objetos WINFUNCTYPE
        self._cb_refs: List[object] = []

    def _load_dll_binary(self):
        if self._dll is not None:
            return self._dll

        resolved = self.dll_path or find_profit_dll()
        if not resolved:
            raise FileNotFoundError(
                "ProfitDLL.dll / profit.dll não encontrada. Defina PROFIT_DLL_PATH ou informe dll_path."
            )
        self.dll_path = resolved

        if self._dll_loader is not None:
            self._dll = self._dll_loader(resolved)
        else:
            dll_dir = str(Path(resolved).resolve().parent)
            if hasattr(os, "add_dll_directory"):
                try:
                    self._dll_dir_handle = os.add_dll_directory(dll_dir)
                except OSError:
                    pass
            self._dll = WinDLL(resolved)

        self._bind_signatures(self._dll)
        self.dll_loaded = True
        return self._dll

    @staticmethod
    def _bind_signatures(dll) -> None:
        """Configura argtypes/restype para chamadas ctypes seguras (64-bit e 32-bit)."""
        specs = {
            "TranslateTrade": ([c_size_t, POINTER(TConnectorTrade)], c_int),
            "SubscribeTicker": ([c_wchar_p, c_wchar_p], c_int),
            "UnsubscribeTicker": ([c_wchar_p, c_wchar_p], c_int),
            "GetHealthStatus": ([POINTER(c_int)], c_int),
            "SubscribePriceDepth": ([POINTER(TConnectorAssetIdentifier)], c_int),
            "GetPriceGroup": ([POINTER(TConnectorAssetIdentifier), c_ubyte, c_int, POINTER(TConnectorPriceGroup)], c_int),
            "GetHistoryTrades": ([c_wchar_p, c_wchar_p, c_wchar_p, c_wchar_p], c_int),
            "DLLFinalize": ([], c_int),
        }
        for fn_name, (argtypes, restype) in specs.items():
            fn = getattr(dll, fn_name, None)
            if fn is not None and hasattr(fn, "argtypes"):
                fn.argtypes = argtypes
                fn.restype = restype

    def _build_callbacks(self):
        """Instancia e fixa em memória os callbacks nativos stdcall."""
        wrapper = self

        @TStateCallback
        def _state_cb(conn_type: int, result: int):
            wrapper.last_callback_time = datetime.now(TZ_BRASILIA)
            wrapper._last_state_codes[int(conn_type)] = int(result)
            if conn_type == 0:
                wrapper.login_connected = (result == 0)
            elif conn_type == 1:
                wrapper.broker_connected = (result == 5)
            elif conn_type == 2:
                # 4=Conectado, 5=Performance warning, 6=Partial connected
                wrapper.market_connected = result in (4, 5, 6)
            elif conn_type == 3:
                wrapper.activation_ok = (result == 0)

            if wrapper.on_state_change:
                try:
                    wrapper.on_state_change(conn_type, result)
                except Exception as exc:
                    logger.warning("Erro em on_state_change: %s", exc)

        @TTinyBookCallback
        def _tiny_book_cb(asset_id, price: float, qtd: int, side: int):
            ticker = (asset_id.ticker or "").strip().upper()
            exchange = (asset_id.bolsa or resolve_exchange(ticker)).strip().upper()
            if not ticker or price <= 0:
                return
            now = datetime.now(TZ_BRASILIA)
            wrapper.last_callback_time = now
            with wrapper._lock:
                st = wrapper._get_or_create_state(ticker, exchange)
                if side == 0:
                    st.bid = float(price)
                    st.bid_qty = int(qtd)
                elif side == 1:
                    st.ask = float(price)
                    st.ask_qty = int(qtd)
                st.last_update = now
                snap = TickerMarketState(**st.__dict__)

            if wrapper.on_book_update:
                try:
                    wrapper.on_book_update(snap)
                except Exception as exc:
                    logger.warning("Erro em on_book_update(%s): %s", ticker, exc)

        @TNewDailyCallback
        def _daily_cb(
            asset_id, date_str, s_open, s_high, s_low, s_close, s_vol,
            s_ajuste, s_max_lim, s_min_lim, s_vol_buy, s_vol_sell,
            n_qtd, n_negocios, n_open_contracts, n_qtd_buy, n_qtd_sell, n_neg_buy, n_neg_sell
        ):
            ticker = (asset_id.ticker or "").strip().upper()
            exchange = (asset_id.bolsa or resolve_exchange(ticker)).strip().upper()
            if not ticker:
                return
            now = datetime.now(TZ_BRASILIA)
            wrapper.last_callback_time = now
            with wrapper._lock:
                st = wrapper._get_or_create_state(ticker, exchange)
                if s_open > 0:
                    st.day_open = float(s_open)
                if s_high > 0:
                    st.day_high = float(s_high)
                if s_low > 0:
                    st.day_low = float(s_low)
                if s_close > 0 and st.last_price is None:
                    st.last_price = float(s_close)
                if s_vol >= 0:
                    st.session_volume = float(s_vol)
                if n_qtd >= 0:
                    st.session_qty = int(n_qtd)
                st.daily_update = now
                st.last_update = now

        @TConnectorTradeCallback
        def _trade_cb_v2(asset_safe, p_trade: int, flags: int):
            ev = wrapper._decode_connector_trade(asset_safe, p_trade, flags)
            if ev is None:
                return
            wrapper.ingest_trade(
                ticker=ev.ticker,
                exchange=ev.exchange,
                timestamp=ev.timestamp,
                price=ev.price,
                quantity=ev.quantity,
                volume=ev.volume,
                trade_type=ev.trade_type,
                aggressor=ev.aggressor,
                buy_agent=ev.buy_agent,
                sell_agent=ev.sell_agent,
                trade_number=ev.trade_number,
                is_edit=ev.is_edit,
            )

        @TNewTradeCallback
        def _legacy_trade_cb(asset_id, date_str, trade_num, price, vol, qtd, buy_agent, sell_agent, trade_type, is_edit):
            ticker = (asset_id.ticker or "").strip().upper()
            exchange = (asset_id.bolsa or resolve_exchange(ticker)).strip().upper()
            if not ticker:
                return
            now = wrapper._parse_profit_datetime(date_str)
            aggressor = wrapper._trade_type_to_aggressor(trade_type)
            wrapper.ingest_trade(
                ticker=ticker,
                exchange=exchange,
                timestamp=now,
                price=float(price),
                quantity=int(qtd),
                volume=float(vol),
                trade_type=int(trade_type),
                aggressor=aggressor,
                buy_agent=int(buy_agent),
                sell_agent=int(sell_agent),
                trade_number=int(trade_num),
                is_edit=bool(is_edit),
            )

        @TConnectorTradeCallback
        def _history_trade_cb_v2(asset_safe, p_trade: int, flags: int):
            ev = wrapper._decode_connector_trade(asset_safe, p_trade, flags)
            is_last = bool(flags & TC_LAST_PACKET)
            if ev is not None:
                with wrapper._history_lock:
                    wrapper._history_events.append(ev)
            if is_last:
                wrapper._history_done.set()

        @TProgressCallback
        def _progress_cb(asset_id, progress: int):
            wrapper._history_progress = int(progress)
            if int(progress) >= 100:
                wrapper._history_done.set()

        @THealthCallback
        def _health_cb(state: int):
            wrapper.health_frozen = (state == int(TSystemHealthState.Frozen))
            if wrapper.health_frozen:
                wrapper.last_error = "ProfitDLL reportou estado Frozen em HealthCallback."
                logger.error(wrapper.last_error)

        @TInvalidTickerCallback
        def _invalid_ticker_cb(asset_id):
            ticker = asset_id.Ticker or ""
            wrapper.last_error = f"Ativo inválido reportado pela ProfitDLL: {ticker}"
            logger.warning(wrapper.last_error)

        self._cb_refs = [
            _state_cb,
            _tiny_book_cb,
            _daily_cb,
            _trade_cb_v2,
            _legacy_trade_cb,
            _history_trade_cb_v2,
            _progress_cb,
            _health_cb,
            _invalid_ticker_cb,
        ]
        return {
            "state": _state_cb,
            "tiny_book": _tiny_book_cb,
            "daily": _daily_cb,
            "trade_v2": _trade_cb_v2,
            "trade_legacy": _legacy_trade_cb,
            "history_trade_v2": _history_trade_cb_v2,
            "progress": _progress_cb,
            "health": _health_cb,
            "invalid_ticker": _invalid_ticker_cb,
        }

    def probe_dll_status(self) -> Tuple[int, Optional[int]]:
        """
        Verifica se a ProfitDLL já está inicializada e respondendo na memória
        via GetHealthStatus (usado pelo modo --skip-auth).
        Retorna (ret_code, health_state).
        """
        dll = self._load_dll_binary()
        if not hasattr(dll, "GetHealthStatus"):
            return NL_OK, int(TSystemHealthState.Responsive)
        state = c_int(0)
        ret = dll.GetHealthStatus(byref(state))
        return int(ret), int(state.value)

    def _register_secondary_callbacks(self, dll, cbs: Dict[str, object]) -> None:
        if hasattr(dll, "SetTradeCallbackV2"):
            dll.SetTradeCallbackV2(cbs["trade_v2"])
        if hasattr(dll, "SetHistoryTradeCallbackV2"):
            dll.SetHistoryTradeCallbackV2(cbs["history_trade_v2"])
        if hasattr(dll, "SetHealthCallback"):
            dll.SetHealthCallback(cbs["health"])
        if hasattr(dll, "SetInvalidTickerCallback"):
            dll.SetInvalidTickerCallback(cbs["invalid_ticker"])

    def connect(self, timeout_seconds: float = 15.0, skip_auth: Optional[bool] = None) -> bool:
        """
        Carrega a DLL, inicializa sessão (MarketData ou Login completo) e registra callbacks.
        Quando skip_auth=True, ignora ausência de credenciais e verifica apenas se a DLL
        carregou e responde na memória via GetHealthStatus.
        """
        effective_skip = self.skip_auth if skip_auth is None else skip_auth
        try:
            dll = self._load_dll_binary()
        except Exception as exc:
            self.last_error = f"Falha ao carregar ProfitDLL: {exc}"
            if effective_skip:
                logger.warning("[SKIP-AUTH] %s", self.last_error)
            else:
                logger.error(self.last_error)
            return False

        cbs = self._build_callbacks()

        if effective_skip:
            try:
                ret_code, health_state = self.probe_dll_status()
            except Exception as exc:
                self.last_error = f"Falha ao consultar status da ProfitDLL em skip-auth: {exc}"
                logger.warning("[SKIP-AUTH] %s", self.last_error)
                return False

            if ret_code == NL_OK:
                self._register_secondary_callbacks(dll, cbs)
                self.health_frozen = (health_state == int(TSystemHealthState.Frozen))
                self.initialized = True
                self.market_connected = not self.health_frozen
                self.activation_ok = True
                self.last_error = ""
                self.last_callback_time = datetime.now(TZ_BRASILIA)
                return self.market_connected

            self.initialized = False
            self.market_connected = False
            self.last_error = (
                f"ProfitDLL carregada em memória (--skip-auth), aguardando inicialização "
                f"(GetHealthStatus={nresult_to_string(ret_code)})."
            )
            logger.warning("[SKIP-AUTH] %s", self.last_error)
            return False

        if not self.activation_key or not self.user or not self.password:
            self.last_error = (
                "Credenciais ProfitDLL ausentes (PROFIT_ACTIVATION_KEY, PROFIT_USER, PROFIT_PASSWORD)."
            )
            logger.error(self.last_error)
            return False

        if self.routing_mode:
            ret = dll.DLLInitializeLogin(
                c_wchar_p(self.activation_key),
                c_wchar_p(self.user),
                c_wchar_p(self.password),
                cbs["state"],
                None,  # historyCallback
                None,  # orderChangeCallback
                None,  # accountCallback
                cbs["trade_legacy"],
                cbs["daily"],
                None,  # priceBookCallback
                None,  # offerBookCallback
                None,  # historyTradeCallback
                cbs["progress"],
                cbs["tiny_book"],
            )
        else:
            ret = dll.DLLInitializeMarketLogin(
                c_wchar_p(self.activation_key),
                c_wchar_p(self.user),
                c_wchar_p(self.password),
                cbs["state"],
                cbs["trade_legacy"],
                cbs["daily"],
                None,  # priceBookCallback
                None,  # offerBookCallback
                None,  # historyTradeCallback
                cbs["progress"],
                cbs["tiny_book"],
            )

        if ret != NL_OK:
            self.last_error = f"DLLInitialize falhou: {nresult_to_string(ret)} ({ret})"
            logger.error(self.last_error)
            self.initialized = False
            return False

        self._register_secondary_callbacks(dll, cbs)

        deadline = time.monotonic() + max(0.1, timeout_seconds)
        while time.monotonic() < deadline:
            if self.market_connected and (self.activation_ok or not self.routing_mode):
                break
            time.sleep(0.05)

        if not self.market_connected:
            self.initialized = False
            self.last_error = (
                f"ProfitDLL não confirmou Market Data conectado (states={self._last_state_codes}). "
                "Verifique usuário/senha e se a chave de ativação está ativa e não expirada."
            )
            logger.error(self.last_error)
            return False

        self.initialized = True
        self.last_error = ""
        self.last_callback_time = datetime.now(TZ_BRASILIA)
        return True

    def disconnect(self, timeout_seconds: float = 3.0) -> None:
        """Finaliza os serviços da ProfitDLL com timeout seguro (evita travamento em WaitFor)."""
        if self._dll is not None and self.initialized:
            t = threading.Thread(target=self._safe_finalize, name="ProfitDLLFinalize", daemon=True)
            t.start()
            t.join(timeout=timeout_seconds)
        self.initialized = False
        self.market_connected = False
        self.login_connected = False
        self.activation_ok = False

    def _safe_finalize(self) -> None:
        try:
            if self._dll is not None:
                self._dll.DLLFinalize()
        except Exception as exc:
            logger.warning("Erro ao finalizar ProfitDLL: %s", exc)

    def reconnect_with_backoff(self, tickers: Optional[Iterable[str]] = None) -> bool:
        """
        Regra PROJECT_SPEC.md (§5): Se a DLL não responder, logar erro e tentar reconectar após 5 segundos.
        """
        now_mono = time.monotonic()
        elapsed = now_mono - self._last_reconnect_attempt
        if self._last_reconnect_attempt > 0 and elapsed < self.RECONNECT_DELAY_SECONDS:
            time.sleep(self.RECONNECT_DELAY_SECONDS - elapsed)
        elif self._last_reconnect_attempt == 0:
            time.sleep(self.RECONNECT_DELAY_SECONDS)

        self._last_reconnect_attempt = time.monotonic()
        logger.error(
            "ProfitDLL sem resposta (%s). Tentando reconectar agora (após %.1fs)...",
            self.last_error or "watchdog/timeout",
            self.RECONNECT_DELAY_SECONDS,
        )
        self.disconnect()
        ok = self.connect()
        if ok:
            targets = list(tickers) if tickers is not None else list(self._subscribed.keys())
            for sym in targets:
                self.subscribe_ticker(sym, self._subscribed.get(sym))
        return ok

    def subscribe_ticker(self, ticker: str, exchange: Optional[str] = None) -> bool:
        """Inscreve o ativo na ProfitDLL para receber Trades, Daily e TinyBook (Bid/Ask)."""
        sym = (ticker or "").strip().upper()
        exch = (exchange or resolve_exchange(sym)).strip().upper()
        if not sym or self._dll is None or not self.initialized:
            return False

        ret = self._dll.SubscribeTicker(c_wchar_p(sym), c_wchar_p(exch))
        if ret != NL_OK:
            self.last_error = f"SubscribeTicker({sym}, {exch}) falhou: {nresult_to_string(ret)}"
            logger.error(self.last_error)
            return False

        with self._lock:
            self._subscribed[sym] = exch
            self._get_or_create_state(sym, exch)
        return True

    def subscribe_target_assets(self, tickers: Iterable[str] = TARGET_ASSETS) -> Dict[str, bool]:
        """Inscreve todos os ativos alvo configurados em PROJECT_SPEC.md."""
        return {sym: self.subscribe_ticker(sym) for sym in tickers}

    def unsubscribe_ticker(self, ticker: str, exchange: Optional[str] = None) -> bool:
        sym = (ticker or "").strip().upper()
        exch = (exchange or self._subscribed.get(sym) or resolve_exchange(sym)).strip().upper()
        if not sym or self._dll is None or not self.initialized:
            return False
        ret = self._dll.UnsubscribeTicker(c_wchar_p(sym), c_wchar_p(exch))
        with self._lock:
            self._subscribed.pop(sym, None)
        return ret == NL_OK

    def fetch_history_trades(
        self,
        ticker: str,
        dt_start: datetime,
        dt_end: datetime,
        exchange: Optional[str] = None,
        timeout_seconds: float = 30.0,
    ) -> Tuple[int, List[DLLTradeEvent]]:
        """
        Solicita histórico de negócios reais da Nelogica via GetHistoryTrades
        (formato DD/MM/YYYY HH:MM:SS) e aguarda TC_LAST_PACKET / timeout.
        """
        sym = (ticker or "").strip().upper()
        exch = (exchange or resolve_exchange(sym)).strip().upper()
        if not self._dll or not self.initialized:
            raise RuntimeError("ProfitDLL não inicializada para GetHistoryTrades.")
        if not hasattr(self._dll, "GetHistoryTrades"):
            raise RuntimeError("GetHistoryTrades não disponível na DLL carregada.")

        with self._history_lock:
            self._history_events.clear()
        self._history_done.clear()
        self._history_progress = 0

        str_start = dt_start.strftime("%d/%m/%Y %H:%M:%S")
        str_end = dt_end.strftime("%d/%m/%Y %H:%M:%S")
        ret = int(
            self._dll.GetHistoryTrades(
                c_wchar_p(sym),
                c_wchar_p(exch),
                c_wchar_p(str_start),
                c_wchar_p(str_end),
            )
        )
        if ret != NL_OK:
            self.last_error = f"GetHistoryTrades({sym}, {str_start} -> {str_end}) falhou: {nresult_to_string(ret)} ({ret})"
            logger.error(self.last_error)
            return ret, []

        # Aguarda término ou janela de inatividade após início do streaming
        deadline = time.monotonic() + timeout_seconds
        last_count = 0
        idle_ticks = 0
        while time.monotonic() < deadline:
            if self._history_done.wait(timeout=0.5):
                # Pequena folga para drenar callbacks finais enfileirados
                time.sleep(0.25)
                break
            with self._history_lock:
                cur_count = len(self._history_events)
            if cur_count > 0 and cur_count == last_count:
                idle_ticks += 1
                if idle_ticks >= 4:  # 2.0s sem novos trades após receber dados
                    break
            else:
                idle_ticks = 0
                last_count = cur_count

        with self._history_lock:
            events = sorted(self._history_events, key=lambda e: (e.timestamp, e.trade_number))
        return ret, events

    def _decode_connector_trade(self, asset_safe, p_trade: int, flags: int) -> Optional[DLLTradeEvent]:
        ticker_raw = cast(asset_safe.Ticker, c_wchar_p).value if asset_safe.Ticker else ""
        exch_raw = cast(asset_safe.Exchange, c_wchar_p).value if asset_safe.Exchange else ""
        ticker = (ticker_raw or "").strip().upper()
        exchange = (exch_raw or resolve_exchange(ticker)).strip().upper()
        if not ticker or not self._dll:
            return None
        trade = TConnectorTrade(Version=0)
        res = self._dll.TranslateTrade(p_trade, byref(trade))
        if res != NL_OK:
            return None
        return DLLTradeEvent(
            ticker=ticker,
            exchange=exchange,
            timestamp=self._systemtime_to_datetime(trade.TradeDate),
            price=float(trade.Price),
            quantity=int(trade.Quantity),
            volume=float(trade.Volume),
            trade_type=int(trade.TradeType),
            aggressor=self._trade_type_to_aggressor(trade.TradeType),
            buy_agent=int(trade.BuyAgent),
            sell_agent=int(trade.SellAgent),
            trade_number=int(trade.TradeNumber),
            is_edit=bool(flags & TC_IS_EDIT),
        )

    def check_health(self) -> Tuple[bool, str]:
        """Consulta pull via GetHealthStatus(var nState) sem bloquear threads internas."""
        if not self._dll or not self.initialized:
            return False, "DLL não inicializada"
        if hasattr(self._dll, "GetHealthStatus"):
            state = c_int(0)
            ret = self._dll.GetHealthStatus(byref(state))
            if ret != NL_OK:
                msg = f"GetHealthStatus retornou {nresult_to_string(ret)}"
                self.last_error = msg
                return False, msg
            self.health_frozen = (state.value == int(TSystemHealthState.Frozen))
            if self.health_frozen:
                self.last_error = "ProfitDLL watchdog reportou Frozen"
                return False, self.last_error
        if not self.market_connected:
            return False, "Market Data desconectado"
        return True, "OK"

    # ----------------------------------------------------------------------------------
    # API canônica solicitada em PROJECT_SPEC.md (§5)
    # ----------------------------------------------------------------------------------
    def GetLastPrice(self, ticker: str) -> Optional[float]:
        """Retorna o último preço negociado conhecido na memória da DLL."""
        sym = (ticker or "").strip().upper()
        with self._lock:
            st = self._states.get(sym)
            return st.last_price if st else None

    def GetBid(self, ticker: str) -> Optional[float]:
        """Retorna o melhor preço de compra (Best Bid) atualizado pelo TinyBookCallback."""
        sym = (ticker or "").strip().upper()
        with self._lock:
            st = self._states.get(sym)
            return st.bid if st else None

    def GetAsk(self, ticker: str) -> Optional[float]:
        """Retorna o melhor preço de venda (Best Ask) atualizado pelo TinyBookCallback."""
        sym = (ticker or "").strip().upper()
        with self._lock:
            st = self._states.get(sym)
            return st.ask if st else None

    def GetVolume(self, ticker: str) -> float:
        """Retorna a quantidade/volume acumulado do pregão na DLL."""
        sym = (ticker or "").strip().upper()
        with self._lock:
            st = self._states.get(sym)
            if not st:
                return 0.0
            return float(st.session_qty if st.session_qty > 0 else st.session_volume)

    # Aliases em snake_case
    get_last_price = GetLastPrice
    get_bid = GetBid
    get_ask = GetAsk
    get_volume = GetVolume

    def get_quote_snapshot(self, ticker: str) -> Optional[TickerMarketState]:
        """Retorna cópia thread-safe do snapshot completo (Last, Bid, Ask, Volume, Timestamp)."""
        sym = (ticker or "").strip().upper()
        with self._lock:
            st = self._states.get(sym)
            return TickerMarketState(**st.__dict__) if st else None

    # ----------------------------------------------------------------------------------
    # Ingestão interna e helpers
    # ----------------------------------------------------------------------------------
    def ingest_trade(
        self,
        ticker: str,
        exchange: str,
        timestamp: datetime,
        price: float,
        quantity: int,
        volume: float,
        trade_type: int,
        aggressor: str,
        buy_agent: int = 0,
        sell_agent: int = 0,
        trade_number: int = 0,
        is_edit: bool = False,
    ) -> None:
        """Atualiza estado em memória a partir de um negócio e propaga evento."""
        if price <= 0 or quantity <= 0:
            return
        sym = ticker.strip().upper()
        exch = exchange.strip().upper()
        self.last_callback_time = timestamp
        with self._lock:
            st = self._get_or_create_state(sym, exch)
            st.last_price = price
            st.last_trade_qty = quantity
            st.last_aggressor = aggressor
            st.session_qty += quantity
            st.session_volume += volume
            if st.day_open is None:
                st.day_open = price
            st.day_high = price if st.day_high is None else max(st.day_high, price)
            st.day_low = price if st.day_low is None else min(st.day_low, price)
            st.last_update = timestamp

        if self.on_trade_event:
            ev = DLLTradeEvent(
                ticker=sym,
                exchange=exch,
                timestamp=timestamp,
                price=price,
                quantity=quantity,
                volume=volume,
                trade_type=trade_type,
                aggressor=aggressor,
                buy_agent=buy_agent,
                sell_agent=sell_agent,
                trade_number=trade_number,
                is_edit=is_edit,
            )
            try:
                self.on_trade_event(ev)
            except Exception as exc:
                logger.warning("Erro em on_trade_event(%s): %s", sym, exc)

    def ingest_book_top(
        self,
        ticker: str,
        bid: Optional[float] = None,
        bid_qty: int = 0,
        ask: Optional[float] = None,
        ask_qty: int = 0,
        timestamp: Optional[datetime] = None,
    ) -> None:
        """Atualiza topo do book diretamente (útil em testes unitários ou callbacks externos)."""
        sym = ticker.strip().upper()
        now = timestamp or datetime.now(TZ_BRASILIA)
        self.last_callback_time = now
        with self._lock:
            st = self._get_or_create_state(sym, resolve_exchange(sym))
            if bid is not None and bid > 0:
                st.bid = float(bid)
                st.bid_qty = int(bid_qty)
            if ask is not None and ask > 0:
                st.ask = float(ask)
                st.ask_qty = int(ask_qty)
            st.last_update = now
            snap = TickerMarketState(**st.__dict__)
        if self.on_book_update:
            self.on_book_update(snap)

    def _get_or_create_state(self, ticker: str, exchange: str) -> TickerMarketState:
        st = self._states.get(ticker)
        if st is None:
            st = TickerMarketState(ticker=ticker, exchange=exchange)
            self._states[ticker] = st
        return st

    @staticmethod
    def _trade_type_to_aggressor(trade_type: int) -> str:
        if trade_type == int(TTradeType.AggressorBuyer):
            return "BUY"
        if trade_type == int(TTradeType.AggressorSeller):
            return "SELL"
        return "UNDEFINED"

    @staticmethod
    def _systemtime_to_datetime(st: SystemTime) -> datetime:
        if st.wYear == 0 or st.wMonth == 0 or st.wDay == 0:
            return datetime.now(TZ_BRASILIA)
        return datetime(
            year=st.wYear,
            month=st.wMonth,
            day=st.wDay,
            hour=st.wHour,
            minute=st.wMinute,
            second=st.wSecond,
            microsecond=min(999, st.wMilliseconds) * 1000,
            tzinfo=TZ_BRASILIA,
        )

    @staticmethod
    def _parse_profit_datetime(date_str: Optional[str]) -> datetime:
        if date_str:
            for fmt in ("%d/%m/%Y %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    return datetime.strptime(date_str.strip(), fmt).replace(tzinfo=TZ_BRASILIA)
                except ValueError:
                    continue
        return datetime.now(TZ_BRASILIA)
