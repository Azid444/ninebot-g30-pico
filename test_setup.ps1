# Run without hardware using powershell -NoProfile -File test_setup.ps1
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'setup.ps1')
$temp = Join-Path ([IO.Path]::GetTempPath()) ("g30-test-" + [Guid]::NewGuid().ToString())
[void](New-Item -ItemType Directory -Path $temp)
New-PSDrive -Name ZTest -PSProvider FileSystem -Root $temp | Out-Null
$script:volumes = @()
$script:probes = @()
$script:answer = 'INSTALL'
$script:downloads = 0
function Get-PnpDevice { param([switch]$PresentOnly) $script:probes }
function Get-Volume { $script:volumes }
function Read-Host { param($Prompt) $script:answer }
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, $Uri, $OutFile, $TimeoutSec)
    if (!$Uri.EndsWith('/debugprobe-v2.3.1/debugprobe_on_pico.uf2')) { throw 'Wrong download URL' }
    $script:downloads++
    [IO.File]::WriteAllText($OutFile, 'test image')
}
function Assert-Equal($actual, $expected) {
    if ($actual -cne $expected) { throw "Expected '$expected', saw '$actual'" }
}
function Assert-Stopped([scriptblock]$action, [string]$reason) {
    try { & $action } catch {
        if ($_.Exception.Message -notlike "*$reason*") { throw }
        return
    }
    throw "Expected failure ($reason)"
}
try {
    Assert-Equal (Get-ProbeState) ABSENT
    $script:probes = @([PSCustomObject]@{InstanceId='USB\VID_2E8A&PID_000C\123'})
    Assert-Equal (Get-ProbeState) READY
    Initialize-Probe
    Assert-Equal $script:downloads 0

    $script:volumes = @([PSCustomObject]@{FileSystemLabel='RPI-RP2'; DriveLetter='ZTest'})
    Assert-Stopped { Get-ProbeState } 'Multiple'
    Assert-Equal (Get-ProbeState -WaitForRestart) RESTARTING
    $script:probes = @()
    Set-Content -LiteralPath 'ZTest:\INFO_UF2.TXT' -Value 'Board-ID: RPI-RP2350'
    Assert-Stopped { Get-ProbeState } 'identity'
    Set-Content -LiteralPath 'ZTest:\INFO_UF2.TXT' -Value "UF2 Bootloader v3.0`nBoard-ID: RPI-RP2"
    Assert-Equal (Get-ProbeState) 'ZTest:\'
    $script:answer = 'install'
    Assert-Stopped { Install-ProbeFirmware 'ZTest:\' } 'cancelled'
    Assert-Equal $script:downloads 0
    $script:answer = 'INSTALL'
    Assert-Stopped { Install-ProbeFirmware 'ZTest:\' } 'SHA-256'
    Assert-Equal (Test-Path 'ZTest:\debugprobe_on_pico.uf2') $false

    Set-Content -LiteralPath 'ZTest:\fixture' -Value 'test image' -NoNewline -Encoding ASCII
    $probeHash = (Get-FileHash (Join-Path $temp 'fixture')).Hash
    Install-ProbeFirmware 'ZTest:\'
    Assert-Equal (Get-FileHash (Join-Path $temp 'debugprobe_on_pico.uf2')).Hash $probeHash
    # Exercise the real Start-G30 decision path with simulated native exit codes,
    # including a PC with no attached USB device.
    $script:steps = @()
    $script:failOn = ''
    function Initialize-Python { 'Invoke-FakePython' }
    function Initialize-Probe { $script:steps += 'usb' }
    function Invoke-FakePython {
        $step = [IO.Path]::GetFileName($args[0])
        if ($args.Count -gt 1) { $step += ' ' + $args[1] }
        $script:steps += $step
        $global:LASTEXITCODE = [int]($step -ceq $script:failOn)
    }

    Start-G30 -CheckOnly
    Assert-Equal ($script:steps -join ',') 'preflight.py'
    $script:steps = @()
    $script:failOn = 'preflight.py --allow-recovery'
    Assert-Stopped { Start-G30 } 'PC preflight stopped'
    Assert-Equal ($script:steps -join ',') 'preflight.py --allow-recovery'
    $script:steps = @()
    $script:failOn = 'inspect_g30.py --probe-only'
    Assert-Stopped { Start-G30 } 'USB programmer check failed'
    Assert-Equal ($script:steps -join ',') 'preflight.py --allow-recovery,usb,inspect_g30.py --probe-only'
    $script:steps = @()
    $script:failOn = ''
    Start-G30
    Assert-Equal ($script:steps -join ',') 'preflight.py --allow-recovery,usb,inspect_g30.py --probe-only,inspect_g30.py'
    $script:steps = @()
    $script:failOn = 'inspect_g30.py'
    Assert-Stopped { Start-G30 } 'Controller tool stopped'
    Write-Host 'Pico discovery, confirmation, digest, copy and launcher ordering/error tests passed.'
    $global:LASTEXITCODE = 0
} finally {
    Remove-PSDrive ZTest
    Remove-Item -LiteralPath $temp -Force -Recurse
}
