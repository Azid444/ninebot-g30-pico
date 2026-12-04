# Windows PowerShell 5.1, Windows 11
$ErrorActionPreference = 'Stop'
$probeTag = 'debugprobe-v2.3.1'
$probeHash = '6649ebba11df46cfa6cfa1faec9706bd21303893cf3f1e40067284bd4e3792d4'

function Get-ProbeState {
    $probes = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match '^USB\\VID_2E8A&PID_000C\\' })
    $drives = @(Get-Volume | Where-Object { $_.FileSystemLabel -eq 'RPI-RP2' -and $_.DriveLetter })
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
            $state = Get-ProbeState
        } until ($state -eq 'READY' -or (Get-Date) -ge $deadline)
        if ($state -ne 'READY') {
            throw 'Debug Probe did not enumerate. Unplug the Pico, reconnect normally using a data cable, then run again.'
        }
    }
    Write-Host 'Raspberry Pi Debug Probe detected over USB.'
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
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            & $path -I -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))'
            if ($LASTEXITCODE -eq 0) { return $path }
        }
    }
}

function Initialize-Python {
    $dir = Join-Path $PSScriptRoot '.venv'
    $venv = Join-Path $dir 'Scripts\python.exe'
    if (!(Test-Path -LiteralPath $venv)) {
        $python = Find-Python312
        if (!$python) {
            if (!(Get-Command winget.exe -ErrorAction SilentlyContinue)) {
                throw 'Install App Installer from Microsoft Store to enable winget, then run again.'
            }
            & winget.exe install --id Python.Python.3.12 --exact --scope user --source winget --accept-package-agreements --accept-source-agreements | Out-Host
            $python = Find-Python312
            if (!$python) { throw 'Could not locate Python after winget. Install Python 3.12 from python.org for the current user and run again.' }
        }
        & $python -I -m venv $dir | Out-Host
        if ($LASTEXITCODE) { throw 'Virtual environment creation failed. Check that the extracted folder is writable.' }
    }
    & $venv -I -c "from importlib import metadata, util; import sys; sys.exit(0 if util.find_spec('pyocd') and metadata.version('pyocd') == '0.36.0' else 1)"
    if ($LASTEXITCODE) {
        & $venv -I -m pip install --disable-pip-version-check 'pyocd==0.36.0' | Out-Host
        if ($LASTEXITCODE) { throw 'Dependency installation failed. Check your connection and run again.' }
    }
    return $venv
}

function Start-G30 {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $venv = Initialize-Python
    Initialize-Probe
    Write-Host "For new wiring, unplug Pico USB and remove controller power first. Follow the bench instructions in README.md, then reconnect USB and bench power."
    [void](Read-Host 'Press Enter when the exact board pinout is confirmed and the isolated controller is ready for inspection')
    & $venv (Join-Path $PSScriptRoot 'inspect_g30.py')
    if ($LASTEXITCODE) { throw "Controller tool stopped (code $LASTEXITCODE)." }
}

if ($MyInvocation.InvocationName -ne '.') {
    try { Start-G30 } catch { Write-Host $_ -ForegroundColor Red; exit 1 }
}
