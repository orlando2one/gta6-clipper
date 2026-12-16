# GTA 6 Clipper dashboard: live view of every clipping run in this folder.
# Shows recorder status, the clips made, and Claude's latest picks (including near misses).
# Run:  powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\GTA6-Clips\dashboard.ps1"
# Stop with Ctrl+C. Read-only: it never changes or deletes anything.
param([int]$Refresh = 15, [int]$RecentPicks = 8, [switch]$Once)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$LiveBar = 7.5

function Read-Json($path) {
  if (-not (Test-Path $path)) { return $null }
  try { return (Get-Content $path -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return $null }
}
function Format-Hms([double]$sec) {
  $t = [TimeSpan]::FromSeconds([math]::Max(0, $sec))
  return "{0}:{1:00}:{2:00}" -f [int][math]::Floor($t.TotalHours), $t.Minutes, $t.Seconds
}
function Get-Seconds($hms) {
  try { $p = "$hms".Split(':'); return [int]$p[0] * 3600 + [int]$p[1] * 60 + [double]$p[2] } catch { return 0 }
}
function Limit-Text($s, [int]$n) {
  $s = "$s"
  if ($s.Length -le $n) { return $s }
  return $s.Substring(0, $n - 3) + "..."
}
function Write-Line($text, $color) {
  if ($color) { Write-Host $text -ForegroundColor $color } else { Write-Host $text }
}

function Show-Run($dir) {
  $stream = Read-Json (Join-Path $dir "stream.json")
  $state = Read-Json (Join-Path $dir "state.json")
  $rendered = Read-Json (Join-Path $dir "rendered.json")
  $isLive = (Split-Path -Leaf (Split-Path -Parent $dir)) -eq "live"
  $streamer = if ($stream -and $stream.streamer) { $stream.streamer } else { "?" }
  $kind = if ($isLive) { "LIVE" } else { "VOD" }

  Write-Line ("=" * 78) DarkGray
  Write-Line ("[$kind] $streamer  -  " + (Limit-Text $stream.title 55)) Cyan
  Write-Line ("      " + (Split-Path -Leaf $dir)) DarkGray

  # Status line
  if ($state) {
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $fresh = $state.updated -and (($now - [double]$state.updated) -lt 120)
    if ($state.ended) { $status = "ENDED"; $sc = "DarkYellow" }
    elseif ($state.recording -and $fresh) { $status = "RECORDING"; $sc = "Green" }
    elseif ($state.recording) { $status = "STALLED? (no update for " + [int](($now - [double]$state.updated) / 60) + " min)"; $sc = "Red" }
    else { $status = "STOPPED"; $sc = "DarkYellow" }
    $recorded = if ($state.covered) { Format-Hms $state.covered } else { "-" }
    Write-Host "  Status: " -NoNewline; Write-Host $status -ForegroundColor $sc -NoNewline
    Write-Host "   Recorded: $recorded"
  }

  # Progress through windows / chunks
  $picksDir = Join-Path $dir "picks"
  $doneNames = @()
  if (Test-Path $picksDir) { $doneNames = @(Get-ChildItem $picksDir -Filter *.json | ForEach-Object { $_.BaseName }) }
  $srcDir = if (Test-Path (Join-Path $dir "windows")) { Join-Path $dir "windows" } else { Join-Path $dir "chunks" }
  $all = @()
  if (Test-Path $srcDir) { $all = @(Get-ChildItem $srcDir -Filter *.md | ForEach-Object { $_.BaseName }) }
  $waiting = @($all | Where-Object { $doneNames -notcontains $_ })
  $wc = if ($waiting.Count -gt 0) { "Yellow" } else { "Gray" }
  Write-Line ("  Read by Claude: {0} of {1} pieces   Waiting for Claude: {2}" -f $doneNames.Count, $all.Count, $waiting.Count) $wc

  # Clips
  $clips = @()
  if ($rendered) { $clips = @($rendered | Where-Object { -not $_.skipped }) }
  $skipped = @()
  if ($rendered) { $skipped = @($rendered | Where-Object { $_.skipped }) }
  Write-Host ""
  Write-Line ("  CLIPS MADE ({0})" -f $clips.Count) White
  if ($clips.Count -eq 0) { Write-Line "    none yet" DarkGray }
  else {
    Write-Line ("    {0,-3} {1,-8} {2,-4} {3,-8} {4,-5} {5}" -f "#", "Starts", "Len", "Layout", "Score", "Title") DarkGray
    $i = 0
    foreach ($c in $clips) {
      $i++
      $len = [int]((Get-Seconds $c.end) - (Get-Seconds $c.start))
      $exists = $c.file -and (Test-Path $c.file)
      $mark = if ($exists) { "" } else { "  (file missing)" }
      Write-Line ("    {0,-3} {1,-8} {2,-4} {3,-8} {4,-5} {5}{6}" -f $i, $c.start, "${len}s", $c.layout, $c.score, (Limit-Text $c.title 42), $mark) Green
    }
  }
  foreach ($s in $skipped) {
    Write-Line ("    skipped: {0}  ({1})" -f (Limit-Text $s.title 45), (Limit-Text $s.skipped 30)) Red
  }

  # Recent decisions
  Write-Host ""
  Write-Line ("  CLAUDE'S LATEST PICKS (last {0} pieces read)" -f $RecentPicks) White
  if (Test-Path $picksDir) {
    $files = @(Get-ChildItem $picksDir -Filter *.json | Sort-Object Name | Select-Object -Last $RecentPicks)
    foreach ($f in $files) {
      $p = Read-Json $f.FullName
      $items = @($p | Where-Object { $_ -and $_.start })
      if ($items.Count -eq 0) {
        Write-Line ("    {0,-11} nothing clip-worthy" -f $f.BaseName) DarkGray
        continue
      }
      foreach ($it in ($items | Sort-Object { -[double]$_.score })) {
        $made = $false
        foreach ($c in $clips) { if ($c.start -eq $it.start) { $made = $true } }
        if ($made) { $tag = "CLIPPED"; $col = "Green" }
        elseif ([double]$it.score -ge $LiveBar) { $tag = "queued "; $col = "Yellow" }
        else { $tag = "too low"; $col = "DarkYellow" }
        Write-Line ("    {0,-11} {1,4}  {2}  {3}  {4}" -f $f.BaseName, $it.score, $tag, $it.start, (Limit-Text $it.hook 38)) $col
      }
    }
  }

  # Near misses across the whole run (scored 6.5+ but not clipped)
  $near = @()
  if (Test-Path $picksDir) {
    foreach ($f in Get-ChildItem $picksDir -Filter *.json) {
      foreach ($it in @(Read-Json $f.FullName)) {
        if (-not $it -or -not $it.start) { continue }
        $made = $false
        foreach ($c in $clips) { if ($c.start -eq $it.start) { $made = $true } }
        if (-not $made -and [double]$it.score -ge 6.5) { $near += $it }
      }
    }
  }
  if ($near.Count -gt 0) {
    Write-Host ""
    Write-Line ("  NEAR MISSES (scored 6.5+, not clipped: {0})" -f $near.Count) White
    foreach ($n in ($near | Sort-Object { -[double]$_.score } | Select-Object -First 6)) {
      Write-Line ("    {0,4}  {1}  {2}" -f $n.score, $n.start, (Limit-Text $n.hook 55)) DarkYellow
    }
  }

  Write-Host ""
  Write-Line ("  Clips folder: " + (Join-Path $dir "clips")) DarkGray
}

while ($true) {
  $runs = @()
  $liveDir = Join-Path $Root "live"
  if (Test-Path $liveDir) { $runs += @(Get-ChildItem $liveDir -Directory) }
  $runs += @(Get-ChildItem $Root -Directory | Where-Object { $_.Name -ne "live" -and (Test-Path (Join-Path $_.FullName "stream.json")) })
  $runs = @($runs | Sort-Object LastWriteTime -Descending)

  Clear-Host
  Write-Line ("GTA 6 CLIPPER DASHBOARD    updated {0}    refresh every {1}s, Ctrl+C to stop" -f (Get-Date -Format "HH:mm:ss"), $Refresh) Magenta
  Write-Line ("Live clip bar: score {0}+. Read-only view of {1}" -f $LiveBar, $Root) DarkGray
  if ($runs.Count -eq 0) { Write-Host ""; Write-Line "No clipping runs yet." DarkGray }
  foreach ($r in $runs) { Show-Run $r.FullName }

  if ($Once) { break }
  Start-Sleep -Seconds $Refresh
}
