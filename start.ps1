#!/usr/bin/env pwsh
<#
.SYNOPSIS
    启动 AGY-Sync 本地 Web 控制台与局域网同步服务（PowerShell 7+）
#>
param(
    [int]$Port = 18432,
    [string]$Pin = "",
    [switch]$NoBrowser,
    [switch]$NoDiscovery
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$pyArgs = @("-m", "agy_sync", "serve", "--port", "$Port")
if ($Pin) { $pyArgs += @("--pin", $Pin) }
if ($NoBrowser) { $pyArgs += "--no-browser" }
if ($NoDiscovery) { $pyArgs += "--no-discovery" }

& python @pyArgs
