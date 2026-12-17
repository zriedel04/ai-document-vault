<#
.SYNOPSIS
    Install, run, stop and develop AI Document Vault on Windows.

.DESCRIPTION
    .\vault.ps1 install   Sync the Python packages from the lock file, install the frontend
                          packages and build the frontend.
    .\vault.ps1 run       Start the server in the background and open the app in the browser.
    .\vault.ps1 stop      Stop the server that "run" started: ask it to shut down cleanly (running
                          jobs get their bounded wait), and end it only if it has not exited
                          within 30 seconds, or cannot be asked; it then says so.
    .\vault.ps1 dev       Start the server in the background and the Vite dev server in this
                          window; the server stops when the dev server does.
    .\vault.ps1 check     Check the vault without changing it: SQLite's integrity and foreign
                          key checks, every blob re-hashed, and the database compared with the
                          blob store. Prints counts and content hashes, never file names. Exits
                          with 1 if it finds a problem. It can run while the server runs.
    .\vault.ps1 backup -To <folder>
                          Snapshot the database, copy the original files that are not yet
                          in the backup folder and remove old snapshots (the newest of each
                          of the last 14 days and 12 months are kept). Safe while the app runs.
    .\vault.ps1 restore -From <snapshot> -To <folder>
                          Restore a snapshot (<backup folder>\snapshots\<time>, or the backup
                          folder for its latest one) into a new, empty vault folder: the
                          database, every original file checked against its hash, the token and
                          the settings. It never writes over a vault.
    .\vault.ps1 export -To <folder> [-IncludeTrash] [-Layout folder|collection]
                          Write every document's original into a new or empty folder, in the
                          folders it was imported from (or by collection, with -Layout
                          collection), with manifest.json and manifest.csv. Documents in the
                          trash are left out unless -IncludeTrash is given.

    -NoBrowser            Do not open the browser (run and dev).
    -To <folder>          The backup folder (backup) or export folder (export), outside the
                          vault folder; the new vault folder (restore).
    -From <folder>        The snapshot, or the backup folder, to restore from (restore).
    -IncludeTrash         Also export the documents in the trash (export).
    -Layout <layout>      How the export lays out the originals (export): folder (the default),
                          in the folders they were imported from; or collection, one copy in
                          each collection's folder under Collections, and the documents in no
                          collection under Unfiled in the folders they were imported from.

    The settings come from backend\config.toml (copy config.example.toml there and set the vault
    folder) or from the file named by the AIVAULT_CONFIG environment variable.

    The token the app needs (ADR 0016) is read from the vault folder and handed to the page in the
    address fragment. It is never printed. It is visible to local programs for a moment as part of
    the browser's command line, a limit that ADR 0016 accepts. The browser is opened only once the
    server (or, for dev, Vite) answers with the random launch id it was started with, so the token
    never goes to another program that holds the port.

    Works in Windows PowerShell 5.1 and PowerShell 7.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('install', 'run', 'stop', 'dev', 'check', 'backup', 'restore', 'export')]
    [string]$Command,

    [switch]$NoBrowser,

    [string]$To,

    [string]$From,

    [switch]$IncludeTrash,

    # Checked by Invoke-Export with a fixed message (ValidateSet would repeat the typed value).
    [string]$Layout
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
# Whether -Layout was given at all, so that an empty value is refused rather than taken as none.
$script:LayoutGiven = $PSBoundParameters.ContainsKey('Layout')

$script:Root = $PSScriptRoot
$script:BackendDir = Join-Path $script:Root 'backend'
$script:FrontendDir = Join-Path $script:Root 'frontend'
# Where the launcher keeps its own state. Nothing in it is private: a process id and the server's
# own logs, which the backend writes without document content. The folder is git-ignored.
$script:RunDir = Join-Path $script:Root '.run'
$script:RecordFile = Join-Path $script:RunDir 'server.json'
$script:DevPort = 5173
# How long the server may take to start before the launcher gives up on it. The first start of an
# existing vault checks the access list of every file below it, which the backend allows 15 minutes
# (TREE_TIMEOUT_SECONDS in backend/src/vault/storage/acl.py), before its other checks and the
# database migration. A server that exits is noticed at once; this only bounds one that hangs.
# A backend test keeps this above the backend's own bound.
$script:StartupMinutes = 20
# How long "stop" waits for the server to exit after asking it to shut down, before it ends the
# process instead. The server lets open requests finish for 5 seconds (SHUTDOWN_GRACE_SECONDS in
# backend/src/vault/__main__.py) and then gives running jobs 10 (WORKER_STOP_SECONDS in
# backend/src/vault/main.py). A backend test keeps this above the two together.
$script:StopSeconds = 30

