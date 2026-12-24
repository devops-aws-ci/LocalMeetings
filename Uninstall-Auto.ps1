<#
.SYNOPSIS
    Desinstalle proprement LocalMeetings (conserve les transcriptions par defaut).
#>
[CmdletBinding()]
param(
    [switch]$PurgeData
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*reunion_tray.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

foreach ($lnk in @(
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "Reunions Locales.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Startup")) "Reunions Locales.lnk")
)) {
    if (Test-Path $lnk) { Remove-Item -Path $lnk -Force }
}

$appDir = Join-Path $env:LOCALAPPDATA "LocalMeetings\app"
if (Test-Path $appDir) { Remove-Item -Path $appDir -Recurse -Force }

if ($PurgeData) {
    $rootDir = Join-Path $env:LOCALAPPDATA "LocalMeetings"
    if (Test-Path $rootDir) { Remove-Item -Path $rootDir -Recurse -Force }
    Write-Host "Application et donnees supprimees ($rootDir)."
} else {
    Write-Host "Application supprimee. Vos transcriptions sont conservees dans : $env:LOCALAPPDATA\LocalMeetings\reunions\"
}