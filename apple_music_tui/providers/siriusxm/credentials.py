"""Read SiriusXM credentials from a gpg-encrypted file.

The file named by ``AppConfig.siriusxm_credentials_file`` holds the username on
line 1 and the password on line 2. It's decrypted with the user's own gpg
setup on each launch; plaintext is never written to disk or logged, and
error messages never include decrypted content or gpg's stderr.
"""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

DECRYPT_TIMEOUT = 120.0  # long enough to type a passphrase into pinentry


class CredentialsError(Exception):
    """Credentials couldn't be read; the message is user-facing and secret-free."""


async def load_credentials(path: Path, *, gpg: str = "gpg") -> tuple[str, str]:
    """Decrypt ``path`` and return ``(username, password)``.

    gpg runs with ``--no-tty`` and no stdin so it can never draw on the TUI's
    terminal; a passphrase, if needed, is asked for by gpg-agent's pinentry.

    Args:
        path: The encrypted credentials file.
        gpg: gpg executable name or path.

    Raises:
        CredentialsError: The file or gpg is missing, decryption failed or
            timed out, or the plaintext isn't two lines.
    """
    if not path.is_file():
        raise CredentialsError(f"SiriusXM credentials file not found: {path}")
    gpg_path = shutil.which(gpg)
    if gpg_path is None:
        raise CredentialsError("gpg is not installed; it's needed to read the SiriusXM credentials")
    proc = await asyncio.create_subprocess_exec(
        gpg_path, "--quiet", "--no-tty", "--decrypt", str(path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), DECRYPT_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise CredentialsError("Timed out waiting for gpg to decrypt the SiriusXM credentials") from None
    if proc.returncode != 0:
        raise CredentialsError(f"gpg couldn't decrypt the SiriusXM credentials file (exit {proc.returncode})")
    lines = out.decode("utf-8", errors="replace").splitlines()
    if len(lines) < 2 or not lines[0].strip() or not lines[1]:
        raise CredentialsError("The SiriusXM credentials file must contain a username line and a password line")
    return lines[0].strip(), lines[1].rstrip("\r")
