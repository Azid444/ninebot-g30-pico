# Windows PowerShell 5.1, Windows 11 x64
param([switch]$CheckOnly, [switch]$Gui, [switch]$ProbeSetupOnly)
$ErrorActionPreference = 'Stop'
$probeTag = 'debugprobe-v2.3.1'
$probeHash = '6649ebba11df46cfa6cfa1faec9706bd21303893cf3f1e40067284bd4e3792d4'

function Get-ProbeState([switch]$WaitForRestart) {
    $probes = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match '^USB\\VID_2E8A&PID_000C\\' })
    $drives = @(Get-Volume | Where-Object { $_.FileSystemLabel -eq 'RPI-RP2' -and $_.DriveLetter })
    # The boot volume can linger in Windows' volume list after the UF2 reboots.
    # Avoid reading from its disappearing drive while waiting for normal USB.
    if ($WaitForRestart -and $drives.Count) { return 'RESTARTING' }
    if (($probes.Count + $drives.Count) -gt 1) {
        throw 'Multiple debug probes or RP2040 boot drives detected. Connect only the Pico for this job.'
    }
    if ($probes.Count) { return 'READY' }
    if ($drives.Count) {
        $driveRoot = "$($drives[0].DriveLetter):\"
        $info = Get-Content -LiteralPath (Join-Path $driveRoot 'INFO_UF2.TXT') -Raw
        if ($info -notmatch '(?m)^Board-ID:\s*RPI-RP2[ \t]*\r?$') { throw 'Unexpected RP2040 bootloader identity.' }
        return $driveRoot
    }
    return 'ABSENT'
}

function Install-ProbeFirmware([string]$driveRoot) {
    Write-Host "Installing $probeTag will replace the program on the RP2040 at $driveRoot"
    if ((Read-Host 'Check this is your original Raspberry Pi Pico and disconnect its target. Type INSTALL to continue') -cne 'INSTALL') {
        throw 'Pico firmware installation cancelled.'
    }
    $asset = 'debugprobe_on_pico.uf2'
    $url = "https://github.com/raspberrypi/debugprobe/releases/download/$probeTag/$asset"
    $file = New-TemporaryFile
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $file.FullName -TimeoutSec 90
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash -ne $probeHash) {
            throw 'The download failed its official release SHA-256 check. Run again to download a fresh copy.'
        }
        if ((Get-ProbeState) -ne $driveRoot) { throw 'Pico USB state changed during download. Run again.' }
        Copy-Item -LiteralPath $file.FullName -Destination (Join-Path $driveRoot $asset)
    } finally { Remove-Item -LiteralPath $file.FullName }
}

function Initialize-Probe {
    $state = Get-ProbeState
    if ($state -eq 'ABSENT') {
        [void](Read-Host 'Plug in the Pico over USB (hold BOOTSEL during plug-in for first setup). Release the button and press Enter')
        $state = Get-ProbeState
    }
    if ($state -eq 'ABSENT') { throw 'No Pico found. Try a USB data cable and the BOOTSEL instructions again.' }
    if ($state -ne 'READY') {
        Install-ProbeFirmware $state
        Write-Host 'Waiting for the Pico to restart as a Raspberry Pi Debug Probe...'
        $deadline = (Get-Date).AddSeconds(45)
        do {
            Start-Sleep -Seconds 2
            $state = Get-ProbeState -WaitForRestart
        } until ($state -eq 'READY' -or (Get-Date) -ge $deadline)
        if ($state -ne 'READY') {
            throw 'Debug Probe did not enumerate. Unplug the Pico, reconnect normally using a data cable, then run again.'
        }
    }
    Write-Host 'Raspberry Pi Debug Probe detected over USB.'
}

function Test-Python312([string]$path) {
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
    & $path -I -c "import sys,sysconfig; sys.exit(sys.version_info[:2] != (3, 12) or sysconfig.get_platform() != 'win-amd64')"
    return $LASTEXITCODE -eq 0
}

