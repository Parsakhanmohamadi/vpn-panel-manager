import argparse
import asyncio
from collections.abc import Sequence

from aiogram.exceptions import TelegramAPIError
from aiogram.utils.token import TokenValidationError
from alembic.util import CommandError
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.bot import run_bot
from app.config import Settings
from app.database.migrate import upgrade_database
from app.services.security import CredentialProtectionError, initialize_key_file


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ابزار مدیریت VPN Panel Manager")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--check", action="store_true", help="اعتبارسنجی تنظیمات محلی")
    commands.add_argument("--init-key", action="store_true", help="ایجاد یا بررسی کلید رمزنگاری")
    commands.add_argument("--migrate", action="store_true", help="اجرای Migrationهای دیتابیس")
    commands.add_argument("--run", action="store_true", help="اجرای ربات خصوصی تلگرام")
    args = parser.parse_args(argv)
    if not any((args.check, args.init_key, args.migrate, args.run)):
        parser.print_help()
        return 0

    try:
        settings = Settings()
    except ValidationError as error:
        fields = sorted({str(item["loc"][0]) for item in error.errors(include_input=False) if item["loc"]})
        invalid_settings = "، ".join(f"VPN_PANEL_{field.upper()}" for field in fields)
        parser.exit(2, f"تنظیمات نامعتبر است ({invalid_settings}).\n")

    if args.check:
        print("تنظیمات محلی معتبر است.")
    elif args.init_key:
        try:
            initialize_key_file(settings.encryption_key_file)
        except CredentialProtectionError:
            parser.exit(1, "فایل کلید رمزنگاری در دسترس نیست یا نامعتبر است.\n")
        print("کلید رمزنگاری آماده است.")
    elif args.migrate:
        try:
            upgrade_database(settings.database_path)
        except (CommandError, OSError, SQLAlchemyError):
            parser.exit(1, "به‌روزرسانی ساختار دیتابیس انجام نشد.\n")
        print("ساختار دیتابیس به‌روز است.")
    else:
        if settings.bot_token is None or not settings.authorized_user_ids:
            parser.exit(2, "برای اجرای ربات، توکن تلگرام و دست‌کم یک آیدی مجاز را تنظیم کنید.\n")
        try:
            asyncio.run(run_bot(settings.bot_token.get_secret_value(), settings.authorized_user_ids, settings))
        except (CredentialProtectionError, SQLAlchemyError, OSError):
            parser.exit(1, "دسترسی به کلید یا دیتابیس ممکن نیست. آماده‌سازی محلی را بررسی کنید.\n")
        except (TelegramAPIError, TokenValidationError):
            parser.exit(1, "راه‌اندازی ربات تلگرام ناموفق بود. توکن و اتصال را بررسی کنید.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