# \A and \z, not ^ and $: in .NET (as in Python) $ also matches before a trailing newline.
$script:TokenShape = '\A[A-Za-z0-9_-]{32,128}\z'
# The environment variable that carries a start's launch id to the server and to Vite; see
# backend/src/vault/api/health.py and frontend/vite.config.ts.
$script:LaunchVariable = 'VAULT_LAUNCH_ID'
# The environment variable that carries the backup folder to the backend; see
# backend/src/vault/backup.py.
$script:BackupVariable = 'VAULT_BACKUP_TO'
# The environment variables that carry the snapshot and the new vault folder to the backend; see
# backend/src/vault/restore.py.
$script:RestoreFromVariable = 'VAULT_RESTORE_FROM'
$script:RestoreToVariable = 'VAULT_RESTORE_TO'
# The environment variable that carries the export folder; see backend/src/vault/export.py.
$script:ExportVariable = 'VAULT_EXPORT_TO'
# The export layouts the backend writes (LAYOUTS in backend/src/vault/storage/export.py).
$script:ExportLayouts = @('folder', 'collection')


function Test-TokenShape {
    param([AllowNull()][object]$Token)
    return ($Token -is [string]) -and ($Token -match $script:TokenShape)
}

function Get-AppAddress {
    <# The address the browser opens: the token goes in the fragment, which is never sent to a
       server (ADR 0016). The value is never echoed if it is wrong. #>
    param(
        [Parameter(Mandatory)][string]$HostName,
        [Parameter(Mandatory)][int]$Port,
        [Parameter(Mandatory)][string]$Token
    )
    if (-not (Test-TokenShape $Token)) {
        throw 'the token is not in the expected shape; delete the file local-token in the vault folder to create a new one'
    }
    if ($HostName.Contains(':')) { $HostName = "[$HostName]" }
    return "http://${HostName}:${Port}/#token=${Token}"
}

function Get-BackendPython {
    $python = Join-Path $script:BackendDir '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'the backend is not installed yet; run .\vault.ps1 install first'
    }
    return $python
}

function Assert-Tool {
    param([string]$Name, [string]$Hint)
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "$Name is not installed. $Hint"
    }
}

function Invoke-Native {
    <# Run a program in a folder and stop if it fails. #>
    param([string]$File, [string[]]$Arguments, [string]$WorkingDirectory)
    Push-Location -LiteralPath $WorkingDirectory
    try {
        & $File @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "$File $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }
}

function Get-VaultFacts {
    <# Ask the backend itself where the vault is and which port it uses, so the launcher never
       parses config.toml and cannot disagree with the server about either. #>
    $python = Get-BackendPython
    $code = @'
import json
from vault.core.config import load_settings

settings = load_settings()
# ensure_ascii: a path with an accented letter reaches PowerShell as \u00e9, not as bytes that
# the console code page would decode wrongly.
print(json.dumps({
    "vault": None if settings.vault.path is None else str(settings.vault.path),
    "host": settings.server.host,
    "port": settings.server.port,
}, ensure_ascii=True))
'@
    Push-Location -LiteralPath $script:BackendDir
    try {
        $lines = @($code | & $python -)
        if ($LASTEXITCODE -ne 0) {
            throw 'the settings could not be read (see the message above); check backend\config.toml or AIVAULT_CONFIG'
        }
    }
    finally {
        Pop-Location
    }
    $facts = $lines[-1] | ConvertFrom-Json
    if (-not $facts.vault) {
        throw 'no vault folder is set: copy config.example.toml to backend\config.toml and set vault.path (or point AIVAULT_CONFIG at your file)'
    }
    return $facts
}

function Read-Token {
    param([Parameter(Mandatory)][string]$VaultFolder)
    $file = Join-Path $VaultFolder 'local-token'
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw 'the token file local-token is not in the vault folder; the server creates it when it starts'
    }
    $token = (Get-Content -LiteralPath $file -Raw).Trim()
    if (-not (Test-TokenShape $token)) {
        throw 'the file local-token does not hold a token; delete it and start the server again to create a new one'
    }
    return $token
}

function Get-StartStamp {
    <# The start time as a number of ticks. Not a date string: PowerShell 7 turns a date-like
       string into a date when it reads JSON, which would then never compare equal. #>
    param([System.Diagnostics.Process]$Process)
    return [int64]$Process.StartTime.ToUniversalTime().Ticks
}

function Write-TextFile {
    <# UTF-8 without a byte order mark, in both editions. The record holds the vault folder, and
       Windows folder names are not always ASCII (an accented letter in a user name): "-Encoding ASCII" writes a
       "?" for each such letter, and Windows PowerShell 5.1 reads a file without a mark as the
       ANSI code page, so the record is read back with Read-TextFile. The path is absolute, as
       .NET resolves a relative one against the process folder, not the PowerShell location. #>
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string]$Text)
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

