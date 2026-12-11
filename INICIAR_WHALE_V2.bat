@echo off
chcp 65001 >nul
title Whale Flow V2 — DDE Continuo + F8 Guiado + Reteste TIER 1 (WIN B3)
cd /d "C:\Users\glaci\assistente-win-profit"

echo ===============================================================================
echo    INICIANDO WHALE FLOW V2 + PILOTO C4 (FALLBACK V1 PRESERVADO)
echo ===============================================================================
echo.
echo Perfil ativo (1 janela):
echo  - Motor padrao (str1) + Piloto C4 paralelo (PASSIVE_DEFENSE_FAST)
echo  - Defesa contra-tendencia: somente TIER_1_US passivo (^>= 300 cts) em zona
echo  - Premium ^& Discount 50%%: selo informativo nas defesas passivas
echo  - Deixe a aba 'Negocios' aberta no Profit Pro e tecle F8 quando o radar bipar.
echo.
python whale_ny_monitor_v2.py --passive-fast-pilot

pause
