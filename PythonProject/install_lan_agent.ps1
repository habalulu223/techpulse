param(
    [string]$ServerConfigPath = (Join-Path $PSScriptRoot 'lan_agent_config.json'),
    [string]$AgentSourcePath = (Join-Path $PSScriptRoot 'lan_agent.py')
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $ServerConfigPath)) { throw "Server config not found: $ServerConfigPath" }
if (-not (Test-Path -LiteralPath $AgentSourcePath)) { throw "Agent source not found: $AgentSourcePath" }
$serverConfig = Get-Content -LiteralPath $ServerConfigPath -Raw | ConvertFrom-Json
if ($serverConfig.server_url -notmatch '^https://') { throw 'The configured server URL must use HTTPS.' }
$caPath = Join-Path $PSScriptRoot $serverConfig.agent_ca_file
if (-not (Test-Path -LiteralPath $caPath)) { throw "Trusted server certificate not found: $caPath. Run setup_lan_server_tls.ps1 first." }

$python = (Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
if (-not $python) {
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
    if ($launcher) { $python = (& $launcher -3 -c 'import sys; print(sys.executable)' 2>$null | Select-Object -First 1) }
}
if (-not $python -or -not (Test-Path -LiteralPath $python)) { throw 'Install Python 3.10 or later before installing the agent.' }
$versionText = & $python -c 'import sys; print("%s.%s" % sys.version_info[:2])'
if ([version]$versionText -lt [version]'3.10') { throw 'The LAN agent requires Python 3.10 or later.' }
$pcName = Read-Host 'Enter this PC name exactly as it appears in PC Lab'
if (-not $pcName -or $pcName.Length -gt 20) { throw 'PC name must match a saved PC and be at most 20 characters.' }
$enrollmentSecure = Read-Host 'Enter the enrollment key from the server lan_agent_config.json' -AsSecureString
$enrollmentKey = [System.Net.NetworkCredential]::new('', $enrollmentSecure).Password

$installDir = Join-Path $env:ProgramFiles 'TechPulseLanAgent'
$stateDir = Join-Path $env:ProgramData 'TechPulseLanAgent'
New-Item -ItemType Directory -Force -Path $installDir, $stateDir | Out-Null
Copy-Item -LiteralPath $AgentSourcePath -Destination (Join-Path $installDir 'lan_agent.py') -Force
Copy-Item -LiteralPath $caPath -Destination (Join-Path $installDir 'server-ca.pem') -Force
$statePath = Join-Path $installDir 'agent_token.json'
if (Test-Path -LiteralPath $statePath) { Remove-Item -LiteralPath $statePath -Force }
$agentConfig = @{
    server_url = $serverConfig.server_url
    pc_name = $pcName
    ca_file = (Join-Path $installDir 'server-ca.pem')
    enrollment_key = $enrollmentKey
}
$agentConfig | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $installDir 'agent_config.json') -Encoding UTF8
$agentConfig.Clear(); $enrollmentKey = $null
$directoryAcl = New-Object System.Security.AccessControl.DirectorySecurity
$directoryAcl.SetAccessRuleProtection($true, $false)
$inheritance = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
$propagation = [System.Security.AccessControl.PropagationFlags]::None
$allow = [System.Security.AccessControl.AccessControlType]::Allow
foreach ($identity in @('SYSTEM', 'BUILTIN\Administrators')) {
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule($identity, 'FullControl', $inheritance, $propagation, $allow)
    $directoryAcl.AddAccessRule($rule)
}
Set-Acl -LiteralPath $installDir -AclObject $directoryAcl

# The task runs in the boot phase as LocalSystem, before interactive sign-in.
$taskName = 'TechPulse LAN Agent'
$action = New-ScheduledTaskAction -Execute $python -Argument "`"$(Join-Path $installDir 'lan_agent.py')`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description 'TechPulse PC heartbeat and remote command agent' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "Installed and started the TechPulse LAN Agent for $pcName. It starts at boot and restarts after failures."
