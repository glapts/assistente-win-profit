"""
tests/test_profit_dll_integration.py
========================================================================================
Testes unitários e de integração da camada ProfitDLL (ctypes), filtros de qualidade
de dados (Bid/Ask, Spread, Volume, Volatilidade) e ponte com o módulo ScalperGlaucio.
========================================================================================
"""

import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from core.contract import TZ_BRASILIA
from core.harness.data_quality_filter import (
    AssetQualityProfile,
    DataQualityConfig,
    DataQualityFilter,
)
from core.harness.scalper_dll_bridge import ScalperDLLBridge
from core.models import Candle
from feeds.base_feed import FeedConnectionStatus, FeedHealth
from feeds.profit_dll_feed import ProfitDLLFeed
from feeds.profit_dll_types import NL_INTERNAL_ERROR, NL_NOT_INITIALIZED, NL_OK, TAssetID, TSystemHealthState, TTradeType
from feeds.profit_dll_wrapper import (
    ProfitDLLWrapper,
    TARGET_ASSETS,
    find_profit_dll,
    resolve_exchange,
)
from run_scalper_glaucio_dll import connect_profit_dll


class _FakeDLLBinary:
    """Simula a interface binária exportada pela ProfitDLL.dll para testes determinísticos."""

    def __init__(self, fail_health_once: bool = False):
        self.subscribed = []
        self.unsubscribed = []
        self.finalized = False
        self.fail_health_once = fail_health_once
        self.health_calls = 0
        self.callbacks = {}

    def DLLInitializeMarketLogin(self, key, user, pwd, state_cb, trade_cb, daily_cb, pb_cb, ob_cb, hist_cb, prog_cb, tiny_cb):
        self.callbacks["state"] = state_cb
        self.callbacks["trade_legacy"] = trade_cb
        self.callbacks["daily"] = daily_cb
        self.callbacks["tiny_book"] = tiny_cb
        state_cb(0, 0)  # Login OK
        state_cb(2, 4)  # Market Conectado
        state_cb(3, 0)  # Ativação OK
        return NL_OK

    def DLLInitializeLogin(self, key, user, pwd, state_cb, h_cb, oc_cb, acc_cb, trade_cb, daily_cb, pb_cb, ob_cb, hist_cb, prog_cb, tiny_cb):
        return self.DLLInitializeMarketLogin(key, user, pwd, state_cb, trade_cb, daily_cb, pb_cb, ob_cb, hist_cb, prog_cb, tiny_cb)

    def SetTradeCallbackV2(self, cb):
        self.callbacks["trade_v2"] = cb
        return NL_OK

    def SetHealthCallback(self, cb):
        self.callbacks["health"] = cb
        return NL_OK

    def SetInvalidTickerCallback(self, cb):
        self.callbacks["invalid_ticker"] = cb
        return NL_OK

    def SubscribeTicker(self, ticker, bolsa):
        t = ticker.value if hasattr(ticker, "value") else ticker
        b = bolsa.value if hasattr(bolsa, "value") else bolsa
        self.subscribed.append((t, b))
        return NL_OK

    def UnsubscribeTicker(self, ticker, bolsa):
        t = ticker.value if hasattr(ticker, "value") else ticker
        b = bolsa.value if hasattr(bolsa, "value") else bolsa
        self.unsubscribed.append((t, b))
        return NL_OK

    def GetHealthStatus(self, state_ptr):
        self.health_calls += 1
        if self.fail_health_once and self.health_calls == 1:
            return NL_INTERNAL_ERROR
        #ctypes byref passes _Pointer / CArgObject
        state_ptr._obj.value = int(TSystemHealthState.Responsive)
        return NL_OK

    def DLLFinalize(self):
        self.finalized = True
        return NL_OK


