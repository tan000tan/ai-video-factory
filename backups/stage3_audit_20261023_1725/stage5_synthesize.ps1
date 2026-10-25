param(
    [Parameter(Mandatory = $true)][string]$TextFile,
    [Parameter(Mandatory = $true)][string]$OutputWav,
    [string]$Voice = 'Microsoft Huihui Desktop',
    [int]$Rate = 2
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $TextFile)) {
    throw "Text file not found: $TextFile"
}
if (Test-Path -LiteralPath $OutputWav) {
    throw "Refusing to overwrite existing WAV: $OutputWav"
}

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
        if ($installed -contains 'Microsoft Huihui Desktop') {
            $Voice = 'Microsoft Huihui Desktop'
        }
        else {
            throw "Requested voice not found. Installed: $($installed -join ', ')"
        }
    }

    $synth.SelectVoice($Voice)
    $synth.Rate = $Rate
    $synth.Volume = 100

    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
        44100,
        [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono
    )

    $synth.SetOutputToWaveFile($OutputWav, $format)
    $synth.Speak($text)
}
finally {
    $synth.Dispose()
}

$item = Get-Item -LiteralPath $OutputWav
Write-Output ("TTS_OK|" + $item.FullName + "|" + $item.Length + "|" + $Voice)
