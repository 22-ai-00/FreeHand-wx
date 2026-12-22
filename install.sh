#!/bin/sh
# Install Ray (文鳐) with uv.
#
# One-command fresh-machine install (macOS & Linux):
#   curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | bash
#   wget -qO- https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh
#
# Install a pinned release tag or upgrade cleanly (never touches ~/.ray-fh):
#   curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh -s -- --version v0.2.6
#   curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh -s -- --upgrade
#
# Local checkout:
#   ./install.sh                  # installs with all channel extras ([all]: lark-channel-sdk + lark-oapi + websockets) by default
#   ./install.sh --feishu         # Feishu WS only ([feishu])
#   ./install.sh --no-channels    # core + Telegram + Email only (no extra deps)
#   ./install.sh --editable       # editable install for local development
#
# Override the package source with FREEHAND_INSTALL_SPEC=<path-or-git-url> or RAY_VERSION=<vX.Y.Z>.
set -eu

REPO_URL="git+https://github.com/22-ai-00/ray.git"
TARBALL_URL="https://github.com/22-ai-00/ray/archive/refs/heads/main.tar.gz"
DIST_NAME="freehand-ai"
PYTHON_SPEC=">=3.11"
EXTRA="all"
EDITABLE=0
FORCE_GITHUB=0
DRY_RUN=0
RUN_SETUP=0
NO_SETUP=0
NO_AUTO_UV=0
UPGRADE=0
REQ_VERSION="${RAY_VERSION:-}"
FROM_BACKUP=""

_lang_from_token() {
    _raw="${1:-}"
    case "$_raw" in
        ""|C|c|POSIX|posix|C.UTF-8|C.utf8|c.UTF-8|c.utf8|POSIX.UTF-8|POSIX.utf8|UTF-8|utf-8|UTF8|utf8)
            return 1
            ;;
    esac
    _base="${_raw%%@*}"
    _base="${_base%%.*}"
    case "$_base" in
        ""|C|c|POSIX|posix|UTF-8|utf-8|UTF8|utf8) return 1 ;;
        zh|ZH|Zh|zh[-_]*|ZH[-_]*|Zh[-_]*) printf 'zh\n'; return 0 ;;
        *) printf 'en\n'; return 0 ;;
    esac
}

_override_from_token() {
    _raw="${1:-}"
    case "$_raw" in
        "") return 2 ;;
        auto|AUTO|system|SYSTEM|default|DEFAULT) return 1 ;;
        zh|ZH|Zh|zh[-_]*|ZH[-_]*|Zh[-_]*|chinese|CHINESE|cn|CN) printf 'zh\n'; return 0 ;;
        en|EN|En|en[-_]*|EN[-_]*|En[-_]*|english|ENGLISH) printf 'en\n'; return 0 ;;
        *) return 2 ;;
    esac
}

_parse_locale_file() {
    _f="$1"
    [ -r "$_f" ] || return 1
    _f_all=""
    _f_msg=""
    _f_lang=""
    while IFS= read -r _line || [ -n "$_line" ]; do
        while :; do
            case "$_line" in
                " "*|"	"*) _line="${_line#?}" ;;
                *) break ;;
            esac
        done
        case "$_line" in
            ""|"#"*) continue ;;
            "export "*)
                _line="${_line#export }"
                while :; do
                    case "$_line" in
                        " "*|"	"*) _line="${_line#?}" ;;
                        *) break ;;
                    esac
                done
                ;;
        esac
        case "$_line" in
            LC_ALL=*) _f_all="${_line#LC_ALL=}" ;;
            LC_MESSAGES=*) _f_msg="${_line#LC_MESSAGES=}" ;;
            LANG=*) _f_lang="${_line#LANG=}" ;;
        esac
    done < "$_f"
    for _val in "$_f_all" "$_f_msg" "$_f_lang"; do
        _val="${_val#\"}"
        _val="${_val%\"}"
        _val="${_val#\'}"
        _val="${_val%\'}"
        if _lang_from_token "$_val"; then
            return 0
        fi
    done
    return 1
}