function Read-TextFile {
    param([Parameter(Mandatory)][string]$Path)
    return [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
}

function Write-Record {
    <# Remember the server: its process id and start time, and the settings it was started with, so
       a later "run" talks to the server that is up and not to whatever the settings say now. #>
    param([System.Diagnostics.Process]$Process, [object]$Facts, [string]$Launch)
    New-Item -ItemType Directory -Force -Path $script:RunDir | Out-Null
    # The launch id lets "stop" prove that the server on the address is this process before it
    # sends the token there. It is not a secret: /api/health gives it to anyone who asks.
    $record = [ordered]@{
        pid     = $Process.Id
        started = (Get-StartStamp $Process)
        host    = [string]$Facts.host
        port    = [int]$Facts.port
        vault   = [string]$Facts.vault
        launch  = $Launch
    }
    Write-TextFile $script:RecordFile ($record | ConvertTo-Json)
}

function Remove-Record {
    <# Forget the server. Given a process, only if the record still names that process (and that
       start time, when it is known): "stop" can end the server of a "dev" that is still open, and
       a later "run" then starts another and writes its record, which dev must not remove when it
       closes, or that server would run where "stop" cannot find it. #>
    param([object]$Process, [object]$Started)
    if ($null -ne $Process) {
        try {
            $record = Read-TextFile $script:RecordFile | ConvertFrom-Json
            $mine = ([int]$record.pid -eq [int]$Process.Id) -and
                (($null -eq $Started) -or ([int64]$record.started -eq [int64]$Started))
        }
        catch {
            return   # no record, or one that Get-RunningServer will clear
        }
        if (-not $mine) { return }
    }
    Remove-Item -LiteralPath $script:RecordFile -Force -ErrorAction SilentlyContinue
}

function Get-RunningServer {
    <# The server the last "run" started, or $null: its Process, the settings it was started with
       (Host, Port and Vault) and its launch id (Launch), each $null if the record lacks it or holds
       something unusable. The record holds the process id
       and its start time, so a process that only reuses the number is never taken for the server.
       A record that cannot be read, or that names a process that has ended, is removed. #>
    if (-not (Test-Path -LiteralPath $script:RecordFile -PathType Leaf)) { return $null }
    try {
        $record = Read-TextFile $script:RecordFile | ConvertFrom-Json
        $process = Get-Process -Id ([int]$record.pid) -ErrorAction Stop
        if ((Get-StartStamp $process) -eq [int64]$record.started) {
            $names = @($record.PSObject.Properties.Name)
            $recordedHost = $null
            $recordedPort = $null
            $recordedVault = $null
            $recordedLaunch = $null
            if (($names -contains 'host') -and ($record.host -is [string]) -and $record.host) {
                $recordedHost = $record.host
            }
            if (($names -contains 'port') -and ($record.port -is [ValueType]) -and ($record.port -isnot [bool]) -and ([int]$record.port -ge 1) -and ([int]$record.port -le 65535)) {
                $recordedPort = [int]$record.port
            }
            if (($names -contains 'vault') -and ($record.vault -is [string]) -and $record.vault) {
                $recordedVault = $record.vault
            }
            if (($names -contains 'launch') -and (Test-TokenShape $record.launch)) {
                $recordedLaunch = $record.launch
            }
            return [pscustomobject]@{
                Process = $process
                Host    = $recordedHost
                Port    = $recordedPort
                Vault   = $recordedVault
                Launch  = $recordedLaunch
            }
        }
    }
    catch {
        # unreadable, or no such process: stale either way
    }
    Remove-Record
    return $null
}

function Test-PortInUse {
    <# True if something accepts connections on the address. The server's own readiness check
       is "something answers /api/health", which another copy of the app on the same port would
       satisfy for a child that is about to fail to bind, so a taken port is refused before
       anything is started. (A wildcard address cannot be connected to, so it is probed on
       loopback.) A probe that cannot run counts as free: the start-up then reports what it finds. #>
    param([Parameter(Mandatory)][string]$HostName, [Parameter(Mandatory)][int]$Port)
    if ($HostName -eq '0.0.0.0') { $HostName = '127.0.0.1' }
    if ($HostName -eq '::') { $HostName = '::1' }
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $pending = $client.BeginConnect($HostName, $Port, $null, $null)
        if (-not $pending.AsyncWaitHandle.WaitOne(2000)) { return $false }
        try {
            $client.EndConnect($pending)
            return $true
        }
        catch {
            return $false   # refused: nothing listens
        }
    }
    catch {
        return $false
    }
    finally {
        $client.Close()
    }
}

function Get-LockName {
    <# One lock per checkout (its state folder), so two copies of the app are not made to wait
       for each other. The name is a hash because a mutex name cannot hold backslashes. #>
    $hash = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $hash.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($script:RunDir.ToLowerInvariant()))
    }
    finally {
        $hash.Dispose()
    }
    return 'Local\AIVaultLauncher-' + ([BitConverter]::ToString($bytes) -replace '-', '').Substring(0, 32)
}

