$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot 'engine\.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'AI WorkSpace is not installed. Run install.ps1 first.'
}

& $python -X utf8 (Join-Path $PSScriptRoot 'engine\upgrade.py') @args
exit $LASTEXITCODE
