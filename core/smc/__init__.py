"""
core/smc/__init__.py
Módulos avançados de Smart Money Concepts (SMC/ICT) para WIN B3.
"""

from core.smc.dynamic_range_manager import (
    DynamicRangeManager,
    DynamicRangeState,
    DynamicRangeEvent,
    M5CandleBuilder
)
from core.smc.scalper_glaucio import (
    ScalperGlaucio,
    ScalperSignal,
    CandleM1,
    FVGZone
)
from core.smc.b3_opening_drive import (
    VALIDATED_DDE_TAGS,
    WHALE_OPEN_DDE_TAGS,
    DDEMarketSnapshot,
    OpeningCandle,
    OpeningFlowSnapshot,
    OpeningZoneRef,
    OpeningDriveAlert,
    PostAuctionOpenDetector,
    OpeningCandleTracker,
    OpeningDriveDecisionEngine,
    compute_zones_snapshot_meta,
    append_opening_alert_json,
    build_auction_radar_summary,
)

__all__ = [
    "DynamicRangeManager",
    "DynamicRangeState",
    "DynamicRangeEvent",
    "M5CandleBuilder",
    "ScalperGlaucio",
    "ScalperSignal",
    "CandleM1",
    "FVGZone",
    "VALIDATED_DDE_TAGS",
    "WHALE_OPEN_DDE_TAGS",
    "DDEMarketSnapshot",
    "OpeningCandle",
    "OpeningFlowSnapshot",
    "OpeningZoneRef",
    "OpeningDriveAlert",
    "PostAuctionOpenDetector",
    "OpeningCandleTracker",
    "OpeningDriveDecisionEngine",
    "compute_zones_snapshot_meta",
    "append_opening_alert_json",
    "build_auction_radar_summary",
]
