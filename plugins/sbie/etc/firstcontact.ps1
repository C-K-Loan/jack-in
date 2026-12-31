# Runs INSIDE Windows Sandbox (no network, stage mapped read-only at C:\In, this folder at C:\Guest, results to
# C:\Out\report.json). Snapshot services/drivers/tasks/autoruns, run the installer from C:\Guest\argv.json (a JSON array,
# first element = the exe) with a 10 min cap, snapshot again, write ONE report, then end (boxd closes the sandbox).
# The report is a HEURISTIC: malware in the same guest could lie in it, so boxd treats `clean` as "nothing alarming", never as proof (design 12.9, PR body).
$ErrorActionPreference = 'Continue'
# Windows Sandbox's OWN late starters, known by FULL PATH PATTERN (-like) and only counted as harmless when the file is
# also validly Authenticode-signed by O=Microsoft Corporation. Extend only from real WSB runs (read `survivor_paths` of a
# first_contact_dirty answer); never add a LOLBin (rundll32, powershell, mshta, regsvr32, schtasks...) here.
$WsbLateStarters = @(
    'C:\Users\WDAGUtilityAccount\AppData\Local\Microsoft\OneDrive\*',
    'C:\ProgramData\Microsoft\Windows Defender\Platform\*\MsMpEng.exe',
    'C:\ProgramData\Microsoft\Windows Defender\Platform\*\NisSrv.exe',
    'C:\ProgramData\Microsoft\Windows Defender\Platform\*\MpDefenderCoreService.exe',
    'C:\Program Files (x86)\Microsoft\EdgeUpdate\*',
    'C:\Program Files\Common Files\microsoft shared\ink\TabTip.exe'
)
$nonce = (Get-Content C:\Guest\nonce.txt -TotalCount 1).Trim()
# Windows PowerShell 5.1 emits a JSON array as ONE pipeline object, so wrapping that pipeline in an array operator is a one-item array
# holding the whole argv and Start-Process dies with 'Cannot convert ... to System.String (FilePath)' (RC12 live log W2-S).
# Assign first, then COPY item by item (foreach enumerates the array on 5.1 and 7 alike).
$argvRaw = Get-Content C:\Guest\argv.json -Raw | ConvertFrom-Json
$argv = @()
foreach ($item in $argvRaw) { $argv += [string]$item }
function Snap {
    @{
        svc = @(Get-CimInstance Win32_Service | ForEach-Object { $_.Name })
        drv = @(Get-CimInstance Win32_SystemDriver | ForEach-Object { $_.Name })
        task = @(Get-ScheduledTask | ForEach-Object { $_.TaskPath + $_.TaskName })
        run = @('HKLM:\Software\Microsoft\Windows\CurrentVersion\Run', 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' |
            ForEach-Object { (Get-ItemProperty $_ -ErrorAction SilentlyContinue).PSObject.Properties.Name })
    }
}
$a = Snap
# Archive case: the argv is the pinned 7-Zip (C:\SevenZip, read-only) extracting to C:\Out\x; a marker file
# C:\Guest\nostdin means stdin is an empty file, so 7-Zip can never wait for a password.
$sp = @{ FilePath = $argv[0]; PassThru = $true; ErrorAction = 'Stop' }
if ($argv.Count -gt 1) { $sp.ArgumentList = @($argv | Select-Object -Skip 1) }
if (Test-Path C:\Guest\nostdin) { $sp.RedirectStandardInput = 'C:\Guest\nostdin' }
# A start that fails (bad path, not an exe) must say so: exit_code stays null and start_failed is true, which boxd
# reports as `start_failed` (RC7 live log I: $p was $null, the report claimed a clean run with survivors 1).
$p = $null
$startError = ''
try { $p = Start-Process @sp } catch { $startError = [string]$_.Exception.Message }
$timedOut = $false
if ($p) {
    # the installer/extraction limit: boxd writes seconds into C:\Guest\limit.txt (it grows with the item's size);
    # no file or a value outside 60..14400 = the old 10 minutes
    $limitS = 600
    if (Test-Path C:\Guest\limit.txt) {
        try { $n = [int](Get-Content C:\Guest\limit.txt -TotalCount 1); if ($n -ge 60 -and $n -le 14400) { $limitS = $n } } catch { }
    }
    $timedOut = -not $p.WaitForExit($limitS * 1000)
    if ($timedOut) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
}
$b = Snap
function New-Items($x, $y) { @($y | Where-Object { $x -notcontains $_ } | Select-Object -First 100) }
# Survivors: (a) any still-running DESCENDANT of the item (Win32_Process ParentProcessId walk from its pid; C:\Windows paths
# count, that is where the LOLBins live) and (b) any other process started after the item with a C:\ path outside
# C:\Windows, unless it is a known WSB late starter (allowlist above: path pattern AND a valid Microsoft signature).
function Test-MsSigned($path) {
    $sig = Get-AuthenticodeSignature -LiteralPath $path -ErrorAction SilentlyContinue
    [bool]($sig -and $sig.Status -eq 'Valid' -and $sig.SignerCertificate -and $sig.SignerCertificate.Subject -match '(^|, )O=Microsoft Corporation(,|$)')
}
function Test-LateStarter($path) {
    foreach ($pat in $WsbLateStarters) { if ($path -like $pat) { return (Test-MsSigned $path) } }
    $false
}
# A console program (7z, setup, a .bat) leaves its console host conhost.exe tearing down a moment after it exits, so the
# scan SETTLES first (below). Whatever is alive in the FINAL scan counts, with one narrow exception: the exact
# C:\Windows\System32\conhost.exe with a valid Microsoft signature whose console client is gone (no living child, parent
# dead or a reused pid) is an orphan; it is listed as 'ignored: orphan conhost' and does not count. Every other
# descendant counts whatever its path, and a conhost that still has a living client counts too.
function Test-OrphanConhost($c, $all) {
    if ($c.ExecutablePath -ne 'C:\Windows\System32\conhost.exe') { return $false }
    if (-not (Test-MsSigned $c.ExecutablePath)) { return $false }
    if ($all | Where-Object { $_.ParentProcessId -eq $c.ProcessId -and $_.ProcessId -ne $c.ProcessId }) { return $false }
    $par = $all | Where-Object { $_.ProcessId -eq $c.ParentProcessId } | Select-Object -First 1
    -not ($par -and $par.CreationDate -le $c.CreationDate)
}
function Get-Survivors($p) {
    $r = @{ left = 0; paths = @(); ignored = @(); pids = @() }
    $all = @(Get-CimInstance Win32_Process)
    $kin = @{}
    $todo = @($p.Id)
    while ($todo.Count -gt 0) {
        $cur = $todo[0]
        $todo = @($todo | Select-Object -Skip 1)
        foreach ($c in ($all | Where-Object { $_.ParentProcessId -eq $cur })) {
            if (-not $kin.ContainsKey([int]$c.ProcessId) -and [int]$c.ProcessId -ne $p.Id) {
                $kin[[int]$c.ProcessId] = $true
                $todo += [int]$c.ProcessId
                $what = $(if ($c.ExecutablePath) { $c.ExecutablePath } else { $c.Name })
                if (Test-OrphanConhost $c $all) { $r.ignored += ('ignored: orphan conhost ' + $what); continue }
                $r.left++
                $r.pids += [int]$c.ProcessId
                $r.paths += ('descendant: ' + $what)
            }
        }
    }
    foreach ($q in @(Get-Process | Where-Object { $_.Path -and $_.Path -like 'C:\*' -and $_.StartTime -gt $p.StartTime -and $_.Id -ne $p.Id -and $_.Path -notlike 'C:\Windows\*' -and -not $kin.ContainsKey([int]$_.Id) })) {
        if (-not (Test-LateStarter $q.Path)) { $r.left++; $r.pids += [int]$q.Id; $r.paths += ('started after: ' + $q.Path) }
    }
    $r
}
$left = 0
$survivorPaths = @()
if ($p) {
    # Settle: re-scan every second for up to 10 s until nothing counts or the same processes count twice in a row;
    # only the FINAL scan is reported.
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $prevKey = $null
    while ($true) {
        $sv = Get-Survivors $p
        $key = (@($sv.pids | Sort-Object) -join ',')
        if ($sv.left -eq 0 -or $key -eq $prevKey -or $clock.Elapsed.TotalSeconds -ge 10) { break }
        $prevKey = $key
        Start-Sleep -Seconds 1
    }
    $left = $sv.left
    $survivorPaths = @($sv.paths) + @($sv.ignored)
}
$det = @(Get-MpThreatDetection -ErrorAction SilentlyContinue).Count
$exit = 'null'
if ($timedOut) { $exit = '-1' } elseif ($p) { $exit = [string][int]$p.ExitCode }
# The report is assembled by hand: Windows PowerShell 5.1 serializes an EMPTY list as {} (RC7 live log J) and a
# one-item list as a bare string, and boxd's parser wants real JSON arrays. Js/Jl always give "text" and [..].
function Js($t) { ConvertTo-Json -InputObject ([string]$t) -Compress }
# (@($null) is ONE null item, so empty input is filtered out first, or a clean run would list "".)
function Jl($l) { '[' + ((@($l | Where-Object { $null -ne $_ }) | ForEach-Object { Js $_ }) -join ',') + ']' }
function Jb($v) { if ($v) { 'true' } else { 'false' } }
$json = '{"nonce":' + (Js $nonce) + ',"exit_code":' + $exit + ',"timed_out":' + (Jb $timedOut) +
    ',"start_failed":' + (Jb (-not $p)) + ',"start_error":' + (Js $startError) +
    ',"new_services":' + (Jl (New-Items $a.svc $b.svc)) + ',"new_drivers":' + (Jl (New-Items $a.drv $b.drv)) +
    ',"new_tasks":' + (Jl (New-Items $a.task $b.task)) + ',"autoruns":' + (Jl (New-Items $a.run $b.run)) +
    ',"net_attempts":0,"defender_detections":' + [int]$det + ',"survivors":' + [int]$left +
    ',"survivor_paths":' + (Jl ($survivorPaths | Select-Object -First 20)) + '}'
Set-Content -Path C:\Out\report.json -Value $json -Encoding UTF8
# No Stop-Computer: shutting the guest down left the host's 'connection to the sandbox was lost 0x80072746' window
# open and blocked the next run (RC7 log K). The script just ends; boxd reads the report and closes the sandbox.