detect_lang() {
    if [ -n "${RAY_LANG:-}" ]; then
        _rc=0
        _ov="$(_override_from_token "$RAY_LANG")" || _rc=$?
        if [ "$_rc" -eq 0 ]; then
            printf '%s\n' "$_ov"
            return 0
        fi
    elif [ -n "${FREEHAND_LANG:-}" ]; then
        _rc=0
        _ov="$(_override_from_token "$FREEHAND_LANG")" || _rc=$?
        if [ "$_rc" -eq 0 ]; then
            printf '%s\n' "$_ov"
            return 0
        fi
    fi

    for _val in "${LC_ALL:-}" "${LC_MESSAGES:-}" "${LANG:-}"; do
        if _lang_from_token "$_val"; then
            return 0
        fi
    done
    if [ -n "${LANGUAGE:-}" ]; then
        _old_ifs="${IFS:-}"
        IFS=':'
        for _part in $LANGUAGE; do
            IFS="$_old_ifs"
            if _lang_from_token "$_part"; then
                return 0
            fi
        done
        IFS="$_old_ifs"
    fi

    _os="$(uname -s 2>/dev/null || echo unknown)"
    if [ "$_os" = "Darwin" ] && command -v defaults >/dev/null 2>&1; then
        _apple_raw="$(defaults read -g AppleLanguages 2>/dev/null || true)"
        for _tok in $_apple_raw; do
            _clean="${_tok%,}"
            _clean="${_clean#\(}"
            _clean="${_clean%\)}"
            _clean="${_clean#\"}"
            _clean="${_clean%\"}"
            if _lang_from_token "$_clean"; then
                return 0
            fi
        done
    else
        for _lf in /etc/locale.conf /etc/default/locale; do
            if _parse_locale_file "$_lf"; then
                return 0
            fi
        done
    fi

    printf 'zh\n'
}

RAY_UI_LANG="$(detect_lang)"

usage() {
    if [ "$RAY_UI_LANG" = "zh" ]; then
        cat <<'EOF'
用法：install.sh [选项]

选项：
  --all                 安装全部消息通道依赖（lark-channel-sdk + lark-oapi + websockets）[默认]
  --feishu              仅安装飞书依赖（lark-channel-sdk + lark-oapi）
  --no-channels         跳过可选通道依赖（Telegram 与 Email 保持纯标准库）
  --no-feishu           --no-channels 的别名
  --editable            以可编辑模式安装本地源码目录
  --github              从 GitHub 安装，而非当前本地目录
  --version <vX.Y.Z>    安装指定发布标签（也可通过 RAY_VERSION=<vX.Y.Z> 指定）
  --upgrade             平滑升级已有 uv tool 安装（不修改 ~/.ray-fh）
  --setup               安装完成后自动运行 `ray setup`
  --no-setup            跳过安装后的 `ray setup` 引导提示
  --no-auto-uv          缺少 uv 时直接报错，不自动安装 uv
  --dry-run             仅打印解析后的安装步骤并退出
  -h, --help            显示此帮助信息
EOF
        return 0
    fi
    cat <<'EOF'
Usage: install.sh [options]

Options:
  --all                 Include all channel dependencies (lark-channel-sdk + lark-oapi + websockets) [default]
  --feishu              Include Feishu support only (lark-channel-sdk + lark-oapi)
  --no-channels         Skip optional channel dependencies (Telegram + Email remain stdlib)
  --no-feishu           Alias for --no-channels
  --editable            Install a local checkout in editable mode
  --github              Install from GitHub instead of the current checkout
  --version <vX.Y.Z>    Install a specific release tag (or set RAY_VERSION=<vX.Y.Z>)
  --upgrade             Upgrade an existing uv tool install cleanly without touching ~/.ray-fh
  --setup               Run `ray setup` automatically after install
  --no-setup            Skip the post-install `ray setup` prompt/handoff
  --no-auto-uv          Fail instead of auto-installing uv when uv is missing
  --dry-run             Print the resolved install steps and exit
  -h, --help            Show this help message
EOF
}

