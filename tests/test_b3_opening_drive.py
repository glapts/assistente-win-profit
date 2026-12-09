"""
tests/test_b3_opening_drive.py
===============================================================================
Testes unitários isolados da Fase 1 (B3 Opening Drive 09:00–09:15) e do
detector real pós-leilão / anti-barras-fantasmas do ProfitDDEFeed.
Nunca escreve nem modifica arquivos reais em data/.
===============================================================================
"""

import json
import os
import tempfile
import unittest
from datetime import date, datetime, time as dtime

from core.smc.b3_opening_drive import (
    DDEMarketSnapshot,
    OpeningCandle,
    OpeningFlowSnapshot,
    OpeningZoneRef,
    PostAuctionOpenDetector,
    OpeningCandleTracker,
    OpeningDriveDecisionEngine,
    append_opening_alert_json,
    build_auction_radar_summary,
    compute_zones_snapshot_meta,
    parse_br_date,
    parse_br_float,
    parse_br_time,
)
from whale_ny_monitor import NYCashOpenManager, WhaleCluster, WhaleNYMonitor


class TestB3OpeningDrive(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.zones_path = os.path.join(self._tmp_dir.name, "niveis_test.json")
        self.log_path = os.path.join(self._tmp_dir.name, "sinais_abertura_test.json")

        self.fixture_zones = {
            "versao_contrato": "2.0",
            "ativo": "WINZ26",
            "data_referencia": "2026-12-08",
            "dealing_range": {
                "topo_estrutural": 179800.0,
                "fundo_estrutural": 160280.0,
                "equilibrium_50": 170040.0,
            },
            "zonas_fvg": [
                {
                    "id": "ZONA_19_BREAKDOWN_ABERTURA_169550",
                    "tipo_original": "BEARISH",
                    "top": 169600.0,
                    "ce_50": 169550.0,
                    "bottom": 169500.0,
                    "setup_primario": "CONTINUATION_SELL",
                    "stop_sugerido_pts": 250.0,
                    "alvo_sugerido_pts": 400.0,
                    "status": "UNMITIGATED",
                },
                {
                    "id": "ZONA_20_SUPORTE_MIN_07DEZ_168850",
                    "tipo_original": "BULLISH",
                    "top": 168900.0,
                    "ce_50": 168850.0,
                    "bottom": 168800.0,
                    "setup_primario": "CONTINUATION_BUY",
                    "stop_sugerido_pts": 250.0,
                    "alvo_sugerido_pts": 400.0,
                    "status": "UNMITIGATED",
                },
                {
                    "id": "ZONA_21_BREAKDOWN_MIN_07DEZ_168700",
                    "tipo_original": "BEARISH",
                    "top": 168750.0,
                    "ce_50": 168700.0,
                    "bottom": 168650.0,
                    "setup_primario": "CONTINUATION_SELL",
                    "stop_sugerido_pts": 250.0,
                    "alvo_sugerido_pts": 400.0,
                    "status": "UNMITIGATED",
                },
            ],
        }
        with open(self.zones_path, "w", encoding="utf-8") as f:
            json.dump(self.fixture_zones, f)

        self.zones = [OpeningZoneRef.coerce(z) for z in self.fixture_zones["zonas_fvg"]]

    def tearDown(self):
        self._tmp_dir.cleanup()

    def test_01_parsers_and_real_dde_snapshot(self):
        raw = {
            "ULT": "168100,00",
            "ABE": "169200,00",
            "FEC": "169540,00",
            "MED": "167731,15",
            "DAT": "08/12/2026",
            "HOR": "18:31:24",
            "FLEI": "-",
            "PRT": "0,00",
            "QTE": "0,00",
            "AJU": "168176,00",
            "AJA": "169351,00",
            "NEG": "6352089,00",
            "VPJ": "677830001457,00",
            "QUL": "4,00",
            "OCP": "168095,00",
            "OVD": "168105,00",
            "VOC": "120,00",
            "VOV": "40,00",
            "AGRVOLC": "7434799,00",
            "AGRVOLV": "7462930,00",
            "AGRNEGC": "2412776,00",
            "AGRNEGV": "2393795,00",
            "DUV": "7",
        }
        snap = DDEMarketSnapshot.from_raw_dict(raw, timestamp=datetime(2026, 12, 8, 18, 32, 0))
        self.assertEqual(snap.ult, 168100.0)
        self.assertEqual(snap.abe, 169200.0)
        self.assertEqual(snap.med, 167731.15)
        self.assertEqual(snap.dat, date(2026, 12, 8))
        self.assertEqual(snap.hor, dtime(18, 31, 24))
        self.assertFalse(snap.in_auction)
        self.assertEqual(snap.spread_pts, 10.0)
        self.assertAlmostEqual(snap.l1_buy_ratio, 0.75)
        self.assertEqual(snap.duv, 7)
        self.assertIsNone(parse_br_float("-"))
        self.assertIsNone(parse_br_date("-"))
        self.assertIsNone(parse_br_time("-"))

    def test_02_post_auction_blocks_prev_close_and_uses_real_abe(self):
        """Reproduz 08/12: leilão só libera às 09:03:15; C1.open deve ser 169.200 (ABE), nunca 169.540 (FEC)."""
        det = PostAuctionOpenDetector()

        # 08:58 — dado de D-1 + leilão com preço teórico
        s_pre = DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 8, 58, 0),
            ult=169540.0, abe=171020.0, fec=169540.0, neg=6593120,
            dat=date(2026, 12, 7), hor=dtime(18, 25, 0), flei="09:00:00",
            prt=169200.0, qte=15000.0,
        )
        ok, _, reason = det.update(s_pre)
        self.assertFalse(ok)
        self.assertEqual(reason, "PRE_MARKET")

        # 09:03:00 — leilão prorrogado até 09:03:15 (ULT ainda 169.540)
        s_auc = DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 3, 0),
            ult=169540.0, abe=171020.0, fec=169540.0, neg=6593120,
            dat=date(2026, 12, 8), hor=dtime(9, 0, 0), flei="09:03:15",
            prt=169200.0, qte=22000.0,
        )
        ok, _, reason = det.update(s_auc)
        self.assertFalse(ok)
        self.assertIn("IN_AUCTION_FLEI", reason)

        # 09:03:15 — leilão encerrou! FLEI='-', ABE=169.200, ULT=169.050, NEG resetou
        s_open = DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 3, 15),
            ult=169050.0, abe=169200.0, fec=169540.0, neg=1250,
            dat=date(2026, 12, 8), hor=dtime(9, 3, 15), flei="-",
            prt=0.0, qte=0.0,
        )
        ok, true_open, reason = det.update(s_open)
        self.assertTrue(ok)
        self.assertEqual(true_open, 169200.0)
        self.assertEqual(det.actual_open_time, dtime(9, 3))
        self.assertEqual(reason, "DDE_DAT_HOR_FLEI_CONFIRMED")

    def test_03_post_auction_handles_0900_and_0905_prorogation(self):
        # Abertura exata às 09:00
        d1 = PostAuctionOpenDetector()
        d1.update(DDEMarketSnapshot(timestamp=datetime(2026, 12, 9, 8, 55), ult=168100.0, neg=6352089, dat=date(2026, 12, 8)))
        ok, op, _ = d1.update(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 9, 9, 0, 1), ult=168300.0, abe=168250.0, neg=300,
            dat=date(2026, 12, 9), hor=dtime(9, 0, 1), flei="-",
        ))
        self.assertTrue(ok)
        self.assertEqual(op, 168250.0)
        self.assertEqual(d1.actual_open_time, dtime(9, 0))

        # Prorrogação até 09:05 (como 03/12)
        d2 = PostAuctionOpenDetector()
        d2.update(DDEMarketSnapshot(timestamp=datetime(2026, 12, 3, 8, 59), ult=173650.0, neg=5000000, dat=date(2026, 12, 2)))
        ok_03, _, _ = d2.update(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 3, 9, 3, 0), ult=173650.0, neg=5000000,
            dat=date(2026, 12, 2), hor=dtime(18, 25, 0),
        ))
        self.assertFalse(ok_03)
        ok_05, op_05, _ = d2.update(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 3, 9, 5, 2), ult=172100.0, abe=172200.0, neg=900,
            dat=date(2026, 12, 3), hor=dtime(9, 5, 2), flei="-",
        ))
        self.assertTrue(ok_05)
        self.assertEqual(op_05, 172200.0)
        self.assertEqual(d2.actual_open_time, dtime(9, 5))

    def test_04_fallback_without_dat_hor_flei_and_post_close_stale_guard(self):
        det = PostAuctionOpenDetector(fallback_open_time=dtime(9, 3))
        det.update(DDEMarketSnapshot(timestamp=datetime(2026, 12, 9, 8, 58), ult=168100.0, abe=169200.0, neg=6352089))
        # Às 09:03:00 ainda parado no fechamento anterior -> NÃO abre!
        ok, _, reason = det.update(DDEMarketSnapshot(timestamp=datetime(2026, 12, 9, 9, 3, 0), ult=168100.0, abe=169200.0, neg=6352089))
        self.assertFalse(ok)
        self.assertEqual(reason, "FALLBACK_STILL_AT_PREV_CLOSE")
        # NEG reseta -> abre!
        ok, op, reason = det.update(DDEMarketSnapshot(timestamp=datetime(2026, 12, 9, 9, 3, 5), ult=168400.0, abe=168380.0, neg=420))
        self.assertTrue(ok)
        self.assertEqual(op, 168380.0)
        self.assertEqual(reason, "FALLBACK_NEG_RESET")

        # Anti-barras-fantasmas após 18:25 com HOR congelado
        s_close_1 = DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 9, 18, 31, 25), ult=168100.0, neg=6352089,
            dat=date(2026, 12, 9), hor=dtime(18, 31, 24),
        )
        self.assertTrue(det.is_fresh_market_activity(s_close_1))
        s_night = DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 9, 22, 48, 0), ult=168100.0, neg=6352089,
            dat=date(2026, 12, 9), hor=dtime(18, 31, 24),
        )
        self.assertFalse(det.is_fresh_market_activity(s_night))

    def test_05_tracker_builds_real_candles_and_avg_ticket_after_d1_reset(self):
        trk = OpeningCandleTracker()
        # Semeia acumuladores enormes de D-1 (7.4M)
        trk.seed_premarket_accumulators(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 8, 55),
            agrvolc=7434799.0, agrvolv=7462930.0, agrnegc=2412776, agrnegv=2393795,
        ))
        # Primeiro tick real às 09:03:05 (resetado para 0 -> 100C / 900V)
        trk.update_snapshot(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 3, 5), dat=date(2026, 12, 8), hor=dtime(9, 3, 5),
            ult=169000.0, abe=169200.0, agrvolc=100.0, agrvolv=900.0, agrnegc=50, agrnegv=90, qul=150.0,
        ), true_open_price=169200.0)
        # Mais agressão vendedora às 09:03:45 (+100C/+1000V, +40NC/+100NV -> ticket venda = 10.0)
        trk.update_snapshot(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 3, 45), dat=date(2026, 12, 8), hor=dtime(9, 3, 45),
            ult=168790.0, agrvolc=200.0, agrvolv=1900.0, agrnegc=90, agrnegv=190, qul=300.0,
        ))
        # Virada p/ 09:04 fecha 1m C1
        cl_1 = trk.update_snapshot(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 4, 2), dat=date(2026, 12, 8), hor=dtime(9, 4, 2),
            ult=168850.0, agrvolc=300.0, agrvolv=2100.0, agrnegc=120, agrnegv=220,
        ))
        self.assertEqual(len(cl_1), 1)
        self.assertEqual(cl_1[0].timeframe, 1)
        self.assertEqual(cl_1[0].open, 169200.0)
        self.assertEqual(cl_1[0].close, 168790.0)
        self.assertEqual(cl_1[0].max_qul, 300.0)
        self.assertGreaterEqual(cl_1[0].sell_vol, 1000.0)
        self.assertAlmostEqual(cl_1[0].avg_sell_ticket, 10.0)

        # Virada p/ 09:05 fecha 5m C1
        cl_5 = trk.update_snapshot(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 5, 1), dat=date(2026, 12, 8), hor=dtime(9, 5, 1),
            ult=168550.0, agrvolc=400.0, agrvolv=3100.0, agrnegc=150, agrnegv=320,
        ))
        self.assertEqual(len(cl_5), 1)
        self.assertEqual(cl_5[0].timeframe, 5)
        self.assertEqual(cl_5[0].slot_index, 1)
        self.assertEqual(cl_5[0].open, 169200.0)

    def test_06_1m_c1_is_radar_only_and_does_not_consume_quota(self):
        eng = OpeningDriveDecisionEngine()
        c1_1m = OpeningCandle(
            timeframe=1, slot_index=1,
            open_time=datetime(2026, 12, 8, 9, 3),
            close_time=datetime(2026, 12, 8, 9, 4),
            open=169200.0, high=169210.0, low=168600.0, close=168620.0,
            buy_vol=500.0, sell_vol=2000.0, is_closed=True,
        )
        radar = eng.evaluate_1m_c1(c1_1m, self.zones, now=datetime(2026, 12, 8, 9, 4))
        self.assertIsNotNone(radar)
        self.assertEqual(radar.state, "RADAR_1M_IMPULSE")
        self.assertEqual(radar.direction, "SHORT")
        self.assertFalse(radar.is_executable)
        self.assertEqual(eng.opening_signals_emitted, 0)

    def test_07_opening_ignition_requires_real_flow_no_fake_20_pts(self):
        eng = OpeningDriveDecisionEngine()
        # 5m C1 rompendo ZONA_21 (168.650) com corpo forte (84%) e range 700 pts
        c1_5m = OpeningCandle(
            timeframe=5, slot_index=1,
            open_time=datetime(2026, 12, 8, 9, 0),
            close_time=datetime(2026, 12, 8, 9, 5),
            open=169200.0, high=169210.0, low=168510.0, close=168560.0,
            buy_vol=0.0, sell_vol=0.0, is_closed=True,
        )
        # Sem fluxo (mesmo com macro 20/20 -> 15/15): 30 + 25 + 0 + 15 = 70 < 80 -> NÃO dispara!
        no_flow = eng.evaluate_5m_candle(
            c1_5m, self.zones, flow=OpeningFlowSnapshot(source="NONE"),
            cross_market_pts_raw=20, cross_market_desc="Macro 4/4",
            now=datetime(2026, 12, 8, 9, 5),
        )
        self.assertIsNone(no_flow)

        # Com fluxo DDE unilateral (80% SELL, ticket médio 8.0 cts): 30 + 25 + 35 = 90 >= 80 -> DISPARA!
        c1_5m.buy_vol = 600.0
        c1_5m.sell_vol = 2400.0
        c1_5m.buy_trades = 200
        c1_5m.sell_trades = 300
        al = eng.evaluate_5m_candle(
            c1_5m, self.zones, cross_market_pts_raw=0,
            now=datetime(2026, 12, 8, 9, 5),
        )
        self.assertIsNotNone(al)
        self.assertEqual(al.state, "OPENING_IGNITION")
        self.assertEqual(al.direction, "SHORT")
        self.assertTrue(al.is_executable)
        self.assertEqual(al.score, 90)
        self.assertEqual(al.suggested_size_pct, 50)
        self.assertEqual(al.stop_loss, 168560.0 + 250.0)
        self.assertEqual(al.take_profit, 168560.0 - 400.0)

        # Supressão de conflito: LONG em 168.700 dentro de 5 min deve ser BLOQUEADO!
        sup, msg = eng.is_suppressed_opposite(168700.0, "LONG", datetime(2026, 12, 8, 9, 6))
        self.assertTrue(sup)
        self.assertIn("CONFLITO SUPRIMIDO", msg)

    def test_08_opening_defense_with_rejection_wick(self):
        eng = OpeningDriveDecisionEngine()
        # 5m C1 varre suporte 168.850 [168800-168900] mas fecha acima com pavio inferior de 65%
        c1_def = OpeningCandle(
            timeframe=5, slot_index=1,
            open_time=datetime(2026, 12, 8, 9, 0),
            close_time=datetime(2026, 12, 8, 9, 5),
            open=169000.0, high=169150.0, low=168650.0, close=169050.0,
            buy_vol=1800.0, sell_vol=600.0, buy_trades=200, sell_trades=200, is_closed=True,
        )
        al = eng.evaluate_5m_candle(c1_def, self.zones, now=datetime(2026, 12, 8, 9, 5))
        self.assertIsNotNone(al)
        self.assertEqual(al.state, "OPENING_DEFENSE")
        self.assertEqual(al.direction, "LONG")
        self.assertTrue(al.is_executable)
        self.assertGreaterEqual(al.score, 85)

    def test_09_exhaustion_blocks_overextended_c1_and_c2(self):
        eng = OpeningDriveDecisionEngine()
        huge_c1 = OpeningCandle(
            timeframe=5, slot_index=1,
            open_time=datetime(2026, 12, 8, 9, 0), close_time=datetime(2026, 12, 8, 9, 5),
            open=170000.0, high=170050.0, low=168500.0, close=168550.0, is_closed=True,
        )
        ex1 = eng.evaluate_5m_candle(huge_c1, self.zones, now=datetime(2026, 12, 8, 9, 5))
        self.assertIsNotNone(ex1)
        self.assertEqual(ex1.state, "EXHAUSTION_WARNING")
        self.assertFalse(ex1.is_executable)

        strong_c1 = OpeningCandle(
            timeframe=5, slot_index=1,
            open_time=datetime(2026, 12, 8, 9, 0), close_time=datetime(2026, 12, 8, 9, 5),
            open=169200.0, high=169220.0, low=168700.0, close=168750.0, is_closed=True,
        )
        strong_c2 = OpeningCandle(
            timeframe=5, slot_index=2,
            open_time=datetime(2026, 12, 8, 9, 5), close_time=datetime(2026, 12, 8, 9, 10),
            open=168750.0, high=168770.0, low=168150.0, close=168200.0, is_closed=True,
        )
        ex2 = eng.evaluate_5m_candle(strong_c2, self.zones, prev_5m_c1=strong_c1, now=datetime(2026, 12, 8, 9, 10))
        self.assertIsNotNone(ex2)
        self.assertEqual(ex2.state, "EXHAUSTION_WARNING")
        self.assertEqual(ex2.blocked_reason, "C2_EXHAUSTION_AFTER_STRONG_C1")

    def test_10_risk_gates_first_stop_and_max_1_signal(self):
        c1_5m = OpeningCandle(
            timeframe=5, slot_index=1,
            open_time=datetime(2026, 12, 8, 9, 0), close_time=datetime(2026, 12, 8, 9, 5),
            open=169200.0, high=169210.0, low=168510.0, close=168560.0,
            buy_vol=400.0, sell_vol=2200.0, buy_trades=150, sell_trades=250, is_closed=True,
        )
        # 1º stop antes das 10:00 trava a abertura
        eng1 = OpeningDriveDecisionEngine()
        blk = eng1.evaluate_5m_candle(c1_5m, self.zones, daily_stops_count=1, now=datetime(2026, 12, 8, 9, 5))
        self.assertIsNotNone(blk)
        self.assertFalse(blk.is_executable)
        self.assertEqual(blk.blocked_reason, "OPENING_FIRST_STOP_LOCKOUT")

        # Máximo de 1 sinal executável por manhã
        eng2 = OpeningDriveDecisionEngine(max_opening_signals=1)
        ok1 = eng2.evaluate_5m_candle(c1_5m, self.zones, now=datetime(2026, 12, 8, 9, 5))
        self.assertTrue(ok1.is_executable)
        c2_indec_prev = OpeningCandle(
            timeframe=5, slot_index=1,
            open_time=datetime(2026, 12, 8, 9, 0), close_time=datetime(2026, 12, 8, 9, 5),
            open=168900.0, high=169100.0, low=168700.0, close=168920.0, is_closed=True,
        )
        c2_5m = OpeningCandle(
            timeframe=5, slot_index=2,
            open_time=datetime(2026, 12, 8, 9, 5), close_time=datetime(2026, 12, 8, 9, 10),
            open=169000.0, high=169010.0, low=168500.0, close=168550.0,
            buy_vol=300.0, sell_vol=2000.0, is_closed=True,
        )
        blk2 = eng2.evaluate_5m_candle(c2_5m, self.zones, prev_5m_c1=c2_indec_prev, now=datetime(2026, 12, 8, 9, 10))
        self.assertIsNotNone(blk2)
        self.assertFalse(blk2.is_executable)
        self.assertEqual(blk2.blocked_reason, "MAX_OPENING_SIGNALS_REACHED")

    def test_11_snapshot_hash_pre_0855_persistence_and_regimes(self):
        meta_pre = compute_zones_snapshot_meta(self.zones_path, ref_time=datetime(2026, 12, 8, 8, 45))
        self.assertTrue(meta_pre["is_pre_0855"])
        self.assertEqual(len(meta_pre["sha256"]), 64)

        meta_post = compute_zones_snapshot_meta(self.zones_path, ref_time=datetime(2026, 12, 8, 9, 2))
        self.assertFalse(meta_post["is_pre_0855"])

        # Regimes B3 + NY intactos
        r_auc, _, b_auc = NYCashOpenManager.get_regime(datetime(2026, 12, 8, 8, 57))
        self.assertEqual(r_auc, "PRE_B3_AUCTION")
        self.assertFalse(b_auc)
        r_b3, _, b_b3 = NYCashOpenManager.get_regime(datetime(2026, 12, 8, 9, 5))
        self.assertEqual(r_b3, "B3_OPENING_DRIVE")
        self.assertFalse(b_b3)
        r_ny, _, b_ny = NYCashOpenManager.get_regime(datetime(2026, 12, 8, 11, 31))
        self.assertEqual(r_ny, "AUCTION_HOLD")
        self.assertTrue(b_ny)

        # Integração end-to-end via WhaleNYMonitor (híbrido DDE + F8 + gravação atômica isolada)
        mon = WhaleNYMonitor(
            zones_json_path=self.zones_path,
            enable_b3_open=True,
            opening_log_path=self.log_path,
        )
        mon.opening_engine.register_zones_snapshot(self.zones_path, ref_time=datetime(2026, 12, 8, 8, 50))
        mon._latest_f8_cluster = WhaleCluster(
            cluster_id="C_F8", start_time=datetime(2026, 12, 8, 9, 4, 50),
            last_time=datetime(2026, 12, 8, 9, 4, 52),
            broker="Morgan", tier="TIER_1_US", side="VENDA",
            total_quantity=600, trades_count=2, vwap_price=168600.0, magnitude="WHALE_BLOCK",
        )
        # Pré-mercado 08:57 -> radar resumo
        s_pre = DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 8, 57), ult=169540.0, fec=169540.0,
            prt=169200.0, qte=18000.0, flei="09:00:00", aja=169351.0, neg=6593120,
            dat=date(2026, 12, 7), duv=1,
        )
        radar_txt = build_auction_radar_summary(s_pre, self.zones, "WINZ26")
        self.assertIn("GAP=-340 pts", radar_txt)
        self.assertIn("ROLAGEM", radar_txt)
        mon.ingest_opening_snapshot(s_pre, emit_console=False, persist=True)

        # Abertura real 09:03:05 (ABE 169.200) -> fecha 1m C1 em 09:04 -> fecha 5m C1 em 09:05 rompendo 168.650
        mon.ingest_opening_snapshot(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 3, 5), dat=date(2026, 12, 8), hor=dtime(9, 3, 5),
            ult=168900.0, abe=169200.0, fec=169540.0, neg=500, flei="-",
            agrvolc=200.0, agrvolv=1200.0, agrnegc=80, agrnegv=120,
        ), emit_console=False, persist=True)
        mon.ingest_opening_snapshot(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 4, 30), dat=date(2026, 12, 8), hor=dtime(9, 4, 30),
            ult=168560.0, abe=169200.0, neg=3500, flei="-",
            agrvolc=500.0, agrvolv=3000.0, agrnegc=180, agrnegv=300,
        ), emit_console=False, persist=True)
        out = mon.ingest_opening_snapshot(DDEMarketSnapshot(
            timestamp=datetime(2026, 12, 8, 9, 5, 1), dat=date(2026, 12, 8), hor=dtime(9, 5, 1),
            ult=168520.0, abe=169200.0, neg=4100, flei="-",
            agrvolc=550.0, agrvolv=3200.0, agrnegc=200, agrnegv=320,
        ), emit_console=False, persist=True)

        self.assertTrue(any(a.state == "OPENING_IGNITION" and a.direction == "SHORT" and a.flow_source == "HYBRID" for a in out))
        self.assertTrue(os.path.exists(self.log_path))
        saved = json.load(open(self.log_path, encoding="utf-8"))
        self.assertGreaterEqual(len(saved["snapshots"]), 1)
        self.assertTrue(saved["snapshots"][0]["is_pre_0855"])

        # Agora, se o usuário apertar F8 às 09:06 em 168.800 (suporte) -> LONG conflitante é SUPRIMIDO!
        conflict_tape = "09:06:10.100\tMorgan\t168.800*\t500\tBTG\tVendedor\n"
        f8_alerts = mon.process_text_payload(conflict_tape, ref_date=datetime(2026, 12, 8, 9, 6, 12), check_staleness=False)
        self.assertEqual(len(f8_alerts), 0)


if __name__ == "__main__":
    unittest.main()
