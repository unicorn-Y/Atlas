#requires -Version 5.1
<#
.SYNOPSIS
    Atlas repository hygiene audit and cleanup planner.

.DESCRIPTION
    Scans the Atlas checkout for the repository-hygiene debt tracked by the R2
    remediation:

      * stale/dangling git worktrees
      * scratch directories (.tmp-wave*, .tmp-pytest*, _backup_pre_merge)
      * historical prototype HTML checked into docs/
      * tracked artifacts/ output
      * tracked files larger than a threshold that are logs, data dumps,
        archives or binaries

    DEFAULT MODE IS DRY-RUN. Nothing is deleted or unstaged unless -Execute is
    passed explicitly. In dry-run the script only reads git metadata and file
    sizes and prints the planned actions.

    Files removed from git tracking with "git rm --cached" stay on disk: the
    repository shrinks, the local checkout loses nothing. Nothing is committed
    or pushed by this script.

.PARAMETER RepoRoot
    Repository root. Defaults to the parent directory of this script.

.PARAMETER DryRun
    Explicit dry-run mode (the default). Mutually exclusive with -Execute.

.PARAMETER Execute
    Opt-in destructive mode. Required to actually prune worktrees, delete
    scratch directories, or run "git rm --cached". Review dry-run output first.

.PARAMETER LargeFileThresholdMB
    Size threshold for the large-file audit. Default 2 (MB), matching the
    pre-commit check-added-large-files gate.

.PARAMETER IncludePrototypeHtml
    Also plan untracking of docs/**/prototype*.html. Off by default because
    documentation may still link these files; enable after reviewing references.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts/cleanup-repo-hygiene.ps1

    Print the full cleanup plan without changing anything.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts/cleanup-repo-hygiene.ps1 -Execute

    Apply the plan. Files untracked from git remain on disk; nothing is committed.
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = '',
    [switch]$DryRun,
    [switch]$Execute,
    [double]$LargeFileThresholdMB = 2,
    [switch]$IncludePrototypeHtml
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

if ($DryRun -and $Execute) {
    throw "Pass either -DryRun or -Execute, not both."
}
$script:Execute = [bool]$Execute
$script:Mode = if ($script:Execute) { 'EXECUTE' } else { 'DRY-RUN' }
$script:PlannedCount = 0
$script:ReclaimBytes = 0
$script:AppliedCount = 0

function Write-Header([string]$Text) {
    Write-Host ''
    Write-Host ('=' * 78) -ForegroundColor DarkGray
    Write-Host $Text -ForegroundColor Cyan
    Write-Host ('=' * 78) -ForegroundColor DarkGray
}

function Format-Bytes([double]$Bytes) {
    if ($Bytes -ge 1GB) { return ('{0:N2} GB' -f ($Bytes / 1GB)) }
    if ($Bytes -ge 1MB) { return ('{0:N2} MB' -f ($Bytes / 1MB)) }
    if ($Bytes -ge 1KB) { return ('{0:N2} KB' -f ($Bytes / 1KB)) }
    return ('{0} B' -f [long]$Bytes)
}

function Invoke-Git {
    param([string[]]$Arguments)
    # -C pins every call to the audited checkout: the script must behave the same
    # when invoked from any working directory (e.g. the user's home).
    $output = & git -C $script:RepoRoot -c core.quotepath=false @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ("git {0} failed: {1}" -f ($Arguments -join ' '), ($output -join ' '))
    }
    return $output
}

function Get-TrackedFiles {
    # NUL-delimited listing so paths with spaces survive. Output encoding is
    # forced to UTF-8 because this repository contains CJK file names.
    $previous = [Console]::OutputEncoding
    try {
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
        $chunks = & git -C $script:RepoRoot -c core.quotepath=false ls-files -z 2>&1
        if ($LASTEXITCODE -ne 0) { throw 'git ls-files failed' }
        $joined = ($chunks -join [string][char]0)
        return @($joined -split [string][char]0 | Where-Object { $_ -ne '' })
    }
    finally {
        [Console]::OutputEncoding = $previous
    }
}

