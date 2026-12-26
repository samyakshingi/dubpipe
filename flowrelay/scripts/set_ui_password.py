"""CLI helper generating scrypt password hashes and session secrets for FlowRelay Web Studio."""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import secrets
import sys

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32


def hash_password(password: str) -> str:
    """Hash `password` using stdlib scrypt into `scrypt$n$r$p$salt_b64$hash_b64` format."""
    if not password:
        raise ValueError("Password must not be empty.")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${dk_b64}"


def generate_session_secret() -> str:
    """Generate a CSPRNG URL-safe HMAC session signing key."""
    return secrets.token_urlsafe(32)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m flowrelay.scripts.set_ui_password",
        description=(
            "Generate STUDIO_UI_PASSWORD_HASH (scrypt) and STUDIO_UI_SESSION_SECRET "
            "lines to paste into your local root .env file (never writes files)."
        ),
    )
    parser.add_argument(
        "--password",
        default=None,
        help="Optional password for non-interactive use (omit to prompt securely).",
    )
    parser.add_argument(
        "--no-secret",
        action="store_true",
        help="Print only STUDIO_UI_PASSWORD_HASH without generating a new session secret.",
    )
    args = parser.parse_args(argv)

    pw = args.password
    if pw is None:
        pw1 = getpass.getpass("Enter new FlowRelay Studio password: ")
        pw2 = getpass.getpass("Confirm password: ")
        if not pw1:
            print("ERROR: Password cannot be empty.", file=sys.stderr)
            return 2
        if pw1 != pw2:
            print("ERROR: Passwords do not match.", file=sys.stderr)
            return 2
        pw = pw1
    elif not pw:
        print("ERROR: Password cannot be empty.", file=sys.stderr)
        return 2

    pw_hash = hash_password(pw)
    print("\nAdd these lines to your local root .env (DO NOT commit .env):\n")
    print(f"STUDIO_UI_PASSWORD_HASH={pw_hash}")
    if not args.no_secret:
        print(f"STUDIO_UI_SESSION_SECRET={generate_session_secret()}")
    print("\nThen restart .\\start_flowrelay.ps1 to activate the Web Studio API.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