function Invoke-Locked {
    <# Run a block while holding the launcher's lock. Two commands started together would both
       see "no server", both start one, and the one that fails to bind would delete the record of
       the one that works, leaving a server that "stop" cannot find. A holder that was killed
       leaves the lock abandoned, which the next command simply takes over. #>
    param([Parameter(Mandatory)][scriptblock]$Body, [int]$WaitSeconds = 120)
    $mutex = New-Object System.Threading.Mutex($false, (Get-LockName))
    $held = $false
    try {
        try {
            $held = $mutex.WaitOne([TimeSpan]::FromSeconds($WaitSeconds))
        }
        catch [System.Threading.AbandonedMutexException] {
            $held = $true
        }
        if (-not $held) {
            throw 'another vault.ps1 command is still starting or stopping the server; wait for it to finish and try again'
        }
        & $Body
    }
    finally {
        if ($held) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

function New-LaunchId {
    <# 32 random bytes as base64url (43 characters, the token's alphabet). #>
    $bytes = New-Object byte[] 32
    $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $random.GetBytes($bytes)
    }
    finally {
        $random.Dispose()
    }
    return ([Convert]::ToBase64String($bytes).TrimEnd('=') -replace '\+', '-' -replace '/', '_')
}

function Start-WithLaunchId {
    <# Run a block that starts a process with the launch id in its environment, and take the id
       out of this process's environment again afterwards, whatever happens. #>
    param([Parameter(Mandatory)][string]$Launch, [Parameter(Mandatory)][scriptblock]$Body)
    $previous = [Environment]::GetEnvironmentVariable($script:LaunchVariable, 'Process')
    [Environment]::SetEnvironmentVariable($script:LaunchVariable, $Launch, 'Process')
    try {
        & $Body
    }
    finally {
        # [NullString]: PowerShell passes $null to a string parameter as "", and PowerShell 7's
        # .NET then keeps the variable, empty, instead of removing it.
        if ($null -eq $previous) {
            [Environment]::SetEnvironmentVariable($script:LaunchVariable, [NullString]::Value, 'Process')
        }
        else {
            [Environment]::SetEnvironmentVariable($script:LaunchVariable, $previous, 'Process')
        }
    }
}

function Wait-Launch {
    <# Wait until the address answers with the launch id the process was started with. "Something
       answers" is not enough: the port is checked before the process starts, but another program
       (another Windows account's, too) can take it while the process is still starting, which for
       the server can be many minutes, and the browser would then hand it the vault's token. No
       other program can read the environment of the process started here, so the id proves
       which one answered. #>
    param(
        [Parameter(Mandatory)][string]$Url,
        [Parameter(Mandatory)][string]$Launch,
        [Parameter(Mandatory)][object]$Process,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Hint,
        [Parameter(Mandatory)][double]$Minutes,
        [string]$SlowNote
    )
    $began = Get-Date
    $deadline = $began.AddMinutes($Minutes)
    $told = $false
    while ($true) {
        if ($Process.HasExited) {
            throw "the $Name stopped while starting; $Hint"
        }
        $body = $null
        try {
            $answer = Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 2
            if ($answer.StatusCode -eq 200) {
                $body = $answer.Content
                if ($body -is [byte[]]) { $body = [System.Text.Encoding]::UTF8.GetString($body) }
            }
        }
        catch {
            # not listening yet
        }
        if ($null -ne $body) {
            $id = $null
            try {
                $id = ([string]$body | ConvertFrom-Json).launch
            }
            catch {
                # not JSON, or no launch id in it
            }
            if (($id -is [string]) -and ($id -ceq $Launch)) { return }
            throw "another program answers on the $Name's address, which it took while the $Name was starting; the browser was not opened and the $Name is stopped"
        }
        if ((Get-Date) -gt $deadline) {
            throw "the $Name did not answer within $Minutes minutes; $Hint"
        }
        if ($SlowNote -and -not $told -and ((Get-Date) - $began).TotalSeconds -gt 10) {
            Write-Host $SlowNote
            $told = $true
        }
        Start-Sleep -Milliseconds 500
    }
}

function Start-Backend {
    <# Start the server hidden, remember it and wait until it answers with its launch id. #>
    param([Parameter(Mandatory)][object]$Facts)
    $HostName = [string]$Facts.host
    $Port = [int]$Facts.port
    if (Test-PortInUse $HostName $Port) {
        throw "something already answers on ${HostName}:${Port} (another copy of the app, or another program); stop it, or set another server.port, before starting the server"
    }
    $python = Get-BackendPython
    New-Item -ItemType Directory -Force -Path $script:RunDir | Out-Null
    $launch = New-LaunchId
    $process = Start-WithLaunchId $launch {
        Start-Process -FilePath $python -ArgumentList @('-m', 'vault') `
            -WorkingDirectory $script:BackendDir -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput (Join-Path $script:RunDir 'server.out.log') `
            -RedirectStandardError (Join-Path $script:RunDir 'server.err.log')
    }
    # Whatever stops start-up from completing (a record that cannot be written, a server that
    # exits or never answers, Ctrl+C) must not leave a server running that "stop" cannot find.
    $ready = $false
    try {
        Write-Record $process $Facts $launch
        $url = "http://${HostName}:${Port}/api/health"
        if ($HostName.Contains(':')) { $url = "http://[${HostName}]:${Port}/api/health" }
        Wait-Launch -Url $url -Launch $launch -Process $process -Name 'server' `
            -Hint 'see .run\server.err.log' -Minutes $script:StartupMinutes `
            -SlowNote 'Still starting. The first start of a large vault checks the access list of every file in it, which can take several minutes.'
        $ready = $true
        return $process
    }
    finally {
        if (-not $ready) {
            try {
                Stop-Backend $process
            }
            catch {
                # The start-up error keeps travelling; this says why the server is still there.
                [Console]::Error.WriteLine("vault: $($_.Exception.Message)")
            }
        }
    }
}

function Stop-Backend {
    <# End the server and forget it. The record stays if the process could not be ended, so
       that "stop" can be tried again and the launcher never reports a server that is still
       holding the port as stopped. #>
    param([Parameter(Mandatory)][object]$Process, [object]$Started)
    if ($null -eq $Started) {
        # Read before the process is ended; an ended one may no longer say when it started.
        try { $Started = Get-StartStamp $Process } catch { $Started = $null }
    }
    if (-not $Process.HasExited) {
        try {
            Stop-Process -Id $Process.Id -Force -ErrorAction Stop
        }
        catch {
            # It may have ended on its own just now; otherwise it was refused.
            if (-not $Process.HasExited) {
                throw 'the server could not be stopped (access was refused, or it keeps running); its record is kept, so run .\vault.ps1 stop to try again'
            }
        }
        if (-not $Process.WaitForExit(10000)) {
            throw 'the server did not exit within 10 seconds; its record is kept, so run .\vault.ps1 stop to try again'
        }
    }
    Remove-Record -Process $Process -Started $Started
}

function Get-ServerBase {
    <# http://host:port, as the browser and the server's Origin check spell it. #>
    param([Parameter(Mandatory)][string]$HostName, [Parameter(Mandatory)][int]$Port)
    if ($HostName.Contains(':')) { return "http://[${HostName}]:${Port}" }
    return "http://${HostName}:${Port}"
}

function Invoke-LocalRequest {
    <# One HTTP request to the server: no proxy (the system's proxy must never receive the token),
       no redirect, no kept connection, a timeout, and the answer decoded as UTF-8 whatever the
       console's code page. Returns the status code and the body; an error status is an answer,
       not an exception. Throws only when nothing answered. #>
    param(
        [Parameter(Mandatory)][string]$Method,
        [Parameter(Mandatory)][string]$Url,
        [hashtable]$Headers = @{},
        [int]$TimeoutSeconds = 5
    )
    $request = [System.Net.WebRequest]::Create($Url)
    $request.Method = $Method
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.KeepAlive = $false
    $request.Timeout = $TimeoutSeconds * 1000
    $request.ReadWriteTimeout = $TimeoutSeconds * 1000
    foreach ($name in $Headers.Keys) { $request.Headers[$name] = [string]$Headers[$name] }
    if ($Method -ne 'GET') { $request.ContentLength = 0 }
    $response = $null
    try {
        $response = $request.GetResponse()
    }
    catch {
        # A 4xx or 5xx arrives as a WebException that carries the response; PowerShell may wrap it.
        $inner = $_.Exception
        while (($null -ne $inner) -and -not ($inner -is [System.Net.WebException])) { $inner = $inner.InnerException }
        if (($null -eq $inner) -or ($null -eq $inner.Response)) { throw 'nothing answered' }
        $response = $inner.Response
    }
    try {
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream(), (New-Object System.Text.UTF8Encoding($false)))
        try { $body = $reader.ReadToEnd() } finally { $reader.Dispose() }
        return [pscustomobject]@{ Status = [int]$response.StatusCode; Body = $body }
    }
    finally {
        $response.Close()
    }
}

function Request-Shutdown {
    <# Ask the server on the recorded address to shut down. Returns $null when it took the request,
       or why it was not asked, in fixed text that never holds the token or the vault folder.
       The token goes only to the process that was started: /api/health must first answer with
       the launch id in the record, which no other program can know (see Wait-Launch). Between
       that answer and the request the server holds the port, so no other program can take it. #>
    param([Parameter(Mandatory)][object]$Running)
    if (-not ($Running.Launch -and $Running.Host -and $Running.Port -and $Running.Vault)) {
        return 'its record does not say how to reach it (an older launcher started it)'
    }
    $base = Get-ServerBase $Running.Host $Running.Port
    try {
        $answer = Invoke-LocalRequest -Method 'GET' -Url "$base/api/health"
    }
    catch {
        return 'it does not answer on its address'
    }
    $id = $null
    if ($answer.Status -eq 200) {
        try { $id = ([string]$answer.Body | ConvertFrom-Json).launch } catch { $id = $null }
    }
    if (-not (($id -is [string]) -and ($id -ceq $Running.Launch))) {
        return 'another program answers on its address'
    }
    try {
        $token = Read-Token $Running.Vault
    }
    catch {
        return 'the token could not be read from the vault folder'
    }
    try {
        $answer = Invoke-LocalRequest -Method 'POST' -Url "$base/api/shutdown" -Headers @{
            Authorization = "Bearer $token"
            Origin        = $base
        }
    }
    catch {
        return 'the shutdown request got no answer'
    }
    if ($answer.Status -ne 202) {
        return "the shutdown request was refused (HTTP $($answer.Status))"
    }
    return $null
}

function Stop-Server {
    <# Stop a recorded server cleanly: ask it to shut down (its running jobs get their bounded
       wait) and wait up to -Seconds for the process to exit. If it cannot be asked, or does not
       exit in time, say so and end it (Stop-Backend). Returns $true for a clean stop and $false
       for a forced one. The record is removed only once the process has exited, and only if it
       still names it; Stop-Backend throws and keeps it if the process cannot be ended. The caller
       holds the lock. #>
    param([Parameter(Mandatory)][object]$Running, [double]$Seconds = $script:StopSeconds)
    $process = $Running.Process
    # Read before the process is asked to end; an ended one may no longer say when it started.
    try { $started = Get-StartStamp $process } catch { $started = $null }
    $why = Request-Shutdown $Running
    if ($null -eq $why) {
        if ($process.WaitForExit([int]($Seconds * 1000)) -and $process.HasExited) {
            Remove-Record -Process $process -Started $started
            return $true
        }
        $why = "it did not exit within $Seconds seconds of being asked"
    }
    Write-Host "The server did not stop cleanly: $why. Ending it now; jobs it was running are queued again at the next start."
    Stop-Backend $process $started
    return $false
}

