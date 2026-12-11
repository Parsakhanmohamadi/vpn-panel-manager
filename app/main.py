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
    parser = argparse.ArgumentParser(description="VPN Panel Manager command-line interface")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--check", action="store_true", help="Validate local settings")
    commands.add_argument("--init-key", action="store_true", help="Create or validate the encryption key")
    commands.add_argument("--migrate", action="store_true", help="Apply database migrations")
    commands.add_argument("--run", action="store_true", help="Run the private Telegram bot")
    args = parser.parse_args(argv)
    if not any((args.check, args.init_key, args.migrate, args.run)):
        parser.print_help()
        return 0

    try:
        settings = Settings()
    except ValidationError as error:
        fields = sorted({str(item["loc"][0]) for item in error.errors(include_input=False) if item["loc"]})
        invalid_settings = ", ".join(f"VPN_PANEL_{field.upper()}" for field in fields)
        parser.exit(2, f"Invalid settings ({invalid_settings}).\n")

    if args.check:
        print("Local settings are valid.")
    elif args.init_key:
        try:
            initialize_key_file(settings.encryption_key_file)
        except CredentialProtectionError:
            parser.exit(1, "The encryption key file is unavailable or invalid.\n")
        print("Encryption key is ready.")
    elif args.migrate:
        try:
            upgrade_database(settings.database_path)
        except (CommandError, OSError, SQLAlchemyError):
            parser.exit(1, "Database migration failed.\n")
        print("Database schema is up to date.")
    else:
        if settings.bot_token is None or not settings.authorized_user_ids:
            parser.exit(2, "Configure a Telegram bot token and at least one authorized user ID.\n")
        try:
            asyncio.run(run_bot(settings.bot_token.get_secret_value(), settings.authorized_user_ids, settings))
        except (CredentialProtectionError, SQLAlchemyError, OSError):
            parser.exit(1, "Could not access the encryption key or database. Check the local setup.\n")
        except (TelegramAPIError, TokenValidationError):
            parser.exit(1, "The Telegram bot could not start. Check the token and network connection.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