detect_uv_installer() {
    if command -v curl >/dev/null 2>&1; then
        uv_fetch="curl"
    elif command -v wget >/dev/null 2>&1; then
        uv_fetch="wget"
    else
        uv_fetch=""
    fi
}

prepend_path() {
    dir="$1"
    [ -n "$dir" ] || return 0
    case ":${PATH:-}:" in
        *":$dir:"*) ;;
        *) PATH="$dir${PATH:+:$PATH}"; export PATH ;;
    esac
}

normalize_tag() {
    raw="$1"
    case "$raw" in
        *[!A-Za-z0-9._+-]*|"")
            echo "error: invalid version tag: $raw" >&2
            exit 2
            ;;
        v*) printf '%s\n' "$raw" ;;
        [0-9]*) printf 'v%s\n' "$raw" ;;
        *) printf '%s\n' "$raw" ;;
    esac
}

resolve_github_spec() {
    tag="${1:-}"
    if [ -n "$tag" ]; then
        if command -v git >/dev/null 2>&1; then
            printf '%s@%s\n' "$REPO_URL" "$tag"
        else
            printf 'https://github.com/22-ai-00/ray/archive/refs/tags/%s.tar.gz\n' "$tag"
        fi
    elif command -v git >/dev/null 2>&1; then
        printf '%s\n' "$REPO_URL"
    else
        printf '%s\n' "$TARBALL_URL"
    fi
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --all) EXTRA="all" ;;
        --feishu) EXTRA="feishu" ;;
        --no-channels|--no-feishu) EXTRA="" ;;
        --editable) EDITABLE=1 ;;
        --github) FORCE_GITHUB=1 ;;
        --upgrade) UPGRADE=1 ;;
        --version)
            if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
                echo "error: --version requires a release tag (e.g. v0.2.0)" >&2
                exit 2
            fi
            REQ_VERSION="$2"
            FORCE_GITHUB=1
            shift
            ;;
        --version=*)
            REQ_VERSION="${1#--version=}"
            if [ -z "$REQ_VERSION" ]; then
                echo "error: --version requires a release tag (e.g. v0.2.0)" >&2
                exit 2
            fi
            FORCE_GITHUB=1
            ;;
        --setup) RUN_SETUP=1; NO_SETUP=0 ;;
        --no-setup) NO_SETUP=1; RUN_SETUP=0 ;;
        --no-auto-uv) NO_AUTO_UV=1 ;;
        --from-backup)
            if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
                echo "error: --from-backup requires a backup .tar.gz path" >&2
                exit 2
            fi
            FROM_BACKUP="$2"
            RUN_SETUP=1
            NO_SETUP=0
            shift
            ;;
        --from-backup=*)
            FROM_BACKUP="${1#--from-backup=}"
            if [ -z "$FROM_BACKUP" ]; then
                echo "error: --from-backup requires a backup .tar.gz path" >&2
                exit 2
            fi
            RUN_SETUP=1
            NO_SETUP=0
            ;;
        --dry-run) DRY_RUN=1 ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "error: unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

version_tag=""
if [ -n "$REQ_VERSION" ]; then
    version_tag="$(normalize_tag "$REQ_VERSION")"
    FORCE_GITHUB=1
fi

caller_path="${PATH:-}"
spec="${FREEHAND_INSTALL_SPEC:-}"
if [ -z "$spec" ]; then
    if [ "$FORCE_GITHUB" -eq 1 ]; then
        spec="$(resolve_github_spec "$version_tag")"
    elif [ -f "$0" ]; then
        script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
        if [ -f "$script_dir/pyproject.toml" ] && [ -f "$script_dir/src/freehand/__init__.py" ]; then
            spec="$script_dir"
        else
            spec="$(resolve_github_spec "$version_tag")"
        fi
    else
        spec="$(resolve_github_spec "$version_tag")"
    fi
fi

is_remote=0
case "$spec" in
    git+*|http://*|https://*|ssh://*) is_remote=1 ;;
esac

if [ "$EDITABLE" -eq 1 ] && [ "$is_remote" -eq 1 ]; then
    echo "error: --editable requires a local checkout path, got: $spec" >&2
    exit 2
fi

