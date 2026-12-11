#!/usr/bin/env bash
# Shared operations for the root-owned installer and management command.

SERVICE_USER=vpn-panel-manager
SERVICE_NAME=vpn-panel-manager.service
DEPLOYMENT_LOCK=/run/lock/vpn-panel-manager.lock
INSTALL_ROOT=/opt/vpn-panel-manager
DATA_ROOT=/var/lib/vpn-panel-manager
CONFIG_DIR=/etc/vpn-panel-manager
BACKUP_DIR=/var/backups/vpn-panel-manager
UNIT_PATH=/etc/systemd/system/vpn-panel-manager.service
MANAGE_LINK=/usr/local/sbin/vpn-panel-manager
RELEASES=$INSTALL_ROOT/releases
CURRENT=$INSTALL_ROOT/current
SOURCE_REPO=$INSTALL_ROOT/source.git
BRANCH_FILE=$CONFIG_DIR/update-branch
ADMIN_DIR=$INSTALL_ROOT/admin
DATA_TOOL=$ADMIN_DIR/scripts/deployment_data.py
ENV_FILE=$CONFIG_DIR/runtime.env
DATABASE=$DATA_ROOT/data/vpn-panel-manager.sqlite3
KEY=$DATA_ROOT/secrets/panel.key
PYTHON_RUNTIME=$INSTALL_ROOT/python
UV_CACHE=$DATA_ROOT/uv-cache
UV_INSTALLER=$INSTALL_ROOT/uv-installer
UV=$UV_INSTALLER/bin/uv
PYTHON_VERSION=3.12.14
SYSTEM_PYTHON=/usr/bin/python3

notice() {
    printf '%s\n' "$*" >&2
}

fail() {
    notice "$*"
    return 1
}

require_root() {
    if (( EUID != 0 )); then
        fail 'Run this command with sudo.'
        return 1
    fi
    umask 077
}

lock_deployment() {
    local result
    exec 9>>"$DEPLOYMENT_LOCK" || { fail "Could not open the deployment lock: $DEPLOYMENT_LOCK"; return 1; }
    flock --nonblock --conflict-exit-code 75 9 && return 0
    result=$?
    exec 9>&-
    if (( result == 75 )); then
        fail 'Another VPN Panel Manager installation or management command is running. Finish or cancel it, then retry.'
    else
        fail 'Could not acquire the VPN Panel Manager deployment lock.'
    fi
}

check_platform() {
    local distro_id=$1 version=$2 architecture=$3
    case "$distro_id:$version" in
        ubuntu:22.04|ubuntu:24.04|debian:12) ;;
        *) fail 'Supported operating systems: Ubuntu 22.04, Ubuntu 24.04, and Debian 12.'; return 1 ;;
    esac
    case "$architecture" in
        amd64|arm64) ;;
        *) fail 'Supported architectures: amd64 and arm64.'; return 1 ;;
    esac
}

as_service_user() {
    runuser -u "$SERVICE_USER" -- env -i PATH=/usr/bin:/bin LC_ALL=C.UTF-8 LANGUAGE=en "$@"
}

app_command() (
    local release=$1
    shift
    cd -- "$release" || return 1
    as_service_user env VPN_PANEL_DATABASE_PATH="$DATABASE" VPN_PANEL_ENCRYPTION_KEY_FILE="$KEY" \
        PYTHONDONTWRITEBYTECODE=1 "$release/.venv/bin/python" -m app.main "$@"
)

fetch_install_commit() {
    local checkout=$1 store=$2
    # The online installer clones one commit. Import its shallow boundary into the local store.
    git -c safe.directory="$checkout" --git-dir="$store" fetch --no-tags --update-shallow -- "$checkout" HEAD || return 1
    git --git-dir="$store" rev-parse --verify 'FETCH_HEAD^{commit}'
}

deployment_uv() (
    # runuser inherits the caller's working directory, which may be /root.
    cd -- "$DATA_ROOT" || return 1
    as_service_user env UV_CACHE_DIR="$UV_CACHE" UV_PYTHON_INSTALL_DIR="$PYTHON_RUNTIME" \
        "$UV" --no-config "$@"
)

