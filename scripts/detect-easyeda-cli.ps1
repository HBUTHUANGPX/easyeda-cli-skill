<#
.SYNOPSIS
  Detect EasyEDA Pro / JLCEDA Pro CLI installations on Windows (PowerShell 5.1+).

.DESCRIPTION
  Zero-dependency read-only detector. Locates desktop client installations,
  identifies edition (lceda-pro vs easyeda-pro), validates CLI capability,
  reports advisory minVersionGates, config.json allowedProjectRoots, skill
  layout health, and optionally probes bridge status (`doctor`, `mode query`,
  and active sessions).

.PARAMETER Text
  Print a human-readable summary instead of JSON.

.PARAMETER NoProbe
  Do not run `<exe> --help`.

.PARAMETER Doctor
  Also run `doctor`, `mode query`, and `session list` (when connected).

.PARAMETER Edition
  Restrict detection to one edition: mainland|lceda-pro|international|easyeda-pro.

.PARAMETER TimeoutSec
  Per-probe timeout in seconds (1..300, default: 20).
#>
[CmdletBinding()]
param(
    [switch]$Text,
    [switch]$NoProbe,
    [switch]$Doctor,
    [string]$Edition = '',
    [ValidateRange(1, 300)]
    [int]$TimeoutSec = 20
)

$ErrorActionPreference = 'Stop'

$script:IsWindowsHost = $true
if (Get-Variable -Name IsWindows -ErrorAction SilentlyContinue) {
    $script:IsWindowsHost = [bool]$IsWindows
} elseif ($env:OS -ne 'Windows_NT') {
    $script:IsWindowsHost = $false
}

if (-not $script:IsWindowsHost) {
    Write-Error 'This PowerShell script is for Windows. On macOS/Linux run: bash scripts/detect-easyeda-cli.sh'
    exit 2
}

$script:EditionFilter = ''
if (-not [string]::IsNullOrWhiteSpace($Edition)) {
    switch ($Edition.Trim().ToLowerInvariant()) {
        { $_ -in @('mainland', 'cn', 'zh', 'lceda', 'lceda-pro') } { $script:EditionFilter = 'lceda-pro' }
        { $_ -in @('international', 'intl', 'overseas', 'en', 'easyeda', 'easyeda-pro') } { $script:EditionFilter = 'easyeda-pro' }
        default {
            Write-Error "Invalid -Edition value: $Edition (use mainland|international|lceda-pro|easyeda-pro)"
            exit 2
        }
    }
}

$script:Candidates = [System.Collections.Generic.List[object]]::new()
$script:Warnings = [System.Collections.Generic.List[string]]::new()

function Get-LowerLeaf([string]$Path) {
    return [System.IO.Path]::GetFileNameWithoutExtension($Path).ToLowerInvariant()
}

function Get-DistributionFromName([string]$Name) {
    switch ($Name.ToLowerInvariant()) {
        'lceda-pro' { return 'lceda-pro' }
        'easyeda-pro' { return 'easyeda-pro' }
        default { return '' }
    }
}

function Get-EditionName([string]$Distribution) {
    switch ($Distribution) {
        'lceda-pro' { return 'mainland' }
        'easyeda-pro' { return 'international' }
        default { return 'unknown' }
    }
}

function Get-ProductName([string]$Distribution) {
    switch ($Distribution) {
        'lceda-pro' { return 'JLCEDA Pro' }
        'easyeda-pro' { return 'EasyEDA Pro' }
        default { return 'EasyEDA Pro' }
    }
}

