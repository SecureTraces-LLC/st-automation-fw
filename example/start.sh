#!/bin/sh

case $0 in
    /*) script_path=$0 ;;
    *) script_path=./$0 ;;
esac
CDPATH='' cd -P "${script_path%/*}" || exit 1

project_dir=$PWD
remaining=${PATH-}
safe_path=
while :; do
    directory=${remaining%%:*}
    case $directory in
        /*)
            directory=$(CDPATH='' cd -P "$directory" 2>/dev/null && pwd -P)
            case $directory/ in
                /|"$project_dir/"*) ;;
                *) safe_path=${safe_path:+$safe_path:}$directory ;;
            esac
            ;;
    esac
    case $remaining in
        *:*) remaining=${remaining#*:} ;;
        *) break ;;
    esac
done
PATH=$safe_path
export PATH

manual_uv_install() {
    printf '%s\n' 'uv is required. Install it with:' 'curl -LsSf https://astral.sh/uv/install.sh | sh' >&2
    exit 1
}

install_uv() (
    install_dir=$(mktemp -d) || exit 1
    trap 'rm -rf -- "$install_dir"' 0
    trap 'exit 1' HUP INT TERM
    installer=$install_dir/uv-installer.sh
    curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL \
        https://releases.astral.sh/installers/uv/latest/uv-installer.sh -o "$installer" &&
        sh "$installer"
)

find_installed_uv() {
    for directory in "${UV_INSTALL_DIR-}" "${XDG_BIN_HOME-}" \
        "${XDG_DATA_HOME:+$XDG_DATA_HOME/../bin}" "${HOME:+$HOME/.local/bin}"; do
        case $directory in
            /*) ;;
            *) continue ;;
        esac
        directory=$(CDPATH='' cd -P "$directory" 2>/dev/null && pwd -P) || continue
        case $directory in
            /|//|"$project_dir"|"$project_dir/"*) continue ;;
        esac
        if [ -f "$directory/uv" ] && [ -x "$directory/uv" ]; then
            uv_path=$directory/uv
            case $directory in
                *:*) ;;
                *) PATH=$PATH:$directory ;;
            esac
            return 0
        fi
    done
    return 1
}

[ -n "$safe_path" ] || manual_uv_install
if ! uv_path=$(command -v uv) && ! find_installed_uv; then
    [ -t 0 ] && command -v curl >/dev/null 2>&1 || manual_uv_install
    printf '%s ' 'uv is not installed. Install it now with the official installer from releases.astral.sh? [y/N]' >&2
    IFS= read -r answer || manual_uv_install
    case $answer in
        y|Y) install_uv || manual_uv_install ;;
        *) manual_uv_install ;;
    esac
    if ! find_installed_uv; then
        printf '%s\n' 'uv was not found after installation.' >&2
        manual_uv_install
    fi
fi

if ! command -v git >/dev/null 2>&1; then
    printf '%s\n' 'Git is required. Install it for your platform:' \
        'Debian or Ubuntu: sudo apt-get install git' \
        'Fedora: sudo dnf install git' \
        'macOS: xcode-select --install' \
        'See https://git-scm.com/install/ for other platforms.' >&2
    exit 1
fi

if [ ! -e uv.lock ]; then
    "$uv_path" lock || exit "$?"
fi
"$uv_path" sync --locked || exit "$?"

"$uv_path" run --locked python -c 'from sta_fw.setup_checks import chromium_install_exit_code; raise SystemExit(chromium_install_exit_code())'
probe_status=$?
case $probe_status in
    0) ;;
    3) "$uv_path" run --locked playwright install chromium || exit "$?" ;;
    *) exit "$probe_status" ;;
esac

if ! switch_file=$(command -p mktemp "${TMPDIR:-/tmp}/sta-fw-switch.XXXXXX"); then
    printf '%s\n' 'Could not create a temporary file, so this dashboard cannot switch projects.' >&2
    exec "$uv_path" run --locked sta-fw dashboard
fi
# The shell runs these after the dashboard exits, so the file never outlives the launcher.
trap 'command -p rm -f "$switch_file"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
STA_FW_SWITCH_FILE=$switch_file "$uv_path" run --locked sta-fw dashboard
dashboard_status=$?
switch_to=
if [ -s "$switch_file" ]; then
    IFS= read -r switch_to < "$switch_file"
fi
command -p rm -f "$switch_file"
trap - EXIT HUP INT TERM
if [ -n "$switch_to" ] && [ -f "$switch_to/start.sh" ]; then
    sh_path=$(command -p -v sh) || exit 1
    exec "$sh_path" "$switch_to/start.sh"
fi
exit "$dashboard_status"
