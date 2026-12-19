"""Shared credentials generated automatically for services on the same PC."""

import os
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from tempfile import NamedTemporaryFile, gettempdir
from urllib.parse import urlsplit


def load_local_secret(setting, service_url, filename):
    configured = os.environ.get(setting)
    if configured is not None:
        return configured or None
    if urlsplit(service_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        return None

    workspace = os.path.normcase(str(Path(__file__).resolve().parents[1]))
    directory = Path(gettempdir()) / f"adint-{sha256(workspace.encode()).hexdigest()[:24]}"
    secret_file = directory / filename
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        if not secret_file.exists():
            # Atomic publication ensures simultaneous starts use the same complete key.
            with NamedTemporaryFile(mode="w", encoding="ascii", dir=directory, delete=False) as temporary:
                temporary.write(token_hex(32))
            temporary_path = Path(temporary.name)
            try:
                os.link(temporary_path, secret_file)
            except FileExistsError:
                pass
            finally:
                temporary_path.unlink()
        return secret_file.read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeError):
        return None


def load_log_secret():
    return load_local_secret(
        "LOG_SERVICE_SECRET", os.environ.get("LOG_SERVICE_URL", "http://127.0.0.1:5007"), "log-service.key",
    )
