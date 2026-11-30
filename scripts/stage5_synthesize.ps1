param(
    [Parameter(Mandatory = $true)][string]$TextFile,
    [Parameter(Mandatory = $true)][string]$OutputWav,
    [string]$Voice = 'Microsoft Huihui Desktop',
    [int]$Rate = 2
)

$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

if (-not (Test-Path -LiteralPath $TextFile)) {
    throw "Text file not found: $TextFile"
}
if (Test-Path -LiteralPath $OutputWav) {
    throw "Refusing to overwrite existing WAV: $OutputWav"
}

$outParent = Split-Path -Parent $OutputWav
if ($outParent -and -not (Test-Path -LiteralPath $outParent)) {
    New-Item -ItemType Directory -Force -Path $outParent | Out-Null
}
$tmpWav = "$OutputWav.tmp.$([guid]::NewGuid().ToString('N')).wav"

Add-Type -AssemblyName System.Speech

$text = [System.IO.File]::ReadAllText($TextFile, [System.Text.Encoding]::UTF8).Trim()
if ([string]::IsNullOrWhiteSpace($text)) {
    throw "Narration text is empty: $TextFile"
}

$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $installed = @($synth.GetInstalledVoices() |
        Where-Object { $_.Enabled } |
        ForEach-Object { $_.VoiceInfo.Name })

    if ($installed -notcontains $Voice) {
        throw "Requested voice not found: $Voice. Installed enabled voices: $($installed -join ', ')"
    }

    $synth.SelectVoice($Voice)
    $synth.Rate = $Rate
    $synth.Volume = 100

    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
        44100,
        [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono
    )

    $synth.SetOutputToWaveFile($tmpWav, $format)
    $synth.Speak($text)
    $synth.SetOutputToNull()
}
finally {
    if ($synth) {
        $synth.Dispose()
    }
}

try {
    if (-not (Test-Path -LiteralPath $tmpWav)) {
        throw "TTS failed to create temporary WAV: $tmpWav"
    }
    $tmpItem = Get-Item -LiteralPath $tmpWav
    if ($tmpItem.Length -le 44) {
        throw "TTS generated empty/header-only WAV ($($tmpItem.Length) bytes): $tmpWav"
    }
    if (Test-Path -LiteralPath $OutputWav) {
        throw "Refusing to overwrite existing WAV: $OutputWav"
    }
    Move-Item -LiteralPath $tmpWav -Destination $OutputWav -ErrorAction Stop
}
finally {
    if (Test-Path -LiteralPath $tmpWav) {
        Remove-Item -LiteralPath $tmpWav -Force -ErrorAction SilentlyContinue
    }
}

$item = Get-Item -LiteralPath $OutputWav
Write-Output ("TTS_OK|" + $item.FullName + "|" + $item.Length + "|" + $Voice)
