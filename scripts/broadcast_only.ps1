<#
  Stop every running Python process for listener/amazon_poller/broadcaster,
  then start only broadcaster.py. Useful when you want posting to resume but
  ingestion/polling is paused.

Usage:
  .\scripts\broadcast_only.ps1

Requires PowerShell on Windows. Stopping processes is forced; use with care.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = (Get-Item $PSScriptRoot\..).FullName
Push-Location $repoRoot

function Get-TargetPIDs {
    $cim = Get-CimInstance Win32_Process -Filter @"
(Name='python.exe' AND CommandLine LIKE '%broadcaster.py%')
OR (Name='python.exe' AND CommandLine LIKE '%listener.py%')
OR (Name='python.exe' AND CommandLine LIKE '%amazon_poller.py%')
"@
    $cim | ForEach-Object { [int]$_.ProcessId }
}

$pids = @(Get-TargetPIDs | Where-Object { $_ -ne $PID })
if ($pids.Count -gt 0) {
    Write-Output "Stopping PID(s): $($pids -join ', ')"
    Stop-Process -Id $pids -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
} else {
    Write-Output "No matching Python processes found."
}

$broadcaster = Start-Process `
    -FilePath ".venv\Scripts\python.exe" `
    -ArgumentList "broadcaster.py" `
    -WorkingDirectory $repoRoot `
    -WindowStyle Hidden `
    -PassThru

Write-Output "Broadcaster started: PID $($broadcaster.Id)"
