# Bloomly 一鍵啟動（給 start-bloomly-online.bat／start-bloomly-offline.bat 呼叫）
#   online ：雲端模式（Supabase 登入與資料），需要網路
#   offline：本機模式（不用登入，資料存在 src\task_planner\planner_data.json），沒網路也能用
# 有連上 Wi-Fi（含手機熱點）時，同一個網路的手機可以開 http://<這台電腦的 IP>:8010
param([ValidateSet("online", "offline")][string]$Mode = "online", [int]$Port = 8010)

Set-Location $PSScriptRoot

# 先關掉還佔著這個連接埠的舊 Bloomly
Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }

# 找 Wi-Fi 的 IP；沒連網路就只開在本機
$ip = $null
try {
    $ip = (Get-NetIPConfiguration -InterfaceAlias "Wi-Fi" -ErrorAction Stop).IPv4Address.IPAddress |
        Where-Object { $_ -and $_ -notlike "169.254.*" } | Select-Object -First 1
} catch {}

$env:BLOOMLY_MODE = if ($Mode -eq "online") { "cloud" } else { "local" }
$env:PORT = "$Port"
if ($ip) {
    $env:PLANNER_HOST = "0.0.0.0"
    $env:ALLOWED_HOSTS = $ip
} else {
    $env:PLANNER_HOST = "127.0.0.1"
    Remove-Item Env:ALLOWED_HOSTS -ErrorAction SilentlyContinue
}

$name = if ($Mode -eq "online") { "線上版（雲端帳號）" } else { "離線版（本機資料，不用登入）" }
Write-Host ""
Write-Host "Bloomly $name 啟動中…" -ForegroundColor Magenta
Write-Host "電腦請開 http://127.0.0.1:$Port"
if ($ip) { Write-Host "手機請開 http://${ip}:$Port （手機要連同一個 Wi-Fi／熱點）" -ForegroundColor Green }
else { Write-Host "沒偵測到 Wi-Fi，手機連不到，只能在這台電腦上用。" -ForegroundColor Yellow }
if ($Mode -eq "online") { Write-Host "線上版需要網路；網路不穩請改用 start-bloomly-offline.bat。" }
Write-Host "關掉這個視窗就會停止 Bloomly。"
Write-Host ""

# 等伺服器起來再幫你開瀏覽器
Start-Job -ScriptBlock { param($p) Start-Sleep 4; Start-Process "http://127.0.0.1:$p" } -ArgumentList $Port | Out-Null

& .\.venv_mcp\Scripts\python.exe src\task_planner\planner_web.py
