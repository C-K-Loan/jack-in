# SYSTEM helper for the cell firewall (design 12.11). Runs as the scheduled task `@TASK@` (SYSTEM, started on
# demand by the boxd user ONLY, see CellFirewall.task.xml). boxd runs non-admin and never calls New-NetFirewallRule:
# it writes a request into the spool and starts this task, then waits (bounded) for the result and REFUSES the install
# (`firewall_failed`) when there is none or it says no (fail closed).
#
#   spool\req\req-<16 hex>.json   {"id","box","exe"[,"action"]}   written by boxd (user-writable: treat as HOSTILE input)
#   spool\res\res-<16 hex>.json   {"id","ok","detail","box","exe","action"}   written ONLY here (boxd has read-only access)
#
# action: absent or "block" = the in+out block rules (the default, every exe). "internet_only" = the user's per-exe internet
# exception (2026-12-18, Example Party App 3 in Cell_44): -InternetOnly makes New-CellFirewallRule.ps1 replace that exe's
# block-all rules by BLOCK outbound to the private ranges (LAN, tailnet CGNAT, link-local, loopback; IPv4 + IPv6), so only the
# internet stays open. It is accepted ONLY for a (box, FULL path) pair in CellFirewall-netexc.json NEXT TO this file: the
# path as the box sees it, or that same file's copy under the box root; the file name alone never matches (the cell picks names)
# (admin-write only, same ACL as CellFirewall-roots.json: SYSTEM/Administrators Full, others Read+Execute):
#   [{"box":"Cell_44","path":"D:\\CellApps\\<id>\\The Example Party App 3.exe"}]
# boxd's config.json alone can never open the network: a missing or invalid file, or an unlisted pair, refuses it.
#
# A request is accepted only when the box is Cell_nn and the exe is a plain absolute path (no .., no /, no doubled \,
# no reparse point in any existing part) under <box_root>\Cell_nn\ (the SAME nn), <stage_root>\ or <apps_root>\
# (the install target the box sees; New-CellFirewallRule.ps1 allows the same three roots). The roots come from
# CellFirewall-roots.json NEXT TO this file (admin-write only, never from the request): {"stage_root","apps_root",
# "box_root"} for one set of every cell, or {"sets":[{"cells":"01-40","stage_root":..,"apps_root":..,"box_root":..},..]}
# per cell range (a request is checked against ITS cell's set only; `python -m plugins.sbie.sbieiso fwroots --config config.json`
# writes it). There is NO built-in layout: a missing or invalid file refuses every request (bad_roots_config) and this
# script exits 1, like boxd refuses to start without a `roots` block. Then New-CellFirewallRule.ps1
# (admin-write only, next to this file) makes the in+out block rules. Nothing from the request is ever executed or
# put into a command line beyond those two validated strings.
param([string]$Spool = '@DATA@\boxd\spool',
      [string]$Rule = '@DATA@\boxd\New-CellFirewallRule.ps1')
$ErrorActionPreference = 'Stop'
$RootsFile = Join-Path $PSScriptRoot 'CellFirewall-roots.json'
$NetExcFile = Join-Path $PSScriptRoot 'CellFirewall-netexc.json'
$reqDir = Join-Path $Spool 'req'
$resDir = Join-Path $Spool 'res'

