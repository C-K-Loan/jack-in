# Pre-launch check for untrusted downloads before they may get a launcher entry.
# Runs on the box host, read-only against the item (usually \\<cell-host>\items\_quarantine\<date>-<name>).
# Nothing is executed or extracted. Output: report + per-file hashes in @DATA@\untrusted\<name>\,
# and an overall verdict: PASS (clean scan, nothing alarming), REVIEW (clean scan but things a human should look at),
# FAIL (Defender found something, or the scan could not complete).
param([Parameter(Mandatory)][string]$Path, [string]$OutRoot = '@DATA@\untrusted')
$ErrorActionPreference = 'Continue'
if (-not (Test-Path -LiteralPath $Path)) { throw "not found: $Path" }
$name = Split-Path $Path -Leaf
$out = Join-Path $OutRoot $name; New-Item -ItemType Directory -Force $out | Out-Null
$rep = New-Object System.Collections.ArrayList
function Add-Line($s) { [void]$rep.Add($s) }

# MpCmdRun prints what it found as text; Get-MpThreatDetection stays EMPTY under -DisableRemediation, so the text is
# the source of truth. Real shape:
#   Scanning <iso> found 1 threats.
#   Threat                  : Trojan:Win32/Pomal!rfn
#   Resources               : 2 total
#       file                : <iso>->\SETUP.exe
#       containerfile       : <iso>
# Returns Found (sum of the 'found N threats' lines), Threats (number of 'Threat :' blocks) and Items (one per
# threat/'file :' pair; a threat without a file line still gets one, with an empty File).
function Get-MpCmdRunThreats([string]$Text) {
  $found = 0; $threats = 0; $cur = $null
  $items = New-Object System.Collections.ArrayList
  foreach ($l in ($Text -split "`r?`n")) {
    if ($l -match '^\s*Scanning\s.*\sfound\s+(\d+)\s+threats?\b') { $found += [int]$Matches[1]; continue }
    if ($l -match '^\s*Threat\s*:\s*(\S.*?)\s*$') { $cur = @{ Name = $Matches[1]; File = '' }; $threats++; [void]$items.Add($cur); continue }
    if ($cur -and $l -match '^\s+file\s*:\s*(\S.*?)\s*$') {
      if ($cur.File) { $cur = @{ Name = $cur.Name; File = $Matches[1] }; [void]$items.Add($cur) } else { $cur.File = $Matches[1] }
    }
  }
  @{ Found = $found; Threats = $threats; Items = $items }
}
# Adds the '  DETECTION: <name> :: <file>' lines of one parsed scan; returns the threat count (never below MpCmdRun's own).
# Text only: nothing here can throw on Defender cmdlets, so the count is safe to take BEFORE any enrichment.
function Add-MpDetections($r, [string]$Where) {
  foreach ($i in $r.Items) { Add-Line "  DETECTION: $($i.Name) :: $(if ($i.File) { $i.File } else { $Where })" }
  if ($r.Found -gt $r.Threats) { Add-Line "  DETECTION: unknown (MpCmdRun reported $($r.Found) threats) :: $Where" }
  [Math]::Max($r.Found, $r.Threats)
}
# OPTIONAL enrichment: Get-MpThreatDetection (since $Since, resources like $Like) names MpCmdRun did not print. It only ever
# ADDS (lines + count) and a failure only adds a note: it can never lower a count or change a verdict.
function Add-ExtraDetections($r, $Since, [string]$Like) {
  $extra = 0
  try {
    $names = @{}
    foreach ($i in $r.Items) { $names[[string]$i.Name] = $true }
    foreach ($t in @(Get-MpThreatDetection -EA SilentlyContinue | Where-Object { $_.InitialDetectionTime -ge $Since.AddSeconds(-5) -and (($_.Resources -join ' ') -like $Like) })) {
      $nm = [string](Get-MpThreat -ThreatID $t.ThreatID -EA SilentlyContinue).ThreatName
      if (-not $names[$nm]) { $names[$nm] = $true; $extra++; Add-Line "  DETECTION: $nm :: $($t.Resources -join '; ')" }
    }
  } catch { Add-Line "  note: detection enrichment failed: $($_.Exception.Message)" }
  $extra
}
$script:detections = 0
$script:mpAll = New-Object System.Collections.ArrayList

