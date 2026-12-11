<#
.SYNOPSIS
  注残の警告一覧（docs/注残警告一覧_仕様.md）の API を置く前に、サーバーの .NET と IIS の状態を調べる。

.DESCRIPTION
  読み取りだけを行う。設定・サービス・ファイルは変えない。
  web.config は ASP.NET Core の起動設定（processPath・hostingModel）だけを読み、接続文字列などは読まない。
  結果は画面と、スクリプトと同じフォルダの server_check_<PC名>_<日時>.txt に出す。

  実行: 管理者の PowerShell で
    powershell -ExecutionPolicy Bypass -File .\check_server_for_api.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Continue'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$outFile = Join-Path $PSScriptRoot ("server_check_{0}_{1}.txt" -f $env:COMPUTERNAME, $stamp)
$lines = New-Object System.Collections.Generic.List[string]

function Out-Line([string]$text = '') { $lines.Add($text); Write-Host $text }
function Out-Section([string]$title) { Out-Line ''; Out-Line ('=== ' + $title + ' ===') }

Out-Line ("注残の警告一覧 API のためのサーバー調査  {0}  {1}" -f $env:COMPUTERNAME, (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'))

# --- OS ---
Out-Section 'OS'
try {
    $os = Get-CimInstance Win32_OperatingSystem
    Out-Line ("{0}  版 {1}  ビルド {2}" -f $os.Caption, $os.Version, $os.BuildNumber)
    Out-Line ("最終起動: {0}" -f $os.LastBootUpTime)
} catch { Out-Line ("OS を読めませんでした: {0}" -f $_.Exception.Message) }
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Out-Line ("管理者で実行: {0}" -f $isAdmin)
if (-not $isAdmin) { Out-Line '※ 管理者でないと IIS の設定が読めません。管理者の PowerShell で実行し直してください。' }

# --- .NET の実行環境 ---
Out-Section '.NET（ASP.NET Core・.NET）のランタイム'
$dotnet = Get-Command dotnet -ErrorAction SilentlyContinue
if ($dotnet) {
    Out-Line ("dotnet: {0}" -f $dotnet.Source)
    try { & dotnet --list-runtimes 2>&1 | ForEach-Object { Out-Line ("  " + $_) } } catch { Out-Line '  dotnet --list-runtimes が失敗しました' }
} else {
    Out-Line 'dotnet コマンドがありません（.NET のランタイムは入っていない可能性が高い）'
}
foreach ($arch in 'x64', 'x86') {
    $key = "HKLM:\SOFTWARE\dotnet\Setup\InstalledVersions\$arch\sharedfx\Microsoft.AspNetCore.App"
    if (Test-Path $key) {
        $vers = (Get-Item $key).GetValueNames() -join ', '
        Out-Line ("レジストリ ASP.NET Core（{0}）: {1}" -f $arch, $vers)
    }
}

Out-Section 'Hosting Bundle（インストール済みのプログラム）'
$uninstallKeys = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
                 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
$bundles = Get-ItemProperty $uninstallKeys -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -match 'Hosting Bundle|Windows Server Hosting|ASP\.NET Core Module|AspNetCoreModule' } |
    Sort-Object DisplayName -Unique
if ($bundles) { $bundles | ForEach-Object { Out-Line ("  {0}  {1}" -f $_.DisplayName, $_.DisplayVersion) } }
else { Out-Line '  見つかりません（Hosting Bundle は未導入）' }

Out-Section '.NET Framework'
try {
    $rel = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full' -ErrorAction Stop).Release
    $clr = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\clr.dll'
    $clrVer = if (Test-Path $clr) { (Get-Item $clr).VersionInfo.FileVersion } else { '-' }
    Out-Line ("Release {0}  clr.dll {1}" -f $rel, $clrVer)
} catch { Out-Line '.NET Framework 4.x は見つかりません' }

# --- IIS ---
Out-Section 'IIS'
$w3svc = Get-Service W3SVC -ErrorAction SilentlyContinue
if (-not $w3svc) {
    Out-Line 'IIS（W3SVC）は入っていません'
} else {
    Out-Line ("W3SVC: {0}" -f $w3svc.Status)
    try {
        $iisVer = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\InetStp' -ErrorAction Stop)
        Out-Line ("IIS の版: {0}.{1}" -f $iisVer.MajorVersion, $iisVer.MinorVersion)
    } catch {}
    $ancm = Join-Path $env:ProgramFiles 'IIS\Asp.Net Core Module\V2\aspnetcorev2.dll'
    if (Test-Path $ancm) { Out-Line ("ASP.NET Core Module V2: あり（{0}）" -f (Get-Item $ancm).VersionInfo.FileVersion) }
    else { Out-Line 'ASP.NET Core Module V2: なし' }

    $features = 'IIS-WebServer', 'IIS-WindowsAuthentication', 'IIS-RequestFiltering', 'IIS-ApplicationInit'
    foreach ($f in $features) {
        try {
            $st = (Get-WindowsOptionalFeature -Online -FeatureName $f -ErrorAction Stop).State
            Out-Line ("機能 {0}: {1}" -f $f, $st)
        } catch {
            # Windows Server では Get-WindowsFeature のほうが確実
        }
    }

    try {
        Import-Module WebAdministration -ErrorAction Stop

        Out-Section 'IIS のアプリケーションプール'
        Get-ChildItem IIS:\AppPools | ForEach-Object {
            $clrv = if ([string]::IsNullOrEmpty($_.managedRuntimeVersion)) { 'マネージドなし' } else { $_.managedRuntimeVersion }
            Out-Line ("  {0}  状態={1}  CLR={2}  ID={3}" -f $_.Name, $_.State, $clrv, $_.processModel.identityType)
        }

        Out-Section 'IIS のサイトとアプリケーション'
        Get-ChildItem IIS:\Sites | ForEach-Object {
            $site = $_
            $binds = ($site.bindings.Collection | ForEach-Object { $_.protocol + ' ' + $_.bindingInformation }) -join ' / '
            Out-Line ("サイト {0}  状態={1}  プール={2}" -f $site.Name, $site.State, $site.applicationPool)
            Out-Line ("  バインド: {0}" -f $binds)
            Out-Line ("  物理パス: {0}" -f $site.physicalPath)
            $apps = Get-WebApplication -Site $site.Name -ErrorAction SilentlyContinue
            foreach ($app in $apps) {
                Out-Line ("  アプリ {0}  プール={1}  物理パス={2}" -f $app.path, $app.applicationPool, $app.PhysicalPath)
            }
        }

        Out-Section 'ASP.NET Core で動いているアプリ（web.config の aspNetCore 要素だけを読む）'
        $paths = @()
        Get-ChildItem IIS:\Sites | ForEach-Object {
            $paths += [pscustomobject]@{ Name = $_.Name; Path = [Environment]::ExpandEnvironmentVariables($_.physicalPath) }
            Get-WebApplication -Site $_.Name -ErrorAction SilentlyContinue | ForEach-Object {
                $paths += [pscustomobject]@{ Name = $_.ItemXPath; Path = [Environment]::ExpandEnvironmentVariables($_.PhysicalPath) }
            }
        }
        $found = $false
        foreach ($p in $paths) {
            $cfg = Join-Path $p.Path 'web.config'
            if (-not (Test-Path $cfg)) { continue }
            try {
                [xml]$x = Get-Content -LiteralPath $cfg -Raw -ErrorAction Stop
                $node = $x.SelectSingleNode('//aspNetCore')
                if ($node) {
                    $found = $true
                    Out-Line ("  {0}" -f $p.Path)
                    Out-Line ("    processPath={0}  hostingModel={1}" -f $node.processPath, $node.hostingModel)
                    Get-ChildItem -LiteralPath $p.Path -Filter '*.runtimeconfig.json' -ErrorAction SilentlyContinue | ForEach-Object {
                        try {
                            $rc = Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json
                            $fw = @($rc.runtimeOptions.frameworks) + @($rc.runtimeOptions.framework) | Where-Object { $_ }
                            $tfm = $rc.runtimeOptions.tfm
                            Out-Line ("    {0}: tfm={1}  {2}" -f $_.Name, $tfm, (($fw | ForEach-Object { $_.name + ' ' + $_.version }) -join ', '))
                        } catch {}
                    }
                }
            } catch { }
        }
        if (-not $found) { Out-Line '  ありません' }
    } catch {
        Out-Line ("IIS の設定を読めませんでした: {0}" -f $_.Exception.Message)
    }
}

# --- 置き場所 ---
Out-Section 'パンドラのツールのフォルダ'
$root = 'D:\Tools\Pandora_StockUpdateTool'
if (Test-Path $root) {
    Out-Line ("{0}: あり" -f $root)
    foreach ($sub in 'wholesale_alert_web', 'data', 'output') {
        $p = Join-Path $root $sub
        Out-Line ("  {0}: {1}" -f $sub, $(if (Test-Path $p) { 'あり' } else { 'なし' }))
    }
    try {
        $drive = Get-PSDrive -Name ($root.Substring(0, 1)) -ErrorAction Stop
        Out-Line ("  {0}: ドライブの空き {1:N1} GB" -f $drive.Name, ($drive.Free / 1GB))
    } catch {}
} else {
    Out-Line ("{0}: なし" -f $root)
}

Out-Section '再起動待ち'
$pending = (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending') -or
           (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired')
Out-Line ("再起動待ちの更新: {0}" -f $pending)

$lines | Set-Content -LiteralPath $outFile -Encoding UTF8
Write-Host ''
Write-Host ("結果を保存しました: {0}" -f $outFile)