function Get-ForwardSlashPath([string]$Path) {
    if (-not $Path) { return '' }
    return $Path.Replace('\', '/')
}

function ConvertTo-Win32Arg([string]$Arg) {
    if ($null -eq $Arg) { return '""' }
    if ($Arg.Length -eq 0) { return '""' }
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

function Add-Candidate {
    param(
        [string]$Source,
        [string]$Path,
        [string]$Distribution = ''
    )
    if ([string]::IsNullOrWhiteSpace($Path)) { return }
    $clean = $Path.Trim().Trim('"')
    if (-not (Test-Path -LiteralPath $clean -PathType Leaf)) { return }

    $leaf = Get-LowerLeaf $clean
    if ($leaf -match '^unins' -or $leaf -match 'uninstall' -or $leaf -match 'server' -or $leaf -match 'sim$') {
        return
    }
    if (-not $Distribution) { $Distribution = Get-DistributionFromName $leaf }
    if (-not $Distribution) { return }

    try { $full = [System.IO.Path]::GetFullPath($clean) } catch { $full = $clean }
    foreach ($c in $script:Candidates) {
        if ($c.Path -ieq $full) { return }
    }
    $script:Candidates.Add([pscustomobject]@{
        Source       = $Source
        Path         = $full
        Distribution = $Distribution
    })
}

function Invoke-Cli {
    param(
        [string]$Exe,
        [string[]]$Arguments,
        [int]$TimeoutSeconds = 20
    )
    $result = [pscustomobject]@{
        ExitCode  = $null
        StdOut    = ''
        StdErr    = ''
        TimedOut  = $false
        Exception = ''
    }
    try {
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

        $process = [System.Diagnostics.Process]::Start($psi)
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()

        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            try { $process.Kill() } catch { }
            $result.TimedOut = $true
            $result.StdOut = if ($stdoutTask.Wait(1000)) { $stdoutTask.Result } else { '' }
            $result.StdErr = if ($stderrTask.Wait(1000)) { $stderrTask.Result } else { '' }
            try { $process.Dispose() } catch { }
            return $result
        }

        $result.ExitCode = $process.ExitCode
        $result.StdOut = $stdoutTask.Result
        $result.StdErr = $stderrTask.Result
        $process.Dispose()
    } catch {
        $result.Exception = $_.Exception.Message
    }
    return $result
}

function Get-BuildId([string]$Exe) {
    $versionFile = Join-Path (Split-Path -Parent $Exe) 'version'
    if (Test-Path -LiteralPath $versionFile -PathType Leaf) {
        try { return (Get-Content -LiteralPath $versionFile -TotalCount 1).Trim() } catch { return '' }
    }
    return ''
}

function Get-Semver([string]$Version) {
    if ([string]::IsNullOrWhiteSpace($Version)) { return '' }
    $m = [regex]::Match($Version, '[vV]?(\d+)\.(\d+)\.(\d+)')
    if ($m.Success) {
        return "$($m.Groups[1].Value).$($m.Groups[2].Value).$($m.Groups[3].Value)"
    }
    return ''
}

function Get-SemverKey([string]$Semver) {
    if ([string]::IsNullOrWhiteSpace($Semver)) { return '0000000000.0000000000.0000000000' }
    $parts = $Semver.Split('.')
    $a = [int64]$parts[0]; $b = [int64]$parts[1]; $c = [int64]$parts[2]
    return ('{0:D10}.{1:D10}.{2:D10}' -f $a, $b, $c)
}

function Test-SemverAtLeast([string]$Semver, [string]$Target) {
    if ([string]::IsNullOrWhiteSpace($Semver)) { return $false }
    return (Get-SemverKey $Semver) -ge (Get-SemverKey $Target)
}

function Get-MinVersionGates([string]$Semver) {
    if ([string]::IsNullOrWhiteSpace($Semver)) {
        return [ordered]@{
            cli              = $null
            waitForReady     = $null
            schSource        = $null
            pinGeometry      = $null
            commandGroup     = $null
            persistBarrier   = $null
            canvasConsistent = $null
        }
    }
    return [ordered]@{
        cli              = (Test-SemverAtLeast $Semver '4.1.70')
        waitForReady     = (Test-SemverAtLeast $Semver '4.1.79')
        schSource        = (Test-SemverAtLeast $Semver '4.1.83')
        pinGeometry      = (Test-SemverAtLeast $Semver '4.1.91')
        commandGroup     = (Test-SemverAtLeast $Semver '4.1.93')
        persistBarrier   = (Test-SemverAtLeast $Semver '4.1.106')
        canvasConsistent = (Test-SemverAtLeast $Semver '4.1.118')
    }
}

# ----------------------------------------------------------- skill layout ---

$skillRoot = Split-Path -Parent $PSScriptRoot
$skillLayoutOk = $true
$skillLayoutIssues = [System.Collections.Generic.List[string]]::new()
if (-not (Test-Path -LiteralPath (Join-Path $skillRoot 'SKILL.md') -PathType Leaf)) {
    $skillLayoutOk = $false
    $skillLayoutIssues.Add("SKILL.md not found directly inside $(Get-ForwardSlashPath $skillRoot)")
    $nested = Get-ChildItem -LiteralPath $skillRoot -Directory -ErrorAction SilentlyContinue |
        ForEach-Object { Join-Path $_.FullName 'SKILL.md' } |
        Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if ($nested) {
        $skillLayoutIssues.Add("Found nested SKILL.md at $(Get-ForwardSlashPath $nested) (flatten the extra folder layer)")
    }
}
$rootLeaf = Split-Path -Leaf $skillRoot
if ($rootLeaf -in @('easyeda-cli-skill-main', 'easyeda-cli-skill-master')) {
    $skillLayoutOk = $false
    $skillLayoutIssues.Add("Skill folder is still named '$rootLeaf'; rename it to 'easyeda-cli'")
}

# -------------------------------------------------------------- discovery ---

$overrideUsed = $false
if (-not [string]::IsNullOrWhiteSpace($env:EASYEDA_CLI_PATH)) {
    $overrideUsed = $true
    $ovPath = $env:EASYEDA_CLI_PATH.Trim().Trim('"')
    $ovDist = Get-DistributionFromName (Get-LowerLeaf $ovPath)
    if ($ovDist) {
        Add-Candidate -Source 'env' -Path $ovPath -Distribution $ovDist
    } else {
        $script:Warnings.Add("EASYEDA_CLI_PATH ('$ovPath') does not name lceda-pro or easyeda-pro.")
    }
}

if (-not $overrideUsed) {
    foreach ($commandName in @('lceda-pro', 'easyeda-pro')) {
        $found = Get-Command -Name $commandName -All -ErrorAction SilentlyContinue
        foreach ($item in @($found)) {
            if ($null -eq $item) { continue }
            if ($item.CommandType -eq 'Application' -and $item.Source) {
                Add-Candidate -Source 'path' -Path $item.Source
            }
        }
    }

    $roots = @(
        $env:ProgramFiles,
        ${env:ProgramFiles(x86)},
        $env:ProgramW6432
    ) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique

    foreach ($root in $roots) {
        foreach ($exeName in @('lceda-pro', 'easyeda-pro')) {
            Add-Candidate -Source 'known-dir' -Path (Join-Path $root "$exeName\$exeName.exe")
            Add-Candidate -Source 'known-dir' -Path (Join-Path $root "JLCEDA Pro\$exeName.exe")
            Add-Candidate -Source 'known-dir' -Path (Join-Path $root "EasyEDA Pro\$exeName.exe")
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        foreach ($exeName in @('lceda-pro', 'easyeda-pro')) {
            Add-Candidate -Source 'known-dir' -Path (Join-Path $env:LOCALAPPDATA "Programs\$exeName\$exeName.exe")
            Add-Candidate -Source 'known-dir' -Path (Join-Path $env:LOCALAPPDATA "Programs\JLCEDA Pro\$exeName.exe")
            Add-Candidate -Source 'known-dir' -Path (Join-Path $env:LOCALAPPDATA "Programs\EasyEDA Pro\$exeName.exe")
        }
    }

    $uninstallRoots = @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )
    foreach ($registryRoot in $uninstallRoots) {
        $entries = Get-ItemProperty -Path $registryRoot -ErrorAction SilentlyContinue
        foreach ($entry in @($entries)) {
            if ($null -eq $entry) { continue }
            $haystack = "$($entry.DisplayName) $($entry.InstallLocation) $($entry.DisplayIcon) $($entry.UninstallString)"
            if ($haystack -notmatch '(?i)lceda-pro|easyeda-pro') { continue }
            $loc = ''
            if (-not [string]::IsNullOrWhiteSpace($entry.InstallLocation)) {
                $loc = $entry.InstallLocation.Trim().Trim('"')
            } else {
                foreach ($fallback in @($entry.DisplayIcon, $entry.UninstallString)) {
                    if ([string]::IsNullOrWhiteSpace($fallback)) { continue }
                    $m = [regex]::Match($fallback, '([A-Za-z]:\\[^",]+?\.exe)', 'IgnoreCase')
                    if ($m.Success) { $loc = Split-Path -Parent $m.Groups[1].Value; break }
                }
            }
            if ([string]::IsNullOrWhiteSpace($loc)) { continue }
            foreach ($exeName in @('lceda-pro', 'easyeda-pro')) {
                Add-Candidate -Source 'registry' -Path (Join-Path $loc "$exeName.exe")
            }
        }
    }
}

# ---------------------------------------------------------------- probing ---

$results = [System.Collections.Generic.List[object]]::new()
$probedCount = 0
$maxProbe = 8

foreach ($candidate in $script:Candidates) {
    if ($script:EditionFilter -and $candidate.Distribution -ne $script:EditionFilter) { continue }

    $cliCapable = $null
    $version = ''
    $header = ''
    $probeError = ''
    $versionSource = 'unknown'
    $buildId = Get-BuildId $candidate.Path

    if (-not $NoProbe) {
        $probeError = 'skipped probe (too many candidates)'
        if ($probedCount -lt $maxProbe) {
            $probedCount++
            $run = Invoke-Cli -Exe $candidate.Path -Arguments @('--help') -TimeoutSeconds $TimeoutSec
            $combined = (($run.StdOut -replace "`r", '') + "`n" + ($run.StdErr -replace "`r", '')).Trim()

            if ($run.TimedOut) {
                $cliCapable = $false
                $probeError = "probe timed out after ${TimeoutSec}s"
            } elseif ($run.Exception) {
                $cliCapable = $false
                $probeError = $run.Exception
            } elseif ($run.ExitCode -eq 0 -and $combined -match '(?m)^(Usage:|Commands:)') {
                $cliCapable = $true
                $probeError = ''
                $lines = @($combined -split "`n" | Select-Object -First 12)
                $headerLine = $lines | Where-Object { $_ -match '(JLCEDA|EasyEDA|EASYEDA).*[vV]?[0-9]' } | Select-Object -First 1
                if (-not $headerLine) {
                    $headerLine = $combined -split "`n" | Where-Object { $_.Trim() } | Select-Object -First 1
                }
                if ($headerLine) {
                    $header = $headerLine.Trim()
                    if ($header -match '\s[vV]?([0-9][0-9A-Za-z._-]*)\s*$') {
                        $version = $Matches[1]
                    }
                }
            } else {
                $cliCapable = $false
                $firstLine = $combined -split "`n" | Where-Object { $_.Trim() } | Select-Object -First 1
                $probeError = if ($firstLine) { $firstLine.Trim() } else { "probe failed (exit $($run.ExitCode))" }
            }
        }
    }

    if (-not $version -and $buildId) { $versionSource = 'version-file-only' }
    elseif ($version) { $versionSource = 'help' }

    $semver = Get-Semver $version
    $results.Add([pscustomobject]@{
        Source        = $candidate.Source
        Executable    = $candidate.Path
        Distribution  = $candidate.Distribution
        OnPath        = ($candidate.Source -eq 'path')
        CliCapable    = $cliCapable
        Version       = $version
        Semver        = $semver
        BuildId       = $buildId
        VersionSource = $versionSource
        Header        = $header
        ProbeError    = $probeError
    })
}

# ---------------------------------------------------------------- select ----

function Select-BestItem($Items) {
    $arr = @($Items | Where-Object { $null -ne $_ })
    if ($arr.Count -eq 0) { return $null }
    $usable = @($arr | Where-Object { $_.CliCapable -eq $true })
    $pool = if ($usable.Count -gt 0) { $usable } else { $arr }
    return $pool | Sort-Object -Property @{ Expression = { Get-SemverKey $_.Semver } } -Descending | Select-Object -First 1
}

$pathCandidates = @($results | Where-Object { $_.OnPath })
$usableAll = @($results | Where-Object { $_.CliCapable -eq $true })
$pathBest = Select-BestItem $pathCandidates
$anyBest = Select-BestItem @($results)

$selected = $null
$selectedReason = ''
$ok = $false
$pathFallback = $false

if (-not $NoProbe) {
    if ($usableAll.Count -gt 0) {
        $ok = $true
        if ($null -ne $pathBest -and $pathBest.CliCapable -eq $true) {
            $selected = $pathBest
            $selectedReason = 'on PATH'
        } else {
            $selected = $anyBest
            if ($pathCandidates.Count -gt 0) { $pathFallback = $true }
            $selectedReason = if ($overrideUsed) { 'EASYEDA_CLI_PATH override' } else { 'highest version (not on PATH)' }
        }
    } elseif ($results.Count -gt 0) {
        $selectedReason = 'none (all probes failed)'
    }
} else {
    if ($results.Count -gt 0) {
        $ok = $true
        if ($null -ne $pathBest) {
            $selected = $pathBest
            $selectedReason = 'on PATH (not probed)'
        } else {
            $selected = $anyBest
            $selectedReason = if ($overrideUsed) { 'EASYEDA_CLI_PATH override (not probed)' } else { 'first candidate (not probed)' }
        }
    }
}

$distPool = if ($NoProbe) { @($results) } else { $usableAll }
$distinctDists = @($distPool | Select-Object -ExpandProperty Distribution -Unique)
$ambiguous = ($distinctDists.Count -gt 1)

if ($results.Count -eq 0) {
    if ($script:EditionFilter) {
        $script:Warnings.Add("No installation found matching requested edition '$($script:EditionFilter)'.")
    } elseif ($overrideUsed) {
        $script:Warnings.Add("EASYEDA_CLI_PATH ('$($env:EASYEDA_CLI_PATH)') could not be resolved to an existing executable.")
    } else {
        $script:Warnings.Add('No EasyEDA Pro CLI installation found. Install desktop client v4.1.70+ (lceda.cn or easyeda.com), then re-run.')
    }
} elseif (-not $NoProbe -and $usableAll.Count -eq 0) {
    $script:Warnings.Add("Found $($results.Count) candidate(s), but ALL --help probes failed. Inspect installations[].probeError.")
}
if ($ok -and $pathCandidates.Count -eq 0) {
    $script:Warnings.Add('The client is installed but not on PATH. Use the quoted absolute executable path, or add installDir to PATH.')
}
if ($pathFallback -and $null -ne $selected) {
    $brokenList = (@($pathCandidates | Where-Object { $_.CliCapable -eq $false }) | ForEach-Object { $_.Executable }) -join ', '
    $script:Warnings.Add("PATH entry failed --help ($brokenList); selected working install '$($selected.Distribution)' ($($selected.Executable)).")
}
if ($ambiguous) {
    $script:Warnings.Add('Both lceda-pro (mainland) and easyeda-pro (international) are available. Ask the user which edition to drive (or pass -Edition); never mix sessions.')
}
$oldClients = @($usableAll | Where-Object { $_.Semver -and -not (Test-SemverAtLeast $_.Semver '4.1.70') })
if ($oldClients.Count -gt 0) {
    $script:Warnings.Add('At least one detected client is older than 4.1.70. The CLI requires v4.1.70+; ask the user to upgrade.')
}
foreach ($li in $skillLayoutIssues) {
    $script:Warnings.Add("Skill layout issue: $li")
}

# ------------------------------------------------ config.json & dataDir -----

$dataDir = ''
$allowedProjectRoots = [System.Collections.Generic.List[string]]::new()
if ($null -ne $selected) {
    $folderName = if ($selected.Distribution -eq 'lceda-pro') { 'LCEDA-Pro' } else { 'EasyEDA-Pro' }
    $docCandidates = [System.Collections.Generic.List[string]]::new()
    try {
        $myDocs = [Environment]::GetFolderPath('MyDocuments')
        if (-not [string]::IsNullOrWhiteSpace($myDocs)) { $docCandidates.Add((Join-Path $myDocs $folderName)) }
    } catch { }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $docCandidates.Add((Join-Path $env:USERPROFILE "Documents\$folderName"))
        $docCandidates.Add((Join-Path $env:USERPROFILE "OneDrive\Documents\$folderName"))
    }
    foreach ($dc in $docCandidates) {
        if (Test-Path -LiteralPath $dc -PathType Container) {
            $dataDir = Get-ForwardSlashPath $dc
            $cfgFile = Join-Path $dc 'config.json'
            if (Test-Path -LiteralPath $cfgFile -PathType Leaf) {
                try {
                    $cfg = Get-Content -LiteralPath $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json
                    if ($null -ne $cfg.APP_PROJECT_DIR) {
                        foreach ($r in @($cfg.APP_PROJECT_DIR)) {
                            if (-not [string]::IsNullOrWhiteSpace([string]$r)) {
                                $allowedProjectRoots.Add((Get-ForwardSlashPath ([string]$r)))
                            }
                        }
                    }
                } catch { }
            }
            break
        }
    }
}

