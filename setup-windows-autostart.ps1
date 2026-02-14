<#
Register two Scheduled Tasks that run at user logon:
 - Sunlight - uvicorn (runs backend)
 - Sunlight - tunnel (runs localtunnel via npx)

Run this script once from an elevated PowerShell to register tasks that will start at logon.
#>
$repo = Split-Path -Parent $MyInvocation.MyCommand.Definition
$uvicornScript = Join-Path $repo 'start_uvicorn.ps1'
$tunnelScript  = Join-Path $repo 'start_tunnel.ps1'

function Register-TaskIfMissing($name, $script){
  $exists = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if ($exists) { Write-Host "Task '$name' already registered."; return }
  $action = New-ScheduledTaskAction -Execute 'PowerShell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
  $trigger = New-ScheduledTaskTrigger -AtLogOn
  try {
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -RunLevel Highest -Description "Start $name on user logon" | Out-Null
    Write-Host "Registered task: $name"
  } catch {
    Write-Warning "Couldn't register scheduled task (likely missing elevation). Falling back to HKCU Run key."
    $runValue = "powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
    $regPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    Set-ItemProperty -Path $regPath -Name $name -Value $runValue
    Write-Host "Added Run key entry: $name"
  }
}

Register-TaskIfMissing -name 'Sunlight - uvicorn' -script $uvicornScript
Register-TaskIfMissing -name 'Sunlight - tunnel'  -script $tunnelScript
Write-Host 'Registration complete. Tasks will run at next logon.'