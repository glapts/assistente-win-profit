import sys
import os
import json
from datetime import datetime

print("==================================================================")
print("        AUDITORIA COMPLETA DE FUNCIONAMENTO: WHALE FLOW MONITOR   ")
print("==================================================================")

from whale_ny_monitor import (
    WhaleNYMonitor,
    TimesTradesParser,
    WhaleClusterAggregator,
    SMCZonesManager,
    NYCashOpenManager,
    CrossMarketState,
    WhaleDecisionEngine,
    VisualConsoleRenderer,
    classify_broker,
    classify_magnitude,
    sanitize_price,
    sanitize_quantity
)

# 1. Auditoria das Zonas SMC
zones_path = os.path.join("data", "niveis_60m.json")
with open(zones_path, "r", encoding="utf-8") as f:
    zdata = json.load(f)
zmgr = SMCZonesManager(zones_path)
print(f"[1/7] Zonas SMC Carregadas     : {len(zmgr.zones)} zonas | Ativo: {zdata.get('ativo')} | Topo: {zdata['dealing_range']['topo_estrutural']} | Fundo: {zdata['dealing_range']['fundo_estrutural']}")

# 2. Auditoria do Runtime State & Circuit Breaker
monitor = WhaleNYMonitor()
monitor.update_cross_market_from_runtime()
print(f"[2/7] Sincronização Runtime    : Stops: {monitor.daily_stops_count}/{monitor.max_daily_stops} | CB Lockout: {monitor.circuit_breaker_active} | Trading Enabled: {monitor.trading_enabled}")

# 3. Auditoria do Regime de Horário (não bloqueado fora do leilão NY 11:30-11:33)
now = datetime.now()
if now.hour == 11 and 30 <= now.minute <= 33:
    now = now.replace(minute=35)
regime_id, regime_desc, is_blocked = NYCashOpenManager.get_regime(now)
print(f"[3/7] Regime Horário ({now.strftime('%H:%M:%S')}) : Regime: {regime_id} | Desc: {regime_desc} | Bloqueado: {is_blocked}")

# Seleciona uma zona ativa do niveis_60m.json para validação
target_zone = zmgr.zones[0] if zmgr.zones else None
assert target_zone is not None, "Nenhuma zona ativa carregada de niveis_60m.json"
test_price = target_zone.ce_50
p_fmt = f"{test_price:,.0f}".replace(",", ".")

# 4. Auditoria do Parser de Times & Trades
raw_line = f"09:35:10.500\tMorgan\t{p_fmt}*\t500\tBTG\tComprador"
rec = TimesTradesParser.parse_line(raw_line)
assert rec is not None, "Falha no parser do T&T"
assert rec.broker == "Morgan", "Falha no broker"
assert rec.quantity == 500, "Falha na quantidade"
assert rec.price == test_price, "Falha no preço"
print(f"[4/7] Parser Times & Trades    : OK -> {rec.broker} agrediu {rec.quantity} cts @ {rec.price}")

# 5. Auditoria do Agregador de Clusters (3s)
agg = WhaleClusterAggregator(window_seconds=3.0)
c1 = agg.add_trade(rec)
assert c1 is not None, "Falha: cluster deveria ser confirmado com 500 cts"
print(f"[5/7] Agregação de Clusters    : OK -> Cluster total {c1.total_quantity} cts em {c1.trades_count} fatiamentos [{c1.magnitude}]")

# 6. Auditoria do Motor de Decisão
cross_ok = CrossMarketState(
    wsp_change_pct=-1.90 if target_zone.zone_type == "SUPPLY_RESISTENCIA" else 0.90,
    wdo_change_pct=0.30 if target_zone.zone_type == "SUPPLY_RESISTENCIA" else -0.30,
    di1f29_change_bps=5.0 if target_zone.zone_type == "SUPPLY_RESISTENCIA" else -4.0,
    blue_chips_alignment="BEARISH" if target_zone.zone_type == "SUPPLY_RESISTENCIA" else "BULLISH"
)
alert = monitor.decision_engine.evaluate_cluster(
    cluster=c1,
    current_price=test_price,
    cross_market=cross_ok,
    current_time=now
)
assert alert is not None, "Falha: alerta deveria ser gerado"
print(f"[6/7] Motor de Decisão         : OK -> Alerta Gerado: {alert.direction} @ {alert.entry_price} (Score: {alert.score})")

# 7. Auditoria de Ingestão e Saída de Alerta Completo
print("[7/7] Teste de Ingestão de Payload e Emissão de Sinal:")
monitor.cross_market = cross_ok
sample_payload = f"""
09:35:10.500\tMorgan\t{p_fmt}*\t500\tBTG\tComprador
09:35:11.200\tMorgan\t{p_fmt}*\t350\tXP\tComprador
"""
out_alerts = monitor.process_text_payload(sample_payload, check_staleness=False)
print(f"Total de Alertas Executáveis Emitidos: {len(out_alerts)}")
assert len(out_alerts) > 0, "Alerta foi indevidamente bloqueado!"
print("==================================================================")
print("     RESULTADO DA AUDITORIA: 100% OPERACIONAL, DESTRAVADO E ÍNTEGRO!")
print("==================================================================")