# ---------------------------------------------------------- -Doctor mode ----

$doctorOutput = $null
if ($Doctor -and $null -ne $selected) {
    $doctorRun = Invoke-Cli -Exe $selected.Executable -Arguments @('doctor') -TimeoutSeconds $TimeoutSec
    $modeRun = Invoke-Cli -Exe $selected.Executable -Arguments @('mode', 'query') -TimeoutSeconds $TimeoutSec

    $rawCombined = (($doctorRun.StdOut -replace "`r", '') + "`n" + ($doctorRun.StdErr -replace "`r", '')).Trim()
    if ($doctorRun.TimedOut) { $rawCombined = ("timed out after ${TimeoutSec}s`n" + $rawCombined).Trim() }
    elseif ($doctorRun.Exception) { $rawCombined = ($doctorRun.Exception + "`n" + $rawCombined).Trim() }

    $doctorOk = $false
    $connected = $false
    $endpoint = ''
    $bridgeVersion = ''
    $versionMatch = $null
    $resultChannel = $null
    $runMode = ''
    $activeSessions = $null
    $activeCliSessions = $null
    $activeUserSessions = $null

    try {
        $parsed = $doctorRun.StdOut | ConvertFrom-Json
        $doctorOk = [bool]$parsed.ok
        if ($null -ne $parsed.value) {
            $connected = [bool]$parsed.value.connected
            if ($null -ne $parsed.value.endpoint) { $endpoint = [string]$parsed.value.endpoint }
            if ($null -ne $parsed.value.bridgeVersion) { $bridgeVersion = [string]$parsed.value.bridgeVersion }
            if ($parsed.value.PSObject.Properties.Name -contains 'versionMatch' -and $null -ne $parsed.value.versionMatch) {
                $versionMatch = [bool]$parsed.value.versionMatch
            }
            if ($parsed.value.PSObject.Properties.Name -contains 'resultChannel') {
                $resultChannel = $parsed.value.resultChannel
            }
        }
    } catch { }

    try {
        $mParsed = $modeRun.StdOut | ConvertFrom-Json
        if ($mParsed.ok -eq $true -and $null -ne $mParsed.value -and $null -ne $mParsed.value.mode) {
            $runMode = [string]$mParsed.value.mode
        }
    } catch { }

    if ($connected) {
        $sessRun = Invoke-Cli -Exe $selected.Executable -Arguments @('session', 'list') -TimeoutSeconds $TimeoutSec
        try {
            $sParsed = $sessRun.StdOut | ConvertFrom-Json
            if ($sParsed.ok -eq $true -and $null -ne $sParsed.value) {
                $active = @($sParsed.value | Where-Object { $null -ne $_ -and $_.status -ne 'closed' })
                $activeSessions = $active.Count
                $activeCliSessions = @($active | Where-Object { $_.origin -eq 'cli' }).Count
                $activeUserSessions = @($active | Where-Object { $_.origin -eq 'user' }).Count
            }
        } catch { }
    }

    if ($versionMatch -eq $false) {
        $script:Warnings.Add('CLI and running editor bridge versions do not match (versionMatch=false). Restart or upgrade the desktop client.')
    }

    $doctorOutput = [ordered]@{
        ok                 = $doctorOk
        connected          = $connected
        endpoint           = $endpoint
        bridgeVersion      = $bridgeVersion
        versionMatch       = $versionMatch
        resultChannel      = $resultChannel
        runMode            = $runMode
        activeSessions     = $activeSessions
        activeCliSessions  = $activeCliSessions
        activeUserSessions = $activeUserSessions
        raw                = $rawCombined
    }
}

