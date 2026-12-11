#!/usr/bin/env bash
set +x
set -Eeuo pipefail

ENTRY=$(readlink -f -- "${BASH_SOURCE[0]}")
SCRIPT_ROOT=$(dirname -- "$ENTRY")
# shellcheck source=scripts/deploy.sh
source "$SCRIPT_ROOT/scripts/deploy.sh"

usage() {
    printf '%s\n' 'استفاده: sudo vpn-panel-manager [فرمان]' \
        'فرمان‌ها: start, stop, restart, status, logs, token, users, backup, restore [FILE], update [BRANCH], uninstall'
}

change_credential() {
    local field=$1 value=''
    if [[ "$field" == VPN_PANEL_BOT_TOKEN ]]; then
        read -rs -p 'توکن جدید: ' value || return 1
        printf '\n' >&2
    else
        read -r -p 'آیدی عددی کاربران مجاز را با کاما وارد کنید: ' value || return 1
    fi
    printf '%s\n' "$value" | "$SYSTEM_PYTHON" "$DATA_TOOL" configure "$ENV_FILE" "$field" || return 1
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        systemctl restart "$SERVICE_NAME" || return 1
    fi
    printf '%s\n' 'تنظیمات ذخیره شد.'
}

restore_command() {
    local archive=${1:-} target
    if [[ -z "$archive" ]]; then
        read -r -p 'مسیر فایل پشتیبان: ' archive || return 1
    fi
    target=$(readlink -f -- "$CURRENT") || return 1
    confirm_action 'دیتابیس، کلید و تنظیمات فعلی از پشتیبان انتخابی بازیابی شوند؟' || return 0
    apply_with_rollback "$target" "$archive" preserve || return 1
    printf '%s\n' 'بازیابی انجام شد.'
}

update_command() {
    local branch=${1:-} commit
    if [[ -z "$branch" && -f "$BRANCH_FILE" ]]; then
        read -r branch < "$BRANCH_FILE" || return 1
    fi
    if [[ -z "$branch" ]]; then
        read -r -p 'نام شاخهٔ GitHub: ' branch || return 1
    fi
    git check-ref-format "refs/heads/$branch" || { fail 'نام شاخه معتبر نیست.'; return 1; }
    git --git-dir="$SOURCE_REPO" fetch --no-tags origin "refs/heads/$branch" || return 1
    commit=$(git --git-dir="$SOURCE_REPO" rev-parse --verify 'FETCH_HEAD^{commit}') || return 1
    if [[ "$(readlink -f -- "$CURRENT" 2>/dev/null)" == "$RELEASES/$commit" ]]; then
        printf '%s\n' 'این نسخه در حال حاضر نصب شده است.'
        return 0
    fi
    prepare_release "$commit" || return 1
    apply_with_rollback "$RELEASES/$commit" '' preserve || return 1
    printf '%s\n' "$branch" > "$BRANCH_FILE" || return 1
    printf 'به‌روزرسانی انجام شد. Commit: %s\n' "$commit"
}

uninstall_command() {
    confirm_action 'سرویس و فایل‌های برنامه حذف شوند؟ دیتابیس، کلید و پشتیبان‌ها حفظ می‌شوند.' || return 0
    systemctl disable --now "$SERVICE_NAME" || return 1
    rm -f -- "$UNIT_PATH" "$MANAGE_LINK" || return 1
    systemctl daemon-reload || return 1
    rm -rf -- "$INSTALL_ROOT" || return 1
    printf '%s\n' 'ربات حذف شد. دیتابیس، کلید و پشتیبان‌ها باقی مانده‌اند.'
    exit 0
}

run_command() {
    local command=$1
    shift
    case "$command" in
        start) start_checked ;;
        stop|restart) systemctl "$command" "$SERVICE_NAME" ;;
        status) systemctl --no-pager status "$SERVICE_NAME" ;;
        logs) journalctl --unit "$SERVICE_NAME" --lines=100 --no-pager ;;
        token) change_credential VPN_PANEL_BOT_TOKEN ;;
        users) change_credential VPN_PANEL_AUTHORIZED_USER_IDS ;;
        backup) backup_data ;;
        restore) restore_command "$@" ;;
        update) update_command "$@" ;;
        uninstall) uninstall_command ;;
        *) usage; return 2 ;;
    esac
}

if [[ "${1:-}" == --help ]]; then
    usage
    exit 0
fi
require_root
if [[ ! -L "$CURRENT" || ! -f "$DATA_TOOL" ]]; then
    fail 'VPN Panel Manager نصب نشده است.'
    exit 1
fi
if (( $# )); then
    lock_deployment
    run_command "$@"
    exit
fi
choices=(exit start stop restart status logs token users backup restore update uninstall)
while true; do
    printf '\n%s\n' '۱. شروع ربات' '۲. توقف ربات' '۳. راه‌اندازی مجدد' \
        '۴. وضعیت ربات' '۵. مشاهدهٔ لاگ‌ها' '۶. تغییر توکن تلگرام' '۷. تغییر کاربران مجاز' \
        '۸. پشتیبان‌گیری' '۹. بازیابی پشتیبان' '۱۰. به‌روزرسانی' '۱۱. حذف ربات' '۰. خروج'
    read -r -p 'انتخاب: ' number || exit 0
    [[ "$number" =~ ^([0-9]|1[01])$ ]] || continue
    [[ "$number" != 0 ]] || exit 0
    # Hold the deployment lock only for the selected operation, not while the menu is idle.
    ( lock_deployment; run_command "${choices[number]}" ) || printf '%s\n' 'فرمان کامل نشد.' >&2
    [[ -L "$CURRENT" ]] || exit 0
done
