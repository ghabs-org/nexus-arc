"""Shared social OAuth registrations. Deployment credentials take precedence."""
import json
import os
import tempfile
from pathlib import Path

from nexus.core.auth.credential_crypto import decrypt_secret, encrypt_secret

PREFIXES = {"linkedin": "NEXUS_LINKEDIN_CLIENT", "x": "NEXUS_X_CLIENT", "meta": "NEXUS_META_APP"}


def managed(provider):
    return any(os.getenv(PREFIXES[provider] + suffix, "").strip() for suffix in ("_ID", "_SECRET"))


def _path(provider):
    root = os.getenv("NEXUS_OAUTH_APP_DIR") or Path.home() / ".local/state/nexus/oauth-apps"
    return Path(root) / (PREFIXES[provider] + ".enc")


def credentials(provider):
    prefix = PREFIXES[provider]
    if managed(provider):
        return os.getenv(prefix + "_ID", "").strip(), os.getenv(prefix + "_SECRET", "").strip()
    try:
        data = json.loads(decrypt_secret(_path(provider).read_text()))
    except FileNotFoundError:
        return "", ""
    if data["provider"] != provider:
        raise ValueError("OAuth provider mismatch")
    return data["id"], data["secret"]


def configured(provider):
    """Keep other sign-in options available if a registration is unreadable."""
    try:
        return all(credentials(provider))
    except Exception:
        return False


def save(provider, client_id, secret):
    if managed(provider) or not all(v and len(v) <= 4096 and v.isprintable() for v in (client_id, secret)):
        raise ValueError("Invalid or deployment-managed registration")
    path = _path(provider)
    payload = encrypt_secret(json.dumps({"provider": provider, "id": client_id, "secret": secret}))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        try:
            stream.write(payload)
            stream.flush()
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)
