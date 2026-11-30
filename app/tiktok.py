"""TikTok Content Posting API – Upload als Entwurf in die TikTok-Inbox (Scope video.upload).

Ablauf:
  1. /tiktok im Telegram-Bot → Login-Link (login_url)
  2. TikTok leitet auf /public/tiktok/callback → exchange_code() speichert die Tokens
  3. Button „🎵 TikTok“ → upload_draft() lädt den Clip hoch, er erscheint als Entwurf in der App

Tokens liegen in DATA_DIR/tiktok_tokens.json (ein Eintrag pro Konto-Name, Standard "default").
Access-Token gilt 24 h und wird automatisch über das Refresh-Token (365 Tage) erneuert.
"""
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com/v2"
SCOPES = "user.info.basic,video.upload"
TOKENS_FILE = config.DATA_DIR / "tiktok_tokens.json"
MAX_SINGLE_CHUNK = 64 * 1024 * 1024        # TikTok: ein Chunk darf max. 64 MB groß sein

_states: dict[str, tuple[str, float]] = {}  # state → (konto, gültig bis)


def enabled() -> bool:
    return bool(config.TIKTOK_CLIENT_KEY and config.TIKTOK_CLIENT_SECRET and config.PUBLIC_BASE_URL)


def redirect_uri() -> str:
    return f"{config.PUBLIC_BASE_URL}/public/tiktok/callback"


