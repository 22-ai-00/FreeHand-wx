#!/bin/sh
# Install FreeHand-wx (Ray / 文鳐) with uv.
#
# One-command fresh-machine install:
#   curl -fsSL https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | bash
#
# Migrate from an existing backup:
#   curl -fsSL https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | bash -s -- \
#     --from-backup ~/ray-backup.tar.gz
#
# Local checkout:
#   ./install.sh                  # installs with all channel extras ([all]: lark-oapi + websockets) by default
#   ./install.sh --feishu         # Feishu WS only ([feishu])
#   ./install.sh --no-channels    # core + Telegram + Email only (no extra deps)
#   ./install.sh --editable       # editable install for local development
#
# Override the package source with FREEHAND_INSTALL_SPEC=<path-or-git-url>.
set -eu

REPO_URL="git+https://github.com/22-ai-00/FreeHand-wx.git"
TARBALL_URL="https://github.com/22-ai-00/FreeHand-wx/archive/refs/heads/main.tar.gz"
DIST_NAME="freehand-ai"
PYTHON_SPEC=">=3.11"
EXTRA="all"
EDITABLE=0
FORCE_GITHUB=0
DRY_RUN=0
RUN_SETUP=0
NO_SETUP=0
NO_AUTO_UV=0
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
  --setup               Run `freehand setup` automatically after install
  --no-setup            Skip the post-install `freehand setup` prompt/handoff
  --no-auto-uv          Fail instead of auto-installing uv when uv is missing
  --from-backup <path>  Restore backup tarball via `freehand setup --from-backup <path>`
  --dry-run             Print the resolved install steps and exit
  -h, --help            Show this help message
EOF
}

prepend_path() {
    dir="$1"
    [ -n "$dir" ] || return 0
    case ":${PATH:-}:" in
        *":$dir:"*) ;;
        *) PATH="$dir${PATH:+:$PATH}"; export PATH ;;
    esac
}