# ----------------------------------------------------------------- output ---

function Get-InstallationObject($Installation) {
    return [ordered]@{
        distribution  = $Installation.Distribution
        edition       = Get-EditionName $Installation.Distribution
        product       = Get-ProductName $Installation.Distribution
        command       = $Installation.Distribution
        installDir    = Get-ForwardSlashPath (Split-Path -Parent $Installation.Executable)
        executable    = Get-ForwardSlashPath $Installation.Executable
        onPath        = [bool]$Installation.OnPath
        cliCapable    = $Installation.CliCapable
        probed        = ($null -ne $Installation.CliCapable)
        version       = $Installation.Version
        buildId       = $Installation.BuildId
        versionSource = $Installation.VersionSource
        versionHeader = $Installation.Header
        probeError    = $Installation.ProbeError
        source        = $Installation.Source
    }
}

try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$arch = switch ($env:PROCESSOR_ARCHITECTURE) {
    'AMD64' { 'x64' }
    'ARM64' { 'arm64' }
    'x86' { 'x86' }
    default { $env:PROCESSOR_ARCHITECTURE }
}

$selSemver = if ($null -ne $selected) { $selected.Semver } else { '' }
$gates = Get-MinVersionGates $selSemver

if ($Text) {
    Write-Output 'EasyEDA Pro CLI detection'
    Write-Output "OS: windows ($arch)"
    if ($results.Count -eq 0) {
        Write-Output 'No EasyEDA Pro CLI installation found.'
    } else {
        Write-Output "Found $($results.Count) candidate(s)"
        foreach ($item in $results) {
            Write-Output ''
            Write-Output "  edition    : $($item.Distribution) ($(Get-EditionName $item.Distribution))"
            Write-Output "  installDir : $(Get-ForwardSlashPath (Split-Path -Parent $item.Executable))"
            Write-Output "  executable : $(Get-ForwardSlashPath $item.Executable)"
            Write-Output "  version    : $(if ($item.Version) { $item.Version } else { 'unknown' })"
            if ($item.BuildId) { Write-Output "  buildId    : $($item.BuildId)" }
            Write-Output "  on PATH    : $($item.OnPath.ToString().ToLowerInvariant())"
            Write-Output "  CLI usable : $(if ($null -eq $item.CliCapable) { 'not probed' } else { $item.CliCapable.ToString().ToLowerInvariant() })"
            Write-Output "  source     : $($item.Source)"
            if ($item.ProbeError) { Write-Output "  probe error: $($item.ProbeError)" }
        }
    }
    if ($null -ne $selected) {
        Write-Output ''
        Write-Output "Selected: $selectedReason"
        Write-Output "  $($selected.Distribution)  ->  $(Get-ForwardSlashPath $selected.Executable)"
        Write-Output "  minVersionGates: $($gates | ConvertTo-Json -Compress)"
        if ($dataDir) { Write-Output "  dataDir        : $dataDir" }
        if ($allowedProjectRoots.Count -gt 0) { Write-Output "  projectRoots   : $($allowedProjectRoots -join ', ')" }
    } elseif ($selectedReason) {
        Write-Output ''
        Write-Output "Selected: $selectedReason"
    }
    if ($null -ne $doctorOutput) {
        Write-Output ''
        Write-Output 'Doctor:'
        Write-Output "  ok             : $($doctorOutput.ok.ToString().ToLowerInvariant())"
        Write-Output "  connected      : $($doctorOutput.connected.ToString().ToLowerInvariant())"
        Write-Output "  endpoint       : $(if ($doctorOutput.endpoint) { $doctorOutput.endpoint } else { 'none' })"
        Write-Output "  bridgeVersion  : $(if ($doctorOutput.bridgeVersion) { $doctorOutput.bridgeVersion } else { 'none' })"
        Write-Output "  versionMatch   : $(if ($null -eq $doctorOutput.versionMatch) { 'null' } else { $doctorOutput.versionMatch.ToString().ToLowerInvariant() })"
        Write-Output "  runMode        : $(if ($doctorOutput.runMode) { $doctorOutput.runMode } else { 'unknown' })"
        Write-Output "  activeSessions : $($doctorOutput.activeSessions) (cli=$($doctorOutput.activeCliSessions), user=$($doctorOutput.activeUserSessions))"
    }
    Write-Output ''
    Write-Output "Skill layout ok: $($skillLayoutOk.ToString().ToLowerInvariant())"
    if ($script:Warnings.Count -gt 0) {
        Write-Output ''
        Write-Output 'Warnings:'
        foreach ($w in $script:Warnings) { Write-Output "  - $w" }
    }
    Write-Output ''
    if ($ok) { exit 0 } else { exit 1 }
}

