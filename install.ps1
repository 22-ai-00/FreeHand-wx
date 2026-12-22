# Install Ray (文鳐) natively on Windows with uv (PowerShell 5.1+ / 7+).
#
# One-command fresh-machine install:
#   irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1 | iex
#
# Parameterized invocation (pinned version, upgrade preserving ~/.ray-fh, or skip setup):
#   & ([scriptblock]::Create((irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1))) -Version v0.2.6 -Upgrade -NoSetup
#
# Local checkout:
#   .\install.ps1                 # installs all channel extras ([all]: lark-channel-sdk + lark-oapi + segno + websockets)
#   .\install.ps1 -Feishu         # Feishu WS + QR setup only ([feishu])
#   .\install.ps1 -NoChannels     # core + Telegram + Email only (pure stdlib)
#   .\install.ps1 -Editable       # editable install for local development
#
# Environment overrides: FREEHAND_INSTALL_SPEC, RAY_VERSION, RAY_LANG, FREEHAND_LANG.
[CmdletBinding()]
param(
    [switch]$All,
    [switch]$Feishu,
    [switch]$NoChannels,
    [switch]$NoFeishu,
    [switch]$Editable,
    [switch]$GitHub,
    [string]$Version = "",
    [switch]$Upgrade,
    [switch]$Setup,
    [switch]$NoSetup,
    [switch]$NoAutoUv,
    [string]$FromBackup = "",
    [switch]$DryRun,
    [Alias('h')][switch]$Help
)

$ErrorActionPreference = 'Stop'

