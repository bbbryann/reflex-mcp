# Reflex MCP Native Windows OCR (Windows 10/11 built-in WinRT Windows.Media.Ocr)
# Zero external dependencies, zero GPU/RAM overhead, outputs identical JSON schema to fast_ocr.swift.
param(
    [Parameter(Position = 0)]
    [string]$ImagePath = "",
    [string]$Roi = ""
)

$sw = [System.Diagnostics.Stopwatch]::StartNew()
function Emit($ok, $text, $lines, $err) {
    $sw.Stop()
    $obj = [ordered]@{
        ok     = [bool]$ok
        engine = "winrt_ocr"
        ms     = [int]$sw.ElapsedMilliseconds
        text   = [string]$text
        lines  = @($lines)
        error  = $err
    }
    Write-Output ($obj | ConvertTo-Json -Compress -Depth 4)
}

try {
    if (-not $ImagePath -or -not (Test-Path -LiteralPath $ImagePath)) {
        Emit $false "" @() "image_path_not_found"
        exit 1
    }

    Add-Type -AssemblyName System.Drawing
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType = WindowsRuntime]
    $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]

    $targetPath = (Resolve-Path -LiteralPath $ImagePath).Path
    $tmpCrop = $null

    if ($Roi) {
        $parts = $Roi.Split(",") | ForEach-Object { [int]$_.Trim() }
        if ($parts.Count -eq 4 -and $parts[2] -gt 0 -and $parts[3] -gt 0) {
            $bmp = [System.Drawing.Bitmap]::FromFile($targetPath)
            try {
                $rect = New-Object System.Drawing.Rectangle($parts[0], $parts[1], $parts[2], $parts[3])
                $rect.Intersect((New-Object System.Drawing.Rectangle(0, 0, $bmp.Width, $bmp.Height)))
                if ($rect.Width -gt 0 -and $rect.Height -gt 0) {
                    $cropped = $bmp.Clone($rect, $bmp.PixelFormat)
                    $tmpCrop = Join-Path $env:TEMP ("ff_ocr_" + [guid]::NewGuid().ToString("N") + ".png")
                    $cropped.Save($tmpCrop, [System.Drawing.Imaging.ImageFormat]::Png)
                    $cropped.Dispose()
                    $targetPath = $tmpCrop
                }
            } finally {
                $bmp.Dispose()
            }
        }
    }

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    function Await($op, $resultType) {
        $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
        $task.Wait()
        return $task.Result
    }

    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($targetPath)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $softwareBitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    $result = Await ($engine.RecognizeAsync($softwareBitmap)) ([Windows.Media.Ocr.OcrResult])

    $lines = @($result.Lines | ForEach-Object { $_.Text })
    Emit $true ($lines -join "`n") $lines $null
} catch {
    Emit $false "" @() $_.Exception.Message
    exit 1
} finally {
    if ($tmpCrop -and (Test-Path -LiteralPath $tmpCrop)) {
        Remove-Item -LiteralPath $tmpCrop -Force -ErrorAction SilentlyContinue
    }
}
