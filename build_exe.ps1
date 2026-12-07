#!/usr/bin/env pwsh
<#
.SYNOPSIS
    可选：使用 PyInstaller 将 AGY-Sync 打包为 Windows 单文件可执行程序 (dist\AGY-Sync.exe)
#>
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

if (-not (Get-Command pyinstaller -ErrorAction SilentlyContinue)) {
    Write-Host "未检测到 pyinstaller，正在通过 uv / pip 安装..." -ForegroundColor Yellow
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        uv pip install pyinstaller
    } else {
        python -m pip install pyinstaller
    }
}

pyinstaller `
    --onefile `
    --name "AGY-Sync" `
    --add-data "agy_sync/static;agy_sync/static" `
    --clean `
    run_app.py

Write-Host "`n打包完成：$PSScriptRoot\dist\AGY-Sync.exe" -ForegroundColor Green
