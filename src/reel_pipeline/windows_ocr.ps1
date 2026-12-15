# Reads text from image files with the OCR engine built into Windows 10/11
# (Windows.Media.Ocr). Nothing to install and nothing leaves the machine.
# Called by visual_analysis.py:
#   powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File windows_ocr.ps1 <image> ...
# Prints one JSON object per image: {"i": <argument index>, "text": "<lines joined by \n>"}.
# Needs Windows PowerShell 5.1 (powershell.exe), which can load WinRT types; pwsh 7 cannot.

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($operation, [Type]$resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($operation))
    $task.Wait(-1) | Out-Null
    $task.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage(
        [Windows.Globalization.Language]::new('en-US'))
}
if ($null -eq $engine) {
    [Console]::Error.WriteLine('No Windows OCR language is installed (Settings > Time & language > Language).')
    exit 3
}

for ($i = 0; $i -lt $args.Count; $i++) {
    $text = ''
    try {
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($args[$i])) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        try {
            $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            $text = ($result.Lines | ForEach-Object { $_.Text }) -join "`n"
        } finally {
            $stream.Dispose()
        }
    } catch {
        [Console]::Error.WriteLine("OCR failed for $($args[$i]): $($_.Exception.Message)")
    }
    [pscustomobject]@{ i = $i; text = $text } | ConvertTo-Json -Compress
}
