# Downloads the latest curl for Windows (curl.se, curl-for-win build) into ..\tools\curl.
# Used by kzapret.bat only when the system has neither git nor curl (Windows 10 1803+ ships curl).
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$root = Split-Path -Parent $PSScriptRoot
$dest = Join-Path $root 'tools\curl'
$build = switch ($env:PROCESSOR_ARCHITECTURE) {
    'ARM64' { 'win64a-mingw' }
    'x86'   { 'win32-mingw' }
    default { 'win64-mingw' }
}

try {
    $page = (Invoke-WebRequest -UseBasicParsing -Uri 'https://curl.se/windows/').Content
    $m = [regex]::Match($page, 'dl-[\d._]+/curl-[\d._]+-' + $build + '\.zip')
    if (-not $m.Success) { throw 'download link not found on https://curl.se/windows/' }

    $tmp = Join-Path $env:TEMP ('kzapret-curl-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $zip = Join-Path $tmp 'curl.zip'
    Invoke-WebRequest -UseBasicParsing -Uri ('https://curl.se/windows/' + $m.Value) -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath $tmp -Force

    $bin = Get-ChildItem -Path $tmp -Recurse -Filter curl.exe | Select-Object -First 1
    if (-not $bin) { throw 'curl.exe not found in the archive' }
    New-Item -ItemType Directory -Path $dest -Force | Out-Null
    Copy-Item -Path (Join-Path $bin.DirectoryName '*') -Destination $dest -Force
    Remove-Item -Recurse -Force $tmp
    Write-Host "[kzapret] curl installed to $dest"
} catch {
    Write-Host "[kzapret] curl install failed: $_"
    exit 1
}
