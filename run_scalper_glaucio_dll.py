"""
run_scalper_glaucio_dll.py
========================================================================================
EXECUTOR PRINCIPAL VIA PROFITDLL (SUBSTITUI LEITURA EXCEL/DDE)
Conecta diretamente à ProfitDLL via ctypes, monitora os ativos alvo B3/BMF
(DI1F29, DI1F31, ITUB4, PETR4, VALE3, WDOFUT, WDOZ26, WINFUT, WINZ26, WSPZ26),
executa o módulo ScalperGlaucio sem alterar suas regras originais e aplica o
DataQualityFilter (Bid/Ask, Spread, Volume mínimo e Volatilidade aceitável).

Suporta modo --skip-auth para inicialização tolerante sem variáveis de ambiente.
========================================================================================
Uso:
  python run_scalper_glaucio_dll.py --symbol WINZ26
  python run_scalper_glaucio_dll.py --symbol WINZ26 --skip-auth
  python run_scalper_glaucio_dll.py --symbol WINZ26 --skip-auth --fallback-dde
========================================================================================
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import time as dt_time
from pathlib import Path
from typing import Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.contract import resolve_symbol
from core.harness.data_quality_filter import (
    AssetQualityProfile,
    DataQualityConfig,
    DataQualityFilter,
    resolve_quality_profile,
)
from core.harness.scalper_dll_bridge import FilteredSignalResult, ScalperDLLBridge
from core.smc.scalper_glaucio import (
    ANSI_BOLD,
    ANSI_CYAN,
    ANSI_GREEN,
    ANSI_RED,
    ANSI_RESET,
    ANSI_YELLOW,
)
from feeds.profit_dll_feed import ProfitDLLFeed
from feeds.profit_dll_wrapper import ProfitDLLWrapper, TARGET_ASSETS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ScalperDLLRunner")


def check_credentials() -> Tuple[str, str, str]:
    """Valida as variáveis de ambiente obrigatórias quando skip_auth=False."""
    key = os.getenv("PROFIT_ACTIVATION_KEY", "").strip()
    user = os.getenv("PROFIT_USER", "").strip()
    password = os.getenv("PROFIT_PASSWORD", "").strip()

    if not all([key, user, password]):
        raise RuntimeError(
            "Credenciais ProfitDLL ausentes (PROFIT_ACTIVATION_KEY, PROFIT_USER, PROFIT_PASSWORD)."
        )
    return key, user, password


def connect_profit_dll(
    skip_auth: bool = False,
    dll_path: Optional[str] = None,
    routing_mode: bool = False,
    market_open_time: Optional[dt_time] = dt_time(9, 3),
    wrapper: Optional[ProfitDLLWrapper] = None,
) -> Tuple[ProfitDLLFeed, bool]:
    """
    Inicializa a conexão com a ProfitDLL respeitando o modo Skip-Auth.

    - skip_auth=False: valida PROFIT_ACTIVATION_KEY, PROFIT_USER e PROFIT_PASSWORD e
      executa o login completo na DLL (lança RuntimeError/ConnectionError em falha).
    - skip_auth=True: carrega a DLL na memória e verifica se ela responde via
      GetHealthStatus sem exigir variáveis de ambiente. Em caso de falha de carga ou
      DLL ainda não inicializada, exibe aviso e retorna (feed, False) sem abortar.
    """
    if not skip_auth:
        check_credentials()
        feed = ProfitDLLFeed(
            wrapper=wrapper,
            dll_path=dll_path,
            routing_mode=routing_mode,
            skip_auth=False,
            market_open_time=market_open_time,
        )
        if not feed.connect():
            raise ConnectionError(
                f"Falha ao conectar na ProfitDLL: {feed.health.error_message or feed.wrapper.last_error}"
            )
        return feed, True

    # Modo Skip-Auth: não exige variáveis de ambiente e trata falhas gracefully
    feed = ProfitDLLFeed(
        wrapper=wrapper,
        dll_path=dll_path,
        routing_mode=routing_mode,
        skip_auth=True,
        market_open_time=market_open_time,
    )
    try:
        connected = feed.connect()
    except Exception as exc:
        print(f"{ANSI_YELLOW}[AVISO --skip-auth] Erro inesperado ao sondar ProfitDLL: {exc}{ANSI_RESET}")
        return feed, False

    if connected:
        print(f"{ANSI_GREEN}[SUCESSO --skip-auth] ProfitDLL carregada e respondendo na memória.{ANSI_RESET}")
        return feed, True

    if feed.wrapper.dll_loaded:
        print(
            f"{ANSI_YELLOW}[AVISO --skip-auth] ProfitDLL carregada ({feed.wrapper.dll_path}), "
            f"porém sem sessão autenticada ativa ({feed.wrapper.last_error}). "
            f"O bot continuará em modo de espera/contingência.{ANSI_RESET}"
        )
    else:
        print(
            f"{ANSI_YELLOW}[AVISO --skip-auth] Não foi possível carregar a ProfitDLL "
            f"({feed.wrapper.last_error or 'arquivo não encontrado'}). "
            f"Continuando execução em modo tolerante a falhas.{ANSI_RESET}"
        )
    return feed, False


def persist_approved_signal(result: FilteredSignalResult) -> None:
    """Persiste sinais aprovados pelo DataQualityFilter em data/sinais_scalper_glaucio.json."""
    out_dir = BASE_DIR / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "sinais_scalper_glaucio.json"

    signals = []
    if out_path.exists():
        try:
            signals = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            signals = []

    sig = result.signal
    signals.append({
        "source": "PROFIT_DLL",
        "ticker": result.ticker,
        "timestamp": sig.timestamp.isoformat(),
        "signal_type": sig.signal_type,
        "direction": sig.direction,
        "candle_ids": sig.candle_ids,
        "trigger_candle_id": sig.trigger_candle_id,
        "ce_50": sig.ce_50,
        "target_price": sig.target_price,
        "stop_price": sig.stop_price,
        "gap_size": sig.gap_size,
        "trend_day": sig.trend_day,
        "description": sig.description,
        "candle_times": sig.candle_times,
        "trigger_candle_time": sig.trigger_candle_time,
        "dll_quality": {
            "spread": result.quality.spread,
            "candle_volume": result.quality.candle_volume,
            "session_volume": result.quality.session_volume,
            "atr": result.quality.atr_value,
            "quote_age_ms": result.quality.quote_age_ms,
        },
    })

    tmp_path = out_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(signals, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, out_path)


def _run_standby_or_dde_fallback(
    bridge: ScalperDLLBridge,
    strategy_symbol: str,
    parsed_open: dt_time,
    fallback_dde: bool = False,
) -> None:
    """
    Mantém o processo ativo em --skip-auth quando a DLL não pôde autenticar/iniciar:
    - Com --fallback-dde: conecta no ProfitDDEFeed já aberto no Profit Pro e alimenta o bridge.
    - Sem --fallback-dde: aguarda intervenção manual/ativação da DLL verificando a cada 5s.
    """
    if fallback_dde:
        from feeds.dde_feed import ProfitDDEFeed

        print(
            f"{ANSI_YELLOW}[CONTINGÊNCIA --skip-auth] Ativando coleta DDE do Profit Pro para "
            f"{strategy_symbol} enquanto aguarda ativação da ProfitDLL...{ANSI_RESET}"
        )
        dde = ProfitDDEFeed(lightweight_mode=True, market_open_time=parsed_open)
        dde.set_callbacks(on_candle=lambda candle: bridge.on_symbol_candle_closed(strategy_symbol, candle))
        dde.connect()
        dde.subscribe_symbol(strategy_symbol)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\n[ScalperGlaucio] Encerrando modo contingência DDE...")
        finally:
            dde.disconnect()
        return

    print(
        f"{ANSI_YELLOW}[STANDBY --skip-auth] ScalperGlaucio pronto para {strategy_symbol}. "
        f"Aguardando inicialização da ProfitDLL ou intervenção manual (Ctrl+C para sair)...{ANSI_RESET}"
    )
    try:
        while True:
            time.sleep(5.0)
            if bridge.feed.wrapper.connect(skip_auth=True):
                print(f"{ANSI_GREEN}[RECONEXÃO] ProfitDLL respondeu! Inscrevendo ativos alvo...{ANSI_RESET}")
                bridge.feed.subscribe_symbols(bridge.watch_tickers)
                bridge.run_forever()
                return
    except KeyboardInterrupt:
        print("\n[ScalperGlaucio] Encerrando modo standby.")


def main(
    symbol: Optional[str] = None,
    open_time_str: str = "09:03",
    dll_path: Optional[str] = None,
    no_filter_trend: bool = False,
    min_volume: Optional[float] = None,
    max_spread: Optional[float] = None,
    routing: bool = False,
    skip_auth: bool = False,
    fallback_dde: bool = False,
):
    strategy_symbol = resolve_symbol(symbol)
    parts = [int(p) for p in open_time_str.split(":")]
    parsed_open = dt_time(parts[0], parts[1])

    print(f"\n{ANSI_CYAN}{'=' * 88}{ANSI_RESET}")
    print(f"{ANSI_BOLD}[ScalperGlaucio] - INICIALIZANDO COLETOR DIRETO PROFITDLL (skip_auth={skip_auth}){ANSI_RESET}")
    print(f"Estratégia principal: {strategy_symbol} | Ativos alvo: {', '.join(TARGET_ASSETS)}")
    print(f"{ANSI_CYAN}{'=' * 88}{ANSI_RESET}\n")

    try:
        feed, is_connected = connect_profit_dll(
            skip_auth=skip_auth,
            dll_path=dll_path,
            routing_mode=routing,
            market_open_time=parsed_open,
        )
    except Exception as exc:
        print(f"{ANSI_RED}[ERRO PROFITDLL]{ANSI_RESET} {exc}")
        sys.exit(1)

    base_profile = resolve_quality_profile(strategy_symbol)
    overrides = {}
    if min_volume is not None or max_spread is not None:
        overrides[strategy_symbol] = AssetQualityProfile(
            max_spread=max_spread if max_spread is not None else base_profile.max_spread,
            min_candle_volume=min_volume if min_volume is not None else base_profile.min_candle_volume,
            min_volatility=base_profile.min_volatility,
            max_volatility=base_profile.max_volatility,
            max_quote_age_ms=base_profile.max_quote_age_ms,
        )

    quality_filter = DataQualityFilter(DataQualityConfig(overrides=overrides))

    def _on_approved(res: FilteredSignalResult):
        persist_approved_signal(res)
        print(
            f"{ANSI_GREEN}{ANSI_BOLD}[SINAL DLL APROVADO]{ANSI_RESET} {res.ticker} | "
            f"{res.signal.direction} @ {res.signal.ce_50} | Spread={res.quality.spread} | "
            f"Vol={res.quality.candle_volume:.0f} | ATR={res.quality.atr_value:.2f}"
        )

    def _on_rejected(res: FilteredSignalResult):
        print(
            f"{ANSI_YELLOW}[SINAL DLL FILTRADO]{ANSI_RESET} {res.ticker} | "
            f"{res.signal.direction} @ {res.signal.ce_50} | Motivos: {', '.join(res.quality.reasons)}"
        )

    bridge = ScalperDLLBridge(
        feed=feed,
        strategy_tickers=(strategy_symbol,),
        watch_tickers=TARGET_ASSETS,
        quality_filter=quality_filter,
        filter_trend=not no_filter_trend,
        beep_on_signal=True,
        market_open_time=parsed_open,
        on_approved_signal=_on_approved,
        on_rejected_signal=_on_rejected,
    )

    if is_connected:
        bridge.feed.subscribe_symbols(bridge.watch_tickers)
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n[ScalperGlaucio] Encerrando monitor ProfitDLL...")
        finally:
            bridge.stop()
    else:
        _run_standby_or_dde_fallback(
            bridge=bridge,
            strategy_symbol=strategy_symbol,
            parsed_open=parsed_open,
            fallback_dde=fallback_dde,
        )


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="ScalperGlaucio + ProfitDLL (leitura direta sem DDE/Excel)")
    parser.add_argument("--symbol", type=str, default=None, help="Ticker principal do ScalperGlaucio (padrão: WIN vigente)")
    parser.add_argument("--open-time", type=str, default="09:03", help="Abertura pós-leilão (padrão: 09:03)")
    parser.add_argument("--dll-path", type=str, default=None, help="Caminho explícito para ProfitDLL.dll / profit.dll")
    parser.add_argument("--no-filter-trend", action="store_true", help="Desativa filtro de tendência do dia")
    parser.add_argument("--min-volume", type=float, default=None, help="Override de volume mínimo do candle de gatilho")
    parser.add_argument("--max-spread", type=float, default=None, help="Override de spread máximo Bid/Ask")
    parser.add_argument("--routing", action="store_true", help="Inicializa com DLLInitializeLogin (com roteamento)")
    parser.add_argument("--skip-auth", action="store_true", default=False, help="Pula validação de credenciais e verifica apenas se a DLL responde em memória")
    parser.add_argument("--fallback-dde", action="store_true", default=False, help="Em --skip-auth, usa DDE do Profit aberto como contingência se a DLL estiver sem sessão")

    args = parser.parse_args()
    main(
        symbol=args.symbol,
        open_time_str=args.open_time,
        dll_path=args.dll_path,
        no_filter_trend=args.no_filter_trend,
        min_volume=args.min_volume,
        max_spread=args.max_spread,
        routing=args.routing,
        skip_auth=args.skip_auth,
        fallback_dde=args.fallback_dde,
    )
