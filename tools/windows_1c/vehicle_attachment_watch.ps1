param([string] $OutputDirectory)
$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
if (-not $OutputDirectory) {
    $OutputDirectory = Join-Path $projectRoot '.private/vehicle-order-attachments'
}
$OutputDirectory = [IO.Path]::GetFullPath($OutputDirectory)
[IO.Directory]::CreateDirectory($OutputDirectory) | Out-Null
$python = Join-Path $projectRoot '.venv/Scripts/python.exe'
$profile = [IO.Path]::GetFullPath((Join-Path $projectRoot '.private/vehicle-files-chrome'))
$runtimePath = Join-Path $OutputDirectory 'export-runtime.json'
$watchPath = Join-Path $OutputDirectory 'export-watch.json'
$marker = Join-Path $OutputDirectory 'export-complete.json'
$lockPath = Join-Path $OutputDirectory 'export-watch.lock'
$utf8 = New-Object Text.UTF8Encoding $false

function Set-WatchStatus([string] $state, $ownerId) {
    $payload = @{state=$state; pid=$PID; owner_pid=$ownerId; utc=[DateTime]::UtcNow.ToString('o')}
    $tempPath = "$watchPath.$PID.tmp"
    [IO.File]::WriteAllText($tempPath, ($payload | ConvertTo-Json -Compress), $utf8)
    if ([IO.File]::Exists($watchPath)) { [IO.File]::Replace($tempPath, $watchPath, "$watchPath.previous") }
    else { [IO.File]::Move($tempPath, $watchPath) }
}

try {
    $lock = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate,
                            [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch [IO.IOException] {
    return
}
try {
    Set-Location -LiteralPath $projectRoot
    while (-not [IO.File]::Exists($marker)) {
        $owner = $null
        if ([IO.File]::Exists($runtimePath)) {
            $runtime = [IO.File]::ReadAllText($runtimePath, $utf8) | ConvertFrom-Json
            $candidate = Get-Process -Id $runtime.pid -ErrorAction SilentlyContinue
            $writtenAt = [DateTimeOffset]::Parse($runtime.utc).UtcDateTime
            if ($candidate -and $candidate.ProcessName -in @('python','pythonw') -and
                $candidate.StartTime.ToUniversalTime() -le $writtenAt) {
                $owner = $candidate
            }
        }
        if ($owner) {
            Set-WatchStatus 'following_exporter' $owner.Id
            Start-Sleep -Seconds 15
            continue
        }
        $privateBrowser = Get-CimInstance Win32_Process -Filter "Name = 'chrome.exe'" |
            Where-Object { $_.CommandLine -and $_.CommandLine.Contains($profile) -and
                           -not $_.CommandLine.Contains('--type=') } | Select-Object -First 1
        if ($privateBrowser) {
            Set-WatchStatus 'waiting_for_existing_export_browser' $null
            Start-Sleep -Seconds 15
            continue
        }
        Set-WatchStatus 'launching_exporter' $null
        $arguments = @('-X','utf8','-m','tools.windows_1c.vehicle_attachment_export','--output',
                       ('"{0}"' -f $OutputDirectory))
        $child = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $projectRoot `
            -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $OutputDirectory 'export-console.log') `
            -RedirectStandardError (Join-Path $OutputDirectory 'export-console-errors.log')
        $child.WaitForExit()
        if (-not [IO.File]::Exists($marker)) { Start-Sleep -Seconds 30 }
    }
    Set-WatchStatus 'complete' $null
} finally {
    $lock.Dispose()
}
