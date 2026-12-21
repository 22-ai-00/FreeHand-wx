#!/bin/sh
# Install Ray (文鳐) with uv.
#
# One-command fresh-machine install (macOS & Linux):
#   curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | bash
#   wget -qO- https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh
#
# Install a pinned release tag or upgrade cleanly (never touches ~/.ray-fh):
#   curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh -s -- --version v0.2.0
#   curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh -s -- --upgrade
#
# Local checkout:
#   ./install.sh                  # installs with all channel extras ([all]: lark-oapi + websockets) by default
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

usage() {
    cat <<'EOF'
Usage: install.sh [options]

Options:
  --all                 Include all channel dependencies (lark-oapi + websockets) [default]
  --feishu              Include Feishu WebSocket support only (lark-oapi)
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
    echo "Ray（文鳐）upgraded in $bin_dir (existing ~/.ray-fh preserved)."
else
    echo "Ray（文鳐）installed into $bin_dir."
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
echo "Host capabilities check:"
os_name="$(uname -s 2>/dev/null || echo unknown)"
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

echo
echo "Quickstart (Ray / 文鳐; compatible aliases: freehand, freehand-wx):"
echo "  - Guided setup:   ray setup          # home, model, channels, living presets, 24x7 service"
echo "  - Model picker:   ray model          # switch model/subscription profile & effort/engine"
echo "  - Auth overview:  ray auth status    # inspect logged-in CLIs & API keys (redacted)"
echo "  - Health check:   ray doctor         # verify environment, assistant home, daemon & gateway"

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
            printf 'Run interactive setup now? [Y/n] ' >/dev/tty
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
