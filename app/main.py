import argparse
from collections.abc import Sequence

from pydantic import ValidationError

from app.config import Settings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ابزار بررسی تنظیمات VPN Panel Manager")
    parser.add_argument("--check", action="store_true", help="اعتبارسنجی تنظیمات محلی")
    args = parser.parse_args(argv)
    if not args.check:
        parser.print_help()
        return 0

    try:
        Settings()
    except ValidationError as error:
        fields = sorted({str(item["loc"][0]) for item in error.errors() if item["loc"]})
        invalid_settings = "، ".join(f"VPN_PANEL_{field.upper()}" for field in fields)
        parser.exit(2, f"تنظیمات نامعتبر است ({invalid_settings}).\n")

    print("تنظیمات محلی معتبر است.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
