# ForceCommand for the boxrpc login (design 12.1). Reads ONE JSON line from stdin, re-checks that it is a JSON
# object whose verb is one of the 13, hands it to boxd over the local named pipe, prints boxd's ONE reply line.
# No shell, no arguments, no environment is trusted: SSH_ORIGINAL_COMMAND is ignored on purpose.
# boxd re-validates every field (plugins/sbie/sbieschema.py is the contract); this script only bounds and relays.
# Anti-squatting (12.11): after connecting, (1) the pipe's OWNER must be the user's SID (first line of boxd.sid,
# admin-written), and (2) SbieApi_QueryProcess must put the pipe server's pid in NO box. It never reads the
# server's image path: boxrpc is a different user and cannot open boxd's process. Anything else = refuse.
# SbieDll.dll is loaded by FULL path (SbieSvc's ImagePath, else the default install dir), never by name:
# it is not on boxrpc's DLL search path (RC7 live log, finding C).
$ErrorActionPreference = 'Stop'
$Verbs = 'status','items','install','launch','procs','kill','ui','act','key','click_xy','shot','playnite_add','reset'
$MaxLine = 4096
$SidPath = '@DATA@\boxd\boxd.sid'
$DefaultSbieDir = 'C:\Program Files\Sandboxie-Plus'

function Fail([string]$why) {
    [Console]::Out.WriteLine((@{ ok = $false; error = 'rpc_failed'; detail = $why } | ConvertTo-Json -Compress))
    exit 1
}

function Get-SbieDll {
    $dir = $DefaultSbieDir
    try {
        $ip = (Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Services\SbieSvc').ImagePath
        if ($ip -match '^\s*"?([^"]+)\\SbieSvc\.exe') { $dir = $Matches[1] }
    } catch { }
    $dll = Join-Path $dir 'SbieDll.dll'
    if (-not (Test-Path -LiteralPath $dll)) { Fail 'no SbieDll' }
    return $dll
}

$NativeSource = @'
[DllImport("kernel32.dll", SetLastError=true)] public static extern bool GetNamedPipeServerProcessId(IntPtr pipe, out uint pid);
[DllImport(@"__SBIEDLL__", CharSet=CharSet.Unicode)] public static extern int SbieApi_QueryProcess(IntPtr pid, System.Text.StringBuilder box, System.Text.StringBuilder image, System.Text.StringBuilder sid, out uint session);
'@

try {
    # ONE line, read a character at a time and bounded BEFORE it is kept (a ReadLine() would buffer any size).
    # Whatever follows the first line is never read. rpc.cmd hands over stdin untouched.
    $sb = New-Object System.Text.StringBuilder
    $in = [Console]::In
    while (($c = $in.Read()) -ge 0 -and $c -ne 10) {
        if ($c -ne 13) { [void]$sb.Append([char]$c) }
        if ($sb.Length -gt $MaxLine) { Fail 'bad line' }
    }
    $line = $sb.ToString()
    if ($line.Length -eq 0) { Fail 'bad line' }
    $req = $line | ConvertFrom-Json
    if ($null -eq $req -or $Verbs -notcontains $req.verb) { Fail 'unknown verb' }
    Add-Type -Namespace Boxd -Name Native -MemberDefinition $NativeSource.Replace('__SBIEDLL__', (Get-SbieDll))
    $pipe = New-Object System.IO.Pipes.NamedPipeClientStream('.', '@PIPE@', [System.IO.Pipes.PipeDirection]::InOut)
    $pipe.Connect(3000)
    [uint32]$spid = 0
    if (-not [Boxd.Native]::GetNamedPipeServerProcessId($pipe.SafePipeHandle.DangerousGetHandle(), [ref]$spid)) { Fail 'server pid' }
    $want = (Get-Content -LiteralPath $SidPath -TotalCount 1).Trim()
    $owner = $pipe.GetAccessControl().GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    if ($owner -ne $want) { Fail 'server owner' }
    $b = New-Object System.Text.StringBuilder 34; $i = New-Object System.Text.StringBuilder 96; $s = New-Object System.Text.StringBuilder 96; [uint32]$ss = 0
    $rc = [Boxd.Native]::SbieApi_QueryProcess([IntPtr]$spid, $b, $i, $s, [ref]$ss)
    if ($rc -ne 0 -and $rc -ne -1073741813) { Fail 'server query' }   # -1073741813 = 0xC000000B: in no box
    if ($rc -eq 0 -and $b.Length -gt 0) { Fail 'server boxed' }
    $w = New-Object System.IO.StreamWriter($pipe)
    $w.AutoFlush = $true
    $r = New-Object System.IO.StreamReader($pipe)
    $w.WriteLine($line)
    [Console]::Out.WriteLine($r.ReadLine())
} catch {
    Fail ('pipe: ' + $_.Exception.GetType().Name)
}