function Open-App {
    param([string]$Address)
    if ($NoBrowser) { return }
    Start-Process $Address
}

function Invoke-Install {
    Assert-Tool 'uv' 'Install it with: winget install --id astral-sh.uv   (https://docs.astral.sh/uv/)'
    Assert-Tool 'node' 'Install Node 22.13 or newer: winget install OpenJS.NodeJS.LTS'
    Assert-Tool 'npm' 'It comes with Node.'
    Write-Host 'Installing the backend packages from the lock file...'
    Invoke-Native 'uv' @('sync', '--locked') $script:BackendDir
    Write-Host 'Installing the frontend packages from the lock file...'
    Invoke-Native 'npm' @('ci') $script:FrontendDir
    Write-Host 'Building the frontend...'
    Invoke-Native 'npm' @('run', 'build') $script:FrontendDir
    Write-Host 'Installed. Copy config.example.toml to backend\config.toml, set vault.path, then run .\vault.ps1 run'
}

function Get-OrStartServer {
    <# The settings of the server that is running, starting one if there is none. #>
    $running = Get-RunningServer
    if ($running) {
        # Talk to the server that is up, whatever the settings say now.
        if (-not ($running.Host -and $running.Port -and $running.Vault)) {
            throw 'the running server was started by an older launcher and its settings are not recorded; stop it with .\vault.ps1 stop and run again'
        }
        $facts = [pscustomobject]@{ host = $running.Host; port = $running.Port; vault = $running.Vault }
        Write-Host 'The server is already running.'
        try {
            $now = Get-VaultFacts
            if (($now.host -ne $facts.host) -or ($now.port -ne $facts.port) -or ($now.vault -ne $facts.vault)) {
                Write-Host 'The settings have changed since it started. Stop it with .\vault.ps1 stop and run again to use them.'
            }
        }
        catch {
            Write-Host 'The settings cannot be read now; opening the server that is running.'
        }
        return $facts
    }
    $facts = Get-VaultFacts
    $null = Start-Backend $facts
    return $facts
}

