[CmdletBinding()]
param(
    [string]$PythonPath,
    [switch]$SkipTests
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$projectRoot = $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($PythonPath)) {
    $pythonCommand = Get-Command python -ErrorAction Stop
    $PythonPath = $pythonCommand.Source
}
$PythonPath = (Resolve-Path -LiteralPath $PythonPath -ErrorAction Stop).Path
if (-not (Test-Path -LiteralPath (Join-Path $projectRoot 'README.md') -PathType Leaf)) {
    throw 'README.md is missing; finish the source package before building.'
}

Push-Location -LiteralPath $projectRoot
try {
    & $PythonPath -c "import sys,struct,PyInstaller,libusb_package,usb,tkinter; assert sys.platform == 'win32' and struct.calcsize('P') == 8, 'Use 64-bit Windows Python'; print('Python',sys.version.split()[0],'PyInstaller',PyInstaller.__version__)"
    if ($LASTEXITCODE -ne 0) { throw 'The selected Python environment lacks required Windows build dependencies.' }
    if (-not $SkipTests) {
        & $PythonPath -m unittest discover -s tests -p 'test_*.py' -v
        if ($LASTEXITCODE -ne 0) { throw 'Offline tests failed; no executable was built.' }
    }
    & $PythonPath -m PyInstaller --noconfirm --clean --distpath (Join-Path $projectRoot 'dist') --workpath (Join-Path $projectRoot 'build') (Join-Path $projectRoot 'ZVE10SoundTool.spec')
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }

    $builtExecutable = Join-Path $projectRoot 'dist/ZVE10SoundTool.exe'
    if (-not (Test-Path -LiteralPath $builtExecutable -PathType Leaf)) { throw 'Expected executable was not produced.' }
    $selfTestPath = Join-Path $projectRoot 'dist/packaged-self-test.json'
    $arguments = @('--self-test', '--output', ('"' + $selfTestPath + '"'))
    $selfTestProcess = Start-Process -FilePath $builtExecutable -ArgumentList $arguments -WindowStyle Hidden -Wait -PassThru
    if ($selfTestProcess.ExitCode -ne 0) { throw "Packaged offline self-test failed; see $selfTestPath" }
    $selfTest = Get-Content -LiteralPath $selfTestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($selfTest.status -ne 'passed' -or $selfTest.camera_access -ne $false -or $selfTest.usb_enumeration -ne $false) {
        throw 'Packaged offline self-test did not produce the required result.'
    }
    $releaseDirectory = Join-Path $projectRoot 'release'
    New-Item -ItemType Directory -Path $releaseDirectory -Force | Out-Null
    Copy-Item -LiteralPath $builtExecutable -Destination (Join-Path $releaseDirectory 'ZVE10SoundTool.exe') -Force
    Copy-Item -LiteralPath (Join-Path $projectRoot 'README.md') -Destination (Join-Path $releaseDirectory 'README.md') -Force
    $hash = Get-FileHash -LiteralPath (Join-Path $releaseDirectory 'ZVE10SoundTool.exe') -Algorithm SHA256
    Write-Host ('Ready: ' + (Join-Path $releaseDirectory 'ZVE10SoundTool.exe'))
    Write-Host ('SHA256: ' + $hash.Hash)
    Write-Host ('Offline validation: ' + $selfTestPath)
} finally {
    Pop-Location
}
