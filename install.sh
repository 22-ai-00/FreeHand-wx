#!/bin/sh
# Install FreeHand-wx (Ray / 文鳐) with uv.
#
# Local checkout:
#   ./install.sh                  # installs with all channel extras ([all]: lark-oapi + websockets) by default
#   ./install.sh --feishu         # Feishu WS only ([feishu])
#   ./install.sh --no-channels    # core + Telegram + Email only (no extra deps)
#   ./install.sh --editable       # editable install for local development
#
# Directly from GitHub:
#   curl -fsSL https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | bash
#
# Override the package source with FREEHAND_INSTALL_SPEC=<path-or-git-url>.
set -eu

REPO_URL="git+https://github.com/22-ai-00/FreeHand-wx.git"
DIST_NAME="freehand-ai"
EXTRA="all"
EDITABLE=0
FORCE_GITHUB=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: install.sh [options]

Options:
  --all          Include all channel dependencies (lark-oapi + websockets) [default]
  --feishu       Include Feishu WebSocket support only (lark-oapi)
  --no-channels  Skip optional channel dependencies (Telegram + Email remain stdlib)
  --no-feishu    Alias for --no-channels
  --editable     Install a local checkout in editable mode
  --github       Install from GitHub instead of the current checkout
  --dry-run      Print the resolved install command and exit
  -h, --help     Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --all) EXTRA="all" ;;
        --feishu) EXTRA="feishu" ;;
        --no-channels|--no-feishu) EXTRA="" ;;
        --editable) EDITABLE=1 ;;
        --github) FORCE_GITHUB=1 ;;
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
        spec="$REPO_URL"
    elif [ -f "$0" ]; then
        script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
        if [ -f "$script_dir/pyproject.toml" ] && [ -f "$script_dir/src/freehand/__init__.py" ]; then
            spec="$script_dir"
        else
            spec="$REPO_URL"
        fi
    else
        spec="$REPO_URL"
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

if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$EDITABLE" -eq 1 ]; then
        echo "uv tool install --force --editable \"$install_spec\""
    else
        echo "uv tool install --force \"$install_spec\""
    fi
    exit 0
fi

if ! command -v uv >/dev/null 2>&1; then
    echo "error: uv is required to install FreeHand-wx." >&2
    echo "Install uv first with:" >&2
    echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
fi

if [ "$EDITABLE" -eq 1 ]; then
    uv tool install --force --editable "$install_spec"
else
    uv tool install --force "$install_spec"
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
        echo
        if [ -f "$bin_dir/env" ]; then
            echo "  . \"$bin_dir/env\"     # or open a new terminal: $bin_dir is not on this shell's PATH yet"
        else
            echo "  uv tool update-shell   # then open a new terminal: $bin_dir is not on this shell's PATH yet"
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
echo "Quickstart (4 steps):"
echo "  1. Configure a model:   freehand provider detect  # or freehand provider add <name> --api-key-stdin --use"
echo "  2. Channels (optional): freehand gateway add-channel feishu|telegram|discord|slack|dingtalk|email --reload"
echo "  3. Start 24x7 daemon:   freehand daemon start && freehand gateway service-config --install"
echo "  4. Pair & live loop:    freehand gateway allow <platform> <owner-id> && freehand cron install-living --enable"