install_spec="$spec"
if [ -n "$EXTRA" ]; then
    case "$install_spec" in
        *"["*"]"*) ;;
        *)
            if [ "$is_remote" -eq 1 ]; then
                install_spec="${DIST_NAME}[${EXTRA}] @ ${spec}"
            else
                install_spec="${spec}[${EXTRA}]"
            fi
            ;;
    esac
fi

has_uv=0
if command -v uv >/dev/null 2>&1; then
    has_uv=1
elif [ -n "${XDG_BIN_HOME:-}" ] && [ -x "$XDG_BIN_HOME/uv" ]; then
    prepend_path "$XDG_BIN_HOME"
    has_uv=1
elif [ -x "$HOME/.local/bin/uv" ]; then
    prepend_path "$HOME/.local/bin"
    has_uv=1
elif [ -x "$HOME/.cargo/bin/uv" ]; then
    prepend_path "$HOME/.cargo/bin"
    has_uv=1
fi

uv_fetch=""
detect_uv_installer

if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$has_uv" -eq 0 ] && [ "$NO_AUTO_UV" -eq 0 ]; then
        if [ "$uv_fetch" = "wget" ]; then
            echo "wget -qO- https://astral.sh/uv/install.sh | sh"
        else
            echo "curl -LsSf https://astral.sh/uv/install.sh | sh"
        fi
    fi
    if [ "$EDITABLE" -eq 1 ]; then
        if [ "$UPGRADE" -eq 1 ]; then
            echo "uv tool install --force --reinstall --upgrade --python \"$PYTHON_SPEC\" --editable \"$install_spec\""
        else
            echo "uv tool install --force --python \"$PYTHON_SPEC\" --editable \"$install_spec\""
        fi
    else
        if [ "$UPGRADE" -eq 1 ]; then
            echo "uv tool install --force --reinstall --upgrade --python \"$PYTHON_SPEC\" \"$install_spec\""
        else
            echo "uv tool install --force --python \"$PYTHON_SPEC\" \"$install_spec\""
        fi
    fi
    echo "ray --version"
    if [ "$NO_SETUP" -eq 0 ]; then
        if [ -n "$FROM_BACKUP" ]; then
            echo "ray setup --from-backup \"$FROM_BACKUP\""
        elif [ "$RUN_SETUP" -eq 1 ]; then
            echo "ray setup"
        fi
    fi
    exit 0
fi

if [ "$has_uv" -eq 0 ]; then
    if [ "$NO_AUTO_UV" -eq 1 ]; then
        echo "error: uv is required to install Ray (文鳐)." >&2
        echo "Install uv first with:" >&2
        echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
        echo "  # or: wget -qO- https://astral.sh/uv/install.sh | sh" >&2
        exit 1
    fi
    if [ "$uv_fetch" = "curl" ]; then
        echo "Installing uv..."
        curl -LsSf https://astral.sh/uv/install.sh | sh
    elif [ "$uv_fetch" = "wget" ]; then
        echo "Installing uv..."
        wget -qO- https://astral.sh/uv/install.sh | sh
    else
        echo "error: curl or wget is required to auto-install uv." >&2
        echo "Install curl first, then re-run this script:" >&2
        echo "  Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y curl" >&2
        echo "  RHEL/Fedora:   sudo dnf install -y curl" >&2
        echo "  Alpine:        apk add curl" >&2
        exit 1
    fi
    if [ -n "${XDG_BIN_HOME:-}" ] && [ -d "$XDG_BIN_HOME" ]; then
        prepend_path "$XDG_BIN_HOME"
    fi
    if [ -d "$HOME/.local/bin" ]; then
        prepend_path "$HOME/.local/bin"
    fi
    if [ -d "$HOME/.cargo/bin" ]; then
        prepend_path "$HOME/.cargo/bin"
    fi
    if ! command -v uv >/dev/null 2>&1; then
        echo "error: uv installation finished, but uv was not found on PATH." >&2
        echo "Expected it under ${XDG_BIN_HOME:-$HOME/.local/bin}/uv, $HOME/.local/bin/uv, or $HOME/.cargo/bin/uv." >&2
        exit 1
    fi
