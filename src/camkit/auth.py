"""Store the Toolpath API key in the OS keychain.

The key lives in the system keyring (macOS Keychain, Windows Credential
Manager) under the service and user name ``camkit.engine`` reads. A non-empty
``TOOLPATH_API_KEY`` environment variable overrides the stored key. Keys are
read with a private prompt, or one line of standard input (``set --stdin``, for
the Fusion add-in's dialog), and never pass through arguments, files or logs.

    python -m camkit.auth set [--stdin] | clear | status
"""

from __future__ import annotations

import getpass
import os
import sys
from collections.abc import Callable, Sequence
from typing import TextIO

import keyring
import keyring.errors

from camkit.engine.engine import KEYRING_SERVICE, KEYRING_USERNAME
from camkit.errors import CamKitError, InvalidInput

ENV_VAR = "TOOLPATH_API_KEY"


def _unavailable(e: Exception) -> CamKitError:
    return CamKitError(
        "keyring_unavailable",
        f"The system keychain can't store the key ({type(e).__name__}). "
        f"Set the {ENV_VAR} environment variable instead.",
    )


def get_key() -> str | None:
    """The stored key, or None. Ignores ``TOOLPATH_API_KEY``."""
    try:
        stored = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except keyring.errors.KeyringError as e:
        raise _unavailable(e) from e
    return stored.strip() if stored else None


def set_key(key: str) -> None:
    """Store ``key`` in the keychain, replacing any stored key."""
    key = key.strip()
    if not key:
        raise InvalidInput("empty_api_key", "The API key is empty.")
    if any(c.isspace() or not c.isprintable() for c in key):
        raise InvalidInput(
            "invalid_api_key", "The API key contains spaces or controls."
        )
    try:
        keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, key)
        stored = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except keyring.errors.KeyringError as e:
        raise _unavailable(e) from e
    if stored != key:
        raise CamKitError(
            "keyring_unavailable",
            f"The system keychain did not keep the key. Set {ENV_VAR} instead.",
        )


def clear_key() -> bool:
    """Remove the stored key. Returns False when none was stored."""
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
    except keyring.errors.PasswordDeleteError:
        return False
    except keyring.errors.KeyringError as e:
        raise _unavailable(e) from e
    return True


def env_override() -> bool:
    return bool(os.environ.get(ENV_VAR, "").strip())


def status_line() -> str:
    """Where the key comes from, never the key itself."""
    source = (
        f"{ENV_VAR} (environment)"
        if env_override()
        else "system keychain"
        if get_key()
        else "none"
    )
    return f"API key source: {source}"


def prompt_and_set(
    *,
    prompt: Callable[[str], str] = getpass.getpass,
    out: Callable[[str], None] = print,
) -> None:
    """Ask for the key without echoing it, then store it."""
    set_key(prompt("Toolpath API key (input is hidden): "))
    _stored(out)


def _stored(out: Callable[[str], None]) -> None:
    out("Stored the API key in the system keychain.")
    if env_override():
        out(f"Note: {ENV_VAR} is set here and takes precedence over the stored key.")


def read_and_set(
    stream: TextIO | None = None, *, out: Callable[[str], None] = print
) -> None:
    """Store the key read as one line of ``stream`` (standard input)."""
    line = (sys.stdin if stream is None else stream).readline()
    key = line.rstrip("\r\n")
    if not key.strip():
        raise InvalidInput("empty_api_key", "No API key was given on standard input.")
    set_key(key)
    _stored(out)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = tuple(args)
    try:
        if command == ("set", "--stdin"):
            read_and_set()
        elif command == ("set",):
            prompt_and_set()
        elif command == ("clear",):
            print(
                "Removed the stored API key." if clear_key() else "No stored API key."
            )
        elif command == ("status",):
            print(status_line())
        else:
            print(
                "usage: python -m camkit.auth set [--stdin] | clear | status",
                file=sys.stderr,
            )
            return 2
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    except (KeyboardInterrupt, EOFError):
        print("\nNo key stored.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
