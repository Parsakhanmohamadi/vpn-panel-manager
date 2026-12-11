#!/usr/bin/env bash
set +x
set -Eeuo pipefail

# Process substitution passes a file descriptor, so there is no checkout next to this script.
if [[ "${BASH_SOURCE[0]}" == /dev/fd/* || "${BASH_SOURCE[0]}" == /proc/self/fd/* ]]; then
    bootstrap_checkout() (
        umask 077
        if ! command -v git >/dev/null || [[ ! -r /etc/ssl/certs/ca-certificates.crt ]]; then
            apt-get update
            DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git ca-certificates
        fi

        checkout=$(mktemp -d)
        trap 'rm -rf -- "$checkout"' EXIT
        git clone --depth 1 --branch feat/panel-tags-and-payments \
            https://github.com/Parsakhanmohamadi/vpn-panel-manager.git "$checkout"
        bash "$checkout/install.sh"
    )

    if (( $# != 0 )); then
        printf '%s\n' 'فرمان نصب آنلاین آرگومان نمی‌گیرد.' >&2
        exit 2
    fi
    if (( EUID != 0 )); then
        # sudo closes the descriptor; pass the loaded bootstrap function instead.
        sudo -- bash -Eeuo pipefail -c "$(declare -f bootstrap_checkout)"$'\n''bootstrap_checkout'
    else
        bootstrap_checkout
    fi
    exit 0
fi

SOURCE_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
# shellcheck source=scripts/deploy.sh
source "$SOURCE_ROOT/scripts/deploy.sh"

if [[ "${1:-}" == "--help" ]]; then
    printf '%s\n' 'استفاده: sudo ./install.sh' 'نصب از نسخهٔ commit‌شدهٔ همین checkout انجام می‌شود.'
    exit 0
fi
if (( $# != 0 )); then
    fail 'برای راهنما ./install.sh --help را اجرا کنید.'
    exit 2
fi
require_root
# shellcheck source=/dev/null
source /etc/os-release
check_platform "$ID" "$VERSION_ID" "$(dpkg --print-architecture)"
if [[ ! -d /run/systemd/system ]]; then
    fail 'برای نصب، systemd باید مدیر سرویس فعال سیستم باشد.'
    exit 1
fi
lock_deployment

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates git python3 python3-venv python3-cryptography util-linux tar gzip tzdata
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$DATA_ROOT" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
if [[ "$(id -u "$SERVICE_USER")" == 0 ]]; then
    fail 'حساب سرویس باید غیر Root باشد.'
    exit 1
fi
install -d -m 0755 "$INSTALL_ROOT" "$RELEASES" "$DATA_ROOT"
install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_ROOT/data" "$DATA_ROOT/secrets" "$UV_CACHE"
install -d -m 0700 "$CONFIG_DIR" "$BACKUP_DIR" "$ADMIN_DIR" "$ADMIN_DIR/scripts"

origin=$(git -c safe.directory="$SOURCE_ROOT" -C "$SOURCE_ROOT" remote get-url origin)
case "$origin" in
    https://*)
        authority=${origin#https://}
        if [[ "${authority%%/*}" == *@* ]]; then
            fail 'برای ریپوی خصوصی از اعتبارنامهٔ Git استفاده کنید. توکن را در URL قرار ندهید.'
            exit 1
        fi ;;
    ssh://*|git@*:*) ;;
    *) fail 'آدرس origin باید Git بر بستر HTTPS یا SSH باشد.'; exit 1 ;;
esac
if [[ ! -d "$SOURCE_REPO" ]]; then
    git init --bare "$SOURCE_REPO"
fi
if ! git --git-dir="$SOURCE_REPO" remote get-url origin >/dev/null 2>&1; then
    git --git-dir="$SOURCE_REPO" remote add origin "$origin"
fi
git -c safe.directory="$SOURCE_ROOT" --git-dir="$SOURCE_REPO" fetch --no-tags -- "$SOURCE_ROOT" HEAD
commit=$(git --git-dir="$SOURCE_REPO" rev-parse --verify 'FETCH_HEAD^{commit}')
branch=$(git -c safe.directory="$SOURCE_ROOT" -C "$SOURCE_ROOT" symbolic-ref --quiet --short HEAD || true)

bootstrap_python "$SOURCE_ROOT/scripts/installer-requirements.txt"
prepare_release "$commit"
release=$RELEASES/$commit
install -m 0700 "$release/manage.sh" "$ADMIN_DIR/manage.sh"
install -m 0600 "$release/scripts/deploy.sh" "$release/scripts/deployment_data.py" "$ADMIN_DIR/scripts/"
ln -sfn -- "$ADMIN_DIR/manage.sh" "$MANAGE_LINK"
if [[ ! -e "$ENV_FILE" ]]; then
    prompt_credentials
else
    "$SYSTEM_PYTHON" "$DATA_TOOL" check-config "$ENV_FILE"
fi
if [[ -f "$DATABASE" && ! -f "$KEY" ]]; then
    fail 'دیتابیس موجود است اما کلید آن پیدا نشد. کلید اصلی را بازیابی کنید.'
    exit 1
fi
app_command "$release" --init-key
install -m 0644 "$release/scripts/vpn-panel-manager.service" "$UNIT_PATH"
systemctl daemon-reload
apply_with_rollback "$RELEASES/$commit" '' yes
if [[ ! -e "$BRANCH_FILE" && -n "$branch" ]]; then
    printf '%s\n' "$branch" > "$BRANCH_FILE"
fi
systemctl enable "$SERVICE_NAME"
systemctl --no-pager status "$SERVICE_NAME"
