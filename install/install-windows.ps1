# delegate-fetch installer (windows). downloads the latest release,
# verifies its sha256, installs into %LOCALAPPDATA%\delegate-fetch,
# creates a venv with the adapter dependencies, writes config, and
# registers a logon scheduled task that keeps it running.
#
#   powershell -ExecutionPolicy Bypass -File install-windows.ps1
#       [-NoDeps] [-Artifact ZIP] [-Bind ADDR] [-Instance NAME]
#
# -Artifact installs from a local release zip instead of github
# (its .sha256 sibling is verified when present). bind the tailnet
# address so peers can reach this instance; the service only
# answers loopback + tailnet sources either way.
# pure ascii: powershell 5.1 reads bom-less files as ansi.
param(
    [switch]$NoDeps,
    [string]$Artifact = "",
    [string]$Bind = "127.0.0.1",
    [string]$Instance = $env:COMPUTERNAME.ToLower()
)
$ErrorActionPreference = "Stop"
$Repo = "casuconsulto/delegate-fetch"
$InstallDir = Join-Path $env:LOCALAPPDATA "delegate-fetch"

$Python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $Python) { $Python = (Get-Command py).Source }
if (-not $Python) { throw "python 3 required on PATH" }

New-Item -ItemType Directory -Force -Path "$InstallDir\versions" | Out-Null
New-Item -ItemType Directory -Force -Path "$InstallDir\data" | Out-Null
$Work = Join-Path $env:TEMP ("delegate-fetch-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force -Path $Work | Out-Null

try {
    if ($Artifact) {
        $Zip = $Artifact
        if ($Zip -match "-([0-9]+\.[0-9]+\.[0-9]+)\.zip$") {
            $Version = $Matches[1]
        } else { throw "cannot read version from artifact name" }
        if (Test-Path "$Zip.sha256") {
            $Expected = ((Get-Content "$Zip.sha256" -Raw) -split "\s+")[0]
            $Actual = (Get-FileHash $Zip -Algorithm SHA256).Hash.ToLower()
            if ($Actual -ne $Expected.ToLower()) {
                throw "artifact sha256 mismatch"
            }
        }
    } else {
        $Release = Invoke-RestMethod `
            "https://api.github.com/repos/$Repo/releases/latest"
        $Version = $Release.tag_name.TrimStart("v")
        $ZipUrl = "https://github.com/$Repo/releases/download/" +
            "v$Version/delegate-fetch-$Version.zip"
        $Zip = Join-Path $Work "release.zip"
        Invoke-WebRequest $ZipUrl -OutFile $Zip
        $HashText = (Invoke-WebRequest "$ZipUrl.sha256").Content
        $Expected = ($HashText -split "\s+")[0]
        $Actual = (Get-FileHash $Zip -Algorithm SHA256).Hash.ToLower()
        if ($Actual -ne $Expected.ToLower()) {
            throw "release sha256 mismatch"
        }
    }

    $Dest = Join-Path $InstallDir "versions\$Version"
    if (Test-Path "$Dest.staging") {
        Remove-Item -Recurse -Force "$Dest.staging"
    }
    Expand-Archive $Zip -DestinationPath "$Dest.staging"
    if (Test-Path $Dest) { Remove-Item -Recurse -Force $Dest }
    Move-Item "$Dest.staging" $Dest
    Copy-Item "$Dest\launcher.py" "$InstallDir\launcher.py" -Force
    if (Test-Path "$InstallDir\current.txt") {
        Copy-Item "$InstallDir\current.txt" "$InstallDir\previous.txt"
    }
    Set-Content "$InstallDir\current.txt" $Version

    $VenvPython = "$InstallDir\venv\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        & $Python -m venv "$InstallDir\venv"
    }
    if (-not $NoDeps) {
        & $VenvPython -m pip install -q --upgrade pip
        & $VenvPython -m pip install -q -r "$Dest\requirements.txt"
    }

    $ConfigPath = "$InstallDir\data\config.json"
    if (-not (Test-Path $ConfigPath)) {
        $InstallJson = $InstallDir.Replace("\", "\\")
        @"
{
  "instance_name": "$Instance",
  "bind": "$Bind",
  "port": 47835,
  "install_dir": "$InstallJson",
  "peers": [],
  "preference": [],
  "kind_preferences": {}
}
"@ | Set-Content $ConfigPath
    }

    # logon task, restart on failure (exit 75 after self-update
    # counts as failure, so the task brings the new version up)
    $Pythonw = "$InstallDir\venv\Scripts\pythonw.exe"
    if (-not (Test-Path $Pythonw)) { $Pythonw = $VenvPython }
    $Action = New-ScheduledTaskAction -Execute $Pythonw `
        -Argument "`"$InstallDir\launcher.py`" serve" `
        -WorkingDirectory $InstallDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $Settings = New-ScheduledTaskSettingsSet `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit (New-TimeSpan -Hours 0) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName "delegate-fetch" `
        -Action $Action -Trigger $Trigger -Settings $Settings `
        -Force | Out-Null
    Start-ScheduledTask -TaskName "delegate-fetch"

    Start-Sleep -Seconds 2
    try {
        $Health = Invoke-RestMethod "http://127.0.0.1:47835/health"
        Write-Host ("health: " + ($Health | ConvertTo-Json -Compress))
    } catch {
        Write-Host "health check did not answer yet; check the task"
    }
    Write-Host "delegate-fetch $Version installed at $InstallDir (instance $Instance, bind $Bind)"
    Write-Host "add peers in $ConfigPath, then restart the delegate-fetch task"
} finally {
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
}
