# Reads text from image files with the OCR engine built into Windows 10/11
# (Windows.Media.Ocr). Nothing to install and nothing leaves the machine.
# Called by visual_analysis.py:
#   powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File windows_ocr.ps1 listfile=<path>
# where <path> is a UTF-8 text file with one image path per line (a long reel
# has too many frames for one command line: WinError 206). Image paths given
# directly as arguments also work.
# Prints one JSON object per image: {"i": <line index>, "text": "<lines joined by \n>"}.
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

$paths = @($args)
if ($args.Count -eq 1 -and $args[0].StartsWith('listfile=')) {
    $paths = @(Get-Content -LiteralPath $args[0].Substring(9) -Encoding UTF8 | Where-Object { $_ -ne '' })
}

for ($i = 0; $i -lt $paths.Count; $i++) {
    $text = ''
    try {
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($paths[$i])) ([Windows.Storage.StorageFile])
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
        [Console]::Error.WriteLine("OCR failed for $($paths[$i]): $($_.Exception.Message)")
    }
    [pscustomobject]@{ i = $i; text = $text } | ConvertTo-Json -Compress
}
