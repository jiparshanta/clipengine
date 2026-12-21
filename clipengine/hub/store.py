"""Local storage for the posting hub: app credentials, connected accounts and their tokens.

Everything lives under ~/.clipengine/hub (override with CLIPENGINE_HUB_DIR), outside the repo:

* hub.key       random key, file mode 0600
* secrets.json  app secrets and account tokens, encrypted with the key (Fernet, from `cryptography`); if that
                package is missing the file is written in plain JSON with mode 0600 and a warning is shown
* hub.json      non-secret settings: accounts (platform, brand, name, per-day pace, caption template ...) and
                the global dry-run switch
* queue.db      the posting queue (see queue.py)

Tokens are never returned by the HTTP API and never written to logs.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path

PLATFORMS = ("instagram", "facebook", "tiktok", "youtube")
# app credentials per platform family: Instagram and Facebook Pages share one Meta app
APP_OF = {"instagram": "meta", "facebook": "meta", "tiktok": "tiktok", "youtube": "google"}
APPS = ("meta", "tiktok", "google")

# Per account, per rolling 24 hours. "official" is the platform's published limit (docs/PUBLISHING.md);
# "ceiling" is the most the hub will ever allow (well under the official limit); "default" is the starting pace.
LIMITS = {
    "instagram": {"official": 50, "ceiling": 10, "default": 3, "gap_h": 3.0},
    "facebook": {"official": 30, "ceiling": 10, "default": 3, "gap_h": 3.0},
    "tiktok": {"official": 15, "ceiling": 6, "default": 3, "gap_h": 3.0},
    "youtube": {"official": 100, "ceiling": 10, "default": 3, "gap_h": 3.0},
}
YOUTUBE_PROJECT_DAILY = 90   # uploads per Google project per day across all channels (Google's default quota: 100)

DEFAULT_SETTINGS = {
    "per_day": None,              # None -> LIMITS[platform]["default"]
    "gap_h": None,                # None -> LIMITS[platform]["gap_h"]
    "caption_template": "{caption}\n\n{hashtags}",
    "title_template": "{title}",  # YouTube title / Facebook title
    "hashtags": "",
    "enabled": True,
    "dry_run": True,              # every new account starts in dry run; turn it off once a dry run looks right
    # YouTube only
    "youtube_privacy": "public",  # public | unlisted | private
    "made_for_kids": None,        # YouTube requires the channel owner to declare this; uploads wait until it is set
    "synthetic_media": False,     # YouTube "altered or synthetic content" disclosure
    # TikTok only
    "tiktok_mode": "draft",       # draft: send to the TikTok inbox to finish in the app; direct: post via the API
    # Instagram only
    "share_to_feed": True,
}

_lock = threading.RLock()


def hub_dir() -> Path:
    d = Path(os.environ.get("CLIPENGINE_HUB_DIR") or (Path.home() / ".clipengine" / "hub"))
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        return None
    kf = hub_dir() / "hub.key"
    if not kf.exists():
        _write_private(kf, Fernet.generate_key())
    return Fernet(kf.read_bytes().strip())


def encryption_status() -> dict:
    ok = _fernet() is not None
    return {"encrypted": ok, "warning": None if ok else
            "Tokens are stored unencrypted (file mode 0600). Install the 'cryptography' package to encrypt them."}


# ------------------------------------------------------------------ secrets (encrypted)

def _load_secrets() -> dict:
    p = hub_dir() / "secrets.json"
    if not p.exists():
        return {"apps": {}, "tokens": {}}
    raw = p.read_bytes()
    f = _fernet()
    if raw.startswith(b"{"):
        return json.loads(raw)
    if f is None:
        raise RuntimeError("secrets.json is encrypted but the 'cryptography' package is not installed")
    return json.loads(f.decrypt(raw))


def _save_secrets(d: dict) -> None:
    raw = json.dumps(d).encode()
    f = _fernet()
    _write_private(hub_dir() / "secrets.json", f.encrypt(raw) if f else raw)


def set_app(app: str, client_id: str, client_secret: str) -> None:
    if app not in APPS:
        raise ValueError(f"unknown app {app!r}")
    client_id, client_secret = (client_id or "").strip(), (client_secret or "").strip()
    if not client_id or not client_secret:
        raise ValueError("give both the app id and the app secret")
    with _lock:
        s = _load_secrets()
        s.setdefault("apps", {})[app] = {"client_id": client_id, "client_secret": client_secret}
        _save_secrets(s)


def get_app(app: str) -> dict | None:
    with _lock:
        return (_load_secrets().get("apps") or {}).get(app)


def remove_app(app: str) -> None:
    with _lock:
        s = _load_secrets()
        (s.get("apps") or {}).pop(app, None)
        _save_secrets(s)


def get_token(account_id: str) -> dict:
    with _lock:
        return dict((_load_secrets().get("tokens") or {}).get(account_id) or {})


def set_token(account_id: str, token: dict) -> None:
    with _lock:
        s = _load_secrets()
        s.setdefault("tokens", {})[account_id] = token
        _save_secrets(s)


def _drop_token(account_id: str) -> None:
    with _lock:
        s = _load_secrets()
        (s.get("tokens") or {}).pop(account_id, None)
        _save_secrets(s)


# ------------------------------------------------------------------ settings and accounts (not secret)

def _load() -> dict:
    p = hub_dir() / "hub.json"
    if not p.exists():
        return {"dry_run": True, "accounts": []}
    return json.loads(p.read_text())


def _save(d: dict) -> None:
    _write_private(hub_dir() / "hub.json", json.dumps(d, indent=1).encode())


def global_dry_run() -> bool:
    with _lock:
        return bool(_load().get("dry_run", True))


def set_global_dry_run(on: bool) -> None:
    with _lock:
        d = _load()
        d["dry_run"] = bool(on)
        _save(d)


def accounts() -> list[dict]:
    with _lock:
        return [_with_defaults(a) for a in _load().get("accounts", [])]


def get_account(account_id: str) -> dict:
    for a in accounts():
        if a["id"] == account_id:
            return a
    raise KeyError(f"no account {account_id!r}")


def _with_defaults(a: dict) -> dict:
    a = dict(a)
    st = {**DEFAULT_SETTINGS, **(a.get("settings") or {})}
    lim = LIMITS[a["platform"]]
    st["per_day"] = min(int(st["per_day"] or lim["default"]), lim["ceiling"])
    st["gap_h"] = max(float(st["gap_h"] or lim["gap_h"]), 1.0)
    a["settings"] = st
    return a


def upsert_account(platform: str, remote_id: str, name: str, token: dict, brand: str | None = None,
                   extra: dict | None = None, demo: bool = False) -> dict:
    """Add or refresh a connected account. Keyed by (platform, remote_id); settings survive a reconnect."""
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    with _lock:
        d = _load()
        for a in d["accounts"]:
            if a["platform"] == platform and a["remote_id"] == str(remote_id):
                a.update({"name": name, "extra": extra or a.get("extra") or {}, "connected_at": int(time.time())})
                if brand:
                    a["brand"] = brand
                _save(d)
                set_token(a["id"], token)
                return _with_defaults(a)
        a = {"id": f"{platform[:2]}_{uuid.uuid4().hex[:10]}", "platform": platform, "remote_id": str(remote_id),
             "name": name, "brand": brand or _slug(name), "extra": extra or {}, "demo": bool(demo),
             "connected_at": int(time.time()), "settings": {}}
        d["accounts"].append(a)
        _save(d)
    set_token(a["id"], token)
    return _with_defaults(a)


SETTING_TYPES = {"per_day": int, "gap_h": float, "caption_template": str, "title_template": str, "hashtags": str,
                 "enabled": bool, "dry_run": bool, "youtube_privacy": str, "made_for_kids": bool,
                 "synthetic_media": bool, "tiktok_mode": str, "share_to_feed": bool}


def update_settings(account_id: str, changes: dict, brand: str | None = None) -> dict:
    clean = {}
    for k, v in (changes or {}).items():
        if k not in SETTING_TYPES:
            raise ValueError(f"unknown setting {k!r}")
        t = SETTING_TYPES[k]
        if v is None and k == "made_for_kids":
            clean[k] = None
            continue
        if t is bool and not isinstance(v, bool):
            raise ValueError(f"{k} must be true or false")
        v = t(v)
        if k in ("caption_template", "title_template", "hashtags") and len(v) > 2200:
            raise ValueError(f"{k} is too long")
        if k == "youtube_privacy" and v not in ("public", "unlisted", "private"):
            raise ValueError("youtube_privacy must be public, unlisted or private")
        if k == "tiktok_mode" and v not in ("draft", "direct"):
            raise ValueError("tiktok_mode must be draft or direct")
        if k == "per_day" and v < 1:
            raise ValueError("per_day must be at least 1")
        clean[k] = v
    with _lock:
        d = _load()
        for a in d["accounts"]:
            if a["id"] == account_id:
                if "per_day" in clean:
                    ceiling = LIMITS[a["platform"]]["ceiling"]
                    if clean["per_day"] > ceiling:
                        raise ValueError(f"{a['platform']} accounts are capped at {ceiling} posts a day here "
                                         f"(the platform's own limit is {LIMITS[a['platform']]['official']})")
                a.setdefault("settings", {}).update(clean)
                if brand is not None:
                    b = _slug(brand)
                    if not b:
                        raise ValueError("brand can't be empty")
                    a["brand"] = b
                _save(d)
                return _with_defaults(a)
    raise KeyError(f"no account {account_id!r}")


def remove_account(account_id: str) -> None:
    with _lock:
        d = _load()
        d["accounts"] = [a for a in d["accounts"] if a["id"] != account_id]
        _save(d)
    _drop_token(account_id)


def public_account(a: dict) -> dict:
    """What the UI may see: no tokens."""
    tok = get_token(a["id"])
    out = {k: a[k] for k in ("id", "platform", "remote_id", "name", "brand", "demo", "connected_at", "settings")}
    out["extra"] = {k: v for k, v in (a.get("extra") or {}).items() if "token" not in k.lower()}
    out["limits"] = LIMITS[a["platform"]]
    out["token_expires_at"] = tok.get("expires_at")
    out["needs_reconnect"] = bool(tok.get("expires_at") and tok["expires_at"] < time.time()
                                  and not tok.get("refresh_token"))
    out["connected"] = bool(tok.get("access_token"))
    return out


def _slug(s: str) -> str:
    import re
    return re.sub(r"[^a-z0-9_-]+", "-", (s or "").lower()).strip("-")[:40]


def new_state() -> str:
    return secrets.token_urlsafe(24)
