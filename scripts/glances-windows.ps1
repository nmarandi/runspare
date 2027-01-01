<#
Run Glances 5 as a hidden scheduled task for smart-run. It starts at boot.
Use an administrator PowerShell:
  .\scripts\glances-windows.ps1 install ADDRESS [PORT]
  .\scripts\glances-windows.ps1 uninstall
ADDRESS is this machine's own LAN or Tailscale address, or 127.0.0.1 on a machine that only launches commands.
#>
param([string]$Action, [string]$Address, [int]$Port = 61208)
$ErrorActionPreference = 'Stop'
$task = 'smart-run Glances'
$folder = Join-Path $HOME '.smart-run'
$conf = Join-Path $folder 'glances.conf'

if ($Action -notin 'install', 'uninstall') { Get-Help $PSCommandPath; exit 2 }
if ($Action -eq 'install') {
    $ip = $null
    if (-not [Net.IPAddress]::TryParse($Address, [ref]$ip) -or $ip.Equals([Net.IPAddress]::Any) -or $ip.Equals([Net.IPAddress]::IPv6Any)) {
        [Console]::Error.WriteLine('Give one LAN or Tailscale IP address, never all of them.'); exit 2
    }
}
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole('Administrators')
if (-not $admin) { [Console]::Error.WriteLine('Run this in an administrator PowerShell.'); exit 1 }

if ($Action -eq 'uninstall') {
    if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $task
        Unregister-ScheduledTask -TaskName $task -Confirm:$false
    }
    if (Test-Path $conf) { Remove-Item $conf }
    Write-Host 'Removed. Glances itself is still installed.'
    Write-Host "If you added the firewall rule: Remove-NetFirewallRule -DisplayName '$task'"
    exit 0
}

$glances = (Get-Command glances -ErrorAction SilentlyContinue).Source
if (-not $glances) { [Console]::Error.WriteLine("Install it first: pipx install 'glances[web]>=5,<6'"); exit 1 }
if ((& $glances --version | Out-String) -notmatch '\bv?5\.\d') { [Console]::Error.WriteLine('This needs Glances 5.'); exit 1 }

$lines = @('[outputs]', "bind_address=$Address", "port=$Port")
if (-not [Net.IPAddress]::IsLoopback($ip)) {
    Write-Host 'Choose a password for Glances.'
    $hash = & $glances --set-password | Select-Object -Last 1
    if ($hash -notlike 'pbkdf2_*') { [Console]::Error.WriteLine('No password was set.'); exit 1 }
    $lines += "password=$hash"
}
New-Item -ItemType Directory -Force $folder | Out-Null
[IO.File]::WriteAllLines($conf, $lines)

$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$run = New-ScheduledTaskAction -Execute $glances -Argument "-s --disable-webui -C `"$conf`""
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)  # the address may not exist yet right after boot
# S4U runs it without a window and without storing your Windows password.
$who = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $task -Action $run -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $settings -Principal $who -Force | Out-Null
Start-ScheduledTask -TaskName $task

Write-Host "Running on ${Address}:$Port."
if (-not [Net.IPAddress]::IsLoopback($ip)) {
    Write-Host 'Windows Firewall blocks it until you allow the launching machine (replace LAUNCHER_IP):'
    Write-Host "  New-NetFirewallRule -DisplayName '$task' -Direction Inbound -Action Allow -Protocol TCP -LocalAddress $Address -LocalPort $Port -RemoteAddress LAUNCHER_IP -Profile Any"
}
