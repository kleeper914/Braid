# Install braid from Windows PowerShell. Set BRAID_VERSION to pin a version.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$UvInstallUrl = "https://astral.sh/uv/install.ps1"
$PackageName = "braid-coding-agent"
$PythonVersion = "3.12"
$DefaultRepoSlug = "kleeper914/braid"
$WheelPackages = @(
    "braid_ai",
    "braid_agent",
    "braid_coding_agent",
    "braid_durable",
    "braid_mcp",
    "braid_tui"
)

function Fail {
    param([string]$Message)
    Write-Error $Message
    exit 1
}

function Find-Uv {
    $command = Get-Command uv -ErrorAction SilentlyContinue
    if ($command) {
        return $command.Source
    }
    $candidates = @(
        (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
        (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            return $candidate
        }
    }
    return $null
}

function Read-Checksums {
    param([string]$Path)

    $checksums = @{}
    foreach ($line in Get-Content -LiteralPath $Path) {
        if ($line -notmatch '^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$') {
            continue
        }
        $digest = $Matches[1].ToLowerInvariant()
        $name = $Matches[2]
        if ($name -match '[\\/]' -or $name -eq '..' -or $name -eq '.') {
            Fail "Invalid filename in SHA256SUMS: $name"
        }
        $checksums[$name] = $digest
    }
    return $checksums
}

$RepoSlug = $env:BRAID_REPO
if (-not $RepoSlug) {
    $RepoSlug = $DefaultRepoSlug
}
if ($RepoSlug -notmatch '^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$') {
    Fail "BRAID_REPO must use the owner/repo format: $RepoSlug"
}

$Version = $env:BRAID_VERSION
if ($null -ne $Version) {
    $Version = $Version -replace '^v', ''
    if ([string]::IsNullOrWhiteSpace($Version)) {
        Fail "BRAID_VERSION must not be empty."
    }
    if ($Version -notmatch '^[0-9A-Za-z.+_-]+$') {
        Fail "BRAID_VERSION contains invalid characters: $Version"
    }
}

if ($Version) {
    $Tag = "v$Version"
}
else {
    $LatestUrl = "https://api.github.com/repos/$RepoSlug/releases/latest"
    $Latest = Invoke-RestMethod -Uri $LatestUrl -Headers @{ "User-Agent" = "braid-installer" }
    $Tag = [string]$Latest.tag_name
    if (-not $Tag) {
        Fail "Could not resolve the latest GitHub Release: $LatestUrl"
    }
    if ($Tag -notmatch '^v[0-9A-Za-z][0-9A-Za-z.+_-]*$') {
        Fail "Unsupported release tag format: $Tag"
    }
}

$Uv = Find-Uv
if (-not $Uv) {
    Write-Host "uv was not found. Installing it into the user directory..."
    Invoke-RestMethod -Uri $UvInstallUrl | Invoke-Expression
    $env:Path = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:Path"
    $Uv = Find-Uv
    if (-not $Uv) {
        Fail "uv.exe is still missing after installation. Check the output from $UvInstallUrl."
    }
}

$WorkDir = Join-Path ([System.IO.Path]::GetTempPath()) ("braid-install-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $WorkDir | Out-Null

try {
    $BaseUrl = "https://github.com/$RepoSlug/releases/download/$Tag"
    Write-Host "Resolving GitHub Release: $Tag"

    $SumsPath = Join-Path $WorkDir "SHA256SUMS"
    try {
        Invoke-WebRequest -Uri "$BaseUrl/SHA256SUMS" -OutFile $SumsPath -UseBasicParsing
    }
    catch {
        Fail "Failed to download SHA256SUMS: $BaseUrl/SHA256SUMS"
    }
    $Checksums = Read-Checksums $SumsPath

    $Wheels = @()
    $RootWheel = $null
    foreach ($package in $WheelPackages) {
        $pattern = "^" + [regex]::Escape($package) + "-.*[.]whl$"
        $name = $Checksums.Keys | Where-Object { $_ -match $pattern } | Select-Object -First 1
        if (-not $name) {
            Fail "SHA256SUMS does not contain a wheel for $package."
        }
        $path = Join-Path $WorkDir $name
        try {
            Invoke-WebRequest -Uri "$BaseUrl/$name" -OutFile $path -UseBasicParsing
        }
        catch {
            Fail "Failed to download $name."
        }
        $actual = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $Checksums[$name]) {
            Fail "Checksum mismatch for $name. Download the release again."
        }
        $Wheels += $path
        if ($package -eq "braid_coding_agent") {
            $RootWheel = $path
        }
    }
    if (-not $RootWheel) {
        Fail "The release does not contain a braid_coding_agent wheel."
    }

    & $Uv python install $PythonVersion
    if ($LASTEXITCODE -ne 0) {
        Fail "Failed to install Python $PythonVersion."
    }

    $InstallArgs = @("tool", "install", "--reinstall", "--force", "--python", $PythonVersion)
    foreach ($wheel in $Wheels) {
        if ($wheel -ne $RootWheel) {
            $InstallArgs += @("--with", $wheel)
        }
    }
    $InstallArgs += $RootWheel

    Write-Host "Installing from GitHub Release ${Tag}: $WorkDir"
    & $Uv @InstallArgs
    if ($LASTEXITCODE -ne 0) {
        Fail "Installation failed. Check network access and the GitHub Release assets. When pinning a version, verify that BRAID_VERSION matches a published tag."
    }
}
finally {
    Remove-Item -LiteralPath $WorkDir -Recurse -Force -ErrorAction SilentlyContinue
}

$BinDir = (& $Uv tool dir --bin).Trim()
if (-not $BinDir) {
    $BinDir = Join-Path $env:USERPROFILE ".local\bin"
}

$Braid = $null
foreach ($candidate in @(
    (Join-Path $BinDir "braid.exe"),
    (Join-Path $BinDir "braid.cmd"),
    (Join-Path $BinDir "braid")
)) {
    if (Test-Path -LiteralPath $candidate) {
        $Braid = $candidate
        break
    }
}
if (-not $Braid) {
    Fail "Installation finished, but $BinDir does not contain a braid launcher. Run uv tool list to inspect the installation."
}

$Isolated = $env:UV_TOOL_BIN_DIR -or $env:UV_TOOL_DIR
if ($Isolated) {
    Write-Host "Isolated install: skipping PATH configuration and first-run setup. Entry point: $Braid"
}
else {
    & $Uv tool update-shell | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Could not configure PATH automatically. Add $BinDir to PATH and open a new terminal."
    }
}

Write-Host ""
Write-Host "Installation complete:"
& $Braid --version
if ($LASTEXITCODE -ne 0) {
    Fail "braid --version failed."
}

if (-not $Isolated) {
    Write-Host ""
    & $Braid setup
    if ($LASTEXITCODE -ne 0) {
        Fail "braid setup failed."
    }
}

$Found = Get-Command braid -ErrorAction SilentlyContinue
if ($Found -and $Found.Source -ne $Braid) {
    Write-Host ""
    Write-Host "Warning: braid on PATH resolves to $($Found.Source); the newly installed entry point is $Braid."
    Write-Host "         The older installation may shadow the new version. Reorder PATH or run braid doctor."
}
elseif (-not $Found) {
    Write-Host ""
    Write-Host "The current terminal has not refreshed PATH. Open a new terminal or run:"
    Write-Host "  `$env:Path = `"$BinDir;`$env:Path`""
}

Write-Host ""
Write-Host "Next steps:"
Write-Host "  braid auth login    Configure model credentials"
Write-Host "  braid doctor        Check the installation, configuration, and sandbox"
Write-Host "  braid               Start the interactive terminal"
Write-Host ""
Write-Host "Uninstall: uv tool uninstall $PackageName"
