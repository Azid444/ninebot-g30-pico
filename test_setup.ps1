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
    $probeHash = (Get-FileHash 'ZTest:\fixture').Hash
    Install-ProbeFirmware 'ZTest:\'
    Assert-Equal (Get-FileHash 'ZTest:\debugprobe_on_pico.uf2').Hash $probeHash
    Write-Host 'Pico discovery, ambiguity, board ID, confirmation, digest and copy tests passed.'
} finally {
    Remove-PSDrive ZTest
    Remove-Item -LiteralPath $temp -Force -Recurse
}
