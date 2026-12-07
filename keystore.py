"""
Where the API key lives between runs.

On Windows the key goes into Windows Credential Manager (the same vault Windows uses for saved passwords), through
the `keyring` package. If no system vault is available, it falls back to a file in your user profile that only your
account can read. The key is never written into this folder, so it can't end up in a git commit.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

SERVICE = "Perps Risk Calculator"
USER = "mfp-api-key"


def data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    d = base / "Perps Risk Calculator"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _vault():
    try:
        import keyring
        from keyring.backends import fail
        kr = keyring.get_keyring()
        if isinstance(kr, fail.Keyring) or getattr(kr, "priority", 1) <= 0:
            return None
        return keyring
    except Exception:
        return None


def _file() -> Path:
    return data_dir() / "key"


def valid_format(key: str) -> bool:
    return key.startswith(("fp_live_", "fp_test_")) and len(key) > 12 and key.isprintable() and " " not in key


def load() -> Optional[str]:
    kr = _vault()
    if kr:
        try:
            k = kr.get_password(SERVICE, USER)
            if k:
                return k
        except Exception:
            pass
    f = _file()
    if f.exists():
        k = f.read_text(encoding="utf-8").strip()
        if k:
            return k
    k = os.environ.get("MFP_API_KEY", "").strip()       # older setups that used setx
    return k or None


def save(key: str) -> str:
    """Store the key; returns where it went."""
    kr = _vault()
    if kr:
        try:
            kr.set_password(SERVICE, USER, key)
            if _file().exists():
                _file().unlink()
            return "Windows Credential Manager" if sys.platform == "win32" else "the system keychain"
        except Exception:
            pass
    f = _file()
    f.write_text(key, encoding="utf-8")
    try:
        os.chmod(f, 0o600)
    except OSError:
        pass
    return "your user profile"


def clear() -> None:
    kr = _vault()
    if kr:
        try:
            kr.delete_password(SERVICE, USER)
        except Exception:
            pass
    if _file().exists():
        _file().unlink()


def from_env_only() -> bool:
    """True when the only key we have is the old MFP_API_KEY environment variable (can't be removed from here)."""
    kr = _vault()
    stored = False
    if kr:
        try:
            stored = bool(kr.get_password(SERVICE, USER))
        except Exception:
            pass
    return not stored and not _file().exists() and bool(os.environ.get("MFP_API_KEY", "").strip())