Add-Line "Check-Untrusted  $(Get-Date -Format s)  item: $Path"

# 1) inventory + hashes (sha256), signature status of executables
$exeExt = '.exe', '.dll', '.sys', '.scr', '.com', '.msi', '.cpl', '.ocx'
$scriptExt = '.bat', '.cmd', '.ps1', '.vbs', '.vbe', '.js', '.jse', '.wsf', '.hta', '.lnk', '.reg', '.inf'
$files = @(Get-ChildItem -LiteralPath $Path -Recurse -File -Force -EA SilentlyContinue)
$h = New-Object System.Collections.ArrayList; [void]$h.Add("sha256`tbytes`tsignature`tsigner`tpath")
$unsignedExe = @(); $scripts = @(); $flags = @()
foreach ($f in $files) {
  $sha = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256 -EA SilentlyContinue).Hash
  $sig = ''; $signer = ''
  $ext = $f.Extension.ToLower()
  if ($ext -in $exeExt) {
    $s = Get-AuthenticodeSignature -LiteralPath $f.FullName -EA SilentlyContinue
    $sig = "$($s.Status)"; $signer = if ($s.SignerCertificate) { $s.SignerCertificate.Subject -replace '^CN=([^,]+).*', '$1' } else { '' }
    if ($s.Status -ne 'Valid') { $unsignedExe += $f.FullName.Substring($Path.Length) }
  }
  if ($ext -in $scriptExt) { $scripts += $f.FullName.Substring($Path.Length) }
  if ($f.Name -match '^(autorun\.inf|desktop\.ini)$' -or $ext -in '.scr', '.hta', '.vbs', '.vbe', '.jse', '.wsf') { $flags += "suspicious file type: $($f.FullName.Substring($Path.Length))" }
  if ($f.Name -match '\.(pdf|jpg|png|txt|doc|mp4)\.(exe|scr|bat|cmd|lnk)$') { $flags += "double extension: $($f.FullName.Substring($Path.Length))" }
  [void]$h.Add("$sha`t$($f.Length)`t$sig`t$signer`t$($f.FullName.Substring($Path.Length))")
}
$h | Set-Content (Join-Path $out 'hashes.tsv') -Encoding UTF8
Add-Line "files: $($files.Count), $([math]::Round(($files | Measure-Object Length -Sum).Sum / 1GB, 2)) GB; executables not validly signed: $($unsignedExe.Count); scripts/shortcuts: $($scripts.Count)"
if ($files | Where-Object { $_.Extension -match '^\.(zip|7z|rar|iso|bin|r\d\d)$' }) { Add-Line "note: contains archives/images; Defender scans inside zip/7z/rar but not every packer. Unpack only inside the sandbox." }