fi

if [ "$EDITABLE" -eq 1 ]; then
    if [ "$UPGRADE" -eq 1 ]; then
        uv tool install --force --reinstall --upgrade --python "$PYTHON_SPEC" --editable "$install_spec"
    else
        uv tool install --force --python "$PYTHON_SPEC" --editable "$install_spec"
    fi
else
    if [ "$UPGRADE" -eq 1 ]; then
        uv tool install --force --reinstall --upgrade --python "$PYTHON_SPEC" "$install_spec"
    else
        uv tool install --force --python "$PYTHON_SPEC" "$install_spec"
    fi
fi

bin_dir="$(uv tool dir --bin 2>/dev/null || true)"
if [ -z "$bin_dir" ]; then
    bin_dir="${XDG_BIN_HOME:-$HOME/.local/bin}"
fi
echo
if [ "$UPGRADE" -eq 1 ]; then
    if [ "$RAY_UI_LANG" = "zh" ]; then
        echo "Ray（文鳐）已升级到 ${bin_dir}（保留已有 ~/.ray-fh）。"
    else
        echo "Ray（文鳐）upgraded in ${bin_dir} (existing ~/.ray-fh preserved)."
    fi
else
    if [ "$RAY_UI_LANG" = "zh" ]; then
        echo "Ray（文鳐）已安装到 ${bin_dir}。"
    else
        echo "Ray（文鳐）installed into ${bin_dir}."
    fi
fi

if [ -x "$bin_dir/ray" ]; then
    "$bin_dir/ray" --version || true
elif [ -x "$bin_dir/freehand" ]; then
    "$bin_dir/freehand" --version || true
elif [ -x "$bin_dir/freehand-wx" ]; then
    "$bin_dir/freehand-wx" --version || true
fi

case ":$caller_path:" in
    *":$bin_dir:"*) ;;
    *)
        if [ -z "${UV_TOOL_BIN_DIR:-}" ]; then
            uv tool update-shell >/dev/null 2>&1 || true
        fi
        echo
        if [ -f "$bin_dir/env" ]; then
            echo "  . \"$bin_dir/env\"     # or open a new terminal: $bin_dir is not on this shell's PATH yet"
        else
            echo "  export PATH=\"$bin_dir:\$PATH\"  # or open a new terminal: $bin_dir is not on this shell's PATH yet"
        fi
        ;;
esac

