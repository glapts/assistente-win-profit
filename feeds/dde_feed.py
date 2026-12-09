"""
feeds/dde_feed.py
Conector nativo DDE (Dynamic Data Exchange) para o Nelogica Profit Pro.
Lê as cotações em tempo real do serviço 'profitchart' e tópico 'cot'.
Arquitetura thread-safe: DdeInitialize e DdeConnect executados na mesma thread de polling.
"""

import ctypes
from ctypes import wintypes
import time
import threading
from datetime import datetime, timedelta, time as dt_time
from typing import Optional, Dict

from feeds.base_feed import BaseMarketFeed, FeedHealth, FeedConnectionStatus
from core.models import Candle, Trade, AggressorSide
from core.contract import TZ_BRASILIA, round_to_tick


# DDE Constants
CP_WINUNICODE = 1200
XTYP_REQUEST = 0x00B0 | 0x2000
CF_TEXT = 1
TIMEOUT_MS = 2000

PFNCALLBACK = ctypes.WINFUNCTYPE(
    ctypes.c_void_p, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
)

# Assinaturas estritas Win32/x64 para DDEML (evita truncamento de ponteiros 64-bit para signed 32-bit c_long)
def configure_ddeml_user32(user32_lib=None):
    """Configura argtypes e restype de ponteiro 64-bit para funções DDEML do user32."""
    lib = user32_lib or ctypes.windll.user32
    lib.DdeInitializeW.restype = wintypes.UINT
    lib.DdeInitializeW.argtypes = [ctypes.POINTER(wintypes.DWORD), PFNCALLBACK, wintypes.DWORD, wintypes.DWORD]

    lib.DdeConnect.restype = ctypes.c_void_p
    lib.DdeConnect.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]

    lib.DdeClientTransaction.restype = ctypes.c_void_p
    lib.DdeClientTransaction.argtypes = [
        ctypes.c_char_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.UINT, wintypes.UINT, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    ]

    lib.DdeCreateStringHandleW.restype = ctypes.c_void_p
    lib.DdeCreateStringHandleW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, ctypes.c_int]

    lib.DdeGetData.restype = wintypes.DWORD
    lib.DdeGetData.argtypes = [ctypes.c_void_p, ctypes.c_char_p, wintypes.DWORD, wintypes.DWORD]

    lib.DdeFreeDataHandle.restype = wintypes.BOOL
    lib.DdeFreeDataHandle.argtypes = [ctypes.c_void_p]

    lib.DdeFreeStringHandle.restype = wintypes.BOOL
    lib.DdeFreeStringHandle.argtypes = [wintypes.DWORD, ctypes.c_void_p]

    lib.DdeDisconnect.restype = wintypes.BOOL
    lib.DdeDisconnect.argtypes = [ctypes.c_void_p]

    lib.DdeGetLastError.restype = wintypes.UINT
    lib.DdeGetLastError.argtypes = [wintypes.DWORD]

    lib.DdeUninitialize.restype = wintypes.BOOL
    lib.DdeUninitialize.argtypes = [wintypes.DWORD]
    return lib


user32_dll = configure_ddeml_user32()


