[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateNotNullOrEmpty()]
    [string]$Workspace,

    [ValidateNotNullOrEmpty()]
    [string[]]$Agent = @('cli'),

    [switch]$Help
)

$ErrorActionPreference = 'Stop'
if ($Help) {
    Write-Output 'Usage: install.ps1 [-Workspace PATH] [-Agent CLIENT[,CLIENT...]]'
    Write-Output 'Default workspace: Workspace next to the source checkout.'
    exit 0
}

$uv = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($uv) {
    $uvPath = $uv.Source
} else {
    $uvPath = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    if (-not (Test-Path -LiteralPath $uvPath -PathType Leaf)) {
        throw 'Install uv with winget install --id astral-sh.uv -e, then open a new terminal and rerun setup.'
    }
}

if (-not $PSBoundParameters.ContainsKey('Workspace')) {
    $Workspace = Join-Path (Split-Path -Parent $PSScriptRoot) 'Workspace'
}
$workspacePath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Workspace)
$agentList = ($Agent | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ }) -join ','
if (-not $agentList) { $agentList = 'cli' }
$engine = Join-Path $PSScriptRoot 'engine'
$runtime = Join-Path $engine '.venv'
$python = Join-Path $runtime 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    & $uvPath venv --allow-existing --python 3.12 $runtime
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

& $uvPath pip install --python $python --no-deps -r (Join-Path $engine 'requirements.lock') -e $engine
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $uvPath pip check --python $python
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& $python -X utf8 (Join-Path $engine 'install_workspace.py') $workspacePath $agentList
exit $LASTEXITCODE
