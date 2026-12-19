<#
.SYNOPSIS
  Zero-dependency Windows PowerShell 5.1+ execution wrapper for EasyEDA Pro / JLCEDA Pro CLI.

.DESCRIPTION
  Solves PowerShell stdout capture, UTF-8 encoding (no Chinese mojibake), Win32
  JSON --args quoting, --code-file execution, recursive `.eprj3` format validate
  with nested value.ok checking, and fail-safe CLI session cleanup.

.EXAMPLE
  .\eda-run.ps1 -Subcommand exec -CliArgs @('doctor')
  .\eda-run.ps1 -Subcommand invoke -Session '<id>' -File 'tmp/op.js' -ArgsFile 'tmp/args.json'
  .\eda-run.ps1 -Subcommand validate -Target 'C:/Users/<user>/Documents/LCEDA-Pro/projects/MyBoard'
  .\eda-run.ps1 -Subcommand cleanup-cli-sessions -DryRun
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('exec', 'invoke', 'validate', 'cleanup-cli-sessions')]
    [string]$Subcommand,

    [string]$Edition = '',
    [string[]]$CliArgs = @(),

    # invoke options
    [string]$Session = '',
    [string]$File = '',
    [string]$ArgsFile = '',
    [string]$Fn = '',
    [string]$ExtUuid = '',
    [int]$TimeoutMs = 0,

    # validate options
    [string]$Target = '',
    [switch]$Lenient,
    [switch]$NoSchema,
    [int]$MaxProblems = 0,

    # cleanup-cli-sessions options
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function ConvertTo-Win32Arg([string]$Arg) {
    if ($null -eq $Arg -or $Arg.Length -eq 0) { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $bs = 0
    for ($i = 0; $i -lt $Arg.Length; $i++) {
        $ch = $Arg[$i]
        if ($ch -eq '\') {
            $bs++
        } elseif ($ch -eq '"') {
            [void]$sb.Append('\', $bs * 2 + 1)
            [void]$sb.Append('"')
            $bs = 0
        } else {
            if ($bs -gt 0) {
                [void]$sb.Append('\', $bs)
                $bs = 0
            }
            [void]$sb.Append($ch)
        }
    }
    if ($bs -gt 0) { [void]$sb.Append('\', $bs * 2) }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Invoke-RawCli([string]$Exe, [string[]]$Arguments) {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = (($Arguments | ForEach-Object { ConvertTo-Win32Arg $_ }) -join ' ')
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = $utf8
    $psi.StandardErrorEncoding = $utf8
    $psi.CreateNoWindow = $true
    $psi.WorkingDirectory = Split-Path -Parent $Exe

    $proc = [System.Diagnostics.Process]::Start($psi)
    $outTask = $proc.StandardOutput.ReadToEndAsync()
    $errTask = $proc.StandardError.ReadToEndAsync()
    $proc.WaitForExit()
    $res = [pscustomobject]@{
        ExitCode = $proc.ExitCode
        StdOut   = $outTask.Result
        StdErr   = $errTask.Result
    }
    $proc.Dispose()
    return $res
}

function Resolve-CliExe {
    if (-not [string]::IsNullOrWhiteSpace($env:EASYEDA_CLI_PATH)) {
        if (Test-Path -LiteralPath $env:EASYEDA_CLI_PATH -PathType Leaf) {
            return $env:EASYEDA_CLI_PATH
        }
        throw "EASYEDA_CLI_PATH does not exist: $($env:EASYEDA_CLI_PATH)"
    }
    $detector = Join-Path $PSScriptRoot 'detect-easyeda-cli.ps1'
    $detParams = @{}
    if ($Edition) { $detParams['Edition'] = $Edition }
    $raw = & $detector @detParams | Out-String
    $parsed = $raw | ConvertFrom-Json
    if ($parsed.ok -ne $true -or [string]::IsNullOrWhiteSpace($parsed.executable)) {
        throw 'Failed to detect a usable EasyEDA Pro CLI installation.'
    }
    return [string]$parsed.executable
}

function Test-JsonEnvelopeOk([string]$Text, [bool]$CheckNestedValueOk) {
    $trimmed = if ($null -ne $Text) { $Text.Trim() } else { '' }
    if (-not $trimmed.StartsWith('{')) {
        return (-not $CheckNestedValueOk)
    }
    try {
        $obj = $trimmed | ConvertFrom-Json
    } catch {
        return $false
    }
    if ($obj.ok -ne $true) { return $false }
    if ($CheckNestedValueOk) {
        if ($null -eq $obj.value -or $obj.value.ok -ne $true) { return $false }
    }
    return $true
}

function Resolve-PhysicalPath([string]$RawPath) {
    # Recursively resolve EVERY ancestor symlink/junction AND file/dangling symlink (PowerShell 5.1+, max 40 hops)
    $work = [System.IO.Path]::GetFullPath($RawPath)
    for ($hop = 0; $hop -lt 40; $hop++) {
        $root = [System.IO.Path]::GetPathRoot($work)
        $rel = $work.Substring($root.Length)
        $segs = @($rel.Split(@('\', '/'), [System.StringSplitOptions]::RemoveEmptyEntries))
        $cur = $root.TrimEnd('\', '/')
        if ($root -match '^[A-Za-z]:\\?$') { $cur = $root.TrimEnd('\') + '\' }
        elseif ($root -eq '/' -or $root -eq '\') { $cur = $root }
        $foundLink = $false
        for ($i = 0; $i -lt $segs.Count; $i++) {
            $nextCur = if ($cur.EndsWith('\') -or $cur.EndsWith('/')) { $cur + $segs[$i] } else { Join-Path $cur $segs[$i] }
            try {
                $item = Get-Item -LiteralPath $nextCur -Force -ErrorAction SilentlyContinue
                if ($null -ne $item -and $item.LinkType -and $item.Target) {
                    $t = @($item.Target)[0]
                    if (-not [System.IO.Path]::IsPathRooted($t)) {
                        $t = Join-Path (Split-Path -Parent $nextCur) $t
                    }
                    $tailSegs = if ($i + 1 -lt $segs.Count) { $segs[($i + 1)..($segs.Count - 1)] } else { @() }
                    $joined = $t
                    foreach ($ts in $tailSegs) { $joined = Join-Path $joined $ts }
                    $work = [System.IO.Path]::GetFullPath($joined)
                    $foundLink = $true
                    break
                }
            } catch { }
            $cur = $nextCur
        }
        if (-not $foundLink) { break }
    }
    return $work
}

function Test-RepeatedRootPath([string]$PathStr) {
    $norm = $PathStr.Replace('\', '/')
    $parts = @($norm.Split('/') | Where-Object { $_ -ne '' })
    for ($i = 1; $i -lt $parts.Count; $i++) {
        if ($parts[$i] -match '^[A-Za-z]:$') { return $true }
    }
    $low = @($parts | ForEach-Object { $_.ToLowerInvariant() })
    $roots = @('users', 'home', 'var', 'tmp', 'private', 'opt', 'projects', 'work', 'documents')
    foreach ($seg in @(2, 3)) {
        for ($i = 0; $i -le ($low.Count - $seg - 1); $i++) {
            if ($roots -contains $low[$i]) {
                for ($j = $i + $seg; $j -le ($low.Count - $seg); $j++) {
                    $match = $true
                    for ($k = 0; $k -lt $seg; $k++) {
                        if ($low[$i + $k] -ne $low[$j + $k]) { $match = $false; break }
                    }
                    if ($match) { return $true }
                }
            }
        }
    }
    return $false
}

function Assert-SafeOpenProjectPath([string]$RawPath) {
    if ([string]::IsNullOrWhiteSpace($RawPath)) {
        $err = [ordered]@{
            ok = $false; code = 'EMPTY_PROJECT_PATH'; rawPath = $RawPath; resolvedPath = $null
            reason = 'Project open path must not be empty (#35)'
        } | ConvertTo-Json -Compress
        [Console]::Error.WriteLine($err)
        exit 2
    }
    $norm = $RawPath.Replace('\', '/')
    $resolved = Resolve-PhysicalPath $RawPath
    if (("/$norm/") -match '/\.\./') {
        $err = [ordered]@{
            ok = $false; code = 'RELATIVE_PARENT_SEGMENT_BLOCKED'; rawPath = $RawPath; resolvedPath = $resolved
            reason = 'Project open path contains .. traversal segment; use canonical absolute path (#35)'
        } | ConvertTo-Json -Compress
        [Console]::Error.WriteLine($err)
        exit 2
    }
    if ((Test-RepeatedRootPath $RawPath) -or (Test-RepeatedRootPath $resolved)) {
        $err = [ordered]@{
            ok = $false; code = 'REPEATED_ROOT_PATH_DETECTED'; rawPath = $RawPath; resolvedPath = $resolved
            reason = 'Project open path contains repeated root path segments (#35)'
        } | ConvertTo-Json -Compress
        [Console]::Error.WriteLine($err)
        exit 2
    }
    if (-not [string]::IsNullOrWhiteSpace($env:EASYEDA_ALLOWED_ROOTS)) {
        $rawRoots = $env:EASYEDA_ALLOWED_ROOTS
        # Never split Windows drive letters (e.g. C:\Projects) on ':'!
        if ($rawRoots.Contains(';') -or ($rawRoots -match '(^|[;,])[A-Za-z]:[/\\]')) {
            $allowed = $rawRoots.Split(';') | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
        } else {
            $allowed = $rawRoots.Split(':') | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
        }
        $resNorm = $resolved.Replace('\', '/').TrimEnd('/')
        $okRoot = $false
        foreach ($r in $allowed) {
            $rNorm = (Resolve-PhysicalPath $r).Replace('\', '/').TrimEnd('/')
            if ($resNorm.Equals($rNorm, [System.StringComparison]::OrdinalIgnoreCase) -or
                $resNorm.StartsWith(($rNorm + '/'), [System.StringComparison]::OrdinalIgnoreCase)) {
                $okRoot = $true; break
            }
        }
        if (-not $okRoot) {
            $err = [ordered]@{
                ok = $false; code = 'OUTSIDE_ALLOWED_ROOTS'; rawPath = $RawPath; resolvedPath = $resolved
                allowedRoots = $env:EASYEDA_ALLOWED_ROOTS
                reason = 'Resolved project path escapes EASYEDA_ALLOWED_ROOTS (#35)'
            } | ConvertTo-Json -Compress
            [Console]::Error.WriteLine($err)
            exit 2
        }
    }
}

function Assert-SafeExecOpenArgs([string[]]$Arguments) {
    $isOpen = $false
    $cmdPos = 0
    $firstCmd = ''
    $expectPath = $false
    $skipVal = $false
    $afterDd = $false
    $nonPathValFlags = @('--timeout', '--session', '--edition', '--mode', '--format', '--output', '--cwd', '--log-level', '--search', '--class-name', '--method-name')
    foreach ($a in $Arguments) {
        if (-not $isOpen) {
            if ($skipVal) { $skipVal = $false; continue }
            if ($nonPathValFlags -contains $a) { $skipVal = $true; continue }
            if ($a.StartsWith('-')) { continue }
            $cmdPos++
            if ($cmdPos -eq 1) {
                $firstCmd = $a
                if ($a -eq 'open') { $isOpen = $true }
            } elseif ($cmdPos -eq 2 -and $firstCmd -eq 'project' -and $a -eq 'open') {
                $isOpen = $true
            } else {
                return
            }
            continue
        }
        if ($expectPath) { Assert-SafeOpenProjectPath $a; $expectPath = $false; continue }
        if ($skipVal) { $skipVal = $false; continue }
        if ($afterDd) { Assert-SafeOpenProjectPath $a; continue }
        if ($a -eq '--') { $afterDd = $true }
        elseif ($a -in @('-f', '--file', '--project', '--path')) { $expectPath = $true }
        elseif ($a -match '^(?:-f|--file|--project|--path)=(.*)$') { Assert-SafeOpenProjectPath $Matches[1] }
        elseif ($nonPathValFlags -contains $a) { $skipVal = $true }
        elseif (-not $a.StartsWith('-')) { Assert-SafeOpenProjectPath $a }
    }
    if ($expectPath) { Assert-SafeOpenProjectPath '' }
}

$cliExe = Resolve-CliExe

switch ($Subcommand) {
    'exec' {
        if ($CliArgs.Count -eq 0) { Write-Error 'exec requires -CliArgs'; exit 2 }
        Assert-SafeExecOpenArgs $CliArgs
        $r = Invoke-RawCli -Exe $cliExe -Arguments $CliArgs
        if ($r.StdOut) { Write-Output $r.StdOut.TrimEnd("`r", "`n") }
        if ($r.StdErr) { [Console]::Error.WriteLine($r.StdErr.TrimEnd("`r", "`n")) }
        if ($r.ExitCode -ne 0) { exit $r.ExitCode }
        if (-not (Test-JsonEnvelopeOk $r.StdOut $false)) { exit 1 }
        exit 0
    }

    'invoke' {
        if ([string]::IsNullOrWhiteSpace($Session)) { Write-Error 'invoke requires -Session'; exit 2 }
        if ([string]::IsNullOrWhiteSpace($File)) { Write-Error 'invoke requires -File'; exit 2 }
        if ($File -ne '-' -and -not (Test-Path -LiteralPath $File -PathType Leaf)) {
            Write-Error "Script file not found: $File"; exit 2
        }
        $argsList = [System.Collections.Generic.List[string]]::new()
        $argsList.Add('invoke')
        $argsList.Add('--session'); $argsList.Add($Session)
        $argsList.Add('--code-file'); $argsList.Add($File.Replace('\', '/'))

        if (-not [string]::IsNullOrWhiteSpace($ArgsFile)) {
            if (-not (Test-Path -LiteralPath $ArgsFile -PathType Leaf)) {
                Write-Error "ArgsFile not found: $ArgsFile"; exit 2
            }
            $rawArgs = (Get-Content -LiteralPath $ArgsFile -Raw -Encoding UTF8).Trim()
            if (-not $rawArgs.StartsWith('{') -or -not $rawArgs.EndsWith('}')) {
                Write-Error '-ArgsFile must contain a JSON object ({...}), not an array or primitive.'; exit 2
            }
            try { $obj = $rawArgs | ConvertFrom-Json } catch { Write-Error "Invalid JSON in -ArgsFile: $_"; exit 2 }
            $compact = $obj | ConvertTo-Json -Depth 16 -Compress
            if ([System.Text.Encoding]::UTF8.GetByteCount($compact) -gt 24576) {
                Write-Error '-ArgsFile exceeds 24 KiB inline CLI limit; read large payloads from disk inside JS.'; exit 2
            }
            $argsList.Add('--args'); $argsList.Add($compact)
        }
        if ($Fn) { $argsList.Add('--fn'); $argsList.Add($Fn) }
        if ($ExtUuid) { $argsList.Add('--ext-uuid'); $argsList.Add($ExtUuid) }
        if ($TimeoutMs -gt 0) { $argsList.Add('--timeout'); $argsList.Add([string]$TimeoutMs) }

        $r = Invoke-RawCli -Exe $cliExe -Arguments $argsList.ToArray()
        if ($r.StdOut) { Write-Output $r.StdOut.TrimEnd("`r", "`n") }
        if ($r.StdErr) { [Console]::Error.WriteLine($r.StdErr.TrimEnd("`r", "`n")) }
        if ($r.ExitCode -ne 0) { exit $r.ExitCode }
        if (-not (Test-JsonEnvelopeOk $r.StdOut $false)) { exit 1 }
        exit 0
    }

    'validate' {
        if ([string]::IsNullOrWhiteSpace($Target) -or -not (Test-Path -LiteralPath $Target)) {
            Write-Error "Target not found: $Target"; exit 2
        }
        if ((Test-Path -LiteralPath $Target -PathType Leaf) -and $Target.ToLowerInvariant().EndsWith('.eprj3')) {
            Write-Error "format validate expects V3 source files (.esch2/.epcb2/.epan2/.ecfg/.evar), not a .eprj3 JSON manifest. Pass the project directory instead: $(Split-Path -Parent $Target)"
            exit 2
        }
        $files = [System.Collections.Generic.List[string]]::new()
        if (Test-Path -LiteralPath $Target -PathType Container) {
            $exts = @('.esch2', '.epcb2', '.epan2', '.ecfg', '.evar')
            Get-ChildItem -LiteralPath $Target -Recurse -File |
                Where-Object {
                    $_.FullName -notmatch '([\\/]\.git[\\/]|[\\/]tmp[\\/]|[\\/]node_modules[\\/])' -and
                    ($exts -contains $_.Extension.ToLowerInvariant())
                } | Sort-Object FullName | ForEach-Object { $files.Add($_.FullName) }
        } else {
            $files.Add((Resolve-Path -LiteralPath $Target).Path)
        }

        if ($files.Count -eq 0) {
            ([ordered]@{ ok = $false; checked = 0; failed = 0; error = 'No V3 source files found'; files = @() } | ConvertTo-Json -Depth 6)
            exit 1
        }

        $items = [System.Collections.Generic.List[object]]::new()
        $failed = 0
        foreach ($f in $files) {
            $vArgs = [System.Collections.Generic.List[string]]::new()
            $vArgs.Add('format'); $vArgs.Add('validate'); $vArgs.Add('--file'); $vArgs.Add($f.Replace('\', '/'))
            if ($Lenient) { $vArgs.Add('--lenient'); $vArgs.Add('true') }
            if ($NoSchema) { $vArgs.Add('--no-schema'); $vArgs.Add('true') }
            if ($MaxProblems -gt 0) { $vArgs.Add('--max-problems'); $vArgs.Add([string]$MaxProblems) }

            $r = Invoke-RawCli -Exe $cliExe -Arguments $vArgs.ToArray()
            $fOk = ($r.ExitCode -eq 0) -and (Test-JsonEnvelopeOk $r.StdOut $true)
            if (-not $fOk) { $failed++ }
            $respObj = $null
            try { $respObj = $r.StdOut.Trim() | ConvertFrom-Json } catch { }
            if ($null -ne $respObj) {
                $items.Add([ordered]@{ file = $f.Replace('\', '/'); ok = $fOk; exitCode = $r.ExitCode; response = $respObj })
            } else {
                $items.Add([ordered]@{ file = $f.Replace('\', '/'); ok = $fOk; exitCode = $r.ExitCode; error = ($r.StdErr + $r.StdOut).Trim() })
            }
        }
        $summary = [ordered]@{ ok = ($failed -eq 0); checked = $files.Count; failed = $failed; files = @($items) }
        $summary | ConvertTo-Json -Depth 10
        if ($failed -eq 0) { exit 0 } else { exit 1 }
    }

    'cleanup-cli-sessions' {
        $r = Invoke-RawCli -Exe $cliExe -Arguments @('session', 'list')
        if ($r.ExitCode -ne 0) {
            Write-Error "Failed to list sessions (exit $($r.ExitCode)): $($r.StdErr) $($r.StdOut)"; exit 1
        }
        try {
            $parsed = $r.StdOut.Trim() | ConvertFrom-Json
        } catch {
            Write-Error 'Failed to parse session list JSON; refusing to close any session.'; exit 1
        }
        if ($parsed.ok -ne $true -or $null -eq $parsed.value) {
            Write-Error 'session list returned non-ok response; refusing to close any session.'; exit 1
        }

        $closed = [System.Collections.Generic.List[string]]::new()
        $errors = [System.Collections.Generic.List[string]]::new()
        $skippedUser = 0
        $skippedClosed = 0

        foreach ($s in @($parsed.value)) {
            if ($null -eq $s -or [string]::IsNullOrWhiteSpace([string]$s.sessionId)) { continue }
            $sid = [string]$s.sessionId
            $origin = [string]$s.origin
            $status = [string]$s.status
            if ($status -eq 'closed') { $skippedClosed++; continue }
            if ($origin -eq 'user') { $skippedUser++; continue }
            if ($origin -ne 'cli') { continue }

            if ($DryRun) {
                $closed.Add($sid)
            } else {
                $cr = Invoke-RawCli -Exe $cliExe -Arguments @('session', 'close', '--session', $sid, '--destroy')
                if ($cr.ExitCode -eq 0 -and (Test-JsonEnvelopeOk $cr.StdOut $false)) {
                    $closed.Add($sid)
                } else {
                    $errors.Add("${sid}: $($cr.StdOut.Trim()) $($cr.StdErr.Trim())".Trim())
                }
            }
        }

        $out = [ordered]@{
            ok            = ($errors.Count -eq 0)
            dryRun        = [bool]$DryRun
            skippedUser   = $skippedUser
            skippedClosed = $skippedClosed
            closed        = @($closed)
            errors        = @($errors)
        }
        $out | ConvertTo-Json -Depth 6
        if ($errors.Count -eq 0) { exit 0 } else { exit 1 }
    }
}