resolve_github_spec() {
    if command -v git >/dev/null 2>&1; then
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

caller_path="${PATH:-}"
spec="${FREEHAND_INSTALL_SPEC:-}"
if [ -z "$spec" ]; then
    if [ "$FORCE_GITHUB" -eq 1 ]; then
        spec="$(resolve_github_spec)"
    elif [ -f "$0" ]; then
        script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
        if [ -f "$script_dir/pyproject.toml" ] && [ -f "$script_dir/src/freehand/__init__.py" ]; then
            spec="$script_dir"
        else
            spec="$(resolve_github_spec)"
        fi
    else
        spec="$(resolve_github_spec)"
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
elif [ -x "$HOME/.local/bin/uv" ]; then
    prepend_path "$HOME/.local/bin"
    has_uv=1
elif [ -x "$HOME/.cargo/bin/uv" ]; then
    prepend_path "$HOME/.cargo/bin"
    has_uv=1
fi

if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$has_uv" -eq 0 ] && [ "$NO_AUTO_UV" -eq 0 ]; then
        echo "curl -LsSf https://astral.sh/uv/install.sh | sh"
    fi
    if [ "$EDITABLE" -eq 1 ]; then
        echo "uv tool install --force --python \"$PYTHON_SPEC\" --editable \"$install_spec\""
    else
        echo "uv tool install --force --python \"$PYTHON_SPEC\" \"$install_spec\""
    fi
    if [ "$NO_SETUP" -eq 0 ]; then
        if [ -n "$FROM_BACKUP" ]; then
            echo "freehand setup --from-backup \"$FROM_BACKUP\""
        elif [ "$RUN_SETUP" -eq 1 ]; then
            echo "freehand setup"
        fi
    fi
    exit 0
fi

if [ "$has_uv" -eq 0 ]; then
    if [ "$NO_AUTO_UV" -eq 1 ]; then
        echo "error: uv is required to install FreeHand-wx." >&2
        echo "Install uv first with:" >&2
        echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
        exit 1
    fi
    if ! command -v curl >/dev/null 2>&1; then
        echo "error: curl is required to auto-install uv." >&2
        echo "Install uv manually, then re-run this script." >&2
        exit 1
    fi
    echo "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    [ -d "$HOME/.local/bin" ] && prepend_path "$HOME/.local/bin"
    [ -d "$HOME/.cargo/bin" ] && prepend_path "$HOME/.cargo/bin"
    if ! command -v uv >/dev/null 2>&1; then
        echo "error: uv installation finished, but uv was not found on PATH." >&2
        echo "Expected it under $HOME/.local/bin/uv or $HOME/.cargo/bin/uv." >&2
        exit 1
    fi
fi

if [ "$EDITABLE" -eq 1 ]; then
    uv tool install --force --python "$PYTHON_SPEC" --editable "$install_spec"
else
    uv tool install --force --python "$PYTHON_SPEC" "$install_spec"
fi

bin_dir="$(uv tool dir --bin 2>/dev/null || echo "${XDG_BIN_HOME:-$HOME/.local/bin}")"
echo
echo "FreeHand-wx installed into $bin_dir."

if [ -x "$bin_dir/freehand-wx" ]; then
    "$bin_dir/freehand-wx" --version || true
fi
if [ -x "$bin_dir/freehand" ]; then
    "$bin_dir/freehand" --version || true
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
elif [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
    echo "  - Desktop: Linux GUI available"
else
    echo "  - Desktop: headless ($os_name)"
fi
if command -v cua-driver >/dev/null 2>&1 || [ -x "$HOME/.local/bin/cua-driver" ]; then
    echo "  - Desktop control: cua-driver found"
else
    echo "  - Desktop control: cua-driver not installed (optional for native GUI automation)"
fi
browser_note=""
if [ -d "/Applications/Google Chrome.app" ] || command -v google-chrome >/dev/null 2>&1 \
    || command -v chromium >/dev/null 2>&1; then
    browser_note="Chrome/Chromium found"
else
    browser_note="no Chrome/Chromium detected"
fi
if command -v npx >/dev/null 2>&1; then
    browser_note="$browser_note; npx ready (add Playwright MCP with: freehand mcp add playwright --persistent -- npx -y @playwright/mcp@latest)"
fi
echo "  - Browser: $browser_note"

echo
echo "Quickstart:"
echo "  - Guided setup:   freehand setup          # home, model, channels, living presets, 24x7 service"
echo "  - Model picker:   freehand model          # switch model/subscription profile & effort/engine"
echo "  - Auth overview:  freehand auth status    # inspect logged-in CLIs & API keys (redacted)"
echo "  - Health check:   freehand doctor         # verify environment, assistant home, daemon & gateway"

is_ci=0
case "${CI:-}" in
    true|TRUE|1) is_ci=1 ;;
esac

if [ "$NO_SETUP" -eq 0 ] && [ "$is_ci" -eq 0 ]; then
    freehand_bin="$bin_dir/freehand"
    if [ ! -x "$freehand_bin" ]; then
        freehand_bin="$(command -v freehand 2>/dev/null || true)"
    fi
    has_tty=0
    if { [ -t 0 ] || [ -t 1 ]; } && (exec </dev/tty >/dev/tty) 2>/dev/null; then
        has_tty=1
    fi
    if [ -n "$freehand_bin" ] && [ -x "$freehand_bin" ]; then
        if [ -n "$FROM_BACKUP" ]; then
            echo
            if [ "$has_tty" -eq 1 ] && [ ! -t 0 ]; then
                "$freehand_bin" setup --from-backup "$FROM_BACKUP" </dev/tty
            else
                "$freehand_bin" setup --from-backup "$FROM_BACKUP"
            fi
        elif [ "$RUN_SETUP" -eq 1 ]; then
            echo
            if [ "$has_tty" -eq 1 ] && [ ! -t 0 ]; then
                "$freehand_bin" setup </dev/tty
            else
                "$freehand_bin" setup
            fi
        elif [ "$has_tty" -eq 1 ]; then
            echo
            printf 'Run interactive setup now? [Y/n] ' >/dev/tty
            reply=""
            IFS= read -r reply </dev/tty || reply="n"
            case "$reply" in
                ""|y|Y|yes|YES|Yes)
                    "$freehand_bin" setup </dev/tty
                    ;;
            esac
        fi
    fi
fi
