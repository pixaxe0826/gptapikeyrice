param(
    [ValidateSet('start', 'stop')][string]$Action = 'start',
    [string]$DataDirectory = (Join-Path $PSScriptRoot 'data'),
    [ValidateRange(1024, 65535)][int]$Port,
    [switch]$NoBrowser,
    [switch]$NoDialogs
)

$ErrorActionPreference = 'Stop'
$rootDir = [IO.Path]::GetFullPath($PSScriptRoot)
$DataDirectory = [IO.Path]::GetFullPath($DataDirectory)
$runtimeDir = Join-Path $DataDirectory 'runtime'
$stateFile = Join-Path $runtimeDir 'server.json'
$stdoutFile = Join-Path $runtimeDir 'server.log'
$stderrFile = Join-Path $runtimeDir 'server-error.log'
$appFile = Join-Path $rootDir 'app.py'
$lockHeld = $false
$launchedProcess = $null
$mutex = $null

function Get-WindowlessPython {
    foreach ($name in @('python.exe', 'py.exe')) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if (-not $command) { continue }
        try {
            $probeArgs = @()
            if ($name -eq 'py.exe') { $probeArgs += '-3' }
            $probeArgs += @('-c', 'import sys; assert sys.version_info >= (3, 10); print(sys.executable)')
            $found = @(& $command.Source @probeArgs 2>$null)
            if ($LASTEXITCODE -ne 0 -or $found.Count -ne 1) { continue }
            $candidate = Join-Path (Split-Path $found[0].Trim()) 'pythonw.exe'
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        } catch { continue }
    }
    throw 'Python 3.10+ with pythonw.exe is required. See README.md.'
}

function Get-ManagedProcess($saved) {
    if ($saved.root -ne $rootDir -or $saved.data -ne $DataDirectory) {
        throw 'The launcher state belongs to another app folder.'
    }
    $running = Get-Process -Id ([int]$saved.process_id) -ErrorAction SilentlyContinue
    if (-not $running) { return $null }
    # A PID can be reused. Match the exact launch time and executable before stopping it.
    if ($running.StartTime.ToUniversalTime().Ticks.ToString() -ne $saved.started_ticks) { return $null }
    if ($running.Path -ne $saved.executable -or (Split-Path $running.Path -Leaf) -ne 'pythonw.exe') {
        throw 'The saved process does not match this launcher. No process was stopped.'
    }
    return $running
}

function Test-Server($origin) {
    if ($origin -notmatch '^http://127\.0\.0\.1:[0-9]{4,5}$') { return $false }
    try {
        $reply = Invoke-WebRequest -UseBasicParsing -Uri $origin -TimeoutSec 1
        return $reply.StatusCode -eq 200 -and $reply.Headers.Server -like 'OpenAILocalChat/*'
    } catch { return $false }
}

try {
    $digest = [Security.Cryptography.SHA256]::Create()
    try {
        $lockId = [BitConverter]::ToString($digest.ComputeHash([Text.Encoding]::UTF8.GetBytes($DataDirectory.ToLowerInvariant()))).Replace('-', '')
    } finally { $digest.Dispose() }
    $mutex = New-Object Threading.Mutex($false, ('Local\GPTLocalLauncher-' + $lockId))
    try { $lockHeld = $mutex.WaitOne(20000) }
    catch [Threading.AbandonedMutexException] { $lockHeld = $true }
    if (-not $lockHeld) { throw 'Another launcher is busy. Please try again shortly.' }

    $saved = $null
    $serverProcess = $null
    if (Test-Path -LiteralPath $stateFile) {
        $saved = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $serverProcess = Get-ManagedProcess $saved
    }

    if ($Action -eq 'stop') {
        if ($serverProcess) {
            try {
                $null = Invoke-WebRequest -UseBasicParsing -Uri ($saved.origin + '/api/runtime/shutdown') -Method POST -Headers @{'X-GPT-Request'='1';Origin=$saved.origin} -ContentType 'application/json' -Body '{"cancel":true}' -TimeoutSec 2
                $null = $serverProcess.WaitForExit(5000)
            } catch { }
            if (-not $serverProcess.HasExited) { Stop-Process -Id $serverProcess.Id -ErrorAction Stop }
            $null = $serverProcess.WaitForExit(5000)
        }
        if (Test-Path -LiteralPath $stateFile) { Remove-Item -LiteralPath $stateFile }
        Write-Output 'GPT Local stopped.'
    } elseif ($serverProcess) {
        if (-not (Test-Server $saved.origin)) {
            throw 'The background server exists but is not responding. Use stop.bat before restarting.'
        }
        if (-not $NoBrowser) { Start-Process -FilePath $saved.origin }
        Write-Output ('Reused ' + $saved.origin)
    } else {
        $pythonw = Get-WindowlessPython
        $null = New-Item -ItemType Directory -Path $runtimeDir -Force
        $serverArgs = @(('"{0}"' -f $appFile), '--no-browser', '--data-dir', ('"{0}"' -f $DataDirectory))
        if ($Port) { $serverArgs += @('--port', $Port.ToString()) }
        $launchedProcess = Start-Process -FilePath $pythonw -ArgumentList $serverArgs -WorkingDirectory $rootDir -WindowStyle Hidden -RedirectStandardOutput $stdoutFile -RedirectStandardError $stderrFile -PassThru
        $saved = [ordered]@{
            root = $rootDir; data = $DataDirectory; process_id = $launchedProcess.Id
            started_ticks = $launchedProcess.StartTime.ToUniversalTime().Ticks.ToString()
            executable = $pythonw; origin = $null
        }
        [IO.File]::WriteAllText($stateFile, ($saved | ConvertTo-Json), [Text.Encoding]::UTF8)
        $deadline = [DateTime]::UtcNow.AddSeconds(20)
        while ([DateTime]::UtcNow -lt $deadline) {
            $launchedProcess.Refresh()
            if ($launchedProcess.HasExited) { throw 'The server exited during startup. See data/runtime/server-error.log and server.log.' }
            $firstLine = Get-Content -LiteralPath $stdoutFile -Encoding UTF8 -TotalCount 1 -ErrorAction SilentlyContinue
            if ($firstLine -match '^GPT Local: (http://127\.0\.0\.1:[0-9]{4,5})$') {
                $origin = $Matches[1]
                if (Test-Server $origin) {
                    $saved.origin = $origin
                    break
                }
            }
            Start-Sleep -Milliseconds 150
        }
        if (-not $saved.origin) { throw 'The server did not become ready. See data/runtime/server-error.log and server.log.' }
        [IO.File]::WriteAllText($stateFile, ($saved | ConvertTo-Json), [Text.Encoding]::UTF8)
        if (-not $NoBrowser) { Start-Process -FilePath $saved.origin }
        Write-Output ('Started ' + $saved.origin)
        $launchedProcess = $null
    }
} catch {
    # Only clean up a process created by this invocation, never an existing chat server.
    if ($launchedProcess -and -not $launchedProcess.HasExited) {
        Stop-Process -Id $launchedProcess.Id -ErrorAction SilentlyContinue
    }
    $message = $_.Exception.Message
    if (-not $NoDialogs) {
        $popup = New-Object -ComObject WScript.Shell
        $null = $popup.Popup($message, 0, 'GPT Local', 16)
    }
    Write-Error -Message $message -ErrorAction Continue
    exit 1
} finally {
    if ($lockHeld) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
