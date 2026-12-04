<#
.SYNOPSIS
  Install Vector as a Windows service and ship logs to a Vexor instance.

.PARAMETER VexorUrl
  Base URL of the Vexor server, e.g. https://vexor.example.com

.PARAMETER Token
  Bootstrap token for the ingest endpoint (optional).

.PARAMETER Agent
  vector (default) or fluentbit.

.PARAMETER Logs
  One or more paths/log channels. Defaults to Application,System,Security event logs.

.PARAMETER FileEncoding
  Optional character set for file log sources, passed through to Vector's
  encoding.charset (any encoding_rs label). Common on Windows: UTF-16LE (SQL
  Server ERRORLOG, PowerShell transcripts) or windows-1252 (legacy ANSI logs).
  Applies to all file globs. Blank = UTF-8 (default).

.NOTES
  Every parameter can also come from the environment (VEXOR_URL,
  VEXOR_LOG_TOKEN, VEXOR_LOG_SOURCES separated by ';', VEXOR_LOG_HOST,
  VEXOR_LOG_ENCODING). The Vexor GUI push over SMB uses that, because it runs
  the script from a scheduled task where passing arguments safely is awkward.

  vector-<version>-x86_64-pc-windows-msvc.zip and nssm-2.24.zip placed next to
  this script are used instead of downloading, so hosts without internet
  access can be installed. Both are checked against pinned SHA-256 sums.
  Re-running the script upgrades Vector when the installed version differs.

.EXAMPLE
  install-windows-agent.ps1 -VexorUrl https://vexor.example.com -Token abc -Logs Application,Security
#>
[CmdletBinding()]
param(
  [string]$VexorUrl = $env:VEXOR_URL,
  [string]$Token = $env:VEXOR_LOG_TOKEN,
  [ValidateSet("vector","fluentbit")][string]$Agent = "vector",
  [string[]]$Logs = $(if ($env:VEXOR_LOG_SOURCES) { $env:VEXOR_LOG_SOURCES -split ';' | Where-Object { $_.Trim() } } else { @("Application","System","Security") }),
  [string]$FileEncoding = $env:VEXOR_LOG_ENCODING,
  [string]$HostName = $env:VEXOR_LOG_HOST
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($VexorUrl)) { throw "-VexorUrl (or VEXOR_URL) is required." }
# Windows PowerShell 5.1 defaults to TLS 1.0/1.1, which the download hosts refuse.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072

if (-not ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  throw "Must be run from an elevated PowerShell."
}

$EffectiveHost = if ([string]::IsNullOrWhiteSpace($HostName)) { $env:COMPUTERNAME } else { $HostName }

# Keep in sync with VECTOR_WIN_VERSION / _WIN_PACKAGES in
# api/vexor_logs_api/shipper_router.py (CI compares them).
$VectorVersion = "0.63.0"
$VectorSha256  = "f424d0f40a951020b962e6a401775c16ebef79a97f5516e96d63ab122c8857d4"
$NssmSha256    = "727d1e42275c605e0f04aba98095c38a8e1e46def453cdffce42869428aa6743"
$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$InstallDir = "C:\Program Files\Vexor\vector"
$DataDir    = "C:\ProgramData\Vexor\vector"
$ConfDir    = "C:\ProgramData\Vexor\vector\conf"
New-Item -Force -ItemType Directory $InstallDir,$DataDir,$ConfDir | Out-Null

function Get-Sha256([string]$Path) {
  # The CryptoServiceProvider class is FIPS-validated; Get-FileHash is missing
  # on old hosts and fails on FIPS-enforced ones.
  $sha = New-Object System.Security.Cryptography.SHA256CryptoServiceProvider
  $fs = [IO.File]::OpenRead($Path)
  try { return (($sha.ComputeHash($fs) | ForEach-Object { $_.ToString("x2") }) -join "") }
  finally { $fs.Dispose(); $sha.Dispose() }
}