# 2) Microsoft Defender custom scan of the item (no remediation, report only)
# From here on any exception means the scan could not complete: $crashed makes the verdict FAIL, never REVIEW.
$script:crashed = $null
$code = $null
try {
  $mp = Join-Path $env:ProgramFiles 'Windows Defender\MpCmdRun.exe'
  $t0 = Get-Date
  $scan = & $mp -Scan -ScanType 3 -File $Path -DisableRemediation 2>&1 | Out-String
  $code = $LASTEXITCODE
  [void]$script:mpAll.Add("===== main scan of $Path (exit $code) =====`r`n$scan")
  $hdr = $rep.Count; Add-Line ''   # placeholder: the header needs the count, the DETECTION lines come after it
  $r = Get-MpCmdRunThreats $scan
  $n = Add-MpDetections $r $Path
  $script:detections += $n         # exit code and count are recorded BEFORE the optional enrichment
  $x = Add-ExtraDetections $r $t0 "*$name*"
  $script:detections += $x
  $rep[$hdr] = "defender: exit $code, $([math]::Round(((Get-Date) - $t0).TotalMinutes, 1)) min, detections: $($n + $x)"

  # 2b) Defender does NOT look inside .iso images over SMB: mount each read-only (no autorun from a script) and scan it.
  foreach ($iso in ($files | Where-Object { $_.Extension -ieq '.iso' })) {
    try {
      $drv = $null
      try {   # ONLY the mount: 'could not mount' means exactly that
        $img = Mount-DiskImage -ImagePath $iso.FullName -Access ReadOnly -PassThru -EA Stop
        $letter = ($img | Get-Volume -EA Stop).DriveLetter
        if (-not $letter) { throw 'no drive letter' }
        $drv = "${letter}:\"
      } catch { Add-Line "  could not mount $($iso.Name): $($_.Exception.Message)"; $flags += "iso not scanned: $($iso.Name)" }
      if ($drv) {
        $t1 = Get-Date
        $o = & $mp -Scan -ScanType 3 -File $drv -DisableRemediation 2>&1 | Out-String; $c = $LASTEXITCODE
        if ($c -ne 0) { $code = $c }   # recorded first
        [void]$script:mpAll.Add("===== scan inside $($iso.FullName) (mounted $drv, exit $c) =====`r`n$o")
        $hdr = $rep.Count; Add-Line ''
        $r = Get-MpCmdRunThreats $o
        $n = Add-MpDetections $r $iso.FullName
        $script:detections += $n
        Start-Sleep 3
        $x = Add-ExtraDetections $r $t1 '*'
        $script:detections += $x
        $rep[$hdr] = "defender inside $($iso.Name): exit $c, detections: $($n + $x)"
      }
    } finally { Dismount-DiskImage -ImagePath $iso.FullName -EA SilentlyContinue | Out-Null }
  }

# 2c) earlier Defender detections anywhere on this PC for a file with the same name in this item (e.g. Defender
#     removed SETUP.exe from the host copy before it was copied to the share), and autorun targets that are missing.
$known = @(Get-MpThreatDetection -EA SilentlyContinue)
foreach ($inf in ($files | Where-Object { $_.Name -ieq 'autorun.inf' })) {
  $tgt = (Select-String -LiteralPath $inf.FullName -Pattern '^\s*open\s*=\s*(\S+)' | Select-Object -First 1).Matches.Groups[1].Value
  if ($tgt -and -not (Test-Path -LiteralPath (Join-Path $inf.DirectoryName $tgt))) {
    $flags += "autorun target '$tgt' is MISSING (removed by an antivirus before the copy?)"
    $hit = $known | Where-Object { ($_.Resources -join ' ') -match [regex]::Escape((Split-Path $inf.DirectoryName -Leaf)) + '\\' + [regex]::Escape($tgt) }
    foreach ($t in $hit) { $script:detections++; Add-Line "  EARLIER DETECTION of the missing file: $((Get-MpThreat -ThreatID $t.ThreatID -EA SilentlyContinue).ThreatName) :: $($t.Resources -join '; ')" }
  }
}

} catch { $script:crashed = $_.Exception.Message; Add-Line "  ERROR: scan could not complete: $script:crashed" }

# 3) verdict
$verdict = if ($script:crashed -or $code -eq 2 -or $script:detections -gt 0) { 'FAIL' } elseif ($code -ne 0) { 'FAIL' } elseif ($flags.Count -gt 0) { 'REVIEW' } else { 'PASS' }
foreach ($x in $flags) { Add-Line "  FLAG: $x" }
if ($unsignedExe.Count) { Add-Line "unsigned executables (many legitimate programs are unsigned, but they run ONLY sandboxed):"; $unsignedExe | Select-Object -First 15 | ForEach-Object { Add-Line "  $_" } }
if ($scripts.Count) { Add-Line "scripts/shortcuts (read before running anything):"; $scripts | Select-Object -First 15 | ForEach-Object { Add-Line "  $_" } }
$mpFile = Join-Path $out 'mpcmdrun.txt'   # the FULL MpCmdRun output of every scan, next to report.txt
($script:mpAll -join "`r`n") | Set-Content $mpFile -Encoding UTF8
Add-Line "full mpcmdrun output: $mpFile"
Add-Line "VERDICT: $verdict"
$rep | Set-Content (Join-Path $out 'report.txt') -Encoding UTF8
$rep