$selectedObject = if ($null -ne $selected) { Get-InstallationObject $selected } else { $null }
$installationObjects = @($results | ForEach-Object { Get-InstallationObject $_ })

$output = [ordered]@{
    ok                  = $ok
    skill               = 'easyeda-cli'
    detectedAt          = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    os                  = 'windows'
    arch                = $arch
    wsl                 = $false
    ambiguous           = $ambiguous
    distribution        = if ($null -ne $selected) { $selected.Distribution } else { '' }
    edition             = if ($null -ne $selected) { Get-EditionName $selected.Distribution } else { '' }
    product             = if ($null -ne $selected) { Get-ProductName $selected.Distribution } else { '' }
    command             = if ($null -ne $selected) { $selected.Distribution } else { '' }
    installDir          = if ($null -ne $selected) { Get-ForwardSlashPath (Split-Path -Parent $selected.Executable) } else { '' }
    executable          = if ($null -ne $selected) { Get-ForwardSlashPath $selected.Executable } else { '' }
    version             = if ($null -ne $selected) { $selected.Version } else { '' }
    semver              = $selSemver
    buildId             = if ($null -ne $selected) { $selected.BuildId } else { '' }
    onPath              = if ($null -ne $selected) { [bool]$selected.OnPath } else { $false }
    selected            = $selectedObject
    selectedReason      = $selectedReason
    minVersionGates     = $gates
    dataDir             = $dataDir
    allowedProjectRoots = @($allowedProjectRoots)
    skillLayoutOk       = $skillLayoutOk
    skillLayoutIssues   = @($skillLayoutIssues)
    installations       = $installationObjects
    warnings            = @($script:Warnings)
    doctor              = $doctorOutput
}

$output | ConvertTo-Json -Depth 8
if ($ok) { exit 0 } else { exit 1 }