# Return a verified copy of a package: the one shipped next to this script
# when present (GUI push / offline hosts), otherwise a fresh download.
function Get-Package([string]$Name, [string]$Url, [string]$Sha256) {
  $local = Join-Path $ScriptDir $Name
  if (Test-Path $local) {
    if ((Get-Sha256 $local) -eq $Sha256) { Write-Host "+ using bundled $Name"; return $local }
    Write-Warning "bundled $Name has the wrong checksum, downloading instead"
  }
  $tmp = Join-Path $env:TEMP $Name
  Write-Host "+ downloading $Url"
  Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $tmp
  if ((Get-Sha256 $tmp) -ne $Sha256) {
    Remove-Item -Force $tmp -ErrorAction Ignore
    throw "checksum mismatch for $Name downloaded from $Url"
  }
  return $tmp
}

function Ensure-Nssm {
  $nssm = Join-Path $InstallDir "nssm.exe"
  if (Test-Path $nssm) { return $nssm }
  $tmp = Get-Package "nssm-2.24.zip" "https://nssm.cc/release/nssm-2.24.zip" $NssmSha256
  $exp = "$env:TEMP\nssm-extract"
  Remove-Item -Recurse -Force $exp -ErrorAction Ignore
  Expand-Archive -Path $tmp -DestinationPath $exp
  $found = Get-ChildItem -Recurse -Path $exp -Filter "nssm.exe" | Where-Object { $_.FullName -match "win64" } | Select-Object -First 1
  Copy-Item $found.FullName $nssm -Force
  return $nssm
}

function Install-Vector {
  $exe = Join-Path $InstallDir "vector.exe"
  if (Test-Path $exe) {
    $current = (& $exe --version 2>$null | Select-Object -First 1)
    if ("$current" -match ("^vector " + [regex]::Escape($VectorVersion) + "\b")) {
      Write-Host "vector $VectorVersion already installed"
      return $exe
    }
    Write-Host "+ upgrading Vector ($current) to $VectorVersion"
    # The running service holds vector.exe open; it is re-registered below.
    Stop-Service -Name "vexor-vector" -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
  }
  $name = "vector-$VectorVersion-x86_64-pc-windows-msvc.zip"
  $zip = Get-Package $name "https://github.com/vectordotdev/vector/releases/download/v$VectorVersion/$name" $VectorSha256
  $ext = "$env:TEMP\vector-ext-$VectorVersion"
  Remove-Item -Recurse -Force $ext -ErrorAction Ignore
  Expand-Archive -Path $zip -DestinationPath $ext
  Copy-Item (Get-ChildItem -Recurse -Path $ext -Filter "vector.exe" | Select-Object -First 1).FullName $exe -Force
  return $exe
}

