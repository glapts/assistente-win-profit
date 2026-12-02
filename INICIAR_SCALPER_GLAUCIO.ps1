# INICIAR_SCALPER_GLAUCIO.ps1
# Executor PowerShell: Scalper Glaucio (SMC 1 Minuto - WIN B3)
$Host.UI.RawUI.WindowTitle = "Scalper Glaucio - SMC 1 Minuto WIN B3"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"

Set-Location -Path $PSScriptRoot

Write-Host "========================================================================" -ForegroundColor Cyan
Write-Host " INICIANDO SCALPER GLAUCIO (SMC 1 MINUTO - NELOGICA PROFIT PRO)        " -ForegroundColor Green
Write-Host "========================================================================" -ForegroundColor Cyan
Write-Host ""

python -u run_scalper_glaucio.py --live