bootstrap_python() {
    local requirements=$1
    if [[ ! -x "$UV" ]]; then
        "$SYSTEM_PYTHON" -m venv "$UV_INSTALLER" || return 1
        "$UV_INSTALLER/bin/python" -m pip --isolated install --no-cache-dir --require-hashes \
            --only-binary=:all: --index-url https://pypi.org/simple -r "$requirements" || return 1
    fi
    chmod -R a+rX,go-w "$UV_INSTALLER" || return 1
    if ! find_python >/dev/null 2>&1; then
        install -d -m 0755 -o "$SERVICE_USER" -g "$SERVICE_USER" "$PYTHON_RUNTIME" || return 1
        deployment_uv python install --no-bin "$PYTHON_VERSION" || return 1
        chown -hR root:root "$PYTHON_RUNTIME" || return 1
        chmod -R a+rX,go-w "$PYTHON_RUNTIME" || return 1
    fi
    find_python >/dev/null
}

find_python() {
    deployment_uv python find --no-project --system --managed-python "$PYTHON_VERSION"
}

prepare_release() {
    local commit=$1 release python
    [[ "$commit" =~ ^[0-9a-f]{40,64}$ ]] || { fail 'Invalid commit ID.'; return 1; }
    release=$RELEASES/$commit
    if [[ -f "$release/.prepared" ]]; then
        return 0
    fi
    if [[ "$(readlink -f -- "$CURRENT" 2>/dev/null || true)" == "$release" ]]; then
        fail 'The active release is not fully prepared.'
        return 1
    fi
    if [[ -e "$release" ]]; then
        rm -rf -- "$release" || return 1
    fi
    install -d -m 0755 "$release" || return 1
    git --git-dir="$SOURCE_REPO" archive "$commit" | tar -xf - -C "$release" || return 1
    chmod -R u=rwX,go=rX "$release" || return 1
    python=$(find_python) || return 1
    install -d -m 0755 -o "$SERVICE_USER" -g "$SERVICE_USER" "$release/.venv" || return 1
    deployment_uv venv --python "$python" "$release/.venv" || return 1
    deployment_uv pip sync --require-hashes \
        --only-binary=:all: --default-index https://pypi.org/simple --python "$release/.venv/bin/python" \
        "$release/requirements.txt" || return 1
    chown -hR root:root "$release/.venv" || return 1
    chmod -R a+rX,go-w "$release/.venv" || return 1
    app_command "$release" --check || return 1
    touch "$release/.prepared"
}

activate_link() {
    local target=$1 staging
    staging=$(mktemp -d "$INSTALL_ROOT/.activate.XXXXXXXX") || return 1
    if ! ln -s -- "$target" "$staging/current" || ! mv -Tf -- "$staging/current" "$CURRENT"; then
        rm -rf -- "$staging"
        return 1
    fi
    rmdir -- "$staging"
}

backup_data() {
    local path="$BACKUP_DIR/$(date -u +%Y%m%dT%H%M%SZ)-$$-$RANDOM.tar.gz"
    "$SYSTEM_PYTHON" "$DATA_TOOL" backup --database "$DATABASE" --key "$KEY" \
        --config "$ENV_FILE" --archive "$path" || return 1
    printf '%s\n' "$path"
}

restore_files() {
    local archive=$1 uid gid
    uid=$(id -u "$SERVICE_USER") || return 1
    gid=$(id -g "$SERVICE_USER") || return 1
    install -d -m 0700 -o "$uid" -g "$gid" "$(dirname -- "$DATABASE")" "$(dirname -- "$KEY")" || return 1
    install -d -m 0700 "$(dirname -- "$ENV_FILE")" || return 1
    "$SYSTEM_PYTHON" "$DATA_TOOL" restore --database "$DATABASE" --key "$KEY" \
        --config "$ENV_FILE" --archive "$archive" --uid "$uid" --gid "$gid"
}

start_checked() {
    systemctl start "$SERVICE_NAME" || return 1
    sleep 2
    systemctl is-active --quiet "$SERVICE_NAME"
}

apply_target() {
    local target=$1 restore_archive=$2 should_start=$3
    if [[ -n "$restore_archive" ]]; then
        restore_files "$restore_archive" || return 1
    fi
    app_command "$target" --migrate || return 1
    activate_link "$target" || return 1
    if [[ "$should_start" == yes ]]; then
        start_checked || return 1
    fi
}

