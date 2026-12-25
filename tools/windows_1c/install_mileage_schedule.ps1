# Register the pilot's independent STELS mileage worker for the current Windows user.
[CmdletBinding(SupportsShouldProcess = $true)]
param()

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$pythonw = (Resolve-Path -LiteralPath (Join-Path $project '.venv/Scripts/pythonw.exe')).Path
$wrapper = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'run_mileage_hidden.py')).Path
$database = (Resolve-Path -LiteralPath (Join-Path $project '.private/bot-test/zakaz.db')).Path
$null = Resolve-Path -LiteralPath (Join-Path $project '.venv/Scripts/python.exe')
$account = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'ZAKAZ-STELS-DailyMileage'
$description = "ZAKAZ mileage worker v1 ($project)"
$arguments = '-I "{0}" "{1}"' -f $wrapper, $database

$existing = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -eq $name
if ($existing) {
    $oldAction = @($existing.Actions)
    $owner = $existing.Principal.UserId
    if ($owner -and $owner -notmatch '^S-1-') {
        $owner = ([Security.Principal.NTAccount]$owner).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($existing.Description -ne $description -or
        $oldAction.Count -ne 1 -or $oldAction[0].Execute -ne $pythonw -or
        $oldAction[0].Arguments -ne $arguments -or $oldAction[0].WorkingDirectory -ne $project -or
        $owner -ne $account.User.Value) {
        throw "An existing task named $name belongs to another installation; see its action and owner."
    }
    if ($existing.State -eq 'Running') {
        Write-Output "$name is already installed and currently running."
        return
    }
}

$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $project
$principal = New-ScheduledTaskPrincipal -UserId $account.User.Value -LogonType Interactive -RunLevel Limited
$moscowDate = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTimeOffset]::UtcNow, 'Russian Standard Time').Date
$triggers = @(
    foreach ($hour in 2, 8, 14, 20) {
        $at = $moscowDate.AddHours($hour).AddMinutes(15)
        $trigger = New-ScheduledTaskTrigger -Daily -At $at
        $trigger.StartBoundary = $at.ToString("yyyy-MM-dd'T'HH:mm:ss") + '+03:00'
        $trigger
    }
    New-ScheduledTaskTrigger -AtLogOn -User $account.User.Value
)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -Hidden `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartInterval (New-TimeSpan -Minutes 30) `
    -RestartCount 3 -ExecutionTimeLimit (New-TimeSpan -Hours 5)

if ($PSCmdlet.ShouldProcess($name, 'Schedule local STELS mileage worker at 02:15, 08:15, 14:15 and 20:15 Moscow and at logon')) {
    if ($existing) {
        Set-ScheduledTask -TaskPath '\' -TaskName $name -Principal $principal -Action $action `
            -Settings $settings -Trigger $triggers | Out-Null
        if ($existing.State -eq 'Disabled') {
            Enable-ScheduledTask -TaskPath '\' -TaskName $name | Out-Null
        }
    } else {
        Register-ScheduledTask -TaskPath '\' -TaskName $name -Description $description -Principal $principal `
            -Action $action -Settings $settings -Trigger $triggers | Out-Null
    }
    Get-ScheduledTask -TaskPath '\' -TaskName $name | Select-Object TaskName, State
}
