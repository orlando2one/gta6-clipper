# GTA 6 Clipper installer (Windows).
# Copies the two Claude Code skills to ~\.claude\skills and the dashboard to ~\GTA6-Clips, then runs setup.ps1
# (installs ffmpeg, yt-dlp and the speech model; about 500 MB). Safe to re-run: your clips, settings and
# config.json files are never overwritten.
# Run:  powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1        (add -SkipSetup to only copy files)
param([switch]$SkipSetup)
$ErrorActionPreference = "Stop"
$Here   = $PSScriptRoot
$Skills = Join-Path $env:USERPROFILE ".claude\skills"
$Clips  = Join-Path $env:USERPROFILE "GTA6-Clips"

function Copy-Tree($from, $to) {
  # copy every file that is not there yet, plus code files (.py .ps1 .md .html) so updates arrive
  Get-ChildItem -LiteralPath $from -Recurse -File | ForEach-Object {
    $rel  = $_.FullName.Substring($from.Length).TrimStart('\')
    $dest = Join-Path $to $rel
    $code = $_.Extension -in '.py', '.ps1', '.md', '.html'
    if ($code -or -not (Test-Path -LiteralPath $dest)) {
      New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
      Copy-Item -LiteralPath $_.FullName -Destination $dest -Force
    }
  }
}

Write-Host "Copying skills to $Skills"
Copy-Tree (Join-Path $Here "skills\gta6-clipper") (Join-Path $Skills "gta6-clipper")
Copy-Tree (Join-Path $Here "skills\gta6-live-clipper") (Join-Path $Skills "gta6-live-clipper")
Write-Host "Copying the dashboard to $Clips"
Copy-Tree (Join-Path $Here "GTA6-Clips") $Clips

if ($SkipSetup) { Write-Host "Files copied. Run skills\gta6-clipper\scripts\setup.ps1 later to install the tools."; exit 0 }
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Skills "gta6-clipper\scripts\setup.ps1")