function Test-InRepoRoot([string]$Path) {
    $full = [IO.Path]::GetFullPath($Path)
    $root = [IO.Path]::GetFullPath($script:RepoRoot).TrimEnd('\', '/')
    return $full.StartsWith($root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase) -or
           $full.Equals($root, [StringComparison]::OrdinalIgnoreCase)
}

function Add-Plan {
    param(
        [string]$Category,
        [string]$Target,
        [string]$Action,
        [double]$Bytes = 0,
        [string]$Note = ''
    )
    $script:PlannedCount++
    $script:ReclaimBytes += $Bytes
    $entry = [pscustomobject]@{
        Category = $Category
        Target   = $Target
        Action   = $Action
        Bytes    = $Bytes
        Note     = $Note
    }
    Write-Host ("[{0}] {1,-24} {2}" -f $script:Mode, $Category, $Target)
    if ($Bytes -gt 0) {
        Write-Host ("         size: {0}" -f (Format-Bytes $Bytes)) -ForegroundColor DarkGray
    }
    if ($Note) {
        Write-Host ("         note: {0}" -f $Note) -ForegroundColor DarkGray
    }
    return $entry
}

function Invoke-PlannedGitUncache {
    param([string[]]$Paths)
    if (-not $script:Execute -or $Paths.Count -eq 0) { return }
    $batch = @($Paths | Where-Object { $_ })
    if ($batch.Count -eq 0) { return }
    & git -C $script:RepoRoot -c core.quotepath=false rm --cached --quiet -- @batch
    if ($LASTEXITCODE -ne 0) {
        throw ("git rm --cached failed for {0} paths" -f $batch.Count)
    }
    $script:AppliedCount += $batch.Count
}

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    # $PSScriptRoot is not populated during parameter binding in -File mode.
    $RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
}
if (-not (Test-Path -LiteralPath $RepoRoot)) {
    throw "Repository root not found: $RepoRoot"
}
$script:RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not (Test-Path -LiteralPath (Join-Path $script:RepoRoot '.git'))) {
    throw "Not a git checkout (missing .git): $script:RepoRoot"
}
$toplevel = (Invoke-Git @('rev-parse', '--show-toplevel') | Select-Object -First 1)
$toplevel = [IO.Path]::GetFullPath($toplevel).TrimEnd('\', '/')
if (-not $toplevel.Equals([IO.Path]::GetFullPath($script:RepoRoot).TrimEnd('\', '/'), [StringComparison]::OrdinalIgnoreCase)) {
    throw "RepoRoot is not the git top-level. Expected '$toplevel', got '$script:RepoRoot'."
}

Write-Header ("Atlas repo hygiene - mode: {0}" -f $script:Mode)
Write-Host ("repo root : {0}" -f $script:RepoRoot)
Write-Host ("git HEAD  : {0}" -f ((Invoke-Git @('rev-parse', '--short', 'HEAD')) -join ' '))
Write-Host ("branch    : {0}" -f ((Invoke-Git @('rev-parse', '--abbrev-ref', 'HEAD')) -join ' '))
if (-not $script:Execute) {
    Write-Host 'No changes will be made. Re-run with -Execute to apply.' -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# 1. Git worktrees
# ---------------------------------------------------------------------------
Write-Header '1. Git worktrees'
$worktreeLines = Invoke-Git @('worktree', 'list', '--porcelain')
$worktrees = @()
$current = $null
foreach ($line in $worktreeLines) {
    if ($line -like 'worktree *') {
        if ($null -ne $current) { $worktrees += $current }
        $current = [pscustomobject]@{ Path = $line.Substring(9); Prunable = $false; Exists = $false }
    }
    elseif ($null -ne $current -and $line -like 'prunable*') {
        $current.Prunable = $true
    }
}
if ($null -ne $current) { $worktrees += $current }
foreach ($wt in $worktrees) {
    $wt.Exists = Test-Path -LiteralPath $wt.Path
}
$stale = @($worktrees | Where-Object { $_.Prunable -or (-not $_.Exists) })
if ($stale.Count -eq 0) {
    Write-Host ("[OK] {0} worktree(s), none stale or prunable." -f $worktrees.Count) -ForegroundColor Green
} else {
    foreach ($wt in $stale) {
        Add-Plan -Category 'worktree-stale' -Target $wt.Path -Action 'git worktree prune' -Note 'dangling worktree metadata' | Out-Null
    }
    if ($script:Execute) {
        Invoke-Git @('worktree', 'prune', '-v') | ForEach-Object { Write-Host ("[EXEC] {0}" -f $_) }
        $script:AppliedCount++
    }
}

# ---------------------------------------------------------------------------
# 2. Scratch directories at repo root
# ---------------------------------------------------------------------------
Write-Header '2. Scratch directories'
$scratchPatterns = @('^\.tmp-wave', '^\.tmp-pytest', '^_backup_pre_merge$')
$scratchDirs = @(
    Get-ChildItem -LiteralPath $script:RepoRoot -Force -Directory |
        Where-Object { $name = $_.Name; @($scratchPatterns | Where-Object { $name -match $_ }).Count -gt 0 }
)
if ($scratchDirs.Count -eq 0) {
    Write-Host '[OK] no scratch directories matching .tmp-wave* / .tmp-pytest* / _backup_pre_merge.' -ForegroundColor Green
} else {
    foreach ($dir in $scratchDirs) {
        if (-not (Test-InRepoRoot $dir.FullName)) { continue }
        $size = (Get-ChildItem -LiteralPath $dir.FullName -Recurse -Force -File -ErrorAction SilentlyContinue |
                 Measure-Object -Property Length -Sum).Sum
        Add-Plan -Category 'scratch-dir' -Target $dir.FullName -Action 'Remove-Item -Recurse' -Bytes ([double]$size) |
            Out-Null
        if ($script:Execute) {
            Remove-Item -LiteralPath $dir.FullName -Recurse -Force
            $script:AppliedCount++
        }
    }
}

# ---------------------------------------------------------------------------
# 3. Historical prototype HTML (opt-in untrack)
# ---------------------------------------------------------------------------
Write-Header '3. Historical prototype HTML'
$tracked = Get-TrackedFiles
$prototypeFiles = @($tracked | Where-Object { $_ -match '^docs/.+/prototype[^/]*\.html$' })
if ($prototypeFiles.Count -eq 0) {
    Write-Host '[OK] no tracked prototype HTML under docs/.' -ForegroundColor Green
} else {
    foreach ($file in $prototypeFiles) {
        $full = Join-Path $script:RepoRoot $file
        $size = if (Test-Path -LiteralPath $full) { (Get-Item -LiteralPath $full).Length } else { 0 }
        if (-not $IncludePrototypeHtml) {
            Add-Plan -Category 'prototype-html' -Target $file -Action 'SKIP (use -IncludePrototypeHtml)' -Bytes 0 `
                -Note 'docs may still reference this file; review links first' | Out-Null
        } else {
            Add-Plan -Category 'prototype-html' -Target $file -Action 'git rm --cached (keep on disk)' -Bytes ([double]$size) `
                -Note 'archive/update docs references before committing' | Out-Null
        }
    }
    if ($IncludePrototypeHtml) {
        Invoke-PlannedGitUncache -Paths $prototypeFiles
        if ($script:Execute) {
            Write-Host ("[EXEC] untracked {0} prototype HTML file(s); local copies retained." -f $prototypeFiles.Count) -ForegroundColor Yellow
        }
    }
}

# ---------------------------------------------------------------------------
# 4. Tracked artifacts/
# ---------------------------------------------------------------------------
Write-Header '4. Tracked artifacts/'
$artifactFiles = @($tracked | Where-Object { $_ -match '^artifacts/' })
if ($artifactFiles.Count -eq 0) {
    Write-Host '[OK] artifacts/ has no tracked files.' -ForegroundColor Green
} else {
    $artifactBytes = 0
    foreach ($file in $artifactFiles) {
        $full = Join-Path $script:RepoRoot $file
        if (Test-Path -LiteralPath $full) { $artifactBytes += (Get-Item -LiteralPath $full).Length }
    }
    Add-Plan -Category 'artifacts-tracked' -Target ("artifacts/ ({0} file(s))" -f $artifactFiles.Count) `
        -Action 'git rm -r --cached' -Bytes $artifactBytes | Out-Null
    Invoke-PlannedGitUncache -Paths $artifactFiles
    if ($script:Execute) {
        Write-Host ("[EXEC] untracked {0} artifact file(s); local copies retained." -f $artifactFiles.Count) -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------------------
# 5. Large tracked logs / data dumps / binaries
# ---------------------------------------------------------------------------
Write-Header '5. Large tracked logs, data dumps and binaries'
$threshold = [double]$LargeFileThresholdMB * 1MB
$largeExtensions = @('.log', '.jsonl', '.bin', '.exe', '.zip', '.7z', '.tar', '.gz', '.dll', '.pyd', '.so', '.dylib', '.tsv', '.csv')
# Runtime dependencies that must stay tracked even when large.
$keepPatterns = @('^core/atlas/_vendor/')
$largeCandidates = New-Object System.Collections.Generic.List[object]
$reviewCandidates = New-Object System.Collections.Generic.List[object]
$keptLarge = New-Object System.Collections.Generic.List[object]
foreach ($file in $tracked) {
    $ext = [IO.Path]::GetExtension($file).ToLowerInvariant()
    if ($largeExtensions -notcontains $ext) { continue }
    $full = Join-Path $script:RepoRoot $file
    if (-not (Test-Path -LiteralPath $full)) { continue }
    $size = (Get-Item -LiteralPath $full).Length
    if ($size -lt $threshold) { continue }
    $isRuntimeDep = @($keepPatterns | Where-Object { $file -match $_ }).Count -gt 0
    if ($isRuntimeDep) {
        $keptLarge.Add([pscustomobject]@{ Path = $file; Bytes = [double]$size })
        continue
    }
    $isBackupCopy = $file -match '(^|/)_backup-[^/]+/' -or $file -match '^tasks/.+/_backup-'
    if (($ext -eq '.tsv' -or $ext -eq '.csv') -and -not $isBackupCopy) {
        # Canonical data snapshots are deliverables, not junk. Report them for
        # human review but never schedule an automatic untrack.
        $reviewCandidates.Add([pscustomobject]@{ Path = $file; Bytes = [double]$size })
        continue
    }
    $largeCandidates.Add([pscustomobject]@{ Path = $file; Bytes = [double]$size; IsBackupCopy = [bool]$isBackupCopy })
}
if ($largeCandidates.Count -eq 0) {
    Write-Host ("[OK] no tracked log/data/binary files over {0:N1} MB." -f $LargeFileThresholdMB) -ForegroundColor Green
} else {
    $byDir = $largeCandidates | Group-Object { Split-Path -Parent $_.Path } | Sort-Object Count -Descending
    foreach ($group in $byDir) {
        $groupBytes = ($group.Group | Measure-Object -Property Bytes -Sum).Sum
        Write-Host ("  {0}  {1} file(s), {2}" -f $group.Name, $group.Count, (Format-Bytes $groupBytes)) -ForegroundColor DarkGray
    }
    foreach ($candidate in ($largeCandidates | Sort-Object Bytes -Descending)) {
        $note = if ($candidate.IsBackupCopy) { 'backup copy; file stays on disk' } else { 'log/binary; file stays on disk' }
        Add-Plan -Category 'large-tracked-file' -Target $candidate.Path -Action 'git rm --cached (keep on disk)' `
            -Bytes $candidate.Bytes -Note $note | Out-Null
    }
    Invoke-PlannedGitUncache -Paths @($largeCandidates | ForEach-Object { $_.Path })
    if ($script:Execute) {
        Write-Host ("[EXEC] untracked {0} large file(s); local copies retained." -f $largeCandidates.Count) -ForegroundColor Yellow
    }
}
foreach ($kept in $keptLarge) {
    Write-Host ("[KEEP] {0} ({1}) - runtime dependency allowlist" -f $kept.Path, (Format-Bytes $kept.Bytes)) -ForegroundColor Yellow
}
foreach ($review in ($reviewCandidates | Sort-Object Bytes -Descending)) {
    Write-Host ("[REVIEW] {0} ({1}) - canonical data snapshot; untrack only by hand after confirming ownership" -f `
        $review.Path, (Format-Bytes $review.Bytes)) -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# 6. Pre-commit activation
# ---------------------------------------------------------------------------
Write-Header '6. Pre-commit hook'
$preCommitConfig = Join-Path $script:RepoRoot '.pre-commit-config.yaml'
if (Test-Path -LiteralPath $preCommitConfig) {
    Write-Host '[OK] .pre-commit-config.yaml present.' -ForegroundColor Green
} else {
    Write-Host '[WARN] .pre-commit-config.yaml missing.' -ForegroundColor Yellow
}
$hookPath = Join-Path $script:RepoRoot '.git/hooks/pre-commit'
if (Test-Path -LiteralPath $hookPath) {
    Write-Host '[OK] .git/hooks/pre-commit is installed.' -ForegroundColor Green
} else {
    Write-Host '[WARN] pre-commit hook is NOT installed. Activate with:' -ForegroundColor Yellow
    Write-Host '       core\.venv\Scripts\python.exe -m pip install pre-commit' -ForegroundColor Yellow
    Write-Host '       core\.venv\Scripts\pre-commit.exe install' -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# 7. Suggested .gitignore additions (printed only; this script does not edit files)
# ---------------------------------------------------------------------------
Write-Header '7. Suggested .gitignore additions'
$gitignore = Join-Path $script:RepoRoot '.gitignore'
$suggested = @('artifacts/', '*.log', 'tasks/dsh-parity/final-*/_backup-*/', '.tmp-wave*/', '.tmp-pytest*/')
foreach ($pattern in $suggested) {
    $present = $false
    if (Test-Path -LiteralPath $gitignore) {
        $present = (Select-String -LiteralPath $gitignore -SimpleMatch -Pattern $pattern -Quiet)
    }
    if ($present) {
        Write-Host ("[OK] {0}" -f $pattern) -ForegroundColor Green
    } else {
        Write-Host ("[ADD?] {0}" -f $pattern) -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
Write-Header 'Summary'
Write-Host ("mode                 : {0}" -f $script:Mode)
Write-Host ("planned actions      : {0}" -f $script:PlannedCount)
Write-Host ("potential reclaim    : {0}" -f (Format-Bytes $script:ReclaimBytes))
if ($script:Execute) {
    Write-Host ("applied actions      : {0}" -f $script:AppliedCount) -ForegroundColor Yellow
    Write-Host 'Nothing was committed. Review "git status" and commit deliberately.' -ForegroundColor Yellow
} else {
    Write-Host 'DRY-RUN only: no worktrees pruned, no directories deleted, no git index changes.' -ForegroundColor Yellow
}
Write-Host ''