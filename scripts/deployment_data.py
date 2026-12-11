"""Protect local deployment credentials, database snapshots and restore files."""

import argparse
import os
import re
import shutil
import sqlite3
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from cryptography.fernet import Fernet, InvalidToken

DATABASE, KEY, CONFIG = "database.sqlite3", "panel.key", "runtime.env"
MEMBERS = (DATABASE, KEY, CONFIG)
TOKEN_VAR = "VPN_PANEL_BOT_TOKEN"
USERS_VAR = "VPN_PANEL_AUTHORIZED_USER_IDS"


class DeploymentDataError(ValueError):
    pass


def _normalize_config(field: str, value: str) -> str:
    if field == TOKEN_VAR and re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", value):
        return value
    if field == USERS_VAR:
        value = value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        parts = [part.strip() for part in value.split(",")]
        if all(re.fullmatch(r"[1-9][0-9]{0,18}", part) and int(part) < 2**63 for part in parts):
            return ",".join(dict.fromkeys(parts))
    raise DeploymentDataError("Invalid Telegram bot token or authorized user IDs.")


def _config_values(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator and name in {TOKEN_VAR, USERS_VAR}:
            values[name] = value.strip()
    return values


def _require_config(path: Path) -> None:
    values = _config_values(path)
    for field in (TOKEN_VAR, USERS_VAR):
        _normalize_config(field, values.get(field, ""))


def configure(path: Path, changes: dict[str, str]) -> None:
    normalized = {field: _normalize_config(field, value) for field, value in changes.items()}
    content = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [line for line in content if line.partition("=")[0].strip() not in normalized]
    lines.extend(f"{field}={value}" for field, value in normalized.items())
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8") as draft:
        draft.write("\n".join(lines) + "\n")
        draft.flush()
        _require_config(Path(draft.name))
        _replace(Path(draft.name), path, uid=os.geteuid(), gid=os.getegid())


def _replace(source: Path, destination: Path, *, uid: int, gid: int) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as draft, source.open("rb") as stream:
            temporary = Path(draft.name)
            shutil.copyfileobj(stream, draft)
            os.fchown(draft.fileno(), uid, gid)
            draft.flush()
            os.fsync(draft.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_only(database: Path) -> sqlite3.Connection:
    return sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True)


def _validate_bundle(paths: dict[str, Path]) -> None:
    _require_config(paths[CONFIG])
    try:
        cipher = Fernet(paths[KEY].read_bytes().strip())
        with closing(_read_only(paths[DATABASE])) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise DeploymentDataError("The backup database failed its integrity check.")
            if db.execute("SELECT version_num FROM alembic_version").fetchone() is None:
                raise DeploymentDataError("Invalid backup database version.")
            for username, password in db.execute("SELECT encrypted_username, encrypted_password FROM panels"):
                cipher.decrypt(username)
                cipher.decrypt(password)
    except DeploymentDataError:
        raise
    except (ValueError, InvalidToken, sqlite3.Error):
        raise DeploymentDataError("The backup database and encryption key are invalid or incompatible.") from None


def backup(database: Path, key: Path, config: Path, output: Path) -> None:
    temporary = None
    try:
        if any(path.is_symlink() or not path.is_file() for path in (database, key, config)):
            raise DeploymentDataError("The database, encryption key, and configuration must be regular files.")
        with TemporaryDirectory() as work:
            snapshot = Path(work) / DATABASE
            with closing(_read_only(database)) as source, closing(sqlite3.connect(snapshot)) as destination:
                source.backup(destination)
            paths = {DATABASE: snapshot, KEY: key, CONFIG: config}
            _validate_bundle(paths)
            with NamedTemporaryFile(dir=output.parent, delete=False) as archive_file:
                temporary = Path(archive_file.name)
                with tarfile.open(fileobj=archive_file, mode="w:gz") as archive:
                    for member, path in paths.items():
                        archive.add(path, arcname=member, recursive=False)
                archive_file.flush()
                os.fsync(archive_file.fileno())
            # Publish atomically while refusing to overwrite an existing backup.
            os.link(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _unpack(archive_path: Path, work: Path) -> dict[str, Path]:
    files = {}
    with tarfile.open(archive_path, mode="r|gz") as archive:
        for entry in archive:
            if entry.name not in MEMBERS or entry.name in files or not entry.isfile():
                raise DeploymentDataError("Invalid backup archive structure.")
            path = work / entry.name
            source = archive.extractfile(entry)
            assert source is not None
            with source, path.open("xb") as target:
                shutil.copyfileobj(source, target)
            files[entry.name] = path
    if set(files) != set(MEMBERS):
        raise DeploymentDataError("The backup archive is missing required files.")
    _validate_bundle(files)
    return files


def verify(archive: Path) -> None:
    with TemporaryDirectory() as work:
        _unpack(archive, Path(work))


def restore(archive: Path, database: Path, key: Path, config: Path, *, uid: int, gid: int) -> None:
    with TemporaryDirectory() as work:
        files = _unpack(archive, Path(work))
        # The calling script has stopped the service and saved a rollback snapshot.
        for suffix in ("-wal", "-shm", "-journal"):
            database.with_name(f"{database.name}{suffix}").unlink(missing_ok=True)
        _replace(files[DATABASE], database, uid=uid, gid=gid)
        _replace(files[KEY], key, uid=uid, gid=gid)
        _replace(files[CONFIG], config, uid=os.geteuid(), gid=os.getegid())


def main() -> int:
    parser = argparse.ArgumentParser(description="VPN Panel Manager deployment data utility")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("backup", "restore"):
        command = commands.add_parser(name)
        for option in ("database", "key", "config", "archive"):
            command.add_argument(f"--{option}", type=Path, required=True)
        if name == "restore":
            command.add_argument("--uid", required=True, type=int)
            command.add_argument("--gid", required=True, type=int)
    for name in ("configure", "check-config"):
        command = commands.add_parser(name)
        command.add_argument("config", type=Path)
        if name == "configure":
            command.add_argument("fields", choices=(TOKEN_VAR, USERS_VAR), nargs="+")
    check = commands.add_parser("verify")
    check.add_argument("archive", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "configure":
            configure(args.config, dict(zip(args.fields, sys.stdin.read().splitlines(), strict=True)))
        elif args.command == "check-config":
            _require_config(args.config)
        elif args.command == "backup":
            backup(args.database, args.key, args.config, args.archive)
        elif args.command == "verify":
            verify(args.archive)
        else:
            restore(args.archive, args.database, args.key, args.config, uid=args.uid, gid=args.gid)
    except DeploymentDataError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, tarfile.TarError, EOFError, ValueError):
        print("The configuration or backup operation failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