class ProfitDDEFeed(BaseMarketFeed):
    """
    Feed oficial DDE do Nelogica Profit Pro.
    Garante que a inicialização e o loop DDEML residam na mesma thread Win32.
    """

    def __init__(
        self,
        service_name: str = "profitchart",
        topic_name: str = "cot",
        lightweight_mode: bool = False,
        market_open_time: Optional[dt_time] = None
    ):
        super().__init__(source_name="Nelogica ProfitPro (DDE)")
        self.service_name = service_name
        self.topic_name = topic_name
        self.lightweight_mode = lightweight_mode
        self.market_open_time = market_open_time
        self.actual_market_open: Optional[dt_time] = market_open_time
        
        self.symbol: Optional[str] = None
        self.running: bool = False
        self.worker_thread: Optional[threading.Thread] = None
        
        # Windows API
        self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32
        
        # Valores em cache
        self.last_price: float = 0.0
        self.last_open: float = 0.0
        self.last_high: float = 0.0
        self.last_low: float = 0.0

        # Módulo Macro S&P 500 DDE
        self.sp500_symbol: Optional[str] = None
        self.on_sp500_tick_callback = None

    def set_sp500_callback(self, callback):
        """Define callback para recepção de ticks em tempo real do S&P 500."""
        self.on_sp500_tick_callback = callback

    def set_sp500_symbol(self, symbol: str):
        """Define o ticker do S&P 500 a ser monitorado (ex: WSPZ26 ou ISPZ26)."""
        if symbol:
            self.sp500_symbol = symbol.upper().strip()

    def connect(self) -> bool:
        """Marca conexão como pronta para a thread."""
        self.health.connected = True
        self.health.status = FeedConnectionStatus.CONNECTING
        return True

    def subscribe_symbol(self, symbol: str) -> bool:
        self.symbol = symbol.upper()
        if not self.running:
            self.running = True
            self.worker_thread = threading.Thread(target=self._worker_thread_run, daemon=True)
            self.worker_thread.start()
        return True

    def _worker_thread_run(self):
        """Thread dedicada que mantém a instância DDE ativa no Windows."""
        # Anexar à desktop interativa
        WINSTA_ALL = 0x37F
        DESKTOP_ALL = 0x1FF
        hwinsta = self.user32.OpenWindowStationW("winsta0", False, WINSTA_ALL)
        if hwinsta:
            self.user32.SetProcessWindowStation(hwinsta)
            hdesk = self.user32.OpenDesktopW("default", 0, False, DESKTOP_ALL)
            if hdesk:
                self.user32.SetThreadDesktop(hdesk)

        def dde_cb(*args):
            return 0

        cb_func = PFNCALLBACK(dde_cb)
        id_inst = wintypes.DWORD(0)
        res = self.user32.DdeInitializeW(ctypes.byref(id_inst), cb_func, 0, 0)
        if res != 0:
            self.health.connected = False
            self.health.status = FeedConnectionStatus.DISCONNECTED
            self.health.error_message = f"DdeInitializeW falhou na thread: {res}"
            return

        hsz_srv = self.user32.DdeCreateStringHandleW(id_inst.value, self.service_name, CP_WINUNICODE)
        hsz_top = self.user32.DdeCreateStringHandleW(id_inst.value, self.topic_name, CP_WINUNICODE)

        # Tentar conectar ao DDE com resiliência a inicialização do Profit Pro
        hconv = None
        while self.running and not hconv:
            hconv = self.user32.DdeConnect(id_inst.value, hsz_srv, hsz_top, None)
            if not hconv:
                err = self.user32.DdeGetLastError(id_inst.value)
                self.health.connected = False
                self.health.status = FeedConnectionStatus.RECONNECTING
                self.health.error_message = (
                    f"Aguardando transmissão DDE do Profit Pro ('{self.service_name}|{self.topic_name}')..."
                )
                time.sleep(1.5)
            else:
                self.health.connected = True
                self.health.status = FeedConnectionStatus.CONNECTED
                self.health.error_message = ""

        if not self.running or not hconv:
            self.user32.DdeFreeStringHandle(id_inst.value, hsz_srv)
            self.user32.DdeFreeStringHandle(id_inst.value, hsz_top)
            self.user32.DdeUninitialize(id_inst.value)
            return

        # ROTA DEDICADA LEVE: Price Action 1M para o ScalperGlaucio (< 50ms)
        if self.lightweight_mode:
            self._worker_thread_run_light(id_inst, hconv, hsz_srv, hsz_top)
            return

        def query_item(item_name: str) -> Optional[str]:
            hsz_item = self.user32.DdeCreateStringHandleW(id_inst.value, item_name, CP_WINUNICODE)
            pdw_res = wintypes.DWORD(0)
            hdata = self.user32.DdeClientTransaction(
                None, 0, hconv, hsz_item, CF_TEXT, XTYP_REQUEST, TIMEOUT_MS, ctypes.byref(pdw_res)
            )
            val = None
            if hdata:
                size = self.user32.DdeGetData(hdata, None, 0, 0)
                if size > 0:
                    buf = ctypes.create_string_buffer(size)
                    self.user32.DdeGetData(hdata, buf, size, 0)
                    val = buf.value.decode('latin-1', errors='replace').strip()
                self.user32.DdeFreeDataHandle(hdata)
            self.user32.DdeFreeStringHandle(id_inst.value, hsz_item)
            return val

        # Estado de agregação minuto a minuto e Tape Reading incremental
        active_1m_candle: Optional[Candle] = None
        current_minute_tag: Optional[int] = None
        last_vol_c: float = 0.0
        last_vol_v: float = 0.0

        # Mapeamento do S&P 500 para ingestão não-bloqueante
        from core.contract import get_current_sp500_contract
        candidate_sp_symbols = []
        if self.sp500_symbol:
            candidate_sp_symbols.append(self.sp500_symbol)
        wsp_sym = get_current_sp500_contract(prefix="WSP")
        isp_sym = get_current_sp500_contract(prefix="ISP")
        if wsp_sym not in candidate_sp_symbols:
            candidate_sp_symbols.append(wsp_sym)
        if isp_sym not in candidate_sp_symbols:
            candidate_sp_symbols.append(isp_sym)

        active_sp_sym = candidate_sp_symbols[0]
        sp_found = False
        last_sp_probe_time = 0.0

        # Loop contínuo de polling na mesma thread
        while self.running:
            try:
                t0 = time.perf_counter()
                now = datetime.now(TZ_BRASILIA)

                val_str = query_item(f"{self.symbol}.ULT")
                t1 = time.perf_counter()
                self.health.latency_ms = (t1 - t0) * 1000.0
                self.health.last_received_time = now

                # Ingestão S&P 500 em tempo real (zero latência adicional ao WIN)
                t_now = time.time()
                if sp_found or (t_now - last_sp_probe_time >= 15.0):
                    last_sp_probe_time = t_now
                    symbols_to_try = [active_sp_sym] if sp_found else candidate_sp_symbols
                    for cand_sym in symbols_to_try:
                        sp_res = query_item(f"{cand_sym}.ULT")
                        if sp_res:
                            active_sp_sym = cand_sym
                            sp_found = True
                            try:
                                sp_clean = sp_res.replace('.', '').replace(',', '.')
                                sp_price = float(sp_clean)
                                if sp_price > 0 and self.on_sp500_tick_callback:
                                    self.on_sp500_tick_callback(sp_price, now, active_sp_sym)
                            except ValueError:
                                pass
                            break

                if val_str:
                    try:
                        clean_val = val_str.replace('.', '').replace(',', '.')
                        price = float(clean_val)
                        self.last_price = price
                        self.health.last_event_time = now
                        self.health.error_message = ""

                        # Ler métricas de sessão do Profit Pro
                        raw_abe = query_item(f"{self.symbol}.ABE")
                        raw_max = query_item(f"{self.symbol}.MAX")
                        raw_min = query_item(f"{self.symbol}.MIN")
                        raw_neg = query_item(f"{self.symbol}.NEG")
                        # Resiliência de tags de agressão (AGRVOLC / AGRCOMP / AGRC)
                        raw_agr_c = (
                            query_item(f"{self.symbol}.AGRVOLC") or 
                            query_item(f"{self.symbol}.AGRCOMP") or 
                            query_item(f"{self.symbol}.AGRC")
                        )
                        raw_agr_v = (
                            query_item(f"{self.symbol}.AGRVOLV") or 
                            query_item(f"{self.symbol}.AGRVEND") or 
                            query_item(f"{self.symbol}.AGRV")
                        )

                        open_p = float(raw_abe.replace('.', '').replace(',', '.')) if raw_abe else price
                        high_p = float(raw_max.replace('.', '').replace(',', '.')) if raw_max else price
                        low_p = float(raw_min.replace('.', '').replace(',', '.')) if raw_min else price
                        trades_count = int(float(raw_neg.replace('.', '').replace(',', '.'))) if raw_neg else 0
                        vol_c = float(raw_agr_c.replace('.', '').replace(',', '.')) if raw_agr_c else 0.0
                        vol_v = float(raw_agr_v.replace('.', '').replace(',', '.')) if raw_agr_v else 0.0

                        self.last_open = open_p
                        self.last_high = high_p
                        self.last_low = low_p

                        # Delta e Tape Reading incremental (sem distorção de acumulação diária)
                        delta_c = 0.0
                        delta_v = 0.0
                        if last_vol_c > 0 and vol_c >= last_vol_c:
                            delta_c = vol_c - last_vol_c
                        if last_vol_v > 0 and vol_v >= last_vol_v:
                            delta_v = vol_v - last_vol_v
                        last_vol_c = vol_c
                        last_vol_v = vol_v

                        if delta_c > 0 or delta_v > 0:
                            self.health.is_flow_available = True
                            if self.on_trade_callback:
                                if delta_c > 0:
                                    self.on_trade_callback(Trade("DDE_BUY", now, price, int(delta_c), AggressorSide.BUY))
                                if delta_v > 0:
                                    self.on_trade_callback(Trade("DDE_SELL", now, price, int(delta_v), AggressorSide.SELL))

                        # Agregação determinística de candles de 1m alinhada ao relógio
                        min_tag = (now.hour * 60) + now.minute
                        if current_minute_tag is None:
                            current_minute_tag = min_tag
                            active_1m_candle = Candle(
                                timeframe=1,
                                open_time=now,
                                close_time=now,
                                open=price,
                                high=price,
                                low=price,
                                close=price,
                                volume=delta_c + delta_v,
                                trades_count=1,
                                buy_volume=delta_c,
                                sell_volume=delta_v,
                                is_closed=False
                            )
                        elif min_tag != current_minute_tag:
                            # O minuto anterior acabou de encerrar -> fechar e despachar barra de 1m (apenas sessão regular >= 09:00)
                            if active_1m_candle is not None:
                                active_1m_candle.is_closed = True
                                active_1m_candle.close_time = now
                                if self.on_candle_callback and active_1m_candle.open_time.hour >= 9:
                                    self.on_candle_callback(active_1m_candle)

                            # Abrir novo candle de 1m para o minuto atual
                            current_minute_tag = min_tag
                            active_1m_candle = Candle(
                                timeframe=1,
                                open_time=now,
                                close_time=now,
                                open=price,
                                high=price,
                                low=price,
                                close=price,
                                volume=delta_c + delta_v,
                                trades_count=1,
                                buy_volume=delta_c,
                                sell_volume=delta_v,
                                is_closed=False
                            )
                        else:
                            # Atualizar candle intrabar de 1m
                            if active_1m_candle is not None:
                                active_1m_candle.high = max(active_1m_candle.high, price)
                                active_1m_candle.low = min(active_1m_candle.low, price)
                                active_1m_candle.close = price
                                active_1m_candle.close_time = now
                                active_1m_candle.volume += (delta_c + delta_v)
                                active_1m_candle.buy_volume += delta_c
                                active_1m_candle.sell_volume += delta_v
                                active_1m_candle.trades_count += 1

                    except ValueError:
                        pass
                else:
                    self.health.error_message = (
                        "Aguardando transmissão do ativo pelo Profit Pro."
                    )

            except Exception as e:
                self.health.error_message = f"Erro no poll DDE: {e}"

            time.sleep(1.0)

        # Encerramento na thread
        self.user32.DdeDisconnect(hconv)
        self.user32.DdeFreeStringHandle(id_inst.value, hsz_srv)
        self.user32.DdeFreeStringHandle(id_inst.value, hsz_top)
        self.user32.DdeUninitialize(id_inst.value)
        self.health.connected = False

    def _worker_thread_run_light(self, id_inst, hconv, hsz_srv, hsz_top):
        """
        Rota DDE leve e dedicada exclusivamente para o motor ScalperGlaucio (Price Action 1M).
        Consulta .ULT com taxa de 80ms e timeout resiliente de 1000ms.
        Agrega candles de 1m alinhados ao relógio e com reconexão automática caso o DDE caia.
        """
        TIMEOUT_LIGHT_MS = 1000

        def query_item_fast(item_name: str) -> Optional[str]:
            nonlocal hconv
            if not hconv:
                return None
            hsz_item = self.user32.DdeCreateStringHandleW(id_inst.value, item_name, CP_WINUNICODE)
            pdw_res = wintypes.DWORD(0)
            hdata = self.user32.DdeClientTransaction(
                None, 0, hconv, hsz_item, CF_TEXT, XTYP_REQUEST, TIMEOUT_LIGHT_MS, ctypes.byref(pdw_res)
            )
            val = None
            if hdata:
                size = self.user32.DdeGetData(hdata, None, 0, 0)
                if size > 0:
                    buf = ctypes.create_string_buffer(size)
                    self.user32.DdeGetData(hdata, buf, size, 0)
                    val = buf.value.decode('latin-1', errors='replace').strip()
                self.user32.DdeFreeDataHandle(hdata)
            self.user32.DdeFreeStringHandle(id_inst.value, hsz_item)
            return val

        def reconnect_dde() -> bool:
            nonlocal hconv
            if hconv:
                try:
                    self.user32.DdeDisconnect(hconv)
                except Exception:
                    pass
                hconv = None
            self.health.connected = False
            self.health.status = FeedConnectionStatus.RECONNECTING
            new_conv = self.user32.DdeConnect(id_inst.value, hsz_srv, hsz_top, None)
            if new_conv:
                hconv = new_conv
                self.health.connected = True
                self.health.status = FeedConnectionStatus.CONNECTED
                self.health.error_message = ""
                return True
            else:
                err = self.user32.DdeGetLastError(id_inst.value)
                self.health.error_message = f"Tentando reconectar ao Profit Pro ({hex(err)})..."
                return False

        from core.smc.b3_opening_drive import DDEMarketSnapshot, PostAuctionOpenDetector

        active_1m_candle: Optional[Candle] = None
        current_minute_tag: Optional[int] = None
        consecutive_failures = 0
        last_reconnect_time = 0.0
        session_started = False
        session_closed_for_day = False
        pending_first_open: Optional[float] = None
        open_cutoff = self.market_open_time or dt_time(9, 3)
        open_detector = PostAuctionOpenDetector(fallback_open_time=open_cutoff)
        last_premarket_poll = 0.0
        last_fresh_check_time = 0.0
        last_session_date = None

        def poll_open_snapshot(ts_naive: datetime) -> DDEMarketSnapshot:
            raw = {
                "ULT": query_item_fast(f"{self.symbol}.ULT"),
                "ABE": query_item_fast(f"{self.symbol}.ABE"),
                "NEG": query_item_fast(f"{self.symbol}.NEG"),
                "DAT": query_item_fast(f"{self.symbol}.DAT"),
                "HOR": query_item_fast(f"{self.symbol}.HOR"),
                "FLEI": query_item_fast(f"{self.symbol}.FLEI"),
                "PRT": query_item_fast(f"{self.symbol}.PRT"),
                "QTE": query_item_fast(f"{self.symbol}.QTE"),
            }
            return DDEMarketSnapshot.from_raw_dict(raw, timestamp=ts_naive)

        while self.running:
            try:
                now = datetime.now(TZ_BRASILIA)
                now_naive = now.replace(tzinfo=None)

                # Reset automático na virada de dia
                if last_session_date is not None and now.date() != last_session_date:
                    session_started = False
                    session_closed_for_day = False
                    pending_first_open = None
                    active_1m_candle = None
                    current_minute_tag = None
                    open_detector.reset_for_day(now.date())
                last_session_date = now.date()

                # Se antes das 09h00, coleta referência de D-1 (baixa frequência) e aguarda
                if now.hour < 9:
                    t_mono = time.time()
                    if t_mono - last_premarket_poll >= 2.0:
                        last_premarket_poll = t_mono
                        if hconv:
                            snap_pre = poll_open_snapshot(now_naive)
                            open_detector.update(snap_pre)
                    time.sleep(0.5)
                    continue

                # Após encerramento confirmado (HOR/NEG congelados pós-18:25), aguarda em standby
                if session_closed_for_day:
                    time.sleep(2.0)
                    continue

                # Filtro real de leilão de abertura (DAT, HOR, FLEI, PRT/QTE, ABE, NEG + fallback):
                # Elimina abertura fantasma com fechamento de D-1 e respeita prorrogações de leilão.
                if not session_started:
                    if not hconv:
                        t_now = time.time()
                        if t_now - last_reconnect_time >= 2.5:
                            last_reconnect_time = t_now
                            reconnect_dde()
                        time.sleep(0.25)
                        continue
                    snap_open = poll_open_snapshot(now_naive)
                    is_open, true_open, reason = open_detector.update(snap_open)
                    if not is_open:
                        time.sleep(0.20)
                        continue
                    # Se o terminal foi aberto já depois do pregão encerrado (ex.: à noite)
                    if now_naive.time() >= dt_time(18, 25) and not open_detector.is_fresh_market_activity(snap_open):
                        session_closed_for_day = True
                        time.sleep(2.0)
                        continue
                    session_started = True
                    pending_first_open = true_open
                    if self.market_open_time is None and open_detector.actual_open_time is not None:
                        self.actual_market_open = open_detector.actual_open_time
                    if true_open:
                        op_fmt = f"{true_open:,.0f}".replace(",", ".")
                        ot_str = (self.actual_market_open or open_detector.actual_open_time or now_naive.time()).strftime("%H:%M")
                        print(f"[DDE_LIGHT] 🔔 Abertura real detectada: {self.symbol} @ {op_fmt} ({ot_str}) [{reason}]", flush=True)

                t0 = time.perf_counter()
                val_str = query_item_fast(f"{self.symbol}.ULT")
                t1 = time.perf_counter()
                cycle_ms = (t1 - t0) * 1000.0
                self.health.latency_ms = cycle_ms
                self.health.last_received_time = now

                # Auto-reconexão se houver falhas consecutivas (> 2.5s)
                if not val_str:
                    consecutive_failures += 1
                    t_now = time.time()
                    if consecutive_failures >= 30 and (t_now - last_reconnect_time >= 2.5):
                        last_reconnect_time = t_now
                        reconnect_dde()
                        consecutive_failures = 0
                    time.sleep(0.08)
                    continue

                consecutive_failures = 0

                try:
                    clean_val = val_str.replace('.', '').replace(',', '.')
                    price = float(clean_val)
                    if price <= 0:
                        time.sleep(0.08)
                        continue
                except ValueError:
                    time.sleep(0.08)
                    continue

                self.last_price = price
                self.health.last_event_time = now
                self.health.error_message = ""

                # Agregação determinística minuto a minuto sincronizada com o relógio B3
                min_tag = (now.hour * 60) + now.minute
                if current_minute_tag is None:
                    first_o = pending_first_open if (pending_first_open and pending_first_open > 0) else price
                    pending_first_open = None
                    current_minute_tag = min_tag
                    active_1m_candle = Candle(
                        timeframe=1,
                        open_time=now,
                        close_time=now,
                        open=first_o,
                        high=max(first_o, price),
                        low=min(first_o, price),
                        close=price,
                        volume=1.0,
                        trades_count=1,
                        is_closed=False
                    )
                elif min_tag != current_minute_tag:
                    # Minuto anterior encerrou: fechar e despachar barra de 1m
                    if active_1m_candle is not None:
                        active_1m_candle.is_closed = True
                        active_1m_candle.close_time = now
                        if self.on_candle_callback:
                            try:
                                self.on_candle_callback(active_1m_candle)
                            except Exception as cb_err:
                                print(f"[{now.strftime('%H:%M:%S')}] Erro ao despachar candle: {cb_err}", flush=True)

                    # Após 18:25, verifica se DAT/HOR/NEG realmente avançaram (evita barras fantasmas à noite)
                    if now_naive.time() >= dt_time(18, 25):
                        snap_chk = DDEMarketSnapshot.from_raw_dict(
                            {
                                "ULT": val_str,
                                "NEG": query_item_fast(f"{self.symbol}.NEG"),
                                "DAT": query_item_fast(f"{self.symbol}.DAT"),
                                "HOR": query_item_fast(f"{self.symbol}.HOR"),
                            },
                            timestamp=now_naive,
                        )
                        if not open_detector.is_fresh_market_activity(snap_chk):
                            active_1m_candle = None
                            current_minute_tag = None
                            session_closed_for_day = True
                            print(f"[DDE_LIGHT] ⏸️ Pregão encerrado (relógio B3 congelado). Pausando geração de barras até o próximo dia.", flush=True)
                            time.sleep(2.0)
                            continue
                    else:
                        # Mantém referência de HOR/NEG atualizada em baixa frequência (a cada 60s)
                        t_mono = time.time()
                        if t_mono - last_fresh_check_time >= 55.0:
                            last_fresh_check_time = t_mono
                            snap_ref = DDEMarketSnapshot.from_raw_dict(
                                {
                                    "ULT": val_str,
                                    "NEG": query_item_fast(f"{self.symbol}.NEG"),
                                    "DAT": query_item_fast(f"{self.symbol}.DAT"),
                                    "HOR": query_item_fast(f"{self.symbol}.HOR"),
                                },
                                timestamp=now_naive,
                            )
                            open_detector.is_fresh_market_activity(snap_ref)

                    # Iniciar novo candle de 1m para o minuto atual
                    current_minute_tag = min_tag
                    active_1m_candle = Candle(
                        timeframe=1,
                        open_time=now,
                        close_time=now,
                        open=price,
                        high=price,
                        low=price,
                        close=price,
                        volume=1.0,
                        trades_count=1,
                        is_closed=False
                    )
                else:
                    # Atualização contínua intra-minuto (sub-100ms)
                    if active_1m_candle is not None:
                        active_1m_candle.high = max(active_1m_candle.high, price)
                        active_1m_candle.low = min(active_1m_candle.low, price)
                        active_1m_candle.close = price
                        active_1m_candle.close_time = now
                        active_1m_candle.volume += 1.0
                        active_1m_candle.trades_count += 1

            except Exception as e:
                print(f"[DDE_LIGHT_ERR] {e}", flush=True)
                self.health.error_message = f"Erro no poll DDE Light: {e}"

            time.sleep(0.08)  # 80ms descanso: ~12 ticks/s, sem congestionamento na fila DDE

        # Encerramento na thread
        self.user32.DdeDisconnect(hconv)
        self.user32.DdeFreeStringHandle(id_inst.value, hsz_srv)
        self.user32.DdeFreeStringHandle(id_inst.value, hsz_top)
        self.user32.DdeUninitialize(id_inst.value)
        self.health.connected = False

    def _query_item(self, item_name: str, timeout_ms: int = 400) -> Optional[str]:
        """Consulta síncrona sob demanda para ferramentas como scan-dde."""
        WINSTA_ALL = 0x37F
        DESKTOP_ALL = 0x1FF
        hwinsta = self.user32.OpenWindowStationW("winsta0", False, WINSTA_ALL)
        if hwinsta:
            self.user32.SetProcessWindowStation(hwinsta)
            hdesk = self.user32.OpenDesktopW("default", 0, False, DESKTOP_ALL)
            if hdesk:
                self.user32.SetThreadDesktop(hdesk)

        # Se chamada fora da thread, cria contexto rápido
        id_inst = wintypes.DWORD(0)
        cb_func = PFNCALLBACK(lambda *args: 0)
        self.user32.DdeInitializeW(ctypes.byref(id_inst), cb_func, 0, 0)
        hsz_srv = self.user32.DdeCreateStringHandleW(id_inst.value, self.service_name, CP_WINUNICODE)
        hsz_top = self.user32.DdeCreateStringHandleW(id_inst.value, self.topic_name, CP_WINUNICODE)
        hconv = self.user32.DdeConnect(id_inst.value, hsz_srv, hsz_top, None)
        val = None
        if hconv:
            hsz_item = self.user32.DdeCreateStringHandleW(id_inst.value, item_name, CP_WINUNICODE)
            pdw_res = wintypes.DWORD(0)
            hdata = self.user32.DdeClientTransaction(
                None, 0, hconv, hsz_item, CF_TEXT, XTYP_REQUEST, timeout_ms, ctypes.byref(pdw_res)
            )
            if hdata:
                size = self.user32.DdeGetData(hdata, None, 0, 0)
                if size > 0:
                    buf = ctypes.create_string_buffer(size)
                    self.user32.DdeGetData(hdata, buf, size, 0)
                    val = buf.value.decode('latin-1', errors='replace').strip()
                self.user32.DdeFreeDataHandle(hdata)
            self.user32.DdeFreeStringHandle(id_inst.value, hsz_item)
            self.user32.DdeDisconnect(hconv)
        self.user32.DdeFreeStringHandle(id_inst.value, hsz_srv)
        self.user32.DdeFreeStringHandle(id_inst.value, hsz_top)
        self.user32.DdeUninitialize(id_inst.value)
        return val

    def disconnect(self):
        self.running = False
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=2.0)
        self.health.connected = False
        self.health.status = FeedConnectionStatus.DISCONNECTED