function Test-RootPath($v) {
    return ($v -is [string]) -and ($v -match '^[C-Z]:(\\[A-Za-z0-9._()+ -]*[A-Za-z0-9_()+-])+$') -and -not (($v -split '\\') -contains '..')
}
function Get-Roots([string]$nn) {
    # the allowed roots OF THIS BOX: the same rule as boxd's config.json (absolute C:-Z: path, no .., no UNC, no trailing
    # dot/space, all three named). Flat file = one set for every cell; {"sets":[{"cells":"01-40",...}]} = one set per cell
    # range, and a request is checked against the set of ITS cell only (never the union). A cell no set covers answers
    # 'no_set'. NO built-in layout: a missing file answers 'no_roots_file' (every request refused, exit 1 below).
    if (-not (Test-Path -LiteralPath $RootsFile)) { return 'no_roots_file' }
    $r = @{}
    try {
        $j = Get-Content -LiteralPath $RootsFile -Raw | ConvertFrom-Json
        $src = $j
        if ($null -ne $j.sets) {
            $src = $null
            $n = [int]$nn
            foreach ($s in @($j.sets)) {
                if ($s.cells -isnot [string] -or $s.cells -notmatch '^(\d{1,2})(?:-(\d{1,2}))?$') { return $null }
                $lo = [int]$Matches[1]; $hi = if ($Matches[2]) { [int]$Matches[2] } else { $lo }
                if ($lo -le $n -and $n -le $hi) { $src = $s }
            }
            if ($null -eq $src) { return 'no_set' }
        }
        foreach ($k in @('stage_root', 'apps_root', 'box_root')) {
            $v = $src.$k
            if (-not (Test-RootPath $v)) { return $null }  # a block names all three
            $r[$k] = $v
        }
    } catch { return $null }
    return $r
}
function Test-Plain([string]$path) {
    if ($path.Length -gt 400 -or $path -notmatch "^[A-Za-z0-9._ ()\[\]+,'&!#@%=~\\:-]+$") { return $false }
    if (($path -split '\\') -contains '..' -or $path -match '\\\\' -or $path.Contains('/')) { return $false }
    if ([IO.Path]::GetFullPath($path) -ne $path) { return $false }
    return $true
}
function Test-NoReparse([string]$path) {
    # every existing component from the drive down: a junction or symlink anywhere would redirect the rule
    $cur = $null
    foreach ($part in ($path -split '\\')) {
        $cur = if ($null -eq $cur) { $part + '\' } else { Join-Path $cur $part }
        $item = Get-Item -LiteralPath $cur -Force -ErrorAction SilentlyContinue
        if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
    }
    return $true
}
function Test-Request($r) {
    if ($r.box -isnot [string] -or $r.box -notmatch '^Cell_(\d{2})$') { return 'bad_box' }
    $nn = $Matches[1]
    if ($r.exe -isnot [string] -or -not (Test-Plain $r.exe)) { return 'bad_path' }
    $roots = Get-Roots $nn
    if ($null -eq $roots -or $roots -eq 'no_roots_file') { return 'bad_roots_config' }
    if ($roots -is [string]) { return 'outside_cell_roots' }
    $esc = @{}; foreach ($k in $roots.Keys) { $esc[$k] = [regex]::Escape($roots[$k]) }
    $ok = $r.exe -match ("^$($esc.box_root)\\Cell_$nn\\[^\\]") -or $r.exe -match ("^$($esc.stage_root)\\[^\\]") -or $r.exe -match ("^$($esc.apps_root)\\[^\\]")
    if (-not $ok) { return 'outside_cell_roots' }
    if (-not (Test-NoReparse $r.exe)) { return 'reparse_point' }
    return $null
}
function Get-NetExc {
    # the admin-written internet allowlist: a list of {box, path}; missing, invalid or too long = NO exception ($null)
    if (-not (Test-Path -LiteralPath $NetExcFile)) { return $null }
    try {
        $j = Get-Content -LiteralPath $NetExcFile -Raw | ConvertFrom-Json
        if ($j -isnot [array]) { $j = @($j) }  # one object, or $null for []: both fail the checks below
        if ($j.Count -gt 8) { return $null }
        foreach ($e in $j) {
            if ($e.box -isnot [string] -or $e.box -notmatch '^Cell_\d{2}$') { return $null }
            if ($e.path -isnot [string] -or $e.path -notmatch '^[C-Z]:\\.+\\[^\\]+\.exe$' -or -not (Test-Plain $e.path)) { return $null }
        }
        return $j
    } catch { return $null }
}
function Test-NetExc($r) {
    # `internet_only` only for a pair this file names: the exact box and the FULL (already validated) path, either as the box
    # sees it (D:\x\y.exe) or as its copy under the box root (<box_root>\Cell_nn\drive\D\x\y.exe)
    $list = Get-NetExc
    if ($null -eq $list) { return 'netexc_not_allowlisted' }
    $roots = Get-Roots $r.box.Substring(5)  # Test-Request already accepted this box's roots
    if ($roots -isnot [hashtable]) { return 'bad_roots_config' }
    foreach ($e in $list) {
        if ($e.box -cne $r.box) { continue }
        $copy = $roots['box_root'] + '\' + $e.box + '\drive\' + $e.path.Substring(0, 1) + $e.path.Substring(2)
        if ($r.exe -ieq $e.path -or $r.exe -ieq $copy) { return $null }
    }
    return 'netexc_not_allowlisted'
}
function Write-Result([string]$id, [bool]$ok, [string]$detail, $box, $exe, [string]$action = 'block') {
    $final = Join-Path $resDir "res-$id.json"
    $tmp = "$final.tmp"
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
    $body = [ordered]@{ id = $id; ok = $ok; detail = $detail; box = $box; exe = $exe; action = $action } | ConvertTo-Json -Compress
    [IO.File]::WriteAllText($tmp, $body, (New-Object Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $tmp -Destination $final -Force
}

# old results are housekeeping: boxd cannot delete from res\
Get-ChildItem -LiteralPath $resDir -Filter 'res-*.json' -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddHours(-1) } | Remove-Item -Force -ErrorAction SilentlyContinue

foreach ($f in @(Get-ChildItem -LiteralPath $reqDir -Filter 'req-*.json' -File -ErrorAction SilentlyContinue)) {
    if ($f.Name -notmatch '^req-([0-9a-f]{16})\.json$') { Remove-Item -LiteralPath $f.FullName -Force -ErrorAction SilentlyContinue; continue }
    $id = $Matches[1]
    $box = $null; $exe = $null; $action = 'block'
    try {
        if ($f.Length -gt 4096 -or ($f.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'bad_request_file' }
        $r = Get-Content -LiteralPath $f.FullName -Raw | ConvertFrom-Json
        if ($r.id -ne $id) { throw 'id_mismatch' }
        $box = $r.box; $exe = $r.exe
        if ($null -ne $r.action) {
            if ($r.action -isnot [string] -or @('block', 'internet_only') -cnotcontains $r.action) { throw 'bad_action' }
            $action = $r.action
        }
        $why = Test-Request $r
        if ($why) { throw $why }
        $extra = @{}  # a HASHTABLE splat binds -InternetOnly by name; an array would pass the string positionally (live bug on the box)
        if ($action -eq 'internet_only') {
            $why = Test-NetExc $r
            if ($why) { throw $why }
            # -InternetOnly (New-CellFirewallRule.ps1): remove this exe's block-all rules, add BLOCK outbound TCP+UDP
            # to the private ranges, -Profile Any on every rule
            $extra = @{ InternetOnly = $true }
        }
        $out = & $Rule -Box $box -ExePath $exe @extra 2>&1 | Out-String  # it throws on any failure ($ErrorActionPreference = Stop)
        Write-Result $id $true ($out.Trim()) $box $exe $action
    } catch {
        Write-Result $id $false ([string]$_.Exception.Message) $box $exe $action
    } finally {
        Remove-Item -LiteralPath $f.FullName -Force -ErrorAction SilentlyContinue
    }
}

# no roots file: every request above was answered bad_roots_config (boxd fails closed), and the task itself fails too,
# so a missing CellFirewall-roots.json is loud in the task history instead of quietly filtering on somebody's D: layout
if (-not (Test-Path -LiteralPath $RootsFile)) {
    [Console]::Error.WriteLine("CellFirewall-helper: no CellFirewall-roots.json next to this script: every request refused. Write it with: python -m plugins.sbie.sbieiso fwroots --config config.json")
    exit 1
}
