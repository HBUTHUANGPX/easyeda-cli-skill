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

Write-Host "`nSummary: $pass passed, $fail failed"
if ($fail -gt 0) { exit 1 }
exit 0