function Write-VectorConfig {
  $toml = @()
  $toml += 'data_dir = "C:/ProgramData/Vexor/vector"'
  $toml += ''
  # Split requested targets into Windows event channels and file globs.
  # A target is a file path/glob when it has a drive letter, is a UNC path or
  # contains a wildcard; otherwise it is an event channel. Channel names may
  # contain '/' (Microsoft-Windows-Sysmon/Operational), so '/' alone is no path.
  $channels = @()
  $files = @()
  foreach ($l in $Logs) {
    $l = $l.Trim()
    if (-not $l) { continue }
    if ($l -match '^[A-Za-z]:' -or $l -match '^\\\\' -or $l -match '[*?]') {
      $files += $l
    } else {
      foreach ($c in ($l -split ',')) { if ($c.Trim()) { $channels += $c.Trim() } }
    }
  }
  $srcInputs = @()
  if ($channels.Count -gt 0) {
    $toml += '[sources.winlog]'
    $toml += 'type = "windows_event_log"'
    $toml += 'channels = [' + (($channels | ForEach-Object { '"' + $_ + '"' }) -join ", ") + ']'
    $toml += ''
    $srcInputs += 'winlog'
  }
  if ($files.Count -gt 0) {
    $toml += '[sources.files]'
    $toml += 'type = "file"'
    $toml += 'include = [' + (($files | ForEach-Object { '"' + ($_ -replace '\\','/') + '"' }) -join ", ") + ']'
    $toml += 'read_from = "beginning"'
    if ($FileEncoding) { $toml += 'encoding.charset = "' + $FileEncoding + '"' }
    $toml += ''
    $srcInputs += 'files'
  }
  $toml += '[transforms.add_host]'
  $toml += 'type    = "remap"'
  $toml += 'inputs  = [' + (($srcInputs | ForEach-Object { '"' + $_ + '"' }) -join ", ") + ']'
  $vrl = ".host = `"$EffectiveHost`"`nif !exists(._msg) {`n  ._msg = to_string(.message) ?? to_string(.Message) ?? to_string(.RenderingInfo.Message) ?? encode_json(.)`n}`nif !exists(.channel) {`n  .channel = to_string(.file) ?? `"file`"`n}"
  $toml += "source  = '''`n$vrl`n'''"
  $toml += ''
  $toml += '[sinks.vexor]'
  $toml += 'type    = "http"'
  $toml += 'inputs  = ["add_host"]'
  $toml += 'uri     = "' + $VexorUrl.TrimEnd('/') + '/api/v1/logs/push?_stream_fields=host,channel"'
  $toml += 'encoding.codec = "json"'
  $toml += 'framing.method = "newline_delimited"'
  $toml += 'compression = "gzip"'
  $toml += 'tls.verify_certificate = false'
  $toml += 'healthcheck.enabled = false'
  if ($Token) {
    $toml += ('request.headers.Authorization = "Bearer ' + $Token + '"')
  }
  Set-Content -Path (Join-Path $ConfDir "vector.toml") -Value ($toml -join "`r`n") -Encoding UTF8
}

if ($Agent -ne "vector") {
  throw "Only the 'vector' agent is supported on Windows in this release."
}

$exe  = Install-Vector
$nssm = Ensure-Nssm
Write-VectorConfig

# Register as Windows service via NSSM
$svc = "vexor-vector"

# NSSM writes to stderr for benign conditions (e.g. stopping/removing a service
# that does not exist yet). Under $ErrorActionPreference='Stop', PowerShell 5.1
# turns that native stderr into a terminating NativeCommandError even with
# 2>$null, so relax error handling for the service-registration section and
# guard the pre-clean with Get-Service.
$svcEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
  if (Get-Service -Name $svc -ErrorAction SilentlyContinue) {
    & $nssm stop $svc 2>&1 | Out-Null
    & $nssm remove $svc confirm 2>&1 | Out-Null
    Start-Sleep -Milliseconds 500
  }
  & $nssm install $svc $exe "--config" (Join-Path $ConfDir "vector.toml") 2>&1 | Out-Null
  & $nssm set $svc Start SERVICE_AUTO_START 2>&1 | Out-Null
  & $nssm set $svc AppStdout (Join-Path $DataDir "vector.log") 2>&1 | Out-Null
  & $nssm set $svc AppStderr (Join-Path $DataDir "vector.err") 2>&1 | Out-Null
  & $nssm start $svc 2>&1 | Out-Null
} finally {
  $ErrorActionPreference = $svcEap
}

# Verify the service was created and is running.
Start-Sleep -Seconds 2
$s = Get-Service -Name $svc -ErrorAction SilentlyContinue
if (-not $s) { throw "vexor-vector service was not created (nssm install failed)." }
if ($s.Status -ne "Running") {
  Write-Warning "vexor-vector service created but not running yet (status: $($s.Status)). Check $DataDir\vector.err"
}

Write-Host "OK: vexor-vector service installed and started."
Write-Host "Logs: $DataDir\vector.log"