function Find-Python312 {
    $candidates = @("$env:LocalAppData\Programs\Python\Python312\python.exe")
    foreach ($key in @('HKCU:\Software\Python\PythonCore\3.12\InstallPath', 'HKLM:\Software\Python\PythonCore\3.12\InstallPath')) {
        if (Test-Path $key) {
            $install = Get-Item $key
            $executable = $install.GetValue('ExecutablePath')
            if ($executable) { $candidates += $executable }
            $dir = $install.GetValue('')
            if ($dir) { $candidates += Join-Path $dir 'python.exe' }
        }
    }
    foreach ($path in $candidates) {
        if (Test-Python312 $path) { return $path }
    }
}

function Initialize-Python {
    $dir = Join-Path $PSScriptRoot '.venv'
    $venv = Join-Path $dir 'Scripts\python.exe'
    if (!(Test-Python312 $venv)) {
        $python = Find-Python312
        if (!$python) {
            if (!(Get-Command winget.exe -ErrorAction SilentlyContinue)) {
                throw 'Install App Installer from Microsoft Store to enable winget, then run again.'
            }
            & winget.exe install --id Python.Python.3.12 --exact --architecture x64 --scope user --source winget --accept-package-agreements --accept-source-agreements | Out-Host
            $python = Find-Python312
            if (!$python) { throw 'Could not locate Python after winget. Install Python 3.12 from python.org for the current user and run again.' }
        }
        & $python -I -m venv $dir | Out-Host
        if ($LASTEXITCODE) { throw 'Virtual environment creation failed. Check that the extracted folder is writable.' }
    }
    # Pip keeps an already satisfied environment usable offline. All transitive
    # Windows x64 wheels selected on initial installation have pinned hashes.
    $requirements = Join-Path $PSScriptRoot 'requirements-win-py312.txt'
    & $venv -I -m pip --isolated install --disable-pip-version-check --only-binary=:all: --require-hashes --index-url https://pypi.org/simple -r $requirements --quiet | Out-Host
    if ($LASTEXITCODE) { throw 'Could not install the verified Windows dependencies. Check your connection and run again.' }
    return $venv
}

function Start-G30([switch]$CheckOnly) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $venv = Initialize-Python
    $preflight = Join-Path $PSScriptRoot 'preflight.py'
    if ($CheckOnly) {
        & $venv $preflight
    } else {
        & $venv $preflight --allow-recovery
    }
    if ($LASTEXITCODE) { throw "PC preflight stopped (code $LASTEXITCODE). See the specific check above." }
    if ($CheckOnly) {
        Write-Host 'PC check complete. Run normally when ready to connect the hardware.'
        return
    }
    Initialize-Probe
    & $venv (Join-Path $PSScriptRoot 'inspect_g30.py') --probe-only
    if ($LASTEXITCODE) { throw 'USB programmer check failed. Reconnect the programmed Pico normally and check its data cable.' }
    Write-Host "For new wiring, unplug Pico USB and remove controller power first. Follow the bench instructions in README.md, then reconnect USB and bench power."
    [void](Read-Host 'Press Enter when the exact board pinout is confirmed and the isolated controller is ready for inspection')
    & $venv (Join-Path $PSScriptRoot 'inspect_g30.py')
    if ($LASTEXITCODE) { throw "Controller tool stopped (code $LASTEXITCODE)." }
}

if ($MyInvocation.InvocationName -ne '.') {
    try {
        if ($ProbeSetupOnly) {
            [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
            Initialize-Probe
        } elseif ($Gui) {
            $venv = Initialize-Python
            & $venv (Join-Path $PSScriptRoot 'gui.py')
            if ($LASTEXITCODE) { throw "Interface stopped (code $LASTEXITCODE)." }
        } else { Start-G30 -CheckOnly:$CheckOnly }
    } catch { Write-Host $_ -ForegroundColor Red; exit 1 }
}
