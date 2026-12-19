<#
.SYNOPSIS
  Offline syntax & unit tests for detect-easyeda-cli.ps1 and eda-run.ps1 on Windows PowerShell 5.1+.
#>
$ErrorActionPreference = 'Stop'
$skillRoot = Split-Path -Parent $PSScriptRoot
$detector = Join-Path $skillRoot 'scripts\detect-easyeda-cli.ps1'
$runner = Join-Path $skillRoot 'scripts\eda-run.ps1'

$pass = 0
$fail = 0

function Assert-Equal($Label, $Expected, $Actual) {
    if ($Expected -eq $Actual) {
        Write-Host "  [PASS] $Label"
        $script:pass++
    } else {
        Write-Host "  [FAIL] $Label (expected='$Expected', actual='$Actual')" -ForegroundColor Red
        $script:fail++
    }
}

Write-Host '=== 1. PowerShell AST Syntax Validation ==='
foreach ($f in @($detector, $runner)) {
    $tokens = $null; $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$tokens, [ref]$errors)
    Assert-Equal "Syntax valid: $(Split-Path -Leaf $f)" 0 $errors.Count
}

Write-Host '=== 2. ConvertTo-Win32Arg JSON Quoting Check ==='
# Extract ConvertTo-Win32Arg from eda-run.ps1 for direct unit testing
$ast = [System.Management.Automation.Language.Parser]::ParseFile($runner, [ref]$null, [ref]$null)
$fnAst = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'ConvertTo-Win32Arg' }, $true)
Invoke-Expression $fnAst.Extent.Text

$quoted = ConvertTo-Win32Arg '{"key":"hello world","path":"C:\\a\\"}'
Assert-Equal 'Quotes and backslashes escaped for Win32' '"{\"key\":\"hello world\",\"path\":\"C:\\a\\\"}"' $quoted
Assert-Equal 'Plain token unchanged' '--session' (ConvertTo-Win32Arg '--session')
Assert-Equal 'Empty string quoted' '""' (ConvertTo-Win32Arg '')

Write-Host '=== 3. Non-existent EASYEDA_CLI_PATH Fail-Fast ==='
$oldEnv = $env:EASYEDA_CLI_PATH
try {
    $env:EASYEDA_CLI_PATH = 'C:\nonexistent\lceda-pro.exe'
    $out = powershell -NoProfile -ExecutionPolicy Bypass -File $detector
    $rc = $LASTEXITCODE
    Assert-Equal 'Missing override exits 1' 1 $rc
    $parsed = ($out -join "`n") | ConvertFrom-Json
    Assert-Equal 'Missing override ok=false' $false $parsed.ok
    Assert-Equal 'Missing override selected=null' $null $parsed.selected
} finally {
    $env:EASYEDA_CLI_PATH = $oldEnv
}

Write-Host '=== 4. Issue #35: PowerShell Open-Path Guard & Windows Drive-Letter Splitting ==='
foreach ($fnName in @('Resolve-PhysicalPath', 'Test-RepeatedRootPath', 'Assert-SafeOpenProjectPath', 'Assert-SafeExecOpenArgs')) {
    $fAst = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $fnName }, $true)
    Invoke-Expression $fAst.Extent.Text
}
Assert-Equal 'Repeated documents root detected' $true (Test-RepeatedRootPath 'C:\Documents\Proj\Documents\Proj\a.eprj3')
Assert-Equal 'Clean Windows project path allowed' $false (Test-RepeatedRootPath 'C:\Projects\BoardB2\BoardB2.eprj3')

$oldRoots = $env:EASYEDA_ALLOWED_ROOTS
try {
    $tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("eda_ps_guard_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null
    $okProj = Join-Path $tmpRoot 'BoardB2.eprj3'
    $env:EASYEDA_ALLOWED_ROOTS = $tmpRoot
    # Single Windows drive-letter root (e.g. C:\...) must NOT split on ':'
    Assert-SafeExecOpenArgs @('open', '--timeout', '5000', $okProj)
    Assert-Equal 'Single Windows drive-letter allowed root passes' $true $true
    # Non-open command with --search open must NOT trigger open guard
    Assert-SafeExecOpenArgs @('doc', 'api', '--search', 'open', '--class-name', 'PCB')
    Assert-Equal 'doc api --search open not falsely blocked' $true $true
} finally {
    $env:EASYEDA_ALLOWED_ROOTS = $oldRoots
    if ($tmpRoot -and (Test-Path $tmpRoot)) { Remove-Item -Recurse -Force $tmpRoot -ErrorAction SilentlyContinue }
}

Write-Host "`nSummary: $pass passed, $fail failed"
if ($fail -gt 0) { exit 1 }
exit 0