function Invoke-Run {
    $facts = Invoke-Locked { Get-OrStartServer }
    $token = Read-Token $facts.vault
    $address = Get-AppAddress -HostName $facts.host -Port $facts.port -Token $token
    Open-App $address
    Write-Host "The app is at http://$($facts.host):$($facts.port)/ (the browser is opened with its token). Stop it with .\vault.ps1 stop"
}

function Invoke-Stop {
    Invoke-Locked {
        $running = Get-RunningServer
        if (-not $running) {
            Write-Host 'The server is not running.'
            return
        }
        if (Stop-Server $running) {
            Write-Host 'The server stopped cleanly.'
        }
        else {
            Write-Host 'The server is stopped (it was ended, not shut down cleanly).'
        }
    }
}

function Invoke-Dev {
    Assert-Tool 'node' 'Install Node 22.13 or newer: winget install OpenJS.NodeJS.LTS'
    $vite = Join-Path $script:FrontendDir 'node_modules\vite\bin\vite.js'
    if (-not (Test-Path -LiteralPath $vite -PathType Leaf)) {
        throw 'the frontend is not installed yet; run .\vault.ps1 install first'
    }
    $facts = Get-VaultFacts
    if ($facts.port -ne 8765 -or $facts.host -ne '127.0.0.1') {
        # frontend/vite.config.ts forwards /api to http://127.0.0.1:8765, so the server has to be
        # there. "localhost" is not enough: it can resolve to ::1.
        throw "dev expects server.host 127.0.0.1 and server.port 8765 (the Vite proxy is fixed to that address), but the settings say $($facts.host) and $($facts.port)"
    }
    # Refused before anything starts; Wait-Launch catches a program that takes it later.
    if (Test-PortInUse '127.0.0.1' $script:DevPort) {
        throw "something already answers on 127.0.0.1:$($script:DevPort) (another dev server, or another program); stop it before starting dev"
    }
    $server = Invoke-Locked {
        if (Get-RunningServer) {
            throw 'a server started by "run" is already running; stop it first with .\vault.ps1 stop'
        }
        Start-Backend $facts
    }
    # Taken while the server is surely running: an ended process may no longer say when it started.
    $serverStarted = Get-StartStamp $server
    $dev = $null
    try {
        $launch = New-LaunchId
        # Node runs Vite directly, in this window: Ctrl+C reaches it, and no cmd.exe asks
        # "Terminate batch job?". The script path is relative, as Windows PowerShell 5.1 does not
        # quote the arguments it passes.
        $dev = Start-WithLaunchId $launch {
            Start-Process -FilePath (Get-Command node -CommandType Application | Select-Object -First 1).Source `
                -ArgumentList @('node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', "$($script:DevPort)", '--strictPort') `
                -WorkingDirectory $script:FrontendDir -NoNewWindow -PassThru
        }
        $null = $dev.Handle   # keeps the exit code readable once it has ended
        Wait-Launch -Url "http://127.0.0.1:$($script:DevPort)/__vault/launch" -Launch $launch -Process $dev `
            -Name 'dev server' -Hint 'see the messages above' -Minutes 2
        $token = Read-Token $facts.vault
        $address = Get-AppAddress -HostName '127.0.0.1' -Port $script:DevPort -Token $token
        Open-App $address
        Write-Host "The dev server is at http://127.0.0.1:$($script:DevPort)/ . Press Ctrl+C to stop it and the server. The server does not reload: stop and start dev after a backend change."
        # A short wait in a loop, so that Ctrl+C reaches this script between the waits.
        while (-not $dev.WaitForExit(500)) { }
        if ($dev.ExitCode -ne 0) {
            throw "the dev server exited with code $($dev.ExitCode)"
        }
    }
    finally {
        if (($null -ne $dev) -and -not $dev.HasExited) {
            Stop-Process -Id $dev.Id -Force -ErrorAction SilentlyContinue
            $null = $dev.WaitForExit(10000)
        }
        # Under the lock, like every other change to the record. Its own server, still the one in
        # the record, is stopped cleanly like "stop" does; one that "stop" already ended (or that
        # the record no longer names) is only made sure of, and a newer record is left alone.
        Invoke-Locked {
            $running = Get-RunningServer
            if (($null -ne $running) -and ($running.Process.Id -eq $server.Id) -and
                ((Get-StartStamp $running.Process) -eq $serverStarted)) {
                $null = Stop-Server $running
            }
            else {
                Stop-Backend $server $serverStarted
            }
        }
    }
}

function Get-CheckVerdict {
    <# What the exit code of python -m vault.check means: $null for a clean vault, otherwise the
       message the launcher stops with. The report itself is already on the console. #>
    param([Parameter(Mandatory)][int]$ExitCode)
    switch ($ExitCode) {
        0 { return $null }
        1 { return 'the integrity check found problems (see the report above); nothing was changed' }
        default { return "the integrity check could not run (exit code $ExitCode, see the message above)" }
    }
}

function Invoke-Check {
    <# Run the backend's read-only integrity check (backend/src/vault/check.py) in the backend
       folder, so it reads the same settings as the server. It takes no lock and touches no
       record: it starts nothing and only reads the vault, so it can run beside the server.
       -Python replaces the backend's interpreter, for the tests. #>
    param([object]$Python)
    if ($null -eq $Python) { $Python = Get-BackendPython }
    Push-Location -LiteralPath $script:BackendDir
    try {
        & $Python -m vault.check
        $code = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
    $verdict = Get-CheckVerdict $code
    if ($null -ne $verdict) { throw $verdict }
}

function Invoke-WithFolders {
    <# Run python -m <Module> in the backend folder and return its exit code. Each folder goes to
       it in an environment variable, not on its command line: Windows PowerShell 5.1 quotes an
       argument that has a space but does not escape a trailing backslash, so "E:\My Backups\"
       would reach Python with a stray quote. A relative folder is taken from this window's
       location, not from the backend folder Python runs in. The variables are put back as they
       were afterwards, whatever happens. The backend's lines are passed on as they are.
       -Python replaces the backend's interpreter, for the tests. #>
    param(
        [Parameter(Mandatory)][string]$Module,
        [Parameter(Mandatory)][System.Collections.IDictionary]$Folders,
        [object]$Python
    )
    if ($null -eq $Python) { $Python = Get-BackendPython }
    $names = @($Folders.Keys)
    $previous = @{}
    foreach ($name in $names) {
        $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    try {
        foreach ($name in $names) {
            $folder = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath([string]$Folders[$name])
            [Environment]::SetEnvironmentVariable($name, $folder, 'Process')
        }
        Push-Location -LiteralPath $script:BackendDir
        try {
            # Windows PowerShell 5.1 turns a native program's error output into an exception
            # while the preference is Stop, so the backend's messages are passed on as plain lines.
            $ErrorActionPreference = 'Continue'
            & $Python -m $Module 2>&1 | ForEach-Object { Write-Host ([string]$_) }
            $code = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = 'Stop'
            Pop-Location
        }
    }
    finally {
        foreach ($name in $names) {
            # [NullString]: see Start-WithLaunchId.
            if ($null -eq $previous[$name]) {
                [Environment]::SetEnvironmentVariable($name, [NullString]::Value, 'Process')
            }
            else {
                [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
            }
        }
    }
    return $code
}

function Invoke-Backup {
    <# Back up the vault into a folder (docs/launcher.md). The backend does the work and prints
       only counts and the snapshot's name; the folder reaches it as Invoke-WithFolders says.
       -Python replaces the backend's interpreter, for the tests. #>
    param([string]$Target, [object]$Python)
    if (-not $Target) {
        throw 'name the backup folder, for example: .\vault.ps1 backup -To E:\VaultBackups'
    }
    $code = Invoke-WithFolders -Module 'vault.backup' -Folders @{ $script:BackupVariable = $Target } -Python $Python
    if ($code -ne 0) {
        throw "the backup did not complete (exit code $code); see the messages above"
    }
}

function Invoke-Restore {
    <# Restore a backup snapshot into a new, empty vault folder (docs/launcher.md). The backend
       does the work and prints only counts and the snapshot's name; both folders reach it as
       Invoke-WithFolders says. It neither stops nor starts the server and never changes the
       settings. -Python replaces the backend's interpreter, for the tests. #>
    param([string]$Source, [string]$Target, [object]$Python)
    if (-not $Source) {
        throw 'name the snapshot to restore, for example: .\vault.ps1 restore -From E:\VaultBackups -To D:\AIVault'
    }
    if (-not $Target) {
        throw 'name a new, empty folder for the restored vault, for example: .\vault.ps1 restore -From E:\VaultBackups -To D:\AIVault'
    }
    $folders = @{ $script:RestoreFromVariable = $Source; $script:RestoreToVariable = $Target }
    $code = Invoke-WithFolders -Module 'vault.restore' -Folders $folders -Python $Python
    if ($code -ne 0) {
        throw "the restore did not complete (exit code $code); see the messages above"
    }
}

function Invoke-Export {
    <# Export the vault into a new or empty folder (docs/launcher.md). The folder goes to the
       backend in an environment variable, as for backup and for the same reason, and a relative
       folder is taken from this window's location. -Layout is one of $script:ExportLayouts, in
       any case, and reaches the backend as --layout in lower case; any other value is refused
       with fixed text that does not repeat it. The backend prints counts only. -Python replaces
       the backend's interpreter, for the tests. #>
    param([string]$Target, [switch]$IncludeTrash, [string]$Layout, [object]$Python)
    if (-not $Target) {
        throw 'name the export folder, for example: .\vault.ps1 export -To E:\VaultExport'
    }
    $layoutName = $null
    if ($PSBoundParameters.ContainsKey('Layout')) {
        foreach ($known in $script:ExportLayouts) {
            if ($known -eq $Layout) { $layoutName = $known }
        }
        if ($null -eq $layoutName) {
            throw 'the export layout is folder or collection, for example: .\vault.ps1 export -To E:\VaultExport -Layout collection'
        }
    }
    if ($null -eq $Python) { $Python = Get-BackendPython }
    $folder = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Target)
    $arguments = @('-m', 'vault.export')
    if ($IncludeTrash) { $arguments += '--include-trash' }
    if ($null -ne $layoutName) { $arguments += @('--layout', $layoutName) }
    $previous = [Environment]::GetEnvironmentVariable($script:ExportVariable, 'Process')
    [Environment]::SetEnvironmentVariable($script:ExportVariable, $folder, 'Process')
    Push-Location -LiteralPath $script:BackendDir
    try {
        # As in Invoke-Backup: the backend's error output is passed on as plain lines.
        $ErrorActionPreference = 'Continue'
        & $Python @arguments 2>&1 | ForEach-Object { Write-Host ([string]$_) }
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = 'Stop'
        Pop-Location
        if ($null -eq $previous) {
            [Environment]::SetEnvironmentVariable($script:ExportVariable, [NullString]::Value, 'Process')
        }
        else {
            [Environment]::SetEnvironmentVariable($script:ExportVariable, $previous, 'Process')
        }
    }
    if ($code -ne 0) {
        throw "the export did not complete (exit code $code); see the messages above"
    }
}

function Main {
    if (-not $Command) {
        Write-Host 'Usage: .\vault.ps1 <install|run|stop|dev|check|backup|restore|export> [-NoBrowser] [-To <folder>] [-From <folder>] [-IncludeTrash] [-Layout folder|collection]   (Get-Help .\vault.ps1 for details)'
        exit 2
    }
    try {
        switch ($Command) {
            'install' { Invoke-Install }
            'run' { Invoke-Run }
            'stop' { Invoke-Stop }
            'dev' { Invoke-Dev }
            'check' { Invoke-Check }
            'backup' { Invoke-Backup $To }
            'restore' { Invoke-Restore $From $To }
            'export' {
                if ($script:LayoutGiven) {
                    Invoke-Export $To -IncludeTrash:$IncludeTrash -Layout $Layout
                }
                else {
                    Invoke-Export $To -IncludeTrash:$IncludeTrash
                }
            }
        }
    }
    catch {
        [Console]::Error.WriteLine("vault: $($_.Exception.Message)")
        exit 1
    }
}

# Dot-sourcing the file (the tests do) loads the functions without running a command.
if ($MyInvocation.InvocationName -ne '.') { Main }