class TestProfitDLLIntegration(unittest.TestCase):

    def test_exchange_resolution_for_all_10_target_assets(self):
        expected = {
            "DI1F29": "F",
            "DI1F31": "F",
            "WDOFUT": "F",
            "WDOZ26": "F",
            "WINFUT": "F",
            "WINZ26": "F",
            "WSPZ26": "F",
            "ITUB4": "B",
            "PETR4": "B",
            "VALE3": "B",
        }
        self.assertEqual(set(TARGET_ASSETS), set(expected.keys()))
        for ticker, bolsa in expected.items():
            self.assertEqual(resolve_exchange(ticker), bolsa)

    def test_wrapper_getters_and_subscribe_target_assets(self):
        fake_dll = _FakeDLLBinary()
        wrapper = ProfitDLLWrapper(
            dll_path="fake_ProfitDLL.dll",
            activation_key="KEY",
            user="user@test",
            password="secret",
            dll_loader=lambda _p: fake_dll,
        )
        self.assertTrue(wrapper.connect(timeout_seconds=0.2))
        subs = wrapper.subscribe_target_assets(TARGET_ASSETS)
        self.assertTrue(all(subs.values()))
        self.assertEqual(len(fake_dll.subscribed), 10)
        self.assertIn(("WINZ26", "F"), fake_dll.subscribed)
        self.assertIn(("PETR4", "B"), fake_dll.subscribed)

        # Simula callbacks TinyBook (Bid=0, Ask=1) e Trade legado via stdcall
        asset_win = TAssetID(ticker="WINZ26", bolsa="F", feed=0)
        fake_dll.callbacks["tiny_book"](asset_win, 180000.0, 25, 0)
        fake_dll.callbacks["tiny_book"](asset_win, 180005.0, 30, 1)
        fake_dll.callbacks["trade_legacy"](
            asset_win, "01/12/2026 09:05:12.100", 101, 180005.0, 900025.0, 50, 3, 8, int(TTradeType.AggressorBuyer), 0
        )

        self.assertEqual(wrapper.GetLastPrice("WINZ26"), 180005.0)
        self.assertEqual(wrapper.GetBid("WINZ26"), 180000.0)
        self.assertEqual(wrapper.GetAsk("WINZ26"), 180005.0)
        self.assertEqual(wrapper.GetVolume("WINZ26"), 50.0)

        wrapper.disconnect()
        self.assertTrue(fake_dll.finalized)

    def test_reconnect_after_5_seconds_when_dll_fails(self):
        fake_dll = _FakeDLLBinary(fail_health_once=True)
        wrapper = ProfitDLLWrapper(
            dll_path="fake_ProfitDLL.dll",
            activation_key="KEY",
            user="user@test",
            password="secret",
            dll_loader=lambda _p: fake_dll,
        )
        wrapper.connect(timeout_seconds=0.2)
        wrapper.subscribe_ticker("WINZ26", "F")

        ok, _ = wrapper.check_health()
        self.assertFalse(ok)

        with patch("feeds.profit_dll_wrapper.time.sleep") as mock_sleep:
            reconnected = wrapper.reconnect_with_backoff()
            self.assertTrue(reconnected)
            mock_sleep.assert_called_with(5.0)

        ok2, _ = wrapper.check_health()
        self.assertTrue(ok2)

    def test_data_quality_filter_checks_spread_volume_and_volatility(self):
        flt = DataQualityFilter(
            DataQualityConfig(
                overrides={
                    "WINZ26": AssetQualityProfile(
                        max_spread=10.0,
                        min_candle_volume=100.0,
                        min_volatility=10.0,
                        max_volatility=300.0,
                        max_quote_age_ms=5000.0,
                    )
                }
            )
        )
        now = datetime(2026, 12, 1, 10, 15, tzinfo=TZ_BRASILIA)
        healthy = FeedHealth(connected=True, source_name="ProfitDLL", status=FeedConnectionStatus.CONNECTED)

        good_candle = Candle(
            timeframe=1, open_time=now, close_time=now,
            open=180000.0, high=180080.0, low=179990.0, close=180070.0, volume=250.0
        )
        flt.update_candle("WINZ26", good_candle)
        dec_ok = flt.evaluate("WINZ26", good_candle, bid=180065.0, ask=180070.0, session_volume=5000.0, last_update=now, feed_health=healthy, now=now)
        self.assertTrue(dec_ok.approved)
        self.assertEqual(dec_ok.spread, 5.0)

        # Spread largo -> bloqueia
        dec_wide = flt.evaluate("WINZ26", good_candle, bid=180050.0, ask=180080.0, session_volume=5000.0, last_update=now, feed_health=healthy, now=now)
        self.assertFalse(dec_wide.approved)
        self.assertTrue(any("WIDE_SPREAD" in r for r in dec_wide.reasons))

        # Volume baixo -> bloqueia
        low_vol_candle = Candle(
            timeframe=1, open_time=now, close_time=now,
            open=180000.0, high=180040.0, low=180000.0, close=180030.0, volume=20.0
        )
        dec_vol = flt.evaluate("WINZ26", low_vol_candle, bid=180025.0, ask=180030.0, session_volume=5000.0, last_update=now, feed_health=healthy, now=now)
        self.assertFalse(dec_vol.approved)
        self.assertTrue(any("LOW_CANDLE_VOLUME" in r for r in dec_vol.reasons))

        # Quote velha (stale) -> bloqueia
        dec_stale = flt.evaluate(
            "WINZ26", good_candle, bid=180065.0, ask=180070.0, session_volume=5000.0,
            last_update=now - timedelta(seconds=10), feed_health=healthy, now=now
        )
        self.assertFalse(dec_stale.approved)
        self.assertTrue(any("STALE_QUOTE" in r for r in dec_stale.reasons))

    def test_end_to_end_dll_bridge_preserves_scalper_glaucio_and_filters_signals(self):
        fake_dll = _FakeDLLBinary()
        wrapper = ProfitDLLWrapper(
            dll_path="fake_ProfitDLL.dll",
            activation_key="KEY",
            user="user@test",
            password="secret",
            dll_loader=lambda _p: fake_dll,
        )
        feed = ProfitDLLFeed(wrapper=wrapper, enable_watchdog=False)
        bridge = ScalperDLLBridge(feed=feed, strategy_tickers=("WINZ26",), watch_tickers=("WINZ26",), beep_on_signal=False)
        bridge.start()

        # Book Bid/Ask saudável (spread 5 pts <= 10 pts)
        wrapper.ingest_book_top("WINZ26", bid=166185.0, bid_qty=20, ask=166190.0, ask_qty=20)

        base = datetime(2026, 12, 1, 9, 3, 5, tzinfo=TZ_BRASILIA)
        # Candle 1 (09:03): O 166000, H 166050, L 165980, C 166040
        wrapper.ingest_trade("WINZ26", "F", base, 166000.0, 60, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", base + timedelta(seconds=10), 166050.0, 40, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", base + timedelta(seconds=20), 165980.0, 30, 1.0, int(TTradeType.AggressorSeller), "SELL")
        wrapper.ingest_trade("WINZ26", "F", base + timedelta(seconds=30), 166040.0, 40, 1.0, int(TTradeType.AggressorBuyer), "BUY")

        # Candle 2 (09:04): O 166040, H 166150, L 166030, C 166140 (fecha Candle 1)
        m2 = base + timedelta(minutes=1)
        wrapper.ingest_trade("WINZ26", "F", m2, 166040.0, 50, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m2 + timedelta(seconds=10), 166030.0, 50, 1.0, int(TTradeType.AggressorSeller), "SELL")
        wrapper.ingest_trade("WINZ26", "F", m2 + timedelta(seconds=20), 166150.0, 50, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m2 + timedelta(seconds=30), 166140.0, 50, 1.0, int(TTradeType.AggressorBuyer), "BUY")

        # Candle 3 (09:05): O 166140, H 166200, L 166060, C 166190 -> Bullish FVG (Gap 10 pts, CE 166055)
        m3 = base + timedelta(minutes=2)
        wrapper.ingest_trade("WINZ26", "F", m3, 166140.0, 50, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m3 + timedelta(seconds=10), 166060.0, 50, 1.0, int(TTradeType.AggressorSeller), "SELL")
        wrapper.ingest_trade("WINZ26", "F", m3 + timedelta(seconds=20), 166200.0, 50, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m3 + timedelta(seconds=30), 166190.0, 50, 1.0, int(TTradeType.AggressorBuyer), "BUY")

        # Atualiza topo de book com timestamp recente antes do fechamento do candle 3
        wrapper.ingest_book_top("WINZ26", bid=166185.0, bid_qty=20, ask=166190.0, ask_qty=20, timestamp=m3 + timedelta(minutes=1))
        # Virada de minuto 09:06 fecha Candle 3 e dispara sinal no ScalperGlaucio
        feed.flush_stale_minutes(now=m3 + timedelta(minutes=1))

        self.assertEqual(len(bridge.approved_history), 1, f"Rejeitados: {[r.quality.reasons for r in bridge.rejected_history]}")
        sig = bridge.approved_history[0].signal
        self.assertEqual(sig.direction, "LONG")
        self.assertEqual(sig.ce_50, 166055.0)
        self.assertEqual(sig.target_price, 166155.0)
        self.assertEqual(sig.stop_price, 165905.0)

        # Testa também bloqueio pelo DataQualityFilter quando spread abrir no segundo sinal
        wrapper.ingest_book_top("WINZ26", bid=166100.0, bid_qty=5, ask=166160.0, ask_qty=5, timestamp=m3 + timedelta(minutes=4))
        m4 = m3 + timedelta(minutes=1)
        m5 = m3 + timedelta(minutes=2)
        m6 = m3 + timedelta(minutes=3)
        wrapper.ingest_trade("WINZ26", "F", m4, 166190.0, 200, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m5, 166220.0, 200, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m5 + timedelta(seconds=15), 166320.0, 200, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m6, 166300.0, 200, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_trade("WINZ26", "F", m6 + timedelta(seconds=15), 166400.0, 200, 1.0, int(TTradeType.AggressorBuyer), "BUY")
        wrapper.ingest_book_top("WINZ26", bid=166300.0, bid_qty=5, ask=166360.0, ask_qty=5, timestamp=m6 + timedelta(minutes=1))
        feed.flush_stale_minutes(now=m6 + timedelta(minutes=1))
        self.assertEqual(len(bridge.approved_history), 1)
        self.assertGreaterEqual(len(bridge.rejected_history), 1)
        self.assertTrue(any("WIDE_SPREAD" in r for r in bridge.rejected_history[-1].quality.reasons))
        bridge.stop()

    def test_connect_profit_dll_skip_auth_modes(self):
        fake_ok = _FakeDLLBinary()
        # 1. skip_auth=False sem credenciais deve falhar
        with patch.dict(os.environ, {"PROFIT_ACTIVATION_KEY": "", "PROFIT_USER": "", "PROFIT_PASSWORD": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                connect_profit_dll(skip_auth=False)

            # 2. skip_auth=True sem credenciais + DLL responsiva (NL_OK) conecta sem erro
            w_ok = ProfitDLLWrapper(dll_path="fake_ProfitDLL.dll", skip_auth=True, dll_loader=lambda _p: fake_ok)
            feed_ok, is_conn = connect_profit_dll(skip_auth=True, wrapper=w_ok)
            self.assertTrue(is_conn)
            self.assertTrue(feed_ok.wrapper.initialized)
            feed_ok.disconnect()

            # 3. skip_auth=True com DLL ainda não inicializada (NL_NOT_INITIALIZED) não aborta
            class _UninitDLL(_FakeDLLBinary):
                def GetHealthStatus(self, state_ptr):
                    return NL_NOT_INITIALIZED

            w_uninit = ProfitDLLWrapper(dll_path="fake_ProfitDLL.dll", skip_auth=True, dll_loader=lambda _p: _UninitDLL())
            feed_wait, is_conn_wait = connect_profit_dll(skip_auth=True, wrapper=w_uninit)
            self.assertFalse(is_conn_wait)
            self.assertTrue(feed_wait.wrapper.dll_loaded)

            # 4. skip_auth=True com falha ao carregar DLL também não lança exceção
            w_missing = ProfitDLLWrapper(
                dll_path="nao_existe.dll",
                skip_auth=True,
                dll_loader=lambda _p: (_ for _ in ()).throw(OSError("DLL missing")),
            )
            feed_miss, is_conn_miss = connect_profit_dll(skip_auth=True, wrapper=w_missing)
            self.assertFalse(is_conn_miss)
            self.assertFalse(feed_miss.wrapper.dll_loaded)

            # 5. connect() com skip_auth=False e Market Data não conectado (ex.: licença expirada) retorna False sem travar
            class _ExpiredDLL(_FakeDLLBinary):
                def DLLInitializeMarketLogin(self, key, user, pwd, state_cb, trade_cb, daily_cb, pb_cb, ob_cb, hist_cb, prog_cb, tiny_cb):
                    state_cb(0, 1)  # Login recusado / expirado
                    state_cb(2, 0)  # Market desconectado
                    return NL_OK

            w_exp = ProfitDLLWrapper(
                dll_path="fake_ProfitDLL.dll",
                activation_key="EXPIRED",
                user="u",
                password="p",
                dll_loader=lambda _p: _ExpiredDLL(),
            )
            self.assertFalse(w_exp.connect(timeout_seconds=0.15))
            self.assertFalse(w_exp.initialized)
            self.assertIn("states=", w_exp.last_error)

    def test_real_profit_dll_exports_load_if_present(self):
        real_dll = find_profit_dll()
        if not real_dll:
            self.skipTest("ProfitDLL.dll não presente nesta máquina.")
        wrapper = ProfitDLLWrapper(dll_path=real_dll)
        dll = wrapper._load_dll_binary()
        for fn in ("DLLInitializeMarketLogin", "DLLInitializeLogin", "DLLFinalize", "SubscribeTicker", "TranslateTrade", "GetHealthStatus"):
            self.assertTrue(hasattr(dll, fn), f"Função ausente na ProfitDLL real: {fn}")


if __name__ == "__main__":
    unittest.main()
