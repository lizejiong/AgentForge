param(
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$Node,
    [Parameter(Mandatory)][string]$Git
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Acceptance must run under an ordinary user'
}
Write-Output "Running acceptance under $($identity.Name)"
Set-Location (Join-Path $PSScriptRoot '../..')
$env:Path = "$(Split-Path $Node);$(Split-Path $Git);$env:Path"
$env:PYTHONUTF8 = '1'
$env:AGENTFORGE_PLATFORM_TEST = '1'
$env:AGENTFORGE_HUB = Join-Path $PWD '.pytest_cache\hub'
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $PWD '.pytest_cache\browsers'
# Start-Process -Credential can inherit the GitHub runner user's temp paths.
$acceptanceTemp = Join-Path $PWD '.pytest_cache\temp'
New-Item -ItemType Directory -Path $acceptanceTemp -Force | Out-Null
$env:TEMP = $acceptanceTemp
$env:TMP = $acceptanceTemp
$env:NPM_CONFIG_CACHE = Join-Path $PWD '.pytest_cache\npm'
& $Python -m venv .venv
$venv = Join-Path $PWD '.venv\Scripts'
& "$venv\python.exe" -m pip install -e '.[dev]'
& "$venv\af.exe" doctor --json | ConvertFrom-Json | Out-Null
& "$venv\af.exe" e2e setup
& "$venv\python.exe" -m pytest -q --basetemp=.pytest_cache/platform tests/unit/test_platform_locks.py tests/unit/test_command_resolution.py tests/unit/test_e2e_scaffold.py tests/unit/test_deployment_vcs.py tests/unit/test_e2e_dynamic_ports.py tests/integration/test_e2e_batch2c_cross_language.py
