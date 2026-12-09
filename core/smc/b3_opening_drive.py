"""
core/smc/b3_opening_drive.py
===============================================================================
FASE 1 — MOTOR B3 OPENING DRIVE (09:00–09:15 BRT) & DETECTOR REAL PÓS-LEILÃO

Responsabilidades:
  1. PostAuctionOpenDetector: identifica o fim real do leilão de abertura B3
     via tags DDE validadas no Profit Pro (DAT, HOR, FLEI, PRT, QTE, ABE, NEG,
     ULT) com fallback seguro quando tags opcionais estiverem desmarcadas.
     Também detecta ticks congelados pós-fechamento para eliminar barras
     fantasmas após 18:25.
  2. OpeningCandleTracker: constrói 1m C1, 5m C1 e 5m C2 reais com métricas
     anatômicas (body_ratio, upper/lower wick ratio) e deltas incrementais de
     agressão DDE (AGRVOLC/V, AGRNEGC/V -> ticket médio institucional).
  3. OpeningFlowSnapshot: interface unificada entre Fase 1 (DDE + Clipboard/F8)
     e Fase 2 (ProfitDLL SetTradeCallback).
  4. OpeningDriveDecisionEngine: classifica explicitamente:
       - RADAR_1M_IMPULSE    (pré-alerta informativo no 1m C1; não consome cota)
       - OPENING_IGNITION    (rompimento/BoS a favor da força, 5m C1 corpo >= 60%)
       - OPENING_DEFENSE     (defesa de D-1 / absorção com pavio >= 40%)
       - EXHAUSTION_WARNING  (5m C1 > 1.300 pts ou 5m C2 esticado)
     Score real 0–100 (sem +20 fictício), limite rígido de 1 gatilho executável
     por manhã, supressão de alertas contrários (±250 pts por 5 min), trava de
     1º stop antes das 10:00 e hash SHA-256 anti-look-ahead pré-08:55.
===============================================================================
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple


# 33 códigos DDE validados ao vivo em profitchart|cot (WINZ26 — 08/12/2026)
VALIDATED_DDE_TAGS: Tuple[str, ...] = (
    "ULT", "ABE", "MAX", "MIN", "FEC", "VAR", "MED",
    "DAT", "HOR", "FLEI", "PRT", "QTE",
    "AJU", "AJA", "CAB",
    "NEG", "QTT", "VPJ", "QUL",
    "OCP", "OVD", "VOC", "VOV", "LOT",
    "AGRVOLC", "AGRVOLV", "AGRSALDO",
    "AGRNEGC", "AGRNEGV", "AGRSALDONEG",
    "AGRVOLCP", "AGRVOLVP",
    "DUV",
)

# Subconjunto leve consultado no loop da abertura do Whale
WHALE_OPEN_DDE_TAGS: Tuple[str, ...] = (
    "ULT", "ABE", "FEC", "MED",
    "DAT", "HOR", "FLEI", "PRT", "QTE",
    "AJU", "AJA", "NEG", "VPJ", "QUL",
    "OCP", "OVD", "VOC", "VOV",
    "AGRVOLC", "AGRVOLV", "AGRNEGC", "AGRNEGV",
    "DUV",
)

_EMPTY_AUCTION_VALUES = {"", "-", "--", "0", "00:00", "00:00:00", "N/D"}


# ---------------------------------------------------------------------------
# PARSERS SEGUROS (FORMATO BRASILEIRO DO PROFIT PRO)
# ---------------------------------------------------------------------------
def parse_br_float(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace("%", "").replace("R$", "").replace("*", "").strip()
    if not s or s in ("-", "--", "N/D"):
        return None
    try:
        if "," in s:
            s = s.replace(".", "").replace(",", ".")
        elif s.count(".") > 1:
            s = s.replace(".", "")
        return float(s)
    except ValueError:
        return None


def parse_br_int(raw: Optional[str]) -> Optional[int]:
    val = parse_br_float(raw)
    if val is None:
        return None
    try:
        return int(round(val))
    except (ValueError, OverflowError):
        return None


def parse_br_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    s = str(raw).strip()
    if s in ("-", "--", "N/D"):
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_br_time(raw: Optional[str]) -> Optional[dtime]:
    if not raw:
        return None
    s = str(raw).strip()
    if s in ("-", "--", "N/D"):
        return None
    for fmt in ("%H:%M:%S.%f", "%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue
    return None


def is_flei_active(raw_flei: Optional[str]) -> bool:
    """Retorna True se o campo FLEI (Fim do Leilão) indica leilão em andamento."""
    if raw_flei is None:
        return False
    s = str(raw_flei).strip().upper()
    return s not in _EMPTY_AUCTION_VALUES


# ---------------------------------------------------------------------------
# MODELOS DE DADOS
# ---------------------------------------------------------------------------
@dataclass
class DDEMarketSnapshot:
    """Snapshot tipado dos campos DDE do Profit Pro (profitchart|cot)."""
    timestamp: datetime
    ult: Optional[float] = None
    abe: Optional[float] = None
    max_p: Optional[float] = None
    min_p: Optional[float] = None
    fec: Optional[float] = None
    var_pct: Optional[float] = None
    med: Optional[float] = None          # VWAP diária real do Profit
    dat: Optional[date] = None           # Data real do último negócio B3
    hor: Optional[dtime] = None          # Hora real do último negócio B3
    flei: Optional[str] = None           # Fim do Leilão ('-' fora de leilão)
    prt: Optional[float] = None          # Preço Teórico de leilão
    qte: Optional[float] = None          # Quantidade Teórica de leilão
    aju: Optional[float] = None          # Ajuste do dia
    aja: Optional[float] = None          # Ajuste anterior
    cab: Optional[float] = None          # Contratos em aberto (Open Interest)
    neg: Optional[int] = None            # Nº acumulado de negócios
    qtt: Optional[float] = None          # Quantidade acumulada de contratos
    vpj: Optional[float] = None          # Volume financeiro projetado
    qul: Optional[float] = None          # Quantidade do último negócio
    ocp: Optional[float] = None          # Melhor oferta de compra
    ovd: Optional[float] = None          # Melhor oferta de venda
    voc: Optional[float] = None          # Volume na melhor compra (L1)
    vov: Optional[float] = None          # Volume na melhor venda (L1)
    lot: Optional[float] = None          # Lote padrão
    agrvolc: Optional[float] = None      # Volume acumulado agressão compra
    agrvolv: Optional[float] = None      # Volume acumulado agressão venda
    agrsaldo: Optional[float] = None     # Saldo acumulado de agressão
    agrnegc: Optional[int] = None        # Nº acumulado negócios agr. compra
    agrnegv: Optional[int] = None        # Nº acumulado negócios agr. venda
    agrsaldoneg: Optional[int] = None    # Saldo acumulado negócios agressão
    agrvolcp: Optional[float] = None     # % volume agr. compra (dia)
    agrvolvp: Optional[float] = None     # % volume agr. venda (dia)
    duv: Optional[int] = None            # Dias úteis para o vencimento

    @classmethod
    def from_raw_dict(cls, raw: Dict[str, Optional[str]], timestamp: Optional[datetime] = None) -> "DDEMarketSnapshot":
        ts = timestamp or datetime.now()
        flei_raw = raw.get("FLEI")
        return cls(
            timestamp=ts,
            ult=parse_br_float(raw.get("ULT")),
            abe=parse_br_float(raw.get("ABE")),
            max_p=parse_br_float(raw.get("MAX")),
            min_p=parse_br_float(raw.get("MIN")),
            fec=parse_br_float(raw.get("FEC")),
            var_pct=parse_br_float(raw.get("VAR")),
            med=parse_br_float(raw.get("MED")),
            dat=parse_br_date(raw.get("DAT")),
            hor=parse_br_time(raw.get("HOR")),
            flei=flei_raw.strip() if isinstance(flei_raw, str) else None,
            prt=parse_br_float(raw.get("PRT")),
            qte=parse_br_float(raw.get("QTE")),
            aju=parse_br_float(raw.get("AJU")),
            aja=parse_br_float(raw.get("AJA")),
            cab=parse_br_float(raw.get("CAB")),
            neg=parse_br_int(raw.get("NEG")),
            qtt=parse_br_float(raw.get("QTT")),
            vpj=parse_br_float(raw.get("VPJ")),
            qul=parse_br_float(raw.get("QUL")),
            ocp=parse_br_float(raw.get("OCP")),
            ovd=parse_br_float(raw.get("OVD")),
            voc=parse_br_float(raw.get("VOC")),
            vov=parse_br_float(raw.get("VOV")),
            lot=parse_br_float(raw.get("LOT")),
            agrvolc=parse_br_float(raw.get("AGRVOLC")),
            agrvolv=parse_br_float(raw.get("AGRVOLV")),
            agrsaldo=parse_br_float(raw.get("AGRSALDO")),
            agrnegc=parse_br_int(raw.get("AGRNEGC")),
            agrnegv=parse_br_int(raw.get("AGRNEGV")),
            agrsaldoneg=parse_br_int(raw.get("AGRSALDONEG")),
            agrvolcp=parse_br_float(raw.get("AGRVOLCP")),
            agrvolvp=parse_br_float(raw.get("AGRVOLVP")),
            duv=parse_br_int(raw.get("DUV")),
        )

    @property
    def in_auction(self) -> bool:
        if is_flei_active(self.flei):
            return True
        if (self.prt or 0.0) > 0.0 and (self.qte or 0.0) > 0.0:
            # Durante leilão ativo de abertura o Profit publica PRT e QTE > 0
            return True
        return False

    @property
    def spread_pts(self) -> Optional[float]:
        if self.ocp and self.ovd and self.ocp > 0 and self.ovd >= self.ocp:
            return round(self.ovd - self.ocp, 2)
        return None

    @property
    def l1_buy_ratio(self) -> Optional[float]:
        voc = self.voc or 0.0
        vov = self.vov or 0.0
        tot = voc + vov
        if tot <= 0:
            return None
        return voc / tot


@dataclass
class OpeningCandle:
    """Candle real de abertura (1m, 2m ou 5m) com anatomia e fluxo incremental DDE."""
    timeframe: int                # 1, 2 ou 5
    slot_index: int               # 1 = C1, 2 = C2
    open_time: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    buy_vol: float = 0.0          # Δ AGRVOLC dentro do candle
    sell_vol: float = 0.0         # Δ AGRVOLV dentro do candle
    buy_trades: int = 0           # Δ AGRNEGC dentro do candle
    sell_trades: int = 0          # Δ AGRNEGV dentro do candle
    max_qul: float = 0.0          # Maior lote no último negócio observado
    spread_pts: Optional[float] = None
    l1_buy_ratio: Optional[float] = None
    vwap_med: Optional[float] = None
    vpj: Optional[float] = None
    is_closed: bool = False
    # Sub-contadores de fluxo PÓS-EXTREMO (isolam a reação real dentro do pavio)
    low_wick_buy_vol: float = 0.0
    low_wick_sell_vol: float = 0.0
    low_wick_buy_trades: int = 0
    low_wick_sell_trades: int = 0
    high_wick_buy_vol: float = 0.0
    high_wick_sell_vol: float = 0.0
    high_wick_buy_trades: int = 0
    high_wick_sell_trades: int = 0
    prev_close_fec: Optional[float] = None

    @property
    def range_pts(self) -> float:
        return max(0.0, self.high - self.low)

    @property
    def body_pts(self) -> float:
        return abs(self.close - self.open)

    @property
    def body_ratio(self) -> float:
        r = self.range_pts
        return (self.body_pts / r) if r > 0 else 0.0

    @property
    def upper_wick_pts(self) -> float:
        return max(0.0, self.high - max(self.open, self.close))

    @property
    def lower_wick_pts(self) -> float:
        return max(0.0, min(self.open, self.close) - self.low)

    @property
    def upper_wick_ratio(self) -> float:
        r = self.range_pts
        return (self.upper_wick_pts / r) if r > 0 else 0.0

    @property
    def lower_wick_ratio(self) -> float:
        r = self.range_pts
        return (self.lower_wick_pts / r) if r > 0 else 0.0

    @property
    def direction(self) -> str:
        if self.close > self.open:
            return "BULLISH"
        if self.close < self.open:
            return "BEARISH"
        return "DOJI"

    @property
    def total_agg_vol(self) -> float:
        return self.buy_vol + self.sell_vol

    @property
    def dde_imbalance_side(self) -> str:
        if self.buy_vol > self.sell_vol:
            return "BUY"
        if self.sell_vol > self.buy_vol:
            return "SELL"
        return "NEUTRAL"

    @property
    def dde_imbalance_pct(self) -> float:
        tot = self.total_agg_vol
        if tot <= 0:
            return 0.5
        return max(self.buy_vol, self.sell_vol) / tot

    @property
    def avg_buy_ticket(self) -> Optional[float]:
        if self.buy_trades <= 0 or self.buy_vol <= 0:
            return None
        return self.buy_vol / self.buy_trades

    @property
    def avg_sell_ticket(self) -> Optional[float]:
        if self.sell_trades <= 0 or self.sell_vol <= 0:
            return None
        return self.sell_vol / self.sell_trades

    def wick_reaction_stats(self, direction: str) -> Tuple[float, float, Optional[float], Optional[float]]:
        """
        Retorna (reaction_vol, opposite_vol, reaction_pct, reaction_avg_ticket)
        acumulados EXCLUSIVAMENTE após o extremo que originou o pavio:
          - direction == 'LONG'  -> fluxo após a mínima (reação do pavio inferior)
          - direction == 'SHORT' -> fluxo após a máxima (reação do pavio superior)
        """
        if direction == "LONG":
            rv, ov, rt = self.low_wick_buy_vol, self.low_wick_sell_vol, self.low_wick_buy_trades
        else:
            rv, ov, rt = self.high_wick_sell_vol, self.high_wick_buy_vol, self.high_wick_sell_trades
        tot = rv + ov
        pct = (rv / tot) if tot > 0 else None
        avg_tk = (rv / rt) if (rt > 0 and rv > 0) else None
        return rv, ov, pct, avg_tk


@dataclass
class OpeningFlowSnapshot:
    """
    Interface unificada de fluxo institucional.
    - Fase 1: preenchida via DDE_DELTA (AGRVOLC/V + AGRNEGC/V) e/ou F8_CLIPBOARD.
    - Fase 2: preenchida via ProfitDLL (SetTradeCallback) sem alterar o motor.
    """
    source: str = "NONE"                # "HYBRID" | "F8_CLIPBOARD" | "DDE_DELTA" | "PROFIT_DLL" | "NONE"
    buy_vol: float = 0.0
    sell_vol: float = 0.0
    buy_trades: int = 0
    sell_trades: int = 0
    baseline_ticket: float = 3.1        # Média real WINZ26 08/12 (~3,08C / 3,12V)
    max_qul: float = 0.0
    spread_pts: Optional[float] = None
    l1_buy_ratio: Optional[float] = None
    vwap_med: Optional[float] = None
    vpj: Optional[float] = None
    # Cluster de corretora (via F8_CLIPBOARD ou PROFIT_DLL)
    broker: Optional[str] = None
    tier: Optional[str] = None          # "TIER_1_US" | "TIER_2_GLOBAL" | "TIER_3_DMA"
    cluster_side: Optional[str] = None  # "COMPRA" | "VENDA"
    cluster_qty: int = 0
    cluster_magnitude: Optional[str] = None
    cluster_time: Optional[datetime] = None

    @property
    def total_vol(self) -> float:
        return self.buy_vol + self.sell_vol

    @property
    def imbalance_side(self) -> str:
        if self.buy_vol > self.sell_vol:
            return "BUY"
        if self.sell_vol > self.buy_vol:
            return "SELL"
        return "NEUTRAL"

    @property
    def imbalance_pct(self) -> float:
        tot = self.total_vol
        if tot <= 0:
            return 0.5
        return max(self.buy_vol, self.sell_vol) / tot

    @property
    def avg_buy_ticket(self) -> Optional[float]:
        return (self.buy_vol / self.buy_trades) if (self.buy_trades > 0 and self.buy_vol > 0) else None

    @property
    def avg_sell_ticket(self) -> Optional[float]:
        return (self.sell_vol / self.sell_trades) if (self.sell_trades > 0 and self.sell_vol > 0) else None

    def has_valid_cluster(self) -> bool:
        if not self.broker or not self.cluster_side or self.cluster_qty <= 0:
            return False
        req = 600 if self.tier == "TIER_3_DMA" else 400
        return self.cluster_qty >= req

    @classmethod
    def from_candle_and_cluster(
        cls,
        candle: OpeningCandle,
        cluster: Optional[Any] = None,
        now: Optional[datetime] = None,
        cluster_max_age_sec: float = 45.0,
        baseline_ticket: float = 3.1,
    ) -> "OpeningFlowSnapshot":
        has_dde = candle.total_agg_vol > 0
        broker = tier = c_side = c_mag = None
        c_qty = 0
        c_time = None
        has_cluster = False

        if cluster is not None:
            ref_t = now or candle.close_time
            ct = getattr(cluster, "last_time", None)
            if ct is None or abs((ref_t - ct).total_seconds()) <= cluster_max_age_sec:
                broker = getattr(cluster, "broker", None)
                tier = getattr(cluster, "tier", None)
                c_side = getattr(cluster, "side", None)
                c_qty = int(getattr(cluster, "total_quantity", 0) or 0)
                c_mag = getattr(cluster, "magnitude", None)
                c_time = ct
                req = 600 if tier == "TIER_3_DMA" else 400
                has_cluster = bool(broker and c_side and c_qty >= req)

        if has_dde and has_cluster:
            src = "HYBRID"
        elif has_cluster:
            src = "F8_CLIPBOARD"
        elif has_dde:
            src = "DDE_DELTA"
        else:
            src = "NONE"

        return cls(
            source=src,
            buy_vol=candle.buy_vol,
            sell_vol=candle.sell_vol,
            buy_trades=candle.buy_trades,
            sell_trades=candle.sell_trades,
            baseline_ticket=baseline_ticket,
            max_qul=candle.max_qul,
            spread_pts=candle.spread_pts,
            l1_buy_ratio=candle.l1_buy_ratio,
            vwap_med=candle.vwap_med,
            vpj=candle.vpj,
            broker=broker if has_cluster else None,
            tier=tier if has_cluster else None,
            cluster_side=c_side if has_cluster else None,
            cluster_qty=c_qty if has_cluster else 0,
            cluster_magnitude=c_mag if has_cluster else None,
            cluster_time=c_time if has_cluster else None,
        )


@dataclass
class OpeningZoneRef:
    """Visão leve de uma zona SMC (compatível com SMCZoneContext e FVGZone)."""
    zone_id: str
    zone_type: str        # "SUPPLY_RESISTENCIA" | "DEMAND_SUPORTE"
    top: float
    bottom: float
    ce_50: float
    stop_pts: float = 250.0
    alvo_pts: float = 400.0
    notes: str = ""

    @classmethod
    def coerce(cls, z: Any) -> "OpeningZoneRef":
        if isinstance(z, cls):
            return z
        if hasattr(z, "zone_id") and hasattr(z, "zone_type"):
            return cls(
                zone_id=str(z.zone_id),
                zone_type=str(z.zone_type),
                top=float(z.top),
                bottom=float(z.bottom),
                ce_50=float(z.ce_50),
                stop_pts=float(getattr(z, "stop_pts", 250.0)),
                alvo_pts=float(getattr(z, "alvo_pts", 400.0)),
                notes=str(getattr(z, "notes", "") or ""),
            )
        # Fallback para dict (JSON niveis_60m.json) ou FVGZone Pydantic
        if isinstance(z, dict):
            z_id = z.get("id", "UNKNOWN")
            setup = str(z.get("setup_primario", "")).upper()
            tipo = str(z.get("tipo_original", "")).upper()
            top = float(z.get("top", 0.0))
            bot = float(z.get("bottom", 0.0))
            ce = float(z.get("ce_50", (top + bot) / 2.0))
            stop_pts = float(z.get("stop_sugerido_pts", 250.0))
            alvo_pts = float(z.get("alvo_sugerido_pts", 400.0))
            notes = str(z.get("notes", "") or "")
        else:
            z_id = str(getattr(z, "id", "UNKNOWN"))
            setup = str(getattr(getattr(z, "setup_primario", ""), "value", getattr(z, "setup_primario", ""))).upper()
            tipo = str(getattr(getattr(z, "tipo_original", ""), "value", getattr(z, "tipo_original", ""))).upper()
            top = float(getattr(z, "top", 0.0))
            bot = float(getattr(z, "bottom", 0.0))
            ce = float(getattr(z, "ce_50", (top + bot) / 2.0))
            stop_pts = float(getattr(z, "stop_sugerido_pts", 250.0))
            alvo_pts = float(getattr(z, "alvo_sugerido_pts", 400.0))
            notes = str(getattr(z, "notes", "") or "")

        if "BUY" in setup or (not setup and tipo in ("BULLISH", "SWEEP_SSL", "IFVG_BULLISH")):
            zt = "DEMAND_SUPORTE"
        else:
            zt = "SUPPLY_RESISTENCIA"

        return cls(
            zone_id=z_id,
            zone_type=zt,
            top=max(top, bot),
            bottom=min(top, bot),
            ce_50=ce,
            stop_pts=stop_pts,
            alvo_pts=alvo_pts,
            notes=notes,
        )


@dataclass
class OpeningDriveAlert:
    """Alerta emitido pelo motor B3_OPENING_DRIVE (09:00–09:15)."""
    alert_id: str
    timestamp: datetime
    state: str                          # RADAR_1M_IMPULSE | OPENING_IGNITION | OPENING_DEFENSE | EXHAUSTION_WARNING
    direction: str                      # LONG | SHORT | NEUTRAL
    is_executable: bool
    timeframe: int                      # 1 ou 5
    candle_slot: int                    # 1 = C1, 2 = C2
    entry_price: float
    stop_loss: float
    take_profit: float
    suggested_size_pct: int             # 50% na validação da abertura
    score: int
    score_breakdown: Dict[str, int]
    zone_id: str
    zone_bounds: Tuple[float, float]
    flow_source: str
    candle_anatomy: Dict[str, Any]
    reasons: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    niveis_hash: Optional[str] = None
    niveis_pre_0855: Optional[bool] = None
    blocked_reason: Optional[str] = None

    def to_record(self) -> Dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "timestamp": self.timestamp.isoformat(),
            "state": self.state,
            "direction": self.direction,
            "is_executable": self.is_executable,
            "timeframe": self.timeframe,
            "candle_slot": self.candle_slot,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "suggested_size_pct": self.suggested_size_pct,
            "score": self.score,
            "score_breakdown": dict(self.score_breakdown),
            "zone_id": self.zone_id,
            "zone_bounds": [self.zone_bounds[0], self.zone_bounds[1]],
            "flow_source": self.flow_source,
            "candle_anatomy": dict(self.candle_anatomy),
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "niveis_hash": self.niveis_hash,
            "niveis_pre_0855": self.niveis_pre_0855,
            "blocked_reason": self.blocked_reason,
        }


# ---------------------------------------------------------------------------
# 1. DETECTOR REAL DE ABERTURA PÓS-LEILÃO & ANTI-STALE
# ---------------------------------------------------------------------------
class PostAuctionOpenDetector:
    """
    Identifica o fim real do leilão de abertura B3 sem depender de horário fixo
    (09:03) e impede a contaminação de C1.open com o fechamento anterior (FEC).
    Também identifica ticks congelados pós-fechamento (DAT/HOR parados).
    """

    def __init__(self, fallback_open_time: dtime = dtime(9, 3), market_open_start: dtime = dtime(9, 0)):
        self.fallback_open_time = fallback_open_time
        self.market_open_start = market_open_start

        self.session_date: Optional[date] = None
        self.prev_ult: Optional[float] = None
        self.prev_abe: Optional[float] = None
        self.prev_fec: Optional[float] = None
        self.prev_neg: Optional[int] = None
        self.prev_dat: Optional[date] = None

        self.first_seen_neg: Optional[int] = None
        self.first_seen_ult: Optional[float] = None

        self.is_market_open: bool = False
        self.actual_open_time: Optional[dtime] = None
        self.actual_open_price: Optional[float] = None
        self.detection_reason: str = "WAITING"

        self._last_trade_key: Optional[Tuple[Optional[date], Optional[dtime]]] = None
        self._last_neg_seen: Optional[int] = None
        self._last_ult_seen: Optional[float] = None

    def reset_for_day(self, new_date: date):
        self.session_date = new_date
        self.is_market_open = False
        self.actual_open_time = None
        self.actual_open_price = None
        self.detection_reason = "WAITING"
        self.first_seen_neg = None
        self.first_seen_ult = None
        self._last_trade_key = None
        self._last_neg_seen = None
        self._last_ult_seen = None

    def _record_prev_reference(self, snap: DDEMarketSnapshot):
        if snap.ult and snap.ult > 0:
            self.prev_ult = snap.ult
        if snap.abe and snap.abe > 0:
            self.prev_abe = snap.abe
        if snap.fec and snap.fec > 0:
            self.prev_fec = snap.fec
        if snap.neg is not None and snap.neg > 0:
            self.prev_neg = snap.neg
        if snap.dat is not None:
            self.prev_dat = snap.dat

    def _mark_open(self, snap: DDEMarketSnapshot, open_price: float, reason: str) -> Tuple[bool, float, str]:
        self.is_market_open = True
        open_dt_time = snap.hor if (snap.hor is not None and snap.hor >= self.market_open_start) else snap.timestamp.time()
        self.actual_open_time = open_dt_time.replace(second=0, microsecond=0)
        self.actual_open_price = open_price
        self.detection_reason = reason
        self._last_trade_key = (snap.dat, snap.hor) if snap.hor is not None else None
        self._last_neg_seen = snap.neg
        self._last_ult_seen = snap.ult
        return True, open_price, reason

    def update(self, snap: DDEMarketSnapshot) -> Tuple[bool, Optional[float], str]:
        today = snap.timestamp.date()
        now_t = snap.timestamp.time()

        if self.session_date is None:
            self.session_date = today
        elif today != self.session_date:
            self.reset_for_day(today)

        if self.is_market_open:
            return True, self.actual_open_price, self.detection_reason

        # 1. Antes das 09:00: armazena referência de D-1 (sem abrir candle)
        if now_t < self.market_open_start:
            self._record_prev_reference(snap)
            return False, None, "PRE_MARKET"

        # 2. Se DAT estiver disponível e for de dia anterior -> dado ainda é de D-1
        if snap.dat is not None and snap.dat < today:
            self._record_prev_reference(snap)
            return False, None, "STALE_PREV_DATE"

        # 3. Se FLEI (Fim do Leilão) indica leilão ativo -> aguarda encerramento
        if is_flei_active(snap.flei):
            return False, None, f"IN_AUCTION_FLEI_{snap.flei}"

        # 4. Preço teórico + quantidade teórica ativos durante janela de leilão (09:00–09:15)
        if (snap.prt or 0.0) > 0.0 and (snap.qte or 0.0) > 0.0 and now_t < dtime(9, 15):
            # Se FLEI ainda não veio preenchido mas PRT/QTE > 0 e ainda não houve negócio hoje
            if snap.hor is None or snap.hor < self.market_open_start or (snap.neg is not None and snap.neg == 0):
                return False, None, "IN_AUCTION_THEORETICAL"
            if self.prev_neg is not None and snap.neg is not None and snap.neg == self.prev_neg:
                return False, None, "IN_AUCTION_PREV_NEG"

        if snap.ult is None or snap.ult <= 0:
            return False, None, "NO_PRICE"

        # 5. Caminho principal: Profit publicou DAT == hoje e HOR >= 09:00:00
        if snap.dat == today and snap.hor is not None:
            if snap.hor < self.market_open_start:
                return False, None, "HOR_BEFORE_OPEN"
            if snap.neg is not None and snap.neg <= 0:
                return False, None, "ZERO_TRADES"
            if self.prev_neg is not None and snap.neg is not None and snap.neg == self.prev_neg:
                return False, None, "NEG_UNCHANGED_FROM_PREV"

            # Escolhe ABE real do dia quando positivo (evita pegar FEC por atraso do ULT)
            true_open = snap.abe if (snap.abe and snap.abe > 0) else snap.ult
            return self._mark_open(snap, true_open, "DDE_DAT_HOR_FLEI_CONFIRMED")

        # 6. Caminho fallback (quando DAT/HOR estiverem desmarcados no Profit):
        # 6a. Reset explícito de NEG (caiu de milhões de D-1 para início do pregão)
        if self.prev_neg is not None and snap.neg is not None and 0 < snap.neg < (self.prev_neg * 0.5):
            true_open = snap.abe if (snap.abe and snap.abe > 0 and snap.abe != self.prev_abe) else snap.ult
            return self._mark_open(snap, true_open, "FALLBACK_NEG_RESET")

        # 6b. ABE mudou frente a D-1 (e preço válido)
        if self.prev_abe is not None and snap.abe is not None and snap.abe > 0 and snap.abe != self.prev_abe:
            if self.prev_neg is None or snap.neg is None or snap.neg != self.prev_neg:
                return self._mark_open(snap, snap.abe, "FALLBACK_ABE_CHANGED")

        # 6c. Se iniciou já após 09:00 (sem referência pré-09h), monitora avanço real
        if self.prev_ult is None and self.prev_neg is None:
            if now_t < self.fallback_open_time:
                if self.first_seen_neg is None and snap.neg is not None:
                    self.first_seen_neg = snap.neg
                if self.first_seen_ult is None:
                    self.first_seen_ult = snap.ult
                if (self.first_seen_neg is not None and snap.neg is not None and snap.neg > self.first_seen_neg):
                    true_open = snap.abe if (snap.abe and snap.abe > 0) else snap.ult
                    return self._mark_open(snap, true_open, "FALLBACK_MIDOPEN_NEG_ADVANCE")
                return False, None, "FALLBACK_WAITING_CUTOFF"
            # Após cutoff sem referência prévia
            true_open = snap.abe if (snap.abe and snap.abe > 0 and now_t < dtime(9, 10)) else snap.ult
            return self._mark_open(snap, true_open, "FALLBACK_CUTOFF_NO_PREV")

        # 6d. Possui referência pré-09h, após cutoff: exige mudança real frente ao fechamento D-1
        if now_t >= self.fallback_open_time:
            if snap.ult != self.prev_ult:
                true_open = snap.abe if (snap.abe and snap.abe > 0 and snap.abe != self.prev_abe) else snap.ult
                return self._mark_open(snap, true_open, "FALLBACK_ULT_MOVED")
            return False, None, "FALLBACK_STILL_AT_PREV_CLOSE"

        return False, None, "WAITING_REAL_OPEN"

    def is_fresh_market_activity(self, snap: DDEMarketSnapshot, session_end: dtime = dtime(18, 25)) -> bool:
        """
        Retorna False quando o mercado está parado/fechado (evita barras fantasmas
        após 18:25 ou durante pausas com DAT/HOR e NEG congelados).
        """
        today = snap.timestamp.date()
        if snap.dat is not None and snap.dat < today:
            return False

        # Se HOR está disponível, verifica se o relógio da B3 avançou ou NEG cresceu
        if snap.hor is not None:
            key = (snap.dat, snap.hor)
            neg_advanced = (
                snap.neg is not None
                and self._last_neg_seen is not None
                and snap.neg > self._last_neg_seen
            )
            key_changed = (self._last_trade_key is None or key != self._last_trade_key)
            if key_changed or neg_advanced:
                self._last_trade_key = key
                if snap.neg is not None:
                    self._last_neg_seen = snap.neg
                if snap.ult is not None:
                    self._last_ult_seen = snap.ult
                # Após encerramento regular + leilão de fechamento, não reabre barra
                if snap.timestamp.time() > dtime(18, 35) and snap.hor <= dtime(18, 35):
                    return False
                return True
            # Relógio B3 congelado: após 18:25 bloqueia criação de barras fantasmas
            if snap.timestamp.time() >= session_end:
                return False
            # Durante pregão regular, se preço não mudou e HOR igual, é mesmo tick
            return False

        # Fallback sem HOR: após session_end exige avanço real de NEG ou ULT
        if snap.timestamp.time() >= session_end:
            neg_adv = (
                snap.neg is not None
                and self._last_neg_seen is not None
                and snap.neg > self._last_neg_seen
            )
            ult_chg = (
                snap.ult is not None
                and self._last_ult_seen is not None
                and snap.ult != self._last_ult_seen
            )
            if neg_adv or ult_chg:
                self._last_neg_seen = snap.neg
                self._last_ult_seen = snap.ult
                return True
            return False

        if snap.neg is not None:
            self._last_neg_seen = snap.neg
        if snap.ult is not None:
            self._last_ult_seen = snap.ult
        return True


# ---------------------------------------------------------------------------
# 2. AGREGADOR DE CANDLES REAIS DE ABERTURA (1m C1, 5m C1, 5m C2)
# ---------------------------------------------------------------------------
class OpeningCandleTracker:
    """
    Constrói os 3 candles estruturais da abertura B3:
      - c1_1m : 1ª barra de 1 minuto pós-leilão
      - c1_5m : 1ª barra de 5 minutos (alinhada ao grid B3: ex. 09:00–09:05)
      - c2_5m : 2ª barra de 5 minutos (ex. 09:05–09:10)
    Acumula deltas incrementais de agressão DDE (AGRVOLC/V e AGRNEGC/V) de forma
    resiliente a reset de acumulador na virada de dia.
    """

    def __init__(self):
        self.session_date: Optional[date] = None
        self.c1_1m: Optional[OpeningCandle] = None
        self.c1_2m: Optional[OpeningCandle] = None
        self.c1_5m: Optional[OpeningCandle] = None
        self.c2_5m: Optional[OpeningCandle] = None

        self._active_1m: Optional[OpeningCandle] = None
        self._active_1m_bucket: Optional[int] = None
        self._1m_count: int = 0

        self._active_2m: Optional[OpeningCandle] = None
        self._active_2m_bucket: Optional[int] = None

        self._active_5m: Optional[OpeningCandle] = None
        self._active_5m_bucket: Optional[int] = None
        self._5m_count: int = 0

        self._last_agrvolc: Optional[float] = None
        self._last_agrvolv: Optional[float] = None
        self._last_agrnegc: Optional[int] = None
        self._last_agrnegv: Optional[int] = None

    def reset_for_day(self, d: date):
        self.session_date = d
        self.c1_1m = None
        self.c1_2m = None
        self.c1_5m = None
        self.c2_5m = None
        self._active_1m = None
        self._active_1m_bucket = None
        self._1m_count = 0
        self._active_2m = None
        self._active_2m_bucket = None
        self._active_5m = None
        self._active_5m_bucket = None
        self._5m_count = 0
        self._last_agrvolc = None
        self._last_agrvolv = None
        self._last_agrnegc = None
        self._last_agrnegv = None

    def _compute_flow_deltas(self, snap: DDEMarketSnapshot) -> Tuple[float, float, int, int]:
        dc = dv = 0.0
        dnc = dnv = 0

        if snap.agrvolc is not None:
            if self._last_agrvolc is not None and snap.agrvolc >= self._last_agrvolc:
                dc = snap.agrvolc - self._last_agrvolc
            elif self._last_agrvolc is None and snap.agrvolc > 0 and snap.timestamp.time() < dtime(9, 6):
                # Primeiro tick logo na abertura do dia: se o valor já é do pregão novo (não milhões de D-1)
                if snap.agrvolc < 500_000:
                    dc = snap.agrvolc
            self._last_agrvolc = snap.agrvolc

        if snap.agrvolv is not None:
            if self._last_agrvolv is not None and snap.agrvolv >= self._last_agrvolv:
                dv = snap.agrvolv - self._last_agrvolv
            elif self._last_agrvolv is None and snap.agrvolv > 0 and snap.timestamp.time() < dtime(9, 6):
                if snap.agrvolv < 500_000:
                    dv = snap.agrvolv
            self._last_agrvolv = snap.agrvolv

        if snap.agrnegc is not None:
            if self._last_agrnegc is not None and snap.agrnegc >= self._last_agrnegc:
                dnc = snap.agrnegc - self._last_agrnegc
            elif self._last_agrnegc is None and snap.agrnegc > 0 and snap.timestamp.time() < dtime(9, 6):
                if snap.agrnegc < 200_000:
                    dnc = snap.agrnegc
            self._last_agrnegc = snap.agrnegc

        if snap.agrnegv is not None:
            if self._last_agrnegv is not None and snap.agrnegv >= self._last_agrnegv:
                dnv = snap.agrnegv - self._last_agrnegv
            elif self._last_agrnegv is None and snap.agrnegv > 0 and snap.timestamp.time() < dtime(9, 6):
                if snap.agrnegv < 200_000:
                    dnv = snap.agrnegv
            self._last_agrnegv = snap.agrnegv

        return dc, dv, dnc, dnv

    def seed_premarket_accumulators(self, snap: DDEMarketSnapshot):
        """Semeia acumuladores de D-1 antes da abertura para detectar reset limpo."""
        if snap.agrvolc is not None:
            self._last_agrvolc = snap.agrvolc
        if snap.agrvolv is not None:
            self._last_agrvolv = snap.agrvolv
        if snap.agrnegc is not None:
            self._last_agrnegc = snap.agrnegc
        if snap.agrnegv is not None:
            self._last_agrnegv = snap.agrnegv

    def update_snapshot(
        self,
        snap: DDEMarketSnapshot,
        true_open_price: Optional[float] = None,
    ) -> List[OpeningCandle]:
        """
        Atualiza os candles ativos a partir de um snapshot pós-leilão.
        Retorna a lista de candles recém-fechados (entre c1_1m, c1_5m e c2_5m).
        """
        closed: List[OpeningCandle] = []
        if snap.ult is None or snap.ult <= 0:
            return closed

        today = snap.timestamp.date()
        if self.session_date != today:
            self.reset_for_day(today)

        # Usa relógio B3 (HOR) quando consistente com o dia corrente
        eff_dt = snap.timestamp
        if snap.hor is not None and (snap.dat is None or snap.dat == today):
            eff_dt = datetime.combine(today, snap.hor)

        price = snap.ult
        dc, dv, dnc, dnv = self._compute_flow_deltas(snap)
        qul = snap.qul or 0.0
        min_total = eff_dt.hour * 60 + eff_dt.minute
        bucket_2m = (min_total // 2) * 2
        bucket_5m = (min_total // 5) * 5

        # --- 1m C1 ---
        if self.c1_1m is None:
            if self._active_1m is None:
                o_p = true_open_price if (true_open_price and true_open_price > 0) else price
                self._1m_count = 1
                self._active_1m_bucket = min_total
                self._active_1m = OpeningCandle(
                    timeframe=1,
                    slot_index=1,
                    open_time=eff_dt.replace(second=0, microsecond=0),
                    close_time=eff_dt,
                    open=o_p,
                    high=max(o_p, price),
                    low=min(o_p, price),
                    close=price,
                    buy_vol=dc,
                    sell_vol=dv,
                    buy_trades=dnc,
                    sell_trades=dnv,
                    max_qul=qul,
                    spread_pts=snap.spread_pts,
                    l1_buy_ratio=snap.l1_buy_ratio,
                    vwap_med=snap.med,
                    vpj=snap.vpj,
                    is_closed=False,
                )
            elif min_total > self._active_1m_bucket:
                self._active_1m.is_closed = True
                self._active_1m.close_time = eff_dt.replace(second=0, microsecond=0)
                self.c1_1m = self._active_1m
                closed.append(self.c1_1m)
                self._active_1m = None
            else:
                c = self._active_1m
                c.high = max(c.high, price)
                c.low = min(c.low, price)
                c.close = price
                c.close_time = eff_dt
                c.buy_vol += dc
                c.sell_vol += dv
                c.buy_trades += dnc
                c.sell_trades += dnv
                c.max_qul = max(c.max_qul, qul)
                if snap.spread_pts is not None:
                    c.spread_pts = snap.spread_pts
                if snap.l1_buy_ratio is not None:
                    c.l1_buy_ratio = snap.l1_buy_ratio
                if snap.med is not None:
                    c.vwap_med = snap.med
                if snap.vpj is not None:
                    c.vpj = snap.vpj

        # --- 2m C1 (alinhado ao grid do Profit: 09:00, 09:02, 09:04...) c/ fluxo pós-extremo ---
        if self.c1_2m is None:
            if self._active_2m is None:
                o_p = true_open_price if (true_open_price and true_open_price > 0) else price
                self._active_2m_bucket = bucket_2m
                b2_open = datetime.combine(today, dtime(bucket_2m // 60, bucket_2m % 60))
                lw_bv = dc if price > o_p else 0.0
                lw_sv = dv if price > o_p else 0.0
                lw_bt = dnc if price > o_p else 0
                lw_st = dnv if price > o_p else 0
                hw_bv = dc if price < o_p else 0.0
                hw_sv = dv if price < o_p else 0.0
                hw_bt = dnc if price < o_p else 0
                hw_st = dnv if price < o_p else 0
                self._active_2m = OpeningCandle(
                    timeframe=2,
                    slot_index=1,
                    open_time=b2_open,
                    close_time=eff_dt,
                    open=o_p,
                    high=max(o_p, price),
                    low=min(o_p, price),
                    close=price,
                    buy_vol=dc,
                    sell_vol=dv,
                    buy_trades=dnc,
                    sell_trades=dnv,
                    max_qul=qul,
                    spread_pts=snap.spread_pts,
                    l1_buy_ratio=snap.l1_buy_ratio,
                    vwap_med=snap.med,
                    vpj=snap.vpj,
                    is_closed=False,
                    low_wick_buy_vol=lw_bv,
                    low_wick_sell_vol=lw_sv,
                    low_wick_buy_trades=lw_bt,
                    low_wick_sell_trades=lw_st,
                    high_wick_buy_vol=hw_bv,
                    high_wick_sell_vol=hw_sv,
                    high_wick_buy_trades=hw_bt,
                    high_wick_sell_trades=hw_st,
                    prev_close_fec=snap.fec,
                )
            elif bucket_2m > self._active_2m_bucket:
                self._active_2m.is_closed = True
                self._active_2m.close_time = datetime.combine(today, dtime(bucket_2m // 60, bucket_2m % 60))
                self.c1_2m = self._active_2m
                closed.append(self.c1_2m)
                self._active_2m = None
            else:
                c2 = self._active_2m
                # Se renovou mínima, zera contador da reação do pavio inferior; senão acumula a puxada de volta
                if price < c2.low:
                    c2.low = price
                    c2.low_wick_buy_vol = 0.0
                    c2.low_wick_sell_vol = 0.0
                    c2.low_wick_buy_trades = 0
                    c2.low_wick_sell_trades = 0
                else:
                    c2.low_wick_buy_vol += dc
                    c2.low_wick_sell_vol += dv
                    c2.low_wick_buy_trades += dnc
                    c2.low_wick_sell_trades += dnv

                # Se renovou máxima, zera contador da reação do pavio superior; senão acumula a rejeição
                if price > c2.high:
                    c2.high = price
                    c2.high_wick_buy_vol = 0.0
                    c2.high_wick_sell_vol = 0.0
                    c2.high_wick_buy_trades = 0
                    c2.high_wick_sell_trades = 0
                else:
                    c2.high_wick_buy_vol += dc
                    c2.high_wick_sell_vol += dv
                    c2.high_wick_buy_trades += dnc
                    c2.high_wick_sell_trades += dnv

                c2.close = price
                c2.close_time = eff_dt
                c2.buy_vol += dc
                c2.sell_vol += dv
                c2.buy_trades += dnc
                c2.sell_trades += dnv
                c2.max_qul = max(c2.max_qul, qul)
                if snap.spread_pts is not None:
                    c2.spread_pts = snap.spread_pts
                if snap.l1_buy_ratio is not None:
                    c2.l1_buy_ratio = snap.l1_buy_ratio
                if snap.med is not None:
                    c2.vwap_med = snap.med
                if snap.vpj is not None:
                    c2.vpj = snap.vpj
                if snap.fec is not None and c2.prev_close_fec is None:
                    c2.prev_close_fec = snap.fec

        # --- 5m C1 e C2 ---
        if self.c2_5m is None:
            if self._active_5m is None:
                o_p = true_open_price if (self._5m_count == 0 and true_open_price and true_open_price > 0) else price
                self._5m_count += 1
                self._active_5m_bucket = bucket_5m
                b_open = datetime.combine(today, dtime(bucket_5m // 60, bucket_5m % 60))
                self._active_5m = OpeningCandle(
                    timeframe=5,
                    slot_index=self._5m_count,
                    open_time=b_open,
                    close_time=eff_dt,
                    open=o_p,
                    high=max(o_p, price),
                    low=min(o_p, price),
                    close=price,
                    buy_vol=dc,
                    sell_vol=dv,
                    buy_trades=dnc,
                    sell_trades=dnv,
                    max_qul=qul,
                    spread_pts=snap.spread_pts,
                    l1_buy_ratio=snap.l1_buy_ratio,
                    vwap_med=snap.med,
                    vpj=snap.vpj,
                    is_closed=False,
                )
            elif bucket_5m > self._active_5m_bucket:
                prev_c = self._active_5m
                prev_c.is_closed = True
                prev_c.close_time = datetime.combine(today, dtime(bucket_5m // 60, bucket_5m % 60))
                if prev_c.slot_index == 1:
                    self.c1_5m = prev_c
                elif prev_c.slot_index == 2:
                    self.c2_5m = prev_c
                closed.append(prev_c)

                if self._5m_count < 2:
                    self._5m_count += 1
                    self._active_5m_bucket = bucket_5m
                    b_open = datetime.combine(today, dtime(bucket_5m // 60, bucket_5m % 60))
                    self._active_5m = OpeningCandle(
                        timeframe=5,
                        slot_index=self._5m_count,
                        open_time=b_open,
                        close_time=eff_dt,
                        open=price,
                        high=price,
                        low=price,
                        close=price,
                        buy_vol=dc,
                        sell_vol=dv,
                        buy_trades=dnc,
                        sell_trades=dnv,
                        max_qul=qul,
                        spread_pts=snap.spread_pts,
                        l1_buy_ratio=snap.l1_buy_ratio,
                        vwap_med=snap.med,
                        vpj=snap.vpj,
                        is_closed=False,
                    )
                else:
                    self._active_5m = None
            else:
                c = self._active_5m
                c.high = max(c.high, price)
                c.low = min(c.low, price)
                c.close = price
                c.close_time = eff_dt
                c.buy_vol += dc
                c.sell_vol += dv
                c.buy_trades += dnc
                c.sell_trades += dnv
                c.max_qul = max(c.max_qul, qul)
                if snap.spread_pts is not None:
                    c.spread_pts = snap.spread_pts
                if snap.l1_buy_ratio is not None:
                    c.l1_buy_ratio = snap.l1_buy_ratio
                if snap.med is not None:
                    c.vwap_med = snap.med
                if snap.vpj is not None:
                    c.vpj = snap.vpj

        return closed

    def feed_1m_bar(
        self,
        bar_time: datetime,
        open_p: float,
        high_p: float,
        low_p: float,
        close_p: float,
        buy_vol: float = 0.0,
        sell_vol: float = 0.0,
        buy_trades: int = 0,
        sell_trades: int = 0,
        vwap_med: Optional[float] = None,
    ) -> List[OpeningCandle]:
        """
        Interface para replay/backtest offline a partir de candles de 1m já fechados.
        Retorna os candles de abertura fechados ao receber esta barra.
        """
        closed: List[OpeningCandle] = []
        today = bar_time.date()
        if self.session_date != today:
            self.reset_for_day(today)

        # 1m C1
        if self.c1_1m is None:
            self.c1_1m = OpeningCandle(
                timeframe=1,
                slot_index=1,
                open_time=bar_time.replace(second=0, microsecond=0),
                close_time=bar_time.replace(second=0, microsecond=0) + timedelta(minutes=1),
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                buy_vol=buy_vol,
                sell_vol=sell_vol,
                buy_trades=buy_trades,
                sell_trades=sell_trades,
                vwap_med=vwap_med,
                is_closed=True,
            )
            closed.append(self.c1_1m)

        # 2m C1 (alinhado ao grid do Profit: 09:00, 09:02, 09:04...)
        if self.c1_2m is None:
            min_total_2 = bar_time.hour * 60 + bar_time.minute
            bucket_2m = (min_total_2 // 2) * 2
            if self._active_2m is None:
                self._active_2m_bucket = bucket_2m
                b2_open = datetime.combine(today, dtime(bucket_2m // 60, bucket_2m % 60))
                self._active_2m = OpeningCandle(
                    timeframe=2,
                    slot_index=1,
                    open_time=b2_open,
                    close_time=bar_time + timedelta(minutes=1),
                    open=open_p,
                    high=high_p,
                    low=low_p,
                    close=close_p,
                    buy_vol=buy_vol,
                    sell_vol=sell_vol,
                    buy_trades=buy_trades,
                    sell_trades=sell_trades,
                    vwap_med=vwap_med,
                    is_closed=False,
                )
            elif bucket_2m > self._active_2m_bucket:
                self._active_2m.is_closed = True
                self._active_2m.close_time = datetime.combine(today, dtime(bucket_2m // 60, bucket_2m % 60))
                self.c1_2m = self._active_2m
                closed.append(self.c1_2m)
                self._active_2m = None
            else:
                c2 = self._active_2m
                c2.high = max(c2.high, high_p)
                c2.low = min(c2.low, low_p)
                c2.close = close_p
                c2.close_time = bar_time + timedelta(minutes=1)
                c2.buy_vol += buy_vol
                c2.sell_vol += sell_vol
                c2.buy_trades += buy_trades
                c2.sell_trades += sell_trades
                if vwap_med is not None:
                    c2.vwap_med = vwap_med

        # 5m C1 e C2 (alinhados ao grid B3 de 5m)
        if self.c2_5m is None:
            min_total = bar_time.hour * 60 + bar_time.minute
            bucket_5m = (min_total // 5) * 5
            if self._active_5m is None:
                self._5m_count += 1
                self._active_5m_bucket = bucket_5m
                b_open = datetime.combine(today, dtime(bucket_5m // 60, bucket_5m % 60))
                self._active_5m = OpeningCandle(
                    timeframe=5,
                    slot_index=self._5m_count,
                    open_time=b_open,
                    close_time=bar_time + timedelta(minutes=1),
                    open=open_p,
                    high=high_p,
                    low=low_p,
                    close=close_p,
                    buy_vol=buy_vol,
                    sell_vol=sell_vol,
                    buy_trades=buy_trades,
                    sell_trades=sell_trades,
                    vwap_med=vwap_med,
                    is_closed=False,
                )
            elif bucket_5m > self._active_5m_bucket:
                prev_c = self._active_5m
                prev_c.is_closed = True
                prev_c.close_time = datetime.combine(today, dtime(bucket_5m // 60, bucket_5m % 60))
                if prev_c.slot_index == 1:
                    self.c1_5m = prev_c
                elif prev_c.slot_index == 2:
                    self.c2_5m = prev_c
                closed.append(prev_c)

                if self._5m_count < 2:
                    self._5m_count += 1
                    self._active_5m_bucket = bucket_5m
                    b_open = datetime.combine(today, dtime(bucket_5m // 60, bucket_5m % 60))
                    self._active_5m = OpeningCandle(
                        timeframe=5,
                        slot_index=self._5m_count,
                        open_time=b_open,
                        close_time=bar_time + timedelta(minutes=1),
                        open=open_p,
                        high=high_p,
                        low=low_p,
                        close=close_p,
                        buy_vol=buy_vol,
                        sell_vol=sell_vol,
                        buy_trades=buy_trades,
                        sell_trades=sell_trades,
                        vwap_med=vwap_med,
                        is_closed=False,
                    )
                else:
                    self._active_5m = None
            else:
                c = self._active_5m
                c.high = max(c.high, high_p)
                c.low = min(c.low, low_p)
                c.close = close_p
                c.close_time = bar_time + timedelta(minutes=1)
                c.buy_vol += buy_vol
                c.sell_vol += sell_vol
                c.buy_trades += buy_trades
                c.sell_trades += sell_trades
                if vwap_med is not None:
                    c.vwap_med = vwap_med

        return closed


# ---------------------------------------------------------------------------
# 3. HASH ANTI-LOOK-AHEAD PRÉ-08:55 & PERSISTÊNCIA ATÔMICA
# ---------------------------------------------------------------------------
def compute_zones_snapshot_meta(json_path: str, ref_time: Optional[datetime] = None) -> Dict[str, Any]:
    """Gera metadados + SHA-256 de niveis_60m.json para auditoria anti-look-ahead."""
    now = ref_time or datetime.now()
    if not json_path or not os.path.exists(json_path):
        return {
            "path": json_path,
            "sha256": None,
            "frozen_at": now.isoformat(),
            "is_pre_0855": now.time() < dtime(8, 55),
            "exists": False,
        }
    with open(json_path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    return {
        "path": json_path,
        "sha256": digest,
        "frozen_at": now.isoformat(),
        "is_pre_0855": now.time() < dtime(8, 55),
        "exists": True,
    }


def append_opening_alert_json(
    output_path: str,
    alert: OpeningDriveAlert,
    snapshot_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Persiste alerta de abertura em JSON com gravação atômica (os.replace)."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        payload: Dict[str, Any] = {"snapshots": [], "alerts": []}
        if os.path.exists(output_path):
            try:
                with open(output_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    payload = loaded
                    payload.setdefault("snapshots", [])
                    payload.setdefault("alerts", [])
                elif isinstance(loaded, list):
                    payload["alerts"] = loaded
            except Exception:
                payload = {"snapshots": [], "alerts": []}

        if snapshot_meta and snapshot_meta.get("sha256"):
            known = {s.get("sha256") for s in payload["snapshots"] if isinstance(s, dict)}
            if snapshot_meta["sha256"] not in known:
                payload["snapshots"].append(snapshot_meta)

        payload["alerts"].append(alert.to_record())

        tmp_path = output_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, output_path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 4. MOTOR DE DECISÃO B3 OPENING DRIVE (09:00–09:15)
# ---------------------------------------------------------------------------
class OpeningDriveDecisionEngine:
    """
    Motor determinístico da Fase 1 para a abertura B3 (09:00–09:15 BRT).
    Diferencia IGNIÇÃO (rompimento BoS) de DEFESA (absorção D-1 com pavio),
    mantém 1m C1 como RADAR informativo e usa score real 0–100 sem +20 fictício.
    """

    def __init__(
        self,
        min_body_ratio: float = 0.60,
        min_wick_ratio: float = 0.40,
        min_5m_range_pts: float = 250.0,
        max_5m_range_pts: float = 1300.0,
        proximity_pts: float = 100.0,
        max_breakout_dist_pts: float = 250.0,
        min_dde_imbalance: float = 0.70,
        min_dde_total_vol: float = 500.0,
        min_score: int = 80,
        max_opening_signals: int = 1,
        conflict_suppression_pts: float = 250.0,
        conflict_suppression_sec: float = 300.0,
        stop_pts: float = 250.0,
        target_pts: float = 400.0,
        suggested_size_pct: int = 50,
        max_spread_warn_pts: float = 20.0,
        window_start: dtime = dtime(9, 0),
        window_end: dtime = dtime(9, 15),
        require_f8: bool = False,
    ):
        self.min_body_ratio = min_body_ratio
        self.min_wick_ratio = min_wick_ratio
        self.min_5m_range_pts = min_5m_range_pts
        self.max_5m_range_pts = max_5m_range_pts
        self.proximity_pts = proximity_pts
        self.max_breakout_dist_pts = max_breakout_dist_pts
        self.min_dde_imbalance = min_dde_imbalance
        self.min_dde_total_vol = min_dde_total_vol
        self.min_score = min_score
        self.max_opening_signals = max_opening_signals
        self.conflict_suppression_pts = conflict_suppression_pts
        self.conflict_suppression_sec = conflict_suppression_sec
        self.stop_pts = stop_pts
        self.target_pts = target_pts
        self.suggested_size_pct = suggested_size_pct
        self.max_spread_warn_pts = max_spread_warn_pts
        self.window_start = window_start
        self.window_end = window_end
        self.require_f8 = require_f8

        self.session_date: Optional[date] = None
        self.opening_signals_emitted: int = 0
        self.emitted_alerts: List[OpeningDriveAlert] = []
        self._suppressions: List[Dict[str, Any]] = []
        self.snapshot_meta: Optional[Dict[str, Any]] = None

    def reset_for_day(self, d: date):
        self.session_date = d
        self.opening_signals_emitted = 0
        self.emitted_alerts.clear()
        self._suppressions.clear()

    def _ensure_day(self, now: datetime):
        if self.session_date != now.date():
            self.reset_for_day(now.date())

    def register_zones_snapshot(self, json_path: str, ref_time: Optional[datetime] = None) -> Dict[str, Any]:
        meta = compute_zones_snapshot_meta(json_path, ref_time=ref_time)
        # Mantém o primeiro snapshot pré-08:55 do dia se já existir
        if (
            self.snapshot_meta
            and self.snapshot_meta.get("is_pre_0855")
            and self.snapshot_meta.get("frozen_at", "")[:10] == meta.get("frozen_at", "")[:10]
        ):
            return self.snapshot_meta
        self.snapshot_meta = meta
        return meta

    def is_in_opening_window(self, now: datetime) -> bool:
        t = now.time()
        return self.window_start <= t <= self.window_end

    def _add_suppression(self, direction: str, price: float, now: datetime, zone_id: str):
        opp = "SHORT" if direction == "LONG" else "LONG"
        self._suppressions.append({
            "blocked_direction": opp,
            "price": price,
            "zone_id": zone_id,
            "expires_at": now + timedelta(seconds=self.conflict_suppression_sec),
        })

    def is_suppressed_opposite(self, price: float, candidate_direction: str, now: datetime) -> Tuple[bool, str]:
        self._ensure_day(now)
        cand = candidate_direction.upper()
        active = []
        for s in self._suppressions:
            if now <= s["expires_at"]:
                active.append(s)
                if s["blocked_direction"] == cand and abs(price - s["price"]) <= self.conflict_suppression_pts:
                    rem = int((s["expires_at"] - now).total_seconds())
                    return (
                        True,
                        f"CONFLITO SUPRIMIDO: {cand} próximo a {s['zone_id']} ({s['price']:.0f}) "
                        f"bloqueado por {rem}s após sinal oposto na abertura.",
                    )
        self._suppressions = active
        return False, ""

    @staticmethod
    def _anatomy_dict(candle: OpeningCandle) -> Dict[str, Any]:
        return {
            "open": round(candle.open, 2),
            "high": round(candle.high, 2),
            "low": round(candle.low, 2),
            "close": round(candle.close, 2),
            "range_pts": round(candle.range_pts, 2),
            "body_pts": round(candle.body_pts, 2),
            "body_ratio": round(candle.body_ratio, 3),
            "upper_wick_ratio": round(candle.upper_wick_ratio, 3),
            "lower_wick_ratio": round(candle.lower_wick_ratio, 3),
            "direction": candle.direction,
            "buy_vol": round(candle.buy_vol, 1),
            "sell_vol": round(candle.sell_vol, 1),
            "buy_trades": candle.buy_trades,
            "sell_trades": candle.sell_trades,
            "avg_buy_ticket": round(candle.avg_buy_ticket, 2) if candle.avg_buy_ticket else None,
            "avg_sell_ticket": round(candle.avg_sell_ticket, 2) if candle.avg_sell_ticket else None,
            "dde_imbalance_pct": round(candle.dde_imbalance_pct * 100.0, 1),
            "max_qul": round(candle.max_qul, 1),
            "spread_pts": candle.spread_pts,
            "vwap_med": candle.vwap_med,
        }

    def _find_broken_zone(self, candle: OpeningCandle, zones: Sequence[OpeningZoneRef]) -> Optional[Tuple[OpeningZoneRef, float]]:
        """Encontra a zona estrutural mais próxima rompida no fechamento do candle."""
        best: Optional[Tuple[OpeningZoneRef, float]] = None
        for z in zones:
            if candle.direction == "BULLISH":
                touched_or_crossed = (candle.open <= z.top) or (candle.low <= z.top + self.proximity_pts)
                if touched_or_crossed and candle.close > z.top:
                    dist = candle.close - z.top
                    if dist <= self.max_breakout_dist_pts:
                        if best is None or dist < best[1]:
                            best = (z, dist)
            elif candle.direction == "BEARISH":
                touched_or_crossed = (candle.open >= z.bottom) or (candle.high >= z.bottom - self.proximity_pts)
                if touched_or_crossed and candle.close < z.bottom:
                    dist = z.bottom - candle.close
                    if dist <= self.max_breakout_dist_pts:
                        if best is None or dist < best[1]:
                            best = (z, dist)
        return best

    def _find_defended_zone(self, candle: OpeningCandle, zones: Sequence[OpeningZoneRef]) -> Optional[Tuple[OpeningZoneRef, str, float]]:
        """
        Encontra zona defendida sem rompimento com pavio de rejeição >= min_wick_ratio.
        Retorna (zona, direção 'LONG'|'SHORT', wick_ratio).
        """
        best: Optional[Tuple[OpeningZoneRef, str, float, float]] = None
        for z in zones:
            # Defesa de topo (SHORT): pavio superior rejeita zona e fecha <= z.top
            if candle.upper_wick_ratio >= self.min_wick_ratio:
                touched = candle.high >= (z.bottom - self.proximity_pts)
                held = candle.close <= z.top
                if touched and held and (z.zone_type == "SUPPLY_RESISTENCIA" or candle.close < z.bottom):
                    dist = abs(candle.high - z.ce_50)
                    if best is None or dist < best[3]:
                        best = (z, "SHORT", candle.upper_wick_ratio, dist)

            # Defesa de fundo (LONG): pavio inferior rejeita zona e fecha >= z.bottom
            if candle.lower_wick_ratio >= self.min_wick_ratio:
                touched = candle.low <= (z.top + self.proximity_pts)
                held = candle.close >= z.bottom
                if touched and held and (z.zone_type == "DEMAND_SUPORTE" or candle.close > z.top):
                    dist = abs(candle.low - z.ce_50)
                    if best is None or dist < best[3]:
                        best = (z, "LONG", candle.lower_wick_ratio, dist)

        if best is None:
            return None
        return best[0], best[1], best[2]

    def _find_nearest_zone(self, price: float, zones: Sequence[OpeningZoneRef], max_dist: float) -> Optional[Tuple[OpeningZoneRef, float]]:
        best: Optional[Tuple[OpeningZoneRef, float]] = None
        for z in zones:
            if z.bottom <= price <= z.top:
                dist = 0.0
            else:
                dist = min(abs(price - z.top), abs(price - z.bottom))
            if dist <= max_dist and (best is None or dist < best[1]):
                best = (z, dist)
        return best

    def _score_flow_ignition(self, direction: str, flow: OpeningFlowSnapshot) -> Tuple[int, str]:
        """Pontua fluxo alinhado à ignição (0 a 35 pts)."""
        expected_f8 = "COMPRA" if direction == "LONG" else "VENDA"
        expected_dde = "BUY" if direction == "LONG" else "SELL"

        f8_ok = flow.has_valid_cluster() and flow.cluster_side == expected_f8
        dde_ok = (
            not self.require_f8
            and flow.total_vol >= self.min_dde_total_vol
            and flow.imbalance_side == expected_dde
            and flow.imbalance_pct >= self.min_dde_imbalance
        )
        ticket = flow.avg_buy_ticket if direction == "LONG" else flow.avg_sell_ticket
        ticket_mult = (ticket / flow.baseline_ticket) if (ticket and flow.baseline_ticket > 0) else 1.0
        heavy_ticket = ticket_mult >= 1.8

        parts = []
        pts = 0

        if f8_ok and dde_ok:
            pts = 35
            parts.append(f"Convergência F8 ({flow.broker} {flow.cluster_qty} cts) + DDE ({flow.imbalance_pct*100:.0f}% {expected_dde})")
        elif f8_ok:
            base = 30 if flow.tier in ("TIER_1_US", "TIER_2_GLOBAL") else 25
            bonus = 5 if flow.cluster_qty >= 1000 else 0
            pts = min(35, base + bonus)
            parts.append(f"Cluster {flow.tier} ({flow.broker}) {flow.cluster_qty} cts {expected_f8}")
        elif dde_ok:
            pts = 30 + (5 if heavy_ticket else 0)
            tk_txt = f" | Ticket médio {ticket:.1f} cts ({ticket_mult:.1f}x)" if ticket else ""
            parts.append(f"Fluxo DDE unilateral {flow.imbalance_pct*100:.0f}% {expected_dde} ({flow.total_vol:.0f} cts){tk_txt}")
        elif (
            not self.require_f8
            and flow.total_vol >= self.min_dde_total_vol
            and flow.imbalance_side == expected_dde
            and flow.imbalance_pct >= 0.60
            and ticket_mult >= 2.0
        ):
            pts = 20
            parts.append(f"DDE moderado {flow.imbalance_pct*100:.0f}% {expected_dde} c/ ticket institucional {ticket:.1f} cts ({ticket_mult:.1f}x)")
        else:
            if self.require_f8:
                return 0, "Sem confirmação F8/corretora alinhada (modo F8 obrigatório)"
            return 0, f"Fluxo insuficiente/divergente (DDE {flow.imbalance_pct*100:.0f}% {flow.imbalance_side}, vol={flow.total_vol:.0f})"

        return pts, "; ".join(parts)

    def _score_flow_defense(self, direction: str, flow: OpeningFlowSnapshot) -> Tuple[int, str]:
        """Pontua absorção/defesa institucional na zona (0 a 35 pts)."""
        defense_f8 = "COMPRA" if direction == "LONG" else "VENDA"
        climax_f8 = "VENDA" if direction == "LONG" else "COMPRA"
        defense_dde = "BUY" if direction == "LONG" else "SELL"

        f8_ok = flow.has_valid_cluster() and flow.cluster_side in (defense_f8, climax_f8)
        ticket_c = flow.avg_buy_ticket or 0.0
        ticket_v = flow.avg_sell_ticket or 0.0
        top_ticket = max(ticket_c, ticket_v)
        ticket_mult = (top_ticket / flow.baseline_ticket) if flow.baseline_ticket > 0 else 1.0

        dde_defense = (
            not self.require_f8
            and flow.total_vol >= self.min_dde_total_vol
            and flow.imbalance_side == defense_dde
            and flow.imbalance_pct >= self.min_dde_imbalance
        )
        dde_absorption = (
            not self.require_f8
            and flow.total_vol >= self.min_dde_total_vol
            and flow.imbalance_pct >= self.min_dde_imbalance
            and ticket_mult >= 1.5
        )

        if f8_ok and (dde_defense or dde_absorption):
            mode = "rejeição" if flow.cluster_side == defense_f8 else "absorção de clímax"
            return 35, f"Convergência {mode} F8 ({flow.broker} {flow.cluster_qty} cts) + DDE ({flow.imbalance_pct*100:.0f}%)"
        if f8_ok:
            base = 30 if flow.tier in ("TIER_1_US", "TIER_2_GLOBAL") else 25
            bonus = 5 if flow.cluster_qty >= 1000 else 0
            mode = "rejeição" if flow.cluster_side == defense_f8 else "absorção de clímax"
            return min(35, base + bonus), f"F8 {mode}: {flow.broker} ({flow.tier}) {flow.cluster_qty} cts"
        if dde_defense:
            bonus = 5 if ticket_mult >= 1.8 else 0
            return 30 + bonus, f"Defesa DDE {flow.imbalance_pct*100:.0f}% {defense_dde} ({flow.total_vol:.0f} cts)"
        if dde_absorption:
            return 30, f"Absorção DDE de clímax ({flow.imbalance_pct*100:.0f}%, ticket {top_ticket:.1f} cts = {ticket_mult:.1f}x)"

        return 0, "Sem fluxo de absorção/defesa suficiente na zona"

    def _collect_warnings(self, direction: str, entry: float, flow: OpeningFlowSnapshot, runtime_stale_d1: bool) -> List[str]:
        warns: List[str] = []
        if flow.spread_pts is not None and flow.spread_pts > self.max_spread_warn_pts:
            warns.append(f"Spread largo ({flow.spread_pts:.0f} pts > {self.max_spread_warn_pts:.0f} pts) — risco de slippage!")
        if flow.vwap_med and flow.vwap_med > 0:
            if direction == "LONG" and entry < flow.vwap_med:
                warns.append(f"Entrada abaixo da VWAP/MED ({flow.vwap_med:,.0f})".replace(",", "."))
            elif direction == "SHORT" and entry > flow.vwap_med:
                warns.append(f"Entrada acima da VWAP/MED ({flow.vwap_med:,.0f})".replace(",", "."))
        if runtime_stale_d1:
            warns.append("Cross-market pode ainda refletir variação de fechamento de D-1 (antes da atualização do WSP).")
        if self.snapshot_meta and not self.snapshot_meta.get("is_pre_0855", True):
            warns.append("niveis_60m.json carregado APÓS 08:55 (excluir de estatística A/B estrita pré-mercado).")
        return warns

    def evaluate_1m_c1(
        self,
        candle: OpeningCandle,
        raw_zones: Sequence[Any],
        flow: Optional[OpeningFlowSnapshot] = None,
        now: Optional[datetime] = None,
    ) -> Optional[OpeningDriveAlert]:
        """
        Avalia o 1º candle de 1 minuto pós-leilão exclusivamente como RADAR
        informativo (is_executable=False; não consome cota da abertura).
        """
        ref_t = now or candle.close_time
        self._ensure_day(ref_t)
        if not self.is_in_opening_window(ref_t):
            return None
        if candle.direction == "DOJI" or candle.range_pts < 80.0:
            return None
        if candle.body_ratio < self.min_body_ratio:
            return None

        zones = [OpeningZoneRef.coerce(z) for z in raw_zones]
        broken = self._find_broken_zone(candle, zones)
        near = self._find_nearest_zone(candle.close, zones, self.proximity_pts)

        if not broken and not near:
            return None

        if broken:
            z, dist = broken
            rel = f"ROMPEU {z.zone_id} por {dist:.0f} pts"
        else:
            z, dist = near  # type: ignore[misc]
            rel = f"TESTANDO {z.zone_id} (dist={dist:.0f} pts)"

        direction = "LONG" if candle.direction == "BULLISH" else "SHORT"
        fl = flow or OpeningFlowSnapshot.from_candle_and_cluster(candle)
        entry = candle.close
        sl = (entry - self.stop_pts) if direction == "LONG" else (entry + self.stop_pts)
        tp = (entry + self.target_pts) if direction == "LONG" else (entry - self.target_pts)

        reasons = [
            f"1m C1 forte: corpo {candle.body_ratio*100:.0f}% ({candle.body_pts:.0f}/{candle.range_pts:.0f} pts)",
            f"Interação estrutural: {rel}",
            "PRÉ-ALERTA: aguarde fechamento do 5m C1 (e use F8 se quiser confirmar corretora).",
        ]
        if fl.total_vol > 0:
            reasons.append(f"Fluxo DDE 1m: {fl.imbalance_pct*100:.0f}% {fl.imbalance_side} ({fl.total_vol:.0f} cts)")

        alert = OpeningDriveAlert(
            alert_id=f"RADAR_1M_{ref_t.strftime('%Y%m%d_%H%M%S')}",
            timestamp=ref_t,
            state="RADAR_1M_IMPULSE",
            direction=direction,
            is_executable=False,
            timeframe=1,
            candle_slot=1,
            entry_price=entry,
            stop_loss=sl,
            take_profit=tp,
            suggested_size_pct=self.suggested_size_pct,
            score=0,
            score_breakdown={},
            zone_id=z.zone_id,
            zone_bounds=(z.bottom, z.top),
            flow_source=fl.source,
            candle_anatomy=self._anatomy_dict(candle),
            reasons=reasons,
            niveis_hash=self.snapshot_meta.get("sha256") if self.snapshot_meta else None,
            niveis_pre_0855=self.snapshot_meta.get("is_pre_0855") if self.snapshot_meta else None,
        )
        self.emitted_alerts.append(alert)
        return alert

    def evaluate_2m_c1(
        self,
        candle: OpeningCandle,
        raw_zones: Sequence[Any],
        flow: Optional[OpeningFlowSnapshot] = None,
        prev_close_fec: Optional[float] = None,
        next_open_price: Optional[float] = None,
        now: Optional[datetime] = None,
        min_wick_ratio: float = 0.30,
        dominance_mult: float = 1.2,
        min_range_pts: float = 100.0,
        min_reaction_pct: float = 0.60,
        min_gap_pts: float = 150.0,
    ) -> Optional[OpeningDriveAlert]:
        """
        Modo RADAR para o 1º candle de 2 minutos (abertura do 2º candle de 2m).
        Detecta pavio dominante de rejeição compradora (LONG) ou vendedora (SHORT),
        lê a força real da reação *dentro* do pavio (pós-extremo via DDE e/ou F8)
        e classifica relação com o GAP (FECHANDO_GAP vs. A_FAVOR_GAP).

        SEMPRE retorna is_executable=False (não consome a cota 1/1 da abertura e
        não suprime alertas do 5m C1/C2 nem do F8).
        """
        ref_t = now or candle.close_time
        self._ensure_day(ref_t)
        if not self.is_in_opening_window(ref_t):
            return None
        if candle.range_pts < min_range_pts:
            return None

        lo_r = candle.lower_wick_ratio
        up_r = candle.upper_wick_ratio
        if lo_r >= min_wick_ratio and lo_r > (up_r * dominance_mult):
            direction = "LONG"
            wick_pct = lo_r
            wick_pts = candle.lower_wick_pts
            wick_label = "inferior (defesa compradora)"
        elif up_r >= min_wick_ratio and up_r > (lo_r * dominance_mult):
            direction = "SHORT"
            wick_pct = up_r
            wick_pts = candle.upper_wick_pts
            wick_label = "superior (defesa vendedora)"
        else:
            return None

        fl = flow or OpeningFlowSnapshot.from_candle_and_cluster(candle, now=ref_t)
        fec = prev_close_fec if (prev_close_fec and prev_close_fec > 0) else candle.prev_close_fec
        gap_pts: Optional[float] = None
        gap_relation = "SEM_REF_GAP"
        if fec and fec > 0:
            gap_pts = round(candle.open - fec, 2)
            if abs(gap_pts) < min_gap_pts:
                gap_relation = "GAP_PEQUENO"
            else:
                gap_dir = "LONG" if gap_pts > 0 else "SHORT"
                gap_relation = "FECHANDO_GAP" if direction != gap_dir else "A_FAVOR_GAP"

        # Fluxo isolado na reação pós-extremo (dentro do pavio)
        rv, ov, r_pct, r_tk = candle.wick_reaction_stats(direction)
        expected_f8 = "COMPRA" if direction == "LONG" else "VENDA"
        f8_aligned = fl.has_valid_cluster() and fl.cluster_side == expected_f8
        tk_mult = (r_tk / fl.baseline_ticket) if (r_tk and fl.baseline_ticket > 0) else None

        dde_confirmed = (r_pct is not None and (rv + ov) > 0 and r_pct >= min_reaction_pct)
        if (dde_confirmed or f8_aligned) and gap_relation == "FECHANDO_GAP":
            quality_tag = "FORCA_FORTE"
        elif dde_confirmed or f8_aligned:
            quality_tag = "FORCA_CONFIRMADA"
        elif r_pct is not None and (rv + ov) > 0:
            quality_tag = "FLUXO_FRACO_OU_MISTO"
        else:
            quality_tag = "SEM_DADOS_FLUXO"

        entry = next_open_price if (next_open_price and next_open_price > 0) else candle.close
        sl = (entry - self.stop_pts) if direction == "LONG" else (entry + self.stop_pts)
        tp = (entry + self.target_pts) if direction == "LONG" else (entry - self.target_pts)
        partial_200 = (entry + 200.0) if direction == "LONG" else (entry - 200.0)

        zones = [OpeningZoneRef.coerce(z) for z in raw_zones]
        extreme_price = candle.low if direction == "LONG" else candle.high
        near = self._find_nearest_zone(extreme_price, zones, max_dist=250.0)
        z_id = near[0].zone_id if near else "SEM_ZONA_PROXIMA"
        z_bounds = (near[0].bottom, near[0].top) if near else (candle.low, candle.high)

        reasons = [
            f"Pavio {wick_label}: {wick_pts:.0f} pts ({wick_pct*100:.0f}% do candle de {candle.range_pts:.0f} pts)",
            f"Gatilho ref. na abertura do 2º candle de 2m: {entry:,.0f} | Parcial +200 ({partial_200:,.0f}) | Alvo +400 ({tp:,.0f}) | Stop -250 ({sl:,.0f})".replace(",", "."),
        ]
        if r_pct is not None and (rv + ov) > 0:
            side_txt = "COMPRA" if direction == "LONG" else "VENDA"
            tk_txt = f" | Ticket médio {r_tk:.1f} cts ({tk_mult:.1f}x)" if (r_tk and tk_mult) else ""
            reasons.append(f"Fluxo DENTRO do pavio (pós-extremo): {r_pct*100:.0f}% {side_txt} ({rv:.0f} vs {ov:.0f} cts){tk_txt} [{quality_tag}]")
        else:
            reasons.append(f"Fluxo pós-extremo DDE indisponível neste fechamento [{quality_tag}]")

        if f8_aligned:
            reasons.append(f"Cluster F8 alinhado: {fl.broker} ({fl.tier}) {fl.cluster_qty} cts {fl.cluster_side}")

        if gap_pts is not None:
            gap_badge = "FECHANDO GAP ✅ (hist. 54,2%)" if gap_relation == "FECHANDO_GAP" else (
                "A FAVOR DO GAP ⚠️ (hist. 36,7%)" if gap_relation == "A_FAVOR_GAP" else "GAP pequeno (<150 pts)"
            )
            reasons.append(f"GAP de abertura: {gap_pts:+.0f} pts → {gap_badge}")

        if near:
            reasons.append(f"Extremo do pavio próximo à zona {near[0].zone_id} (dist={near[1]:.0f} pts)")

        warnings: List[str] = []
        if quality_tag == "FLUXO_FRACO_OU_MISTO":
            warnings.append(f"Reação no pavio abaixo de {min_reaction_pct*100:.0f}% — cautela antes de clicar!")
        if gap_relation == "A_FAVOR_GAP":
            warnings.append("Pavio a favor do GAP teve WR histórico de 36,7% em 2026 (abaixo do breakeven 38,5%).")
        if fl.spread_pts is not None and fl.spread_pts > self.max_spread_warn_pts:
            warnings.append(f"Spread largo ({fl.spread_pts:.0f} pts) — risco de slippage na abertura do 2m #2.")

        anatomy = self._anatomy_dict(candle)
        anatomy.update({
            "wick_side": "LOWER" if direction == "LONG" else "UPPER",
            "wick_pts": round(wick_pts, 2),
            "wick_ratio": round(wick_pct, 3),
            "wick_reaction_vol": round(rv, 1),
            "wick_opposite_vol": round(ov, 1),
            "wick_reaction_pct": round(r_pct * 100.0, 1) if r_pct is not None else None,
            "wick_avg_ticket": round(r_tk, 2) if r_tk is not None else None,
            "wick_quality": quality_tag,
            "gap_pts": gap_pts,
            "gap_relation": gap_relation,
            "partial_200_price": round(partial_200, 2),
        })

        # Pontuação informativa (não é corte de execução no modo RADAR)
        bd = {
            "pavio_dominante": 30,
            "fluxo_pavio": 35 if (dde_confirmed and f8_aligned) else (30 if (dde_confirmed or f8_aligned) else 0),
            "gap_fechamento": 20 if gap_relation == "FECHANDO_GAP" else (10 if gap_relation == "GAP_PEQUENO" else 0),
            "zona_60m": 15 if near else 0,
        }
        alert = OpeningDriveAlert(
            alert_id=f"RADAR_2M_{ref_t.strftime('%Y%m%d_%H%M%S')}",
            timestamp=ref_t,
            state="RADAR_2M_WICK",
            direction=direction,
            is_executable=False,
            timeframe=2,
            candle_slot=1,
            entry_price=entry,
            stop_loss=sl,
            take_profit=tp,
            suggested_size_pct=self.suggested_size_pct,
            score=min(100, sum(bd.values())),
            score_breakdown=bd,
            zone_id=z_id,
            zone_bounds=z_bounds,
            flow_source=fl.source,
            candle_anatomy=anatomy,
            reasons=reasons,
            warnings=warnings,
            niveis_hash=self.snapshot_meta.get("sha256") if self.snapshot_meta else None,
            niveis_pre_0855=self.snapshot_meta.get("is_pre_0855") if self.snapshot_meta else None,
        )
        self.emitted_alerts.append(alert)
        return alert

    def evaluate_5m_candle(
        self,
        candle: OpeningCandle,
        raw_zones: Sequence[Any],
        flow: Optional[OpeningFlowSnapshot] = None,
        cross_market_pts_raw: int = 0,          # 0..20 vindo de CrossMarketState (reescalado p/ 0..15)
        cross_market_desc: str = "",
        now: Optional[datetime] = None,
        daily_stops_count: int = 0,
        circuit_breaker_active: bool = False,
        prev_5m_c1: Optional[OpeningCandle] = None,
        runtime_stale_d1: bool = False,
    ) -> Optional[OpeningDriveAlert]:
        """
        Avalia fechamento de 5m C1 (slot 1) ou 5m C2 (slot 2) na janela 09:00–09:15.
        """
        ref_t = now or candle.close_time
        self._ensure_day(ref_t)
        if not self.is_in_opening_window(ref_t):
            return None

        zones = [OpeningZoneRef.coerce(z) for z in raw_zones]
        fl = flow or OpeningFlowSnapshot.from_candle_and_cluster(candle, now=ref_t)
        slot = candle.slot_index

        # 1. Filtro de exaustão / candle esticado
        if candle.range_pts > self.max_5m_range_pts:
            near = self._find_nearest_zone(candle.close, zones, max_dist=500.0)
            z_id = near[0].zone_id if near else "FORA_DE_ZONA"
            z_b = (near[0].bottom, near[0].top) if near else (candle.low, candle.high)
            alert = OpeningDriveAlert(
                alert_id=f"EXHAUST_5M{slot}_{ref_t.strftime('%Y%m%d_%H%M%S')}",
                timestamp=ref_t,
                state="EXHAUSTION_WARNING",
                direction="NEUTRAL",
                is_executable=False,
                timeframe=5,
                candle_slot=slot,
                entry_price=candle.close,
                stop_loss=candle.close,
                take_profit=candle.close,
                suggested_size_pct=0,
                score=0,
                score_breakdown={},
                zone_id=z_id,
                zone_bounds=z_b,
                flow_source=fl.source,
                candle_anatomy=self._anatomy_dict(candle),
                reasons=[
                    f"5m C{slot} ESTICADO: amplitude {candle.range_pts:.0f} pts > limite {self.max_5m_range_pts:.0f} pts.",
                    "Entrada bloqueada por alto risco de slippage e retorno à média.",
                ],
                niveis_hash=self.snapshot_meta.get("sha256") if self.snapshot_meta else None,
                niveis_pre_0855=self.snapshot_meta.get("is_pre_0855") if self.snapshot_meta else None,
                blocked_reason="CANDLE_OVEREXTENDED",
            )
            self.emitted_alerts.append(alert)
            return alert

        if (
            slot == 2
            and prev_5m_c1 is not None
            and prev_5m_c1.body_ratio >= self.min_body_ratio
            and prev_5m_c1.direction == candle.direction
            and candle.direction != "DOJI"
            and candle.body_ratio >= self.min_body_ratio
        ):
            near = self._find_nearest_zone(candle.close, zones, max_dist=500.0)
            z_id = near[0].zone_id if near else "FORA_DE_ZONA"
            z_b = (near[0].bottom, near[0].top) if near else (candle.low, candle.high)
            alert = OpeningDriveAlert(
                alert_id=f"EXHAUST_5M2_{ref_t.strftime('%Y%m%d_%H%M%S')}",
                timestamp=ref_t,
                state="EXHAUSTION_WARNING",
                direction="NEUTRAL",
                is_executable=False,
                timeframe=5,
                candle_slot=2,
                entry_price=candle.close,
                stop_loss=candle.close,
                take_profit=candle.close,
                suggested_size_pct=0,
                score=0,
                score_breakdown={},
                zone_id=z_id,
                zone_bounds=z_b,
                flow_source=fl.source,
                candle_anatomy=self._anatomy_dict(candle),
                reasons=[
                    f"5m C2 com corpo {candle.body_ratio*100:.0f}% após 5m C1 já forte ({prev_5m_c1.body_ratio*100:.0f}%) na mesma direção.",
                    "Bloqueio estatístico de exaustão (5m C2 esticado teve WR 34,5% em 2026).",
                ],
                niveis_hash=self.snapshot_meta.get("sha256") if self.snapshot_meta else None,
                niveis_pre_0855=self.snapshot_meta.get("is_pre_0855") if self.snapshot_meta else None,
                blocked_reason="C2_EXHAUSTION_AFTER_STRONG_C1",
            )
            self.emitted_alerts.append(alert)
            return alert

        # Escala macro 0..20 -> 0..15
        macro_pts = max(0, min(15, int(round(cross_market_pts_raw * 0.75))))

        # 2. Tentativa A: OPENING_IGNITION (5m C1, ou 5m C2 apenas se C1 foi indeciso)
        allow_ignition = (slot == 1) or (slot == 2 and (prev_5m_c1 is None or prev_5m_c1.body_ratio < self.min_body_ratio))
        candidate: Optional[OpeningDriveAlert] = None

        if (
            allow_ignition
            and candle.direction != "DOJI"
            and candle.range_pts >= self.min_5m_range_pts
            and candle.body_ratio >= self.min_body_ratio
        ):
            broken = self._find_broken_zone(candle, zones)
            if broken:
                z, dist = broken
                direction = "LONG" if candle.direction == "BULLISH" else "SHORT"
                flow_pts, flow_desc = self._score_flow_ignition(direction, fl)
                breakdown = {
                    "estrutura_60m": 30,
                    "anatomia_candle": 25,
                    "fluxo_institucional": flow_pts,
                    "cross_market": macro_pts,
                }
                score = min(100, sum(breakdown.values()))
                if score >= self.min_score:
                    entry = candle.close
                    s_pts = z.stop_pts or self.stop_pts
                    t_pts = z.alvo_pts or self.target_pts
                    sl = (entry - s_pts) if direction == "LONG" else (entry + s_pts)
                    tp = (entry + t_pts) if direction == "LONG" else (entry - t_pts)
                    reasons = [
                        f"Rompimento BoS em {z.zone_id} [{z.bottom:.0f}-{z.top:.0f}] (+{dist:.0f} pts além) [+30]",
                        f"5m C{slot} força real: corpo {candle.body_ratio*100:.0f}% ({candle.body_pts:.0f}/{candle.range_pts:.0f} pts) [+25]",
                        f"{flow_desc} [+{flow_pts}]",
                    ]
                    if macro_pts > 0 and cross_market_desc:
                        reasons.append(f"{cross_market_desc} [+{macro_pts}]")
                    candidate = OpeningDriveAlert(
                        alert_id=f"IGNITION_5M{slot}_{ref_t.strftime('%Y%m%d_%H%M%S')}",
                        timestamp=ref_t,
                        state="OPENING_IGNITION",
                        direction=direction,
                        is_executable=True,
                        timeframe=5,
                        candle_slot=slot,
                        entry_price=entry,
                        stop_loss=sl,
                        take_profit=tp,
                        suggested_size_pct=self.suggested_size_pct,
                        score=score,
                        score_breakdown=breakdown,
                        zone_id=z.zone_id,
                        zone_bounds=(z.bottom, z.top),
                        flow_source=fl.source,
                        candle_anatomy=self._anatomy_dict(candle),
                        reasons=reasons,
                        warnings=self._collect_warnings(direction, entry, fl, runtime_stale_d1),
                        niveis_hash=self.snapshot_meta.get("sha256") if self.snapshot_meta else None,
                        niveis_pre_0855=self.snapshot_meta.get("is_pre_0855") if self.snapshot_meta else None,
                    )

        # 3. Tentativa B: OPENING_DEFENSE (rejeição/absorção em zona sem romper)
        if candidate is None and candle.range_pts >= 100.0:
            defended = self._find_defended_zone(candle, zones)
            if defended:
                z, direction, wick_ratio = defended
                flow_pts, flow_desc = self._score_flow_defense(direction, fl)
                breakdown = {
                    "estrutura_60m": 30,
                    "anatomia_candle": 25,
                    "fluxo_institucional": flow_pts,
                    "cross_market": macro_pts,
                }
                score = min(100, sum(breakdown.values()))
                if score >= self.min_score:
                    entry = candle.close
                    s_pts = z.stop_pts or self.stop_pts
                    t_pts = z.alvo_pts or self.target_pts
                    sl = (entry - s_pts) if direction == "LONG" else (entry + s_pts)
                    tp = (entry + t_pts) if direction == "LONG" else (entry - t_pts)
                    reasons = [
                        f"Defesa de zona {z.zone_id} [{z.bottom:.0f}-{z.top:.0f}] sem rompimento [+30]",
                        f"5m C{slot} pavio de rejeição {wick_ratio*100:.0f}% (range {candle.range_pts:.0f} pts) [+25]",
                        f"{flow_desc} [+{flow_pts}]",
                    ]
                    if macro_pts > 0 and cross_market_desc:
                        reasons.append(f"{cross_market_desc} [+{macro_pts}]")
                    candidate = OpeningDriveAlert(
                        alert_id=f"DEFENSE_5M{slot}_{ref_t.strftime('%Y%m%d_%H%M%S')}",
                        timestamp=ref_t,
                        state="OPENING_DEFENSE",
                        direction=direction,
                        is_executable=True,
                        timeframe=5,
                        candle_slot=slot,
                        entry_price=entry,
                        stop_loss=sl,
                        take_profit=tp,
                        suggested_size_pct=self.suggested_size_pct,
                        score=score,
                        score_breakdown=breakdown,
                        zone_id=z.zone_id,
                        zone_bounds=(z.bottom, z.top),
                        flow_source=fl.source,
                        candle_anatomy=self._anatomy_dict(candle),
                        reasons=reasons,
                        warnings=self._collect_warnings(direction, entry, fl, runtime_stale_d1),
                        niveis_hash=self.snapshot_meta.get("sha256") if self.snapshot_meta else None,
                        niveis_pre_0855=self.snapshot_meta.get("is_pre_0855") if self.snapshot_meta else None,
                    )

        if candidate is None:
            return None

        # 4. Governança de Risco Rígida da Abertura
        if circuit_breaker_active:
            candidate.is_executable = False
            candidate.blocked_reason = "CIRCUIT_BREAKER_ACTIVE"
            return candidate

        if daily_stops_count >= 1 and ref_t.time() < dtime(10, 0):
            candidate.is_executable = False
            candidate.blocked_reason = "OPENING_FIRST_STOP_LOCKOUT"
            return candidate

        if self.opening_signals_emitted >= self.max_opening_signals:
            candidate.is_executable = False
            candidate.blocked_reason = "MAX_OPENING_SIGNALS_REACHED"
            return candidate

        suppressed, sup_msg = self.is_suppressed_opposite(candidate.entry_price, candidate.direction, ref_t)
        if suppressed:
            candidate.is_executable = False
            candidate.blocked_reason = sup_msg
            return candidate

        # Autorizado! Consome a cota da abertura e ativa supressão oposta por 5 min
        self.opening_signals_emitted += 1
        self._add_suppression(candidate.direction, candidate.entry_price, ref_t, candidate.zone_id)
        self.emitted_alerts.append(candidate)
        return candidate


# ---------------------------------------------------------------------------
# 5. RADAR PRÉ-ABERTURA (08:55–08:59:59)
# ---------------------------------------------------------------------------
def build_auction_radar_summary(
    snap: DDEMarketSnapshot,
    raw_zones: Sequence[Any],
    symbol: str = "WINZ26",
) -> Optional[str]:
    """Monta resumo conciso de leilão usando PRT, QTE, FLEI, FEC, AJA e DUV."""
    ref_price = snap.prt if (snap.prt and snap.prt > 0) else snap.ult
    if not ref_price or ref_price <= 0:
        return None

    def fp(v: float) -> str:
        return f"{v:,.0f}".replace(",", ".")

    parts = [f"PRT={fp(ref_price)}"]
    if snap.fec and snap.fec > 0:
        gap = ref_price - snap.fec
        pct = (gap / snap.fec) * 100.0
        parts.append(f"GAP={gap:+.0f} pts ({pct:+.2f}%)")
    if snap.qte is not None and snap.qte > 0:
        parts.append(f"QTE={fp(snap.qte)} cts")
    if is_flei_active(snap.flei):
        parts.append(f"Fim={snap.flei}")
    if snap.aja and snap.aja > 0:
        parts.append(f"AjAnt={fp(snap.aja)}")

    zones = [OpeningZoneRef.coerce(z) for z in raw_zones]
    if zones:
        nearest = min(zones, key=lambda z: abs(ref_price - z.ce_50))
        dist = ref_price - nearest.ce_50
        parts.append(f"Zona+{nearest.zone_id} ({dist:+.0f} pts)")

    if snap.duv is not None and snap.duv <= 2:
        parts.append(f"⚠️ ROLAGEM {symbol} em {snap.duv} dia(s) útil(eis)!")

    return " | ".join(parts)
