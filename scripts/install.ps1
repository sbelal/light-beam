<#
.SYNOPSIS
    Installs the standalone zero-Python light-beam Desktop App & CLI on Windows.

.DESCRIPTION
    Downloads the official light-beam-windows-x64.exe single-file binary from
    GitHub Releases, verifies its SHA-256 checksum against SHA256SUMS.txt,
    installs it to %LOCALAPPDATA%\light-beam\light-beam.exe, and adds the
    install directory to your User PATH.

.EXAMPLE
    irm https://raw.githubusercontent.com/sbelal/light-beam/main/scripts/install.ps1 | iex

.EXAMPLE
    .\install.ps1 -Version v0.2.0 -InstallDir "$env:LOCALAPPDATA\light-beam"
#>
[CmdletBinding()]
param(
    [string]$Version = "latest",
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "light-beam"),
    [string]$Repo = "sbelal/light-beam",
    [switch]$NoPathUpdate,
    [switch]$SkipChecksum
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$AssetName = "light-beam-windows-x64.exe"
if ($Version -eq "latest") {
    $BaseUrl = "https://github.com/$Repo/releases/latest/download"
} else {
    $NormalizedTag = if ($Version.StartsWith("v")) { $Version } else { "v$Version" }
    $BaseUrl = "https://github.com/$Repo/releases/download/$NormalizedTag"
}

$BinaryUrl = "$BaseUrl/$AssetName"
$ChecksumUrl = "$BaseUrl/SHA256SUMS.txt"

$TempDir = Join-Path ([System.IO.Path]::GetTempPath()) ("light-beam-install-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TempDir -Force | Out-Null

try {
    $TempBinary = Join-Path $TempDir $AssetName
    Write-Host "Downloading $BinaryUrl ..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $BinaryUrl -OutFile $TempBinary -UseBasicParsing

    if (-not $SkipChecksum) {
        $TempSums = Join-Path $TempDir "SHA256SUMS.txt"
        $SumsDownloaded = $false
        try {
            Invoke-WebRequest -Uri $ChecksumUrl -OutFile $TempSums -UseBasicParsing
            $SumsDownloaded = $true
        } catch {
            Write-Warning "Could not download SHA256SUMS.txt ($($_.Exception.Message)). Skipping checksum verification."
        }

        if ($SumsDownloaded) {
            $ExpectedLine = Get-Content -Path $TempSums | Where-Object { $_ -match "\s+$([regex]::Escape($AssetName))$" } | Select-Object -First 1
            if (-not $ExpectedLine) {
                throw "Checksum entry for $AssetName not found in SHA256SUMS.txt."
            }
            $ExpectedHash = ($ExpectedLine.Trim() -split '\s+')[0].ToLowerInvariant()
            $ActualHash = (Get-FileHash -Path $TempBinary -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($ActualHash -ne $ExpectedHash) {
                throw "SHA-256 verification failed! Expected $ExpectedHash, got $ActualHash."
            }
            Write-Host "SHA-256 checksum verified: $ActualHash" -ForegroundColor Green
        }
    }

    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    $TargetPath = Join-Path $InstallDir "light-beam.exe"
    Move-Item -Path $TempBinary -Destination $TargetPath -Force
    Write-Host "Installed light-beam to: $TargetPath" -ForegroundColor Green

    if (-not $NoPathUpdate) {
        $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
        $Entries = @()
        if ($UserPath) {
            $Entries = $UserPath -split ';' | Where-Object { $_.Trim() -ne "" }
        }
        $NormalizedTarget = $InstallDir.TrimEnd('\').ToLowerInvariant()
        $AlreadyPresent = $false
        foreach ($Entry in $Entries) {
            if ($Entry.TrimEnd('\').ToLowerInvariant() -eq $NormalizedTarget) {
                $AlreadyPresent = $true
                break
            }
        }
        if (-not $AlreadyPresent) {
            $NewUserPath = if ($UserPath) { "$UserPath;$InstallDir" } else { $InstallDir }
            [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
            Write-Host "Added $InstallDir to your User PATH." -ForegroundColor Green
        }
        if (($env:Path -split ';' | ForEach-Object { $_.TrimEnd('\').ToLowerInvariant() }) -notcontains $NormalizedTarget) {
            $env:Path = "$InstallDir;$env:Path"
        }
    }

    Write-Host ""
    Write-Host "light-beam is ready (no Python required):" -ForegroundColor Cyan
    Write-Host "  Desktop App : light-beam app   (or double-click $TargetPath)"
    Write-Host "  CLI Help    : light-beam --help"
    Write-Host "  Note        : Open a new terminal window if 'light-beam' is not recognized in other shells."
}
finally {
    if (Test-Path $TempDir) {
        Remove-Item -Path $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