# Ensure TLS 1.2 on Windows PowerShell 5.1 before any HTTPS downloads.
try {
    [Net.ServicePointManager]::SecurityProtocol = (
        [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    )
} catch {
}

$RepoUrl = 'git+https://github.com/22-ai-00/ray.git'
$ArchiveBase = 'https://github.com/22-ai-00/ray/archive/refs'
$DistName = 'freehand-ai'
$PythonSpec = '>=3.11'

function Resolve-RayLangOverride {
    param([string]$Raw)
    if ([string]::IsNullOrWhiteSpace($Raw)) { return '' }
    $norm = $Raw.Trim().ToLowerInvariant()
    if ($norm -in @('auto', 'system', 'default')) { return 'auto' }
    if ($norm.StartsWith('zh') -or $norm -in @('chinese', 'cn')) { return 'zh' }
    if ($norm.StartsWith('en') -or $norm -in @('english')) { return 'en' }
    return ''
}

function Resolve-RayLang {
    $ov = Resolve-RayLangOverride $env:RAY_LANG
    if ($ov -eq 'zh' -or $ov -eq 'en') { return $ov }
    if ([string]::IsNullOrWhiteSpace($env:RAY_LANG)) {
        $fhOv = Resolve-RayLangOverride $env:FREEHAND_LANG
        if ($fhOv -eq 'zh' -or $fhOv -eq 'en') { return $fhOv }
    }
    try {
        $uiName = [System.Globalization.CultureInfo]::CurrentUICulture.Name
        if (-not [string]::IsNullOrWhiteSpace($uiName) -and $uiName.ToLowerInvariant().StartsWith('en')) {
            return 'en'
        }
    } catch {
    }
    return 'zh'
}

$RayLang = Resolve-RayLang
$IsZh = ($RayLang -eq 'zh')

function Show-Usage {
    if ($IsZh) {
        Write-Host '用法：install.ps1 [选项]'
        Write-Host ''
        Write-Host '选项：'
        Write-Host '  -All                 安装全部消息通道依赖（lark-channel-sdk + lark-oapi + segno + websockets）[默认]'
        Write-Host '  -Feishu              仅安装飞书与扫码依赖（lark-channel-sdk + lark-oapi + segno）'
        Write-Host '  -NoChannels          跳过可选通道依赖（Telegram 与 Email 保持纯标准库）'
        Write-Host '  -NoFeishu            -NoChannels 的别名'
        Write-Host '  -Editable            以可编辑模式安装本地源码目录'
        Write-Host '  -GitHub              从 GitHub 安装，而非当前本地目录'
        Write-Host '  -Version <vX.Y.Z>    安装指定发布标签（也可通过 $env:RAY_VERSION 指定）'
        Write-Host '  -Upgrade             平滑升级已有 uv tool 安装（保留 ~/.ray-fh）'
        Write-Host '  -Setup               安装完成后自动运行 ray setup'
        Write-Host '  -NoSetup             跳过安装后的 ray setup 引导提示'
        Write-Host '  -NoAutoUv            缺少 uv 时直接报错，不自动安装 uv'
        Write-Host '  -FromBackup <path>   安装后从备份归档恢复并运行 ray setup --from-backup'
        Write-Host '  -DryRun              仅打印解析后的安装步骤并退出'
        Write-Host '  -Help, -h            显示此帮助信息'
    } else {
        Write-Host 'Usage: install.ps1 [options]'
        Write-Host ''
        Write-Host 'Options:'
        Write-Host '  -All                 Include all channel extras (lark-channel-sdk + lark-oapi + segno + websockets) [default]'
        Write-Host '  -Feishu              Include Feishu + QR extras only (lark-channel-sdk + lark-oapi + segno)'
        Write-Host '  -NoChannels          Skip optional channel extras (Telegram + Email remain stdlib)'
        Write-Host '  -NoFeishu            Alias for -NoChannels'
        Write-Host '  -Editable            Install a local checkout in editable mode'
        Write-Host '  -GitHub              Install from GitHub instead of the current checkout'
        Write-Host '  -Version <vX.Y.Z>    Install a specific release tag (or set $env:RAY_VERSION)'
        Write-Host '  -Upgrade             Upgrade an existing uv tool install cleanly without touching ~/.ray-fh'
        Write-Host '  -Setup               Run ray setup automatically after install'
        Write-Host '  -NoSetup             Skip the post-install ray setup prompt/handoff'
        Write-Host '  -NoAutoUv            Fail instead of auto-installing uv when uv is missing'
        Write-Host '  -FromBackup <path>   Run ray setup --from-backup <path> after install'
        Write-Host '  -DryRun              Print the resolved install steps and exit'
        Write-Host '  -Help, -h            Show this help message'
    }
}

function Normalize-RayTag {
    param([string]$Raw)
    $trimmed = $Raw.Trim()
    if ([string]::IsNullOrWhiteSpace($trimmed) -or $trimmed -match '[^A-Za-z0-9._+-]') {
        if ($IsZh) {
            throw "错误：无效的版本标签：${Raw}"
        }
        throw "error: invalid version tag: ${Raw}"
    }
    if ($trimmed.StartsWith('v')) { return $trimmed }
    if ($trimmed -match '^[0-9]') { return "v${trimmed}" }
    return $trimmed
}

function Add-PathFront {
    param([string]$Dir)
    if ([string]::IsNullOrWhiteSpace($Dir)) { return }
    $normDir = $Dir.Replace('/', '\').TrimEnd('\')
    if ([string]::IsNullOrWhiteSpace($normDir)) { return }
    $parts = @()
    if (-not [string]::IsNullOrWhiteSpace($env:Path)) {
        $parts = $env:Path -split ';'
    }
    foreach ($entry in $parts) {
        $normEntry = $entry.Replace('/', '\').TrimEnd('\')
        if ($normEntry.Equals($normDir, [System.StringComparison]::OrdinalIgnoreCase)) {
            return
        }
    }
    if ([string]::IsNullOrWhiteSpace($env:Path)) {
        $env:Path = $normDir
    } else {
        $env:Path = "${normDir};$env:Path"
    }
}

function Test-PathContainsDir {
    param(
        [string]$PathValue,
        [string]$Dir
    )
    if ([string]::IsNullOrWhiteSpace($PathValue) -or [string]::IsNullOrWhiteSpace($Dir)) { return $false }
    $normDir = $Dir.Replace('/', '\').TrimEnd('\')
    foreach ($entry in ($PathValue -split ';')) {
        $normEntry = $entry.Replace('/', '\').TrimEnd('\')
        if ($normEntry.Equals($normDir, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Resolve-GitHubSpec {
    param([string]$Tag)
    $hasGit = [bool](Get-Command git -ErrorAction SilentlyContinue)
    if (-not [string]::IsNullOrWhiteSpace($Tag)) {
        if ($hasGit) { return "${RepoUrl}@${Tag}" }
        return "${ArchiveBase}/tags/${Tag}.zip"
    }
    if ($hasGit) { return $RepoUrl }
    return "${ArchiveBase}/heads/main.zip"
}

function Find-GitBash {
    if (-not [string]::IsNullOrWhiteSpace($env:FREEHAND_BASH)) {
        $low = $env:FREEHAND_BASH.Replace('/', '\').ToLowerInvariant()
        if ($low -notmatch '\\(system32|sysnative|windowsapps)\\' -and (Test-Path -LiteralPath $env:FREEHAND_BASH -PathType Leaf)) {
            return $env:FREEHAND_BASH
        }
    }
    $candidates = @()
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd -and $gitCmd.Source) {
        $loc = Split-Path -Parent $gitCmd.Source
        $p1 = Split-Path -Parent $loc
        if ($p1) {
            $candidates += (Join-Path $p1 'bin\bash.exe')
            $p2 = Split-Path -Parent $p1
            if ($p2) { $candidates += (Join-Path $p2 'bin\bash.exe') }
        }
    }
    foreach ($varName in @('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)')) {
        $val = [Environment]::GetEnvironmentVariable($varName)
        if (-not [string]::IsNullOrWhiteSpace($val)) {
            $candidates += (Join-Path $val 'Git\bin\bash.exe')
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Git\bin\bash.exe')
    }
    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand -PathType Leaf) {
            return $cand
        }
    }
    return ''
}

function Find-WindowsBrowser {
    $candidates = @()
    foreach ($varName in @('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)', 'LOCALAPPDATA')) {
        $root = [Environment]::GetEnvironmentVariable($varName)
        if ([string]::IsNullOrWhiteSpace($root)) { continue }
        $candidates += (Join-Path $root 'Google\Chrome\Application\chrome.exe')
        $candidates += (Join-Path $root 'Microsoft\Edge\Application\msedge.exe')
        $candidates += (Join-Path $root 'BraveSoftware\Brave-Browser\Application\brave.exe')
    }
    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand -PathType Leaf) { return $cand }
    }
    foreach ($bin in @('chrome', 'msedge', 'google-chrome', 'chromium')) {
        $cmd = Get-Command $bin -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    return ''
}

if ($Help) {
    Show-Usage
    return
}

$Extra = 'all'
if ($NoChannels -or $NoFeishu) {
    $Extra = ''
} elseif ($Feishu) {
    $Extra = 'feishu'
} elseif ($All) {
    $Extra = 'all'
}

$ReqVersion = $Version
if ([string]::IsNullOrWhiteSpace($ReqVersion) -and -not [string]::IsNullOrWhiteSpace($env:RAY_VERSION)) {
    $ReqVersion = $env:RAY_VERSION
}

$ForceGitHub = [bool]$GitHub
$VersionTag = ''
if (-not [string]::IsNullOrWhiteSpace($ReqVersion)) {
    $VersionTag = Normalize-RayTag $ReqVersion
    $ForceGitHub = $true
}

$RunSetup = [bool]$Setup
$SkipSetup = [bool]$NoSetup
if (-not [string]::IsNullOrWhiteSpace($FromBackup)) {
    $RunSetup = $true
    $SkipSetup = $false
}

$CallerPath = $env:Path
$Spec = $env:FREEHAND_INSTALL_SPEC
if ([string]::IsNullOrWhiteSpace($Spec)) {
    if ($ForceGitHub) {
        $Spec = Resolve-GitHubSpec $VersionTag
    } elseif (-not [string]::IsNullOrWhiteSpace($PSScriptRoot) -and
              (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'pyproject.toml')) -and
              (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'src\freehand\__init__.py'))) {
        $Spec = $PSScriptRoot
    } else {
        $Spec = Resolve-GitHubSpec $VersionTag
    }
}

$IsRemote = ($Spec -match '^(git\+|https?://|ssh://)')
if ($Editable -and $IsRemote) {
    if ($IsZh) {
        throw "错误：-Editable 需要本地源码目录，当前来源为：${Spec}"
    }
    throw "error: -Editable requires a local checkout path, got: ${Spec}"
}

$InstallSpec = $Spec
if (-not [string]::IsNullOrWhiteSpace($Extra) -and $InstallSpec -notmatch '\[[^\]]+\]') {
    if ($IsRemote) {
        $InstallSpec = "${DistName}[${Extra}] @ ${Spec}"
    } else {
        $InstallSpec = "${Spec}[${Extra}]"
    }
}

$HasUv = $false
if (Get-Command uv -ErrorAction SilentlyContinue) {
    $HasUv = $true
} else {
    $uvCandidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:XDG_BIN_HOME)) {
        $uvCandidates += (Join-Path $env:XDG_BIN_HOME 'uv.exe')
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $uvCandidates += (Join-Path $env:USERPROFILE '.local\bin\uv.exe')
        $uvCandidates += (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe')
    }
    foreach ($uvExe in $uvCandidates) {
        if (Test-Path -LiteralPath $uvExe -PathType Leaf) {
            Add-PathFront (Split-Path -Parent $uvExe)
            $HasUv = $true
            break
        }
    }
}

$UvArgs = @('tool', 'install', '--force')
if ($Upgrade) {
    $UvArgs += @('--reinstall', '--upgrade')
}
$UvArgs += @('--python', $PythonSpec)
if ($Editable) {
    $UvArgs += '--editable'
}
$UvArgs += $InstallSpec

function Format-DisplayArgs {
    param([string[]]$ArgList)
    $rendered = @()
    foreach ($a in $ArgList) {
        if ($a -match '[\s><@\[\]]') {
            $rendered += ('"' + $a.Replace('"', '\"') + '"')
        } else {
            $rendered += $a
        }
    }
    return ($rendered -join ' ')
}

if ($DryRun) {
    if (-not $HasUv -and -not $NoAutoUv) {
        Write-Host 'irm https://astral.sh/uv/install.ps1 | iex'
    }
    Write-Host ("uv " + (Format-DisplayArgs $UvArgs))
    Write-Host 'uv tool update-shell'
    Write-Host 'ray --version'
    if (-not $SkipSetup) {
        if (-not [string]::IsNullOrWhiteSpace($FromBackup)) {
            Write-Host "ray setup --from-backup `"${FromBackup}`""
        } elseif ($RunSetup) {
            Write-Host 'ray setup'
        }
    }
    return
}

if (-not $HasUv) {
    if ($NoAutoUv) {
        if ($IsZh) {
            throw "错误：安装 Ray（文鳐）需要 uv。请先运行：irm https://astral.sh/uv/install.ps1 | iex"
        }
        throw "error: uv is required to install Ray. Install uv first with: irm https://astral.sh/uv/install.ps1 | iex"
    }
    if ($IsZh) {
        Write-Host '正在自动安装 uv...'
    } else {
        Write-Host 'Installing uv...'
    }
    Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1' | Invoke-Expression
    if (-not [string]::IsNullOrWhiteSpace($env:XDG_BIN_HOME)) {
        Add-PathFront $env:XDG_BIN_HOME
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        Add-PathFront (Join-Path $env:USERPROFILE '.local\bin')
        Add-PathFront (Join-Path $env:USERPROFILE '.cargo\bin')
    }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        if ($IsZh) {
            throw '错误：uv 安装已完成，但在 PATH 中未找到 uv。请重开 PowerShell 后重试。'
        }
        throw 'error: uv installation finished, but uv was not found on PATH. Reopen PowerShell and retry.'
    }
}

$global:LASTEXITCODE = 0
& uv @UvArgs
if ($LASTEXITCODE -ne 0) {
    if ($IsZh) {
        throw "错误：uv 安装 Ray（文鳐）失败（退出码 ${LASTEXITCODE}）。"
    }
    throw "error: uv could not install Ray (exit code ${LASTEXITCODE})."
}

$binDir = ''
try {
    $rawBin = & uv tool dir --bin 2>$null
    if ($rawBin) {
        $binDir = ($rawBin | Select-Object -First 1).ToString().Trim()
    }
} catch {
}
if ([string]::IsNullOrWhiteSpace($binDir)) {
    if (-not [string]::IsNullOrWhiteSpace($env:UV_TOOL_BIN_DIR)) {
        $binDir = $env:UV_TOOL_BIN_DIR
    } elseif (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $binDir = Join-Path $env:USERPROFILE '.local\bin'
    }
}
if (-not [string]::IsNullOrWhiteSpace($binDir)) {
    $binDir = $binDir.Replace('/', '\')
    Add-PathFront $binDir
}

if (-not (Test-PathContainsDir $CallerPath $binDir) -and [string]::IsNullOrWhiteSpace($env:UV_TOOL_BIN_DIR)) {
    try {
        & uv tool update-shell 2>$null | Out-Null
    } catch {
    }
}

Write-Host ''
if ($Upgrade) {
    if ($IsZh) {
        Write-Host "Ray（文鳐）已升级到 ${binDir}（保留已有 ~/.ray-fh）。"
    } else {
        Write-Host "Ray (文鳐) upgraded in ${binDir} (existing ~/.ray-fh preserved)."
    }
} else {
    if ($IsZh) {
        Write-Host "Ray（文鳐）已安装到 ${binDir}。"
    } else {
        Write-Host "Ray (文鳐) installed into ${binDir}."
    }
}

$rayBin = ''
foreach ($name in @('ray.exe', 'ray', 'freehand.exe', 'freehand', 'freehand-wx.exe')) {
    if (-not [string]::IsNullOrWhiteSpace($binDir)) {
        $cand = Join-Path $binDir $name
        if (Test-Path -LiteralPath $cand -PathType Leaf) {
            $rayBin = $cand
            break
        }
    }
}
if ([string]::IsNullOrWhiteSpace($rayBin)) {
    $foundRay = Get-Command ray -ErrorAction SilentlyContinue
    if (-not $foundRay) { $foundRay = Get-Command freehand -ErrorAction SilentlyContinue }
    if ($foundRay) { $rayBin = $foundRay.Source }
}
if (-not [string]::IsNullOrWhiteSpace($rayBin)) {
    try {
        & $rayBin --version
    } catch {
    }
}

if (-not (Test-PathContainsDir $CallerPath $binDir)) {
    Write-Host ''
    if ($IsZh) {
        Write-Host "  已尝试执行 uv tool update-shell；若新终端仍找不到 ray，请将 ${binDir} 加入 PATH 或重开 PowerShell。"
    } else {
        Write-Host "  Attempted uv tool update-shell; reopen PowerShell (or add ${binDir} to PATH) for future terminals."
    }
}

Write-Host ''
$gitBash = Find-GitBash
$browserExe = Find-WindowsBrowser
$hasNpx = [bool](Get-Command npx -ErrorAction SilentlyContinue)
$hasCua = [bool](Get-Command cua-driver -ErrorAction SilentlyContinue)
if (-not $hasCua -and -not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
    $cuaLocal = Join-Path $env:USERPROFILE '.local\bin\cua-driver.exe'
    $hasCua = Test-Path -LiteralPath $cuaLocal -PathType Leaf
}

if ($IsZh) {
    Write-Host '宿主机能力检测：'
    Write-Host '  - 桌面环境：Windows GUI 可用'
    Write-Host '  - 后台服务：Windows 任务计划（免管理员 ONLOGON，失败自动回退 Startup 文件夹）'
    if (-not [string]::IsNullOrWhiteSpace($gitBash)) {
        Write-Host "  - Shell 环境：已检测到 Git Bash（${gitBash}）"
    } else {
        Write-Host '  - Shell 环境：未检测到 Git Bash（运行命令需先安装：winget install --id Git.Git -e）'
    }
    if ($hasCua) {
        Write-Host '  - 桌面控制：已找到 cua-driver'
    } else {
        Write-Host '  - 桌面控制：未安装 cua-driver（原生桌面 GUI 自动化可选项）'
    }
    if (-not [string]::IsNullOrWhiteSpace($browserExe)) {
        $browserNote = '已检测到 Chrome/Edge/Brave'
    } else {
        $browserNote = '未检测到 Chrome/Edge/Brave'
    }
    if ($hasNpx) {
        $browserNote = "${browserNote}；npx 已就绪（可通过以下命令添加 Playwright MCP：ray mcp add playwright --persistent -- npx -y @playwright/mcp@latest）"
    }
    Write-Host "  - 浏览器：${browserNote}"
} else {
    Write-Host 'Host capabilities check:'
    Write-Host '  - Desktop: Windows GUI available'
    Write-Host '  - Service: Windows Task Scheduler (admin-free ONLOGON, Startup folder fallback)'
    if (-not [string]::IsNullOrWhiteSpace($gitBash)) {
        Write-Host "  - Shell: Git Bash found (${gitBash})"
    } else {
        Write-Host '  - Shell: Git Bash not found (required for agent commands: winget install --id Git.Git -e)'
    }
    if ($hasCua) {
        Write-Host '  - Desktop control: cua-driver found'
    } else {
        Write-Host '  - Desktop control: cua-driver not installed (optional for native GUI automation)'
    }
    if (-not [string]::IsNullOrWhiteSpace($browserExe)) {
        $browserNote = 'Chrome/Edge/Brave found'
    } else {
        $browserNote = 'no Chrome/Edge/Brave detected'
    }
    if ($hasNpx) {
        $browserNote = "${browserNote}; npx ready (add Playwright MCP with: ray mcp add playwright --persistent -- npx -y @playwright/mcp@latest)"
    }
    Write-Host "  - Browser: ${browserNote}"
}

Write-Host ''
if ($IsZh) {
    Write-Host '快速开始（Ray / 文鳐；兼容别名：freehand、freehand-wx）：'
    Write-Host '  - 引导式配置：  ray setup                             # 初始化家目录、模型、通道、主动心跳与常驻服务'
    Write-Host '  - 选择模型：    ray model                             # 切换模型/订阅配置与自定义第三方 API'
    Write-Host '  - 登录态总览：  ray auth status                       # 查看已登录 CLI 与 API Key 状态（脱敏）'
    Write-Host '  - 综合体检：    ray doctor                            # 检查运行环境、Git Bash、助手目录与守护进程'
    Write-Host '  - 开机自启：    ray gateway service-config --install  # 免管理员注册 7x24 后台服务（静默无黑框）'
} else {
    Write-Host 'Quickstart (Ray / 文鳐; compatible aliases: freehand, freehand-wx):'
    Write-Host '  - Guided setup:   ray setup                             # home, model, channels, living presets, 24x7 service'
    Write-Host '  - Model picker:   ray model                             # switch model/subscription profile or custom API'
    Write-Host '  - Auth overview:  ray auth status                       # inspect logged-in CLIs & API keys (redacted)'
    Write-Host '  - Health check:   ray doctor                            # verify environment, Git Bash, home & daemon'
    Write-Host '  - Auto-start:     ray gateway service-config --install  # admin-free silent 24x7 Windows service'
}

$IsCi = ($env:CI -match '^(?i)(true|1)$')
if (-not $SkipSetup -and -not $IsCi -and -not [string]::IsNullOrWhiteSpace($rayBin)) {
    if (-not [string]::IsNullOrWhiteSpace($FromBackup)) {
        Write-Host ''
        & $rayBin setup --from-backup $FromBackup
    } elseif ($RunSetup) {
        Write-Host ''
        & $rayBin setup
    } elseif (-not $Upgrade -and [Environment]::UserInteractive) {
        $isRedirected = $true
        try {
            $isRedirected = ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected)
        } catch {
            $isRedirected = $true
        }
        if (-not $isRedirected) {
            Write-Host ''
            if ($IsZh) {
                $reply = Read-Host '现在运行交互式配置向导吗？[Y/n]'
            } else {
                $reply = Read-Host 'Run interactive setup now? [Y/n]'
            }
            if ([string]::IsNullOrWhiteSpace($reply) -or $reply -match '^(?i)(y|yes)$') {
                & $rayBin setup
            }
        }
    }
}
