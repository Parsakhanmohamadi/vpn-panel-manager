import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr


class CredentialProtectionError(RuntimeError):
    """The encryption key or stored credential cannot be used."""


class CredentialCipher:
    def __init__(self, key_file: Path) -> None:
        try:
            descriptor = os.open(key_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as key_stream:
                metadata = os.fstat(key_stream.fileno())
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
                ):
                    raise CredentialProtectionError("The encryption key file must be private")
                key = key_stream.read(128).strip()
            self._fernet = Fernet(key)
        except (OSError, ValueError):
            raise CredentialProtectionError("Unable to load the encryption key") from None

    def encrypt(self, secret: SecretStr) -> bytes:
        return self._fernet.encrypt(secret.get_secret_value().encode("utf-8"))

    def decrypt(self, ciphertext: bytes) -> SecretStr:
        try:
            return SecretStr(self._fernet.decrypt(ciphertext).decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError):
            raise CredentialProtectionError("Unable to decrypt the stored credential") from None


def initialize_key_file(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent) as key_stream:
            key_stream.write(Fernet.generate_key() + b"\n")
            key_stream.flush()
            os.fsync(key_stream.fileno())
            try:
                os.link(key_stream.name, path)
            except FileExistsError:
                pass
    except OSError:
        raise CredentialProtectionError("Unable to initialize the encryption key") from None
    CredentialCipher(path)