copy_original_state() {
    local path=$1 file name
    for name in database key config wal shm journal; do
        case "$name" in
            database) file=$DATABASE ;;
            key) file=$KEY ;;
            config) file=$ENV_FILE ;;
            *) file=$DATABASE-$name ;;
        esac
        if [[ -e "$file" || -L "$file" ]]; then
            cp -Pp -- "$file" "$path/$name" || return 1
        fi
    done
}

restore_original_state() {
    local path=$1 file name
    for name in database key config wal shm journal; do
        case "$name" in
            database) file=$DATABASE ;;
            key) file=$KEY ;;
            config) file=$ENV_FILE ;;
            *) file=$DATABASE-$name ;;
        esac
        rm -f -- "$file" || return 1
        if [[ -e "$path/$name" || -L "$path/$name" ]]; then
            cp -Pp -- "$path/$name" "$file" || return 1
        fi
    done
}

apply_with_rollback() {
    local target=$1 restore_archive=$2 should_start=$3 old='' checkpoint='' raw='' was_active=no
    if [[ -L "$CURRENT" ]]; then
        old=$(readlink -f -- "$CURRENT") || return 1
    fi
    if [[ -n "$restore_archive" ]]; then
        "$SYSTEM_PYTHON" "$DATA_TOOL" verify "$restore_archive" || return 1
    fi
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        was_active=yes
    fi
    systemctl stop "$SERVICE_NAME" || return 1
    if [[ -n "$restore_archive" ]]; then
        # A restore may be needed because the current files are corrupt or absent.
        if [[ -e "$DATABASE" ]] && checkpoint=$(backup_data); then
            printf 'Backup created before restore: %s\n' "$checkpoint"
        elif raw=$(mktemp -d "$BACKUP_DIR/before-restore.XXXXXXXX") && copy_original_state "$raw"; then
            printf 'Copy of the previous data files: %s\n' "$raw"
        else
            if [[ "$was_active" == yes ]]; then start_checked || true; fi
            return 1
        fi
    elif [[ -e "$DATABASE" ]]; then
        if ! checkpoint=$(backup_data); then
            if [[ "$was_active" == yes ]]; then
                start_checked || notice 'The previous service could not restart after the backup failed.'
            fi
            return 1
        fi
        printf 'Backup created before the change: %s\n' "$checkpoint"
    fi
    if [[ "$should_start" == preserve ]]; then
        should_start=$was_active
    fi

    if apply_target "$target" "$restore_archive" "$should_start"; then
        return 0
    fi

    notice 'The operation failed. Rolling back to the previous release and data.'
    systemctl stop "$SERVICE_NAME" || return 1
    if [[ -n "$checkpoint" ]]; then
        restore_files "$checkpoint" || { notice "Automatic rollback failed. Backup: $checkpoint"; return 1; }
    elif [[ -n "$raw" ]]; then
        restore_original_state "$raw" || { notice "Automatic rollback failed. Copy of previous data: $raw"; return 1; }
    fi
    if [[ -n "$old" ]]; then
        activate_link "$old" || return 1
    else
        rm -f -- "$CURRENT" || return 1
    fi
    if [[ "$was_active" == yes && -n "$old" ]]; then
        start_checked || { fail 'The previous files were restored, but the service could not start.'; return 1; }
    fi
    if [[ -n "$checkpoint" || -n "$raw" ]]; then
        notice 'The previous data and settings were restored.'
    fi
    return 1
}

confirm_action() {
    local answer
    read -r -p "$1 Type yes to confirm: " answer || return 1
    [[ "$answer" == yes ]]
}

prompt_credentials() {
    local token ids
    printf 'Enter your Telegram bot token: ' >&2
    read -rs token || return 1
    printf '\n' >&2
    read -r -p 'Authorized Telegram user IDs (comma-separated): ' ids || return 1
    printf '%s\n%s\n' "$token" "$ids" | "$SYSTEM_PYTHON" "$DATA_TOOL" configure "$ENV_FILE" \
        VPN_PANEL_BOT_TOKEN VPN_PANEL_AUTHORIZED_USER_IDS
}