# ---------------------------------------------------------------- Token-Speicher
def _load() -> dict:
    try:
        return json.loads(TOKENS_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _save(data: dict) -> None:
    TOKENS_FILE.write_text(json.dumps(data, indent=1))
    try:
        TOKENS_FILE.chmod(0o600)
    except OSError:
        pass


def accounts() -> dict:
    """Verbundene Konten ohne Tokens (für Statusanzeigen)."""
    return {k: {"name": v.get("display_name", ""), "refresh_until": v.get("refresh_expires_at", 0)}
            for k, v in _load().items()}


def connected(account: str = "default") -> bool:
    t = _load().get(account)
    return bool(t and t.get("refresh_expires_at", 0) > time.time())


# ---------------------------------------------------------------- HTTP
def _post_form(url: str, data: dict) -> dict:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    return _send(req)


def _post_json(url: str, token: str, data: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json; charset=UTF-8"})
    return _send(req)


def _send(req: urllib.request.Request, timeout: int = 60) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}") | {"_http": e.code}
        except ValueError:
            return {"_http": e.code, "error": {"code": "http_error", "message": str(e)}}
    except urllib.error.URLError as e:
        return {"error": {"code": "network", "message": str(e.reason)}}


def _err(res: dict) -> str | None:
    """TikTok antwortet mit error.code == 'ok' bei Erfolg (Content-API) bzw. ohne 'error' (OAuth)."""
    e = res.get("error")
    if isinstance(e, dict) and e.get("code") not in (None, "", "ok"):
        return f"{e.get('code')}: {e.get('message', '')}".strip()
    if isinstance(e, str) and e:
        return f"{e}: {res.get('error_description', '')}".strip()
    return None


# ---------------------------------------------------------------- OAuth
def login_url(account: str = "default") -> str:
    now = time.time()
    for s, (_, exp) in list(_states.items()):
        if exp < now:
            _states.pop(s, None)
    state = secrets.token_urlsafe(24)
    _states[state] = (account, now + 900)          # Link 15 Minuten gültig
    q = {"client_key": config.TIKTOK_CLIENT_KEY, "scope": SCOPES, "response_type": "code",
         "redirect_uri": redirect_uri(), "state": state}
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def _store_tokens(account: str, res: dict, extra: dict | None = None) -> None:
    now = time.time()
    data = _load()
    entry = data.get(account, {})
    entry.update({
        "open_id": res.get("open_id", entry.get("open_id", "")),
        "access_token": res["access_token"],
        "expires_at": now + int(res.get("expires_in", 86400)) - 300,
        "refresh_token": res.get("refresh_token", entry.get("refresh_token", "")),
        "refresh_expires_at": now + int(res.get("refresh_expires_in", 31536000)) - 3600,
        "scope": res.get("scope", entry.get("scope", "")),
    })
    entry.update(extra or {})
    data[account] = entry
    _save(data)


def exchange_code(code: str, state: str) -> dict:
    """Gibt {"ok": True, "account": ..., "name": ...} oder {"ok": False, "error": ...} zurück."""
    st = _states.pop(state, None)
    if not st or st[1] < time.time():
        return {"ok": False, "error": "Link abgelaufen oder ungültig – schick /tiktok im Bot erneut."}
    account = st[0]
    res = _post_form(f"{API}/oauth/token/", {
        "client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET,
        "code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri()})
    if _err(res) or "access_token" not in res:
        return {"ok": False, "error": _err(res) or str(res)[:300]}
    if "video.upload" not in res.get("scope", ""):
        return {"ok": False, "error": "Berechtigung video.upload wurde nicht erteilt."}
    name = _display_name(res["access_token"])
    _store_tokens(account, res, {"display_name": name})
    return {"ok": True, "account": account, "name": name}


def _display_name(token: str) -> str:
    req = urllib.request.Request(f"{API}/user/info/?fields=open_id,display_name",
                                 headers={"Authorization": f"Bearer {token}"})
    res = _send(req, timeout=20)
    return ((res.get("data") or {}).get("user") or {}).get("display_name", "")


def _token(account: str) -> str:
    data = _load()
    t = data.get(account)
    if not t:
        raise RuntimeError("TikTok nicht verbunden – schick /tiktok im Bot.")
    if t.get("expires_at", 0) > time.time():
        return t["access_token"]
    if t.get("refresh_expires_at", 0) < time.time():
        raise RuntimeError("TikTok-Login abgelaufen – schick /tiktok im Bot.")
    res = _post_form(f"{API}/oauth/token/", {
        "client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET,
        "grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
    if _err(res) or "access_token" not in res:
        raise RuntimeError("Token-Erneuerung fehlgeschlagen: " + (_err(res) or str(res)[:200]))
    _store_tokens(account, res)
    return res["access_token"]


# ---------------------------------------------------------------- Upload
def upload_draft(video: Path, account: str = "default") -> dict:
    """Lädt das Video als Entwurf in die TikTok-Inbox. Gibt {"ok", "publish_id" | "error"} zurück."""
    token = _token(account)
    size = video.stat().st_size
    if size > MAX_SINGLE_CHUNK:
        return {"ok": False, "error": f"Datei zu groß ({size / 1e6:.0f} MB, max. 64 MB)"}
    init = _post_json(f"{API}/post/publish/inbox/video/init/", token, {
        "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": size, "total_chunk_count": 1}})
    if _err(init):
        return {"ok": False, "error": _err(init)}
    d = init.get("data") or {}
    publish_id, upload_url = d.get("publish_id"), d.get("upload_url")
    if not upload_url:
        return {"ok": False, "error": "keine upload_url erhalten: " + str(init)[:200]}

    req = urllib.request.Request(upload_url, data=video.read_bytes(), method="PUT", headers={
        "Content-Type": "video/mp4", "Content-Length": str(size),
        "Content-Range": f"bytes 0-{size - 1}/{size}"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            if r.status not in (200, 201):
                return {"ok": False, "error": f"Upload HTTP {r.status}", "publish_id": publish_id}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"Upload HTTP {e.code}: {e.read()[:200]!r}", "publish_id": publish_id}
    except urllib.error.URLError as e:
        return {"ok": False, "error": f"Upload: {e.reason}", "publish_id": publish_id}
    return {"ok": True, "publish_id": publish_id}


def status(publish_id: str, account: str = "default") -> dict:
    """Status eines Uploads, z. B. PROCESSING_UPLOAD, SEND_TO_USER_INBOX, FAILED."""
    res = _post_json(f"{API}/post/publish/status/fetch/", _token(account), {"publish_id": publish_id})
    if _err(res):
        return {"ok": False, "error": _err(res)}
    return {"ok": True, **(res.get("data") or {})}


def wait_for_inbox(publish_id: str, account: str = "default", timeout: int = 180) -> dict:
    """Wartet, bis TikTok den Entwurf in die Inbox gestellt hat (oder ein Fehler kommt)."""
    end, last = time.time() + timeout, {}
    while time.time() < end:
        last = status(publish_id, account)
        st = last.get("status", "")
        if not last.get("ok") or st in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE", "FAILED"):
            return last
        time.sleep(5)
    return last | {"timeout": True}