echo
os_name="$(uname -s 2>/dev/null || echo unknown)"
if [ "$RAY_UI_LANG" = "zh" ]; then
    echo "宿主机能力检测："
    if [ "$os_name" = "Darwin" ]; then
        echo "  - 桌面环境：macOS GUI 可用"
        echo "  - 后台服务：macOS launchd 可用"
    elif [ "$os_name" = "Linux" ]; then
        if [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${DISPLAY:-}" ]; then
            echo "  - 桌面环境：Linux GUI（Wayland + X11）"
        elif [ -n "${WAYLAND_DISPLAY:-}" ]; then
            echo "  - 桌面环境：Linux GUI（Wayland）"
        elif [ -n "${DISPLAY:-}" ]; then
            echo "  - 桌面环境：Linux GUI（X11）"
        elif [ -n "${SSH_CONNECTION:-}" ] || [ -n "${SSH_TTY:-}" ] || [ -n "${SSH_CLIENT:-}" ]; then
            echo "  - 桌面环境：Linux 无头 SSH（自动 --no-browser；Web IDE：ssh -L 18790:127.0.0.1:18790）"
        else
            echo "  - 桌面环境：Linux 无头模式（无 X11/Wayland 桌面）"
        fi
        if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
            uid_now="$(id -u 2>/dev/null || echo 1)"
            if [ "$uid_now" = "0" ]; then
                echo "  - 后台服务：systemd 系统级可用（/etc/systemd/system）"
            else
                xdg_rt="${XDG_RUNTIME_DIR:-}"
                if [ -z "$xdg_rt" ] && [ -d "/run/user/$uid_now" ]; then
                    xdg_rt="/run/user/$uid_now"
                fi
                if [ -n "$xdg_rt" ] && XDG_RUNTIME_DIR="$xdg_rt" systemctl --user show-environment >/dev/null 2>&1; then
                    cur_user="$(id -un 2>/dev/null || echo "${USER:-user}")"
                    echo "  - 后台服务：systemd --user 可用（提示：loginctl enable-linger ${cur_user}）"
                else
                    echo "  - 后台服务：检测到 systemd，但 user bus 不可用（请使用 --scope system 或 ray daemon start）"
                fi
            fi
        else
            echo "  - 后台服务：未启用 systemd（容器/WSL/无头环境 — 将自动回退为 ray daemon start）"
        fi
    elif [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
        echo "  - 桌面环境：$os_name GUI 可用"
    else
        echo "  - 桌面环境：无头模式（${os_name}）"
    fi
    if command -v cua-driver >/dev/null 2>&1 || [ -x "$HOME/.local/bin/cua-driver" ]; then
        echo "  - 桌面控制：已找到 cua-driver"
    else
        echo "  - 桌面控制：未安装 cua-driver（原生桌面 GUI 自动化可选项）"
    fi
    browser_note=""
    if [ "$os_name" = "Darwin" ] && [ -d "/Applications/Google Chrome.app" ]; then
        browser_note="已检测到 Chrome/Chromium"
    elif command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1 \
        || command -v chromium >/dev/null 2>&1 || command -v chromium-browser >/dev/null 2>&1; then
        browser_note="已检测到 Chrome/Chromium"
    else
        browser_note="未检测到 Chrome/Chromium"
    fi
    if command -v npx >/dev/null 2>&1; then
        browser_note="${browser_note}；npx 已就绪（可通过以下命令添加 Playwright MCP：ray mcp add playwright --persistent -- npx -y @playwright/mcp@latest）"
    fi
    echo "  - 浏览器：$browser_note"
else
    echo "Host capabilities check:"
    if [ "$os_name" = "Darwin" ]; then
        echo "  - Desktop: macOS GUI available"
        echo "  - Service: macOS launchd available"
    elif [ "$os_name" = "Linux" ]; then
        if [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${DISPLAY:-}" ]; then
            echo "  - Desktop: Linux GUI (Wayland + X11)"
        elif [ -n "${WAYLAND_DISPLAY:-}" ]; then
            echo "  - Desktop: Linux GUI (Wayland)"
        elif [ -n "${DISPLAY:-}" ]; then
            echo "  - Desktop: Linux GUI (X11)"
        elif [ -n "${SSH_CONNECTION:-}" ] || [ -n "${SSH_TTY:-}" ] || [ -n "${SSH_CLIENT:-}" ]; then
            echo "  - Desktop: Linux headless SSH (auto --no-browser; Web IDE: ssh -L 18790:127.0.0.1:18790)"
        else
            echo "  - Desktop: Linux headless (no X11/Wayland display)"
        fi
        if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
            uid_now="$(id -u 2>/dev/null || echo 1)"
            if [ "$uid_now" = "0" ]; then
                echo "  - Service: systemd system scope available (/etc/systemd/system)"
            else
                xdg_rt="${XDG_RUNTIME_DIR:-}"
                if [ -z "$xdg_rt" ] && [ -d "/run/user/$uid_now" ]; then
                    xdg_rt="/run/user/$uid_now"
                fi
                if [ -n "$xdg_rt" ] && XDG_RUNTIME_DIR="$xdg_rt" systemctl --user show-environment >/dev/null 2>&1; then
                    cur_user="$(id -un 2>/dev/null || echo "${USER:-user}")"
                    echo "  - Service: systemd --user available (tip: loginctl enable-linger $cur_user)"
                else
                    echo "  - Service: systemd detected, user bus unavailable (use --scope system or ray daemon start)"
                fi
            fi
        else
            echo "  - Service: systemd not active (container/WSL/headless — will fall back to ray daemon start)"
        fi
    elif [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
        echo "  - Desktop: $os_name GUI available"
    else
        echo "  - Desktop: headless ($os_name)"
    fi
    if command -v cua-driver >/dev/null 2>&1 || [ -x "$HOME/.local/bin/cua-driver" ]; then
        echo "  - Desktop control: cua-driver found"
    else
        echo "  - Desktop control: cua-driver not installed (optional for native GUI automation)"
    fi
    browser_note=""
    if [ "$os_name" = "Darwin" ] && [ -d "/Applications/Google Chrome.app" ]; then
        browser_note="Chrome/Chromium found"
    elif command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1 \
        || command -v chromium >/dev/null 2>&1 || command -v chromium-browser >/dev/null 2>&1; then
        browser_note="Chrome/Chromium found"
    else
        browser_note="no Chrome/Chromium detected"
    fi
    if command -v npx >/dev/null 2>&1; then
        browser_note="$browser_note; npx ready (add Playwright MCP with: ray mcp add playwright --persistent -- npx -y @playwright/mcp@latest)"
    fi
    echo "  - Browser: $browser_note"
fi

echo
if [ "$RAY_UI_LANG" = "zh" ]; then
    echo "快速开始（Ray / 文鳐；兼容别名：freehand、freehand-wx）："
    echo "  - 引导式配置：  ray setup          # 初始化家目录、模型、通道、主动心跳与常驻服务"
    echo "  - 选择模型：    ray model          # 切换模型/订阅配置与推理档位/引擎"
    echo "  - 登录态总览：  ray auth status    # 查看已登录 CLI 与 API Key 状态（脱敏）"
    echo "  - 综合体检：    ray doctor         # 检查运行环境、助手目录、守护进程与网关"
else
    echo "Quickstart (Ray / 文鳐; compatible aliases: freehand, freehand-wx):"
    echo "  - Guided setup:   ray setup          # home, model, channels, living presets, 24x7 service"
    echo "  - Model picker:   ray model          # switch model/subscription profile & effort/engine"
    echo "  - Auth overview:  ray auth status    # inspect logged-in CLIs & API keys (redacted)"
    echo "  - Health check:   ray doctor         # verify environment, assistant home, daemon & gateway"
fi

is_ci=0
case "${CI:-}" in
    true|TRUE|1) is_ci=1 ;;
esac

if [ "$NO_SETUP" -eq 0 ] && [ "$is_ci" -eq 0 ]; then
    ray_bin=""
    if [ -x "$bin_dir/ray" ]; then
        ray_bin="$bin_dir/ray"
    elif [ -x "$bin_dir/freehand" ]; then
        ray_bin="$bin_dir/freehand"
    else
        ray_bin="$(command -v ray 2>/dev/null || command -v freehand 2>/dev/null || true)"
    fi
    has_tty=0
    if { [ -t 0 ] || [ -t 1 ]; } && (exec </dev/tty >/dev/tty) 2>/dev/null; then
        has_tty=1
    fi
    if [ -n "$ray_bin" ] && [ -x "$ray_bin" ]; then
        if [ -n "$FROM_BACKUP" ]; then
            echo
            if [ "$has_tty" -eq 1 ] && [ ! -t 0 ]; then
                "$ray_bin" setup --from-backup "$FROM_BACKUP" </dev/tty
            else
                "$ray_bin" setup --from-backup "$FROM_BACKUP"
            fi
        elif [ "$RUN_SETUP" -eq 1 ]; then
            echo
            if [ "$has_tty" -eq 1 ] && [ ! -t 0 ]; then
                "$ray_bin" setup </dev/tty
            else
                "$ray_bin" setup
            fi
        elif [ "$UPGRADE" -eq 0 ] && [ "$has_tty" -eq 1 ]; then
            echo
            if [ "$RAY_UI_LANG" = "zh" ]; then
                printf '现在运行交互式配置向导吗？[Y/n]: ' >/dev/tty
            else
                printf 'Run interactive setup now? [Y/n]: ' >/dev/tty
            fi
            reply=""
            IFS= read -r reply </dev/tty || reply="n"
            case "$reply" in
                ""|y|Y|yes|YES|Yes)
                    "$ray_bin" setup </dev/tty
                    ;;
            esac
        fi
    fi
fi
