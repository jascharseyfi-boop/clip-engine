"""HTTP-API der Clip-Engine (nur im Docker-Netz erreichbar; /public/* über Caddy)."""
import html
import re
import threading
import time
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel

from . import config, pipeline, schedule, store, telegram, tiktok, vizard
from .setup import router as setup_router

app = FastAPI(title="Clip-Engine", version="0.1", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(setup_router)


def auth(x_api_key: str = Header(default="")):
    if not config.API_KEY or x_api_key != config.API_KEY:
        raise HTTPException(401, "X-API-Key fehlt oder falsch")


class JobIn(BaseModel):
    url: str
    lang: str = "en"
    n_clips: int = 3
    min_len: float | None = None
    max_len: float | None = None
    layout: str | None = None
    campaign: str = ""
    rules: str = ""
    brand: str = ""
    chat_id: str | None = None
    transcribe: bool = True
    no_claude: bool = False


def _params(d: dict) -> dict:
    lang = (d.get("lang") or "en").lower()
    return {
        "url": d.get("url", ""),
        "lang": lang,
        "platform_hint": "YouTube Shorts (US audience)" if lang == "en" else "TikTok (German audience)",
        "n_clips": max(1, min(10, int(d.get("n_clips") or 3))),
        "min_len": float(d.get("min_len") or config.MIN_LEN),
        "max_len": float(d.get("max_len") or config.MAX_LEN),
        "layout": d.get("layout") if d.get("layout") in ("blur", "crop", "fit") else config.LAYOUT,
        "campaign": d.get("campaign") or "",
        "rules": d.get("rules") or "",
        "brand": re.sub(r"[^a-z0-9_-]", "", (d.get("brand") or "").lower()),
        "chat_id": d.get("chat_id") or config.TELEGRAM_CHAT_ID,
        "transcribe": d.get("transcribe", True),
        "no_claude": d.get("no_claude", False),
    }


def _create(params: dict) -> dict:
    job_id = store.new_job_id()
    job = {"id": job_id, "status": "queued", "created": time.time(), "params": params, "title": params["url"]}
    store.save(job)
    pos = pipeline.enqueue(job_id)
    return {"job_id": job_id, "queue_position": pos}


@app.on_event("startup")
def _startup():
    pipeline.start_worker()


@app.get("/health")
def health():
    return {"ok": True, "claude": bool(config.ANTHROPIC_API_KEY), "telegram": telegram.enabled(),
            "vizard": vizard.enabled(), "tiktok": tiktok.enabled(), "tiktok_accounts": tiktok.accounts(),
            "public_base": config.PUBLIC_BASE_URL}


@app.post("/jobs", dependencies=[Depends(auth)])
def create_job(j: JobIn):
    return _create(_params(j.model_dump()))


@app.post("/jobs/upload", dependencies=[Depends(auth)])
async def create_job_upload(file: UploadFile = File(...), lang: str = Form("en"), n_clips: int = Form(3),
                            campaign: str = Form(""), rules: str = Form(""), layout: str = Form("")):
    params = _params({"url": f"upload:{file.filename}", "lang": lang, "n_clips": n_clips,
                      "campaign": campaign, "rules": rules, "layout": layout})
    job_id = store.new_job_id()
    d = store.job_dir(job_id)
    d.mkdir(parents=True)
    ext = (file.filename or "x.mp4").rsplit(".", 1)[-1].lower()
    with open(d / f"source.{ext if ext in ('mp4', 'mov', 'mkv', 'webm') else 'mp4'}", "wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    store.save({"id": job_id, "status": "queued", "created": time.time(), "params": params, "title": file.filename})
    return {"job_id": job_id, "queue_position": pipeline.enqueue(job_id)}


class TelegramIn(BaseModel):
    text: str
    chat_id: str
    message_id: int | None = None


URL_RE = re.compile(r"https?://\S+")


@app.post("/telegram/message", dependencies=[Depends(auth)])
def telegram_message(m: TelegramIn):
    """Freitext aus Telegram: Link + optionale Angaben, z. B.
    'https://youtu.be/xyz en 3 crop kampagne: SEGA Metaphor regeln: #MetaphorReFantazio @SEGA'"""
    allowed = [c.strip() for c in str(config.TELEGRAM_CHAT_ID).split(",") if c.strip()]
    if allowed and str(m.chat_id) not in allowed:
        return {"ok": False, "error": "chat not allowed"}
    text = m.text.strip()
    urls = URL_RE.findall(text)
    if text.lower() in ("/start", "/hilfe", "hilfe", "/help"):
        telegram.send_message(m.chat_id, HELP)
        return {"ok": True}
    if text.lower() == "/tiktok" or text.lower().startswith("/tiktok "):
        if not tiktok.enabled():
            telegram.send_message(m.chat_id, "TikTok-App ist noch nicht eingerichtet: TIKTOK_CLIENT_KEY und "
                                             "TIKTOK_CLIENT_SECRET in .env bzw. auf der Setup-Seite eintragen.")
            return {"ok": False}
        parts = text.split()
        account = re.sub(r"[^a-z0-9_-]", "", parts[1].lower()) if len(parts) > 1 else "default"
        acc = tiktok.accounts()
        lines = [f"• {html.escape(k)}: {html.escape(v['name'] or '?')}" for k, v in acc.items()] or ["• noch keins"]
        telegram.send_message(m.chat_id, (
            f"🎵 <b>TikTok verbinden</b> (Konto „{html.escape(account)}“)\n"
            f"Link 15 Min. gültig – im Browser öffnen und mit dem richtigen TikTok-Account anmelden:\n"
            f"{html.escape(tiktok.login_url(account))}\n\nVerbunden:\n" + "\n".join(lines)))
        return {"ok": True}
    if text.lower() in ("/status", "status"):
        jobs = store.list_jobs(5)
        lines = [f"{j['id']} · {j['status']} · {html.escape(str(j.get('title'))[:50])}" for j in jobs] or ["keine Jobs"]
        telegram.send_message(m.chat_id, "\n".join(lines))
        return {"ok": True}
    if text.lower().startswith(("/retry", "retry", "/nochmal")):
        parts = text.split()
        jid = parts[1] if len(parts) > 1 else next((j["id"] for j in store.list_jobs(20) if j["status"] == "failed"), None)
        job = store.load(jid) if jid and jid.isalnum() else None
        if not job:
            telegram.send_message(m.chat_id, "Kein fehlgeschlagener Job gefunden.", m.message_id)
            return {"ok": False}
        store.update(jid, status="queued", error=None, clips=[])
        pos = pipeline.enqueue(jid)
        telegram.send_message(m.chat_id, f"🔁 Job <code>{jid}</code> läuft noch einmal (Platz {pos}).", m.message_id)
        return {"ok": True, "job_id": jid}
    if not urls:
        telegram.send_message(m.chat_id, "Schick mir einen Video-Link. /hilfe zeigt die Optionen.", m.message_id)
        return {"ok": False}
    d = {"url": urls[0], "chat_id": m.chat_id}
    rest = URL_RE.sub(" ", text)
    rules = re.search(r"(?:regeln|rules)\s*:\s*(.+)$", rest, re.I | re.S)
    if rules:
        d["rules"] = rules.group(1).strip()
        rest = rest[:rules.start()]
    camp = re.search(r"(?:kampagne|campaign)\s*:\s*([^\n]+?)(?:\s+(?:regeln|rules)\s*:|$)", rest, re.I)
    if camp:
        d["campaign"] = camp.group(1).strip()
        rest = rest.replace(camp.group(0), " ")
    for tok in rest.lower().split():
        if tok in ("de", "en"):
            d["lang"] = tok
        elif tok.isdigit():
            d["n_clips"] = int(tok)
        elif tok in ("blur", "crop", "fit"):
            d["layout"] = tok
        elif tok in ("ohnetext", "notranscript"):
            d["transcribe"] = False
        elif re.fullmatch(r"[a-z0-9_-]+", tok) and (config.BRANDS_DIR / tok).is_dir():
            d["brand"] = tok
    params = _params(d)
    res = _create(params)
    telegram.send_message(
        m.chat_id,
        f"⏳ Job <code>{res['job_id']}</code> angenommen (Platz {res['queue_position']} in der Warteschlange)\n"
        f"{params['n_clips']} Clips · {params['lang'].upper()} · Layout {params['layout']}"
        + (f"\nKampagne: {html.escape(params['campaign'])}" if params["campaign"] else "")
        + (f"\nBranding: {html.escape(params['brand'])}" if params["brand"] else ""),
        m.message_id)
    return {"ok": True, **res}


HELP = ("<b>Clip-Engine</b>\nSchick einen Link (YouTube, Drive, Dropbox, MP4). Optional dahinter:\n"
        "• <code>en</code> / <code>de</code> – Sprache für Hook, Titel, Beschreibung\n"
        "• Zahl – Anzahl Clips (Standard 3)\n"
        "• <code>blur</code> / <code>crop</code> / <code>fit</code> – 9:16-Layout\n"
        "• Markenname (z. B. <code>autofeed</code>) – Wasserzeichen + Outro aus assets/brands/&lt;name&gt;/\n"
        "• <code>kampagne: Name</code>\n• <code>regeln: Pflicht-Hashtags, Erwähnungen …</code> (am Ende)\n"
        "/status – letzte Jobs\n/retry – letzten fehlgeschlagenen Job wiederholen\n"
        "/tiktok – TikTok-Account verbinden (Upload als Entwurf)\n"
        "Videos ohne Link (Frame.io, Dateien-App): clips.…/setup/upload")


@app.get("/jobs", dependencies=[Depends(auth)])
def jobs():
    return store.list_jobs(30)


@app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
def get_job(job_id: str):
    job = store.load(job_id)
    if not job:
        raise HTTPException(404)
    return job


@app.get("/jobs/{job_id}/clips/{n}/video", dependencies=[Depends(auth)])
def clip_video(job_id: str, n: int):
    job = store.load(job_id)
    if not job or n >= len(job.get("clips", [])):
        raise HTTPException(404)
    return FileResponse(store.job_dir(job_id) / job["clips"][n]["file"], media_type="video/mp4",
                        filename=f"{job_id}_{n}.mp4")


@app.get("/jobs/{job_id}/sheet/{i}", dependencies=[Depends(auth)])
def sheet(job_id: str, i: int):
    p = store.job_dir(job_id) / f"sheet_{i:02d}.jpg"
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg")


@app.get("/public/{token}.mp4")
def public_clip(token: str):
    f = store.find_public(token)
    if not f:
        raise HTTPException(404)
    return FileResponse(f, media_type="video/mp4")


class ActionIn(BaseModel):
    action: str               # yt | tt | no
    callback_query_id: str = ""


def _fmt_local(dt) -> str:
    d = dt.astimezone(ZoneInfo(config.TIMEZONE))
    return ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][d.weekday()] + d.strftime(" %d.%m. %H:%M")


@app.post("/jobs/{job_id}/clips/{n}/action", dependencies=[Depends(auth)])
def clip_action(job_id: str, n: int, a: ActionIn):
    """Wird von n8n bei jedem Button-Klick aufgerufen."""
    job = store.load(job_id)
    if not job or n >= len(job.get("clips", [])):
        telegram.answer_callback(a.callback_query_id, "Clip nicht gefunden (evtl. schon gelöscht)")
        raise HTTPException(404)
    c = job["clips"][n]
    chat, msg = c.get("tg_chat_id"), c.get("tg_message_id")
    ref = f"{job_id}/{n}"

    if a.action == "no":
        store.update_clip(job_id, n, status="rejected")
        telegram.answer_callback(a.callback_query_id, "Verworfen")
        telegram.mark_message(chat, msg, "❌ verworfen")
        return {"next": "none"}

    if a.action == "yt":
        yt = c.get("youtube", {})
        if yt.get("status") in ("pending", "scheduled", "manual"):
            telegram.answer_callback(a.callback_query_id, "Für YouTube schon vorbereitet")
            return {"next": "none"}
        when = schedule.book("youtube", ref)
        tags = [t.lstrip("#") for t in (c.get("hashtags") or [])]
        desc = (c.get("description", "") + "\n\n" + " ".join(c.get("hashtags") or []) + " #Shorts").strip()
        title = (c.get("title") or "Clip")[:95]
        store.update_clip(job_id, n, youtube={"status": "manual", "publish_at": when.isoformat()})
        telegram.answer_callback(a.callback_query_id, f"YouTube: {_fmt_local(when)}")
        ny = when.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M")
        e = html.escape
        telegram.send_message(chat, (
            f"▶️ <b>YouTube-Upload Clip #{n + 1}</b>\n"
            f"Planen für <b>{_fmt_local(when)}</b> (New York {ny})\n\n"
            f"<b>Titel</b> (antippen = kopieren)\n<code>{e(title)}</code>\n\n"
            f"<b>Beschreibung</b>\n<pre>{e(desc[:3000])}</pre>\n"
            f"<b>Tags</b>\n<code>{e(', '.join(tags + ['Shorts']))}</code>\n\n"
            "1. Clip oben lange drücken → In Fotos sichern\n"
            "2. studio.youtube.com (EN-Kanal) → Erstellen → Videos hochladen → Video aus Fotos\n"
            "3. Titel + Beschreibung einfügen, „Nein, nicht speziell für Kinder“\n"
            "4. Sichtbarkeit → Planen → Datum/Uhrzeit von oben → Planen"), msg)
        telegram.mark_message(chat, msg, f"▶️ YouTube {_fmt_local(when)}", keep_buttons={"inline_keyboard": [
            [{"text": f"▶️ YouTube {_fmt_local(when)}", "callback_data": "ce|noop"},
             {"text": "🎵 TikTok DE", "callback_data": f"ce|tt|{job_id}|{n}"}],
            [{"text": "❌ Verwerfen", "callback_data": f"ce|no|{job_id}|{n}"}]]})
        return {"next": "none", "publish_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")}

    if a.action == "tt" and tiktok.enabled():
        st = c.get("tiktok", {}).get("status")
        if st in ("uploading", "inbox"):
            telegram.answer_callback(a.callback_query_id, "Schon an TikTok geschickt")
            return {"next": "none"}
        account = job["params"].get("tiktok_account") or "default"
        if not tiktok.connected(account):
            telegram.answer_callback(a.callback_query_id, "TikTok nicht verbunden – schick /tiktok")
            return {"next": "none", "error": "tiktok not connected"}
        store.update_clip(job_id, n, tiktok={"status": "uploading"})
        telegram.answer_callback(a.callback_query_id, "Lade als Entwurf zu TikTok hoch …")
        threading.Thread(target=_tiktok_upload, args=(job_id, n, account), daemon=True).start()
        return {"next": "none", "tiktok": "uploading"}

    if a.action == "tt":
        if c.get("tiktok", {}).get("status") == "scheduled":
            telegram.answer_callback(a.callback_query_id, "Schon für TikTok geplant")
            return {"next": "none"}
        if not vizard.enabled() or not config.PUBLIC_BASE_URL:
            telegram.answer_callback(a.callback_query_id, "Vizard ist noch nicht eingerichtet (.env)")
            return {"next": "none", "error": "vizard not configured"}
        when = schedule.book("tiktok", ref)
        url = f"{config.PUBLIC_BASE_URL}/public/{c['public_token']}.mp4"
        post = (c.get("description", "") + " " + " ".join(c.get("hashtags") or [])).strip()
        res = vizard.publish(url, int(when.timestamp() * 1000), post[:2000])
        if res["ok"]:
            store.update_clip(job_id, n, tiktok={"status": "scheduled", "publish_at": when.isoformat()})
            telegram.answer_callback(a.callback_query_id, f"TikTok geplant {_fmt_local(when)}")
            telegram.send_message(chat, f"🎵 Clip #{n + 1} für TikTok geplant: {_fmt_local(when)}", msg)
        else:
            schedule.release("tiktok", ref)
            telegram.answer_callback(a.callback_query_id, "Vizard-Fehler: " + res.get("hint", ""))
            telegram.send_message(chat, f"⚠️ TikTok über Vizard fehlgeschlagen: {html.escape(str(res.get('hint')))}"
                                        f" (Code {res.get('code')})", msg)
        return {"next": "none", "vizard": res}

    raise HTTPException(400, "unbekannte Aktion")


class PublishedIn(BaseModel):
    platform: str = "youtube"
    video_id: str = ""
    error: str = ""


@app.post("/jobs/{job_id}/clips/{n}/published", dependencies=[Depends(auth)])
def clip_published(job_id: str, n: int, p: PublishedIn):
    job = store.load(job_id)
    c = job["clips"][n]
    chat, msg = c.get("tg_chat_id"), c.get("tg_message_id")
    yt = c.get("youtube", {})
    if p.error or not p.video_id:
        schedule.release("youtube", f"{job_id}/{n}")
        store.update_clip(job_id, n, youtube={"status": "failed", "error": p.error[:500]})
        telegram.send_message(chat, f"⚠️ YouTube-Upload von Clip #{n + 1} fehlgeschlagen: {html.escape(p.error[:500])}", msg)
        return {"ok": False}
    from datetime import datetime
    when = datetime.fromisoformat(yt.get("publish_at")) if yt.get("publish_at") else None
    store.update_clip(job_id, n, youtube={"status": "scheduled", "video_id": p.video_id,
                                          "publish_at": yt.get("publish_at")})
    telegram.send_message(chat, f"▶️ Clip #{n + 1} auf YouTube hochgeladen, geht online "
                                f"{_fmt_local(when) if when else ''}\nhttps://youtube.com/shorts/{p.video_id}", msg)
    return {"ok": True}


@app.get("/vizard/accounts", dependencies=[Depends(auth)])
def vizard_accounts():
    """Hilfsendpunkt: zeigt die Vizard-Social-Accounts, um VIZARD_TIKTOK_ACCOUNT_ID zu finden."""
    return vizard.social_accounts()

# ---------------------------------------------------------------- TikTok (eigene App, Entwurf in Inbox)
def _tiktok_upload(job_id: str, n: int, account: str) -> None:
    job = store.load(job_id)
    c = job["clips"][n]
    chat, msg = c.get("tg_chat_id"), c.get("tg_message_id")
    try:
        res = tiktok.upload_draft(store.job_dir(job_id) / c["file"], account)
        if res["ok"]:
            st = tiktok.wait_for_inbox(res["publish_id"], account)
            if st.get("status") == "FAILED" or not st.get("ok", True):
                res = {"ok": False, "error": st.get("fail_reason") or st.get("error") or "FAILED",
                       "publish_id": res["publish_id"]}
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": str(e)}
    if not res["ok"]:
        store.update_clip(job_id, n, tiktok={"status": "failed", "error": str(res.get("error"))[:500]})
        telegram.send_message(chat, f"⚠️ TikTok-Upload von Clip #{n + 1} fehlgeschlagen: "
                                    f"{html.escape(str(res.get('error'))[:500])}", msg)
        return
    store.update_clip(job_id, n, tiktok={"status": "inbox", "publish_id": res["publish_id"],
                                         "account": account, "uploaded": time.time()})
    post = (c.get("description", "") + "\n\n" + " ".join(c.get("hashtags") or [])).strip()
    e = html.escape
    telegram.send_message(chat, (
        f"🎵 <b>Clip #{n + 1} liegt als Entwurf in TikTok</b>\n\n"
        f"<b>Text</b> (antippen = kopieren)\n<code>{e(post[:2000])}</code>\n\n"
        "1. TikTok-App → Benachrichtigung bzw. Posteingang → Entwurf öffnen\n"
        "2. Text einfügen, ggf. Sound/Cover wählen\n"
        "3. Posten (Entwurf verfällt nach ca. 24 h)"), msg)


@app.post("/tiktok/upload", dependencies=[Depends(auth)])
def tiktok_upload(file: UploadFile = File(...), account: str = Form("default")):
    """Beliebiges Video (z. B. aus der Infrastruktur-Pipeline) als Entwurf in die TikTok-Inbox laden.
    Antwortet erst, wenn TikTok den Entwurf zugestellt hat (max. ca. 3 Min.)."""
    if not tiktok.enabled():
        return {"ok": False, "error": "TikTok-App nicht eingerichtet (TIKTOK_CLIENT_KEY/SECRET)."}
    acc = re.sub(r"[^a-z0-9_-]", "", (account or "default").lower()) or "default"
    if not tiktok.connected(acc):
        return {"ok": False, "error": f"TikTok-Konto „{acc}“ nicht verbunden – schick /tiktok {acc} an den Clip-Bot."}
    tmp = config.DATA_DIR / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"upload_{int(time.time())}_{acc}.mp4"
    try:
        with open(path, "wb") as f:
            while chunk := file.file.read(1 << 20):
                f.write(chunk)
        res = tiktok.upload_draft(path, acc)
        if res["ok"]:
            st = tiktok.wait_for_inbox(res["publish_id"], acc)
            if st.get("status") == "FAILED" or not st.get("ok", True):
                res = {"ok": False, "publish_id": res["publish_id"],
                       "error": st.get("fail_reason") or st.get("error") or "FAILED"}
            else:
                res["status"] = st.get("status", "")
        return res | {"account": acc}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:500], "account": acc}
    finally:
        path.unlink(missing_ok=True)


_LEGAL_STYLE = ("<style>body{font-family:system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 20px;"
                "line-height:1.55;color:#222}h1{font-size:1.6em}h2{font-size:1.15em;margin-top:1.6em}</style>")


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
                        f"<title>{title}</title>{_LEGAL_STYLE}</head><body>{body}</body></html>")


@app.get("/public/", response_class=HTMLResponse)
def public_index():
    return _page("Clip Engine", (
        "<h1>Clip Engine</h1>"
        "<p>Clip Engine is a private tool that edits the operator's own gaming clips into vertical short videos "
        "and uploads them as drafts to the operator's own TikTok account. The operator reviews and publishes "
        "every video manually in the TikTok app.</p>"
        "<p><a href='/public/legal/terms'>Terms of Service</a> · <a href='/public/legal/privacy'>Privacy Policy</a></p>"
        "<hr><p lang='de'>Clip Engine ist ein privates Werkzeug, das eigene Gaming-Clips in Hochformat-Videos schneidet "
        "und als Entwurf in den eigenen TikTok-Account des Betreibers hochlädt. Veröffentlicht wird jedes Video "
        "manuell in der TikTok-App.</p>"))


@app.get("/public/legal/terms", response_class=HTMLResponse)
def legal_terms():
    return _page("Terms of Service – Clip Engine", (
        "<h1>Terms of Service</h1><p>Last updated: 30 November 2026</p>"
        "<h2>1. Service</h2><p>Clip Engine is a private, non-commercial tool operated by a single individual. "
        "It creates short vertical videos from video material the operator is entitled to use and uploads them "
        "as drafts to TikTok accounts owned by the operator.</p>"
        "<h2>2. Who may use it</h2><p>Only the operator may use Clip Engine. There is no public sign-up. "
        "Connecting a TikTok account is only possible via a time-limited link sent privately to the operator.</p>"
        "<h2>3. TikTok</h2><p>Videos are sent to the TikTok inbox as drafts only. Nothing is published automatically; "
        "the account owner completes and publishes each post in the TikTok app and is responsible for its content "
        "and for compliance with TikTok's Terms of Service and Community Guidelines.</p>"
        "<h2>4. No warranty</h2><p>The service is provided as is, without any warranty.</p>"
        "<h2>5. Contact</h2><p>Questions: via the contact address listed in the TikTok developer app.</p>"
        "<hr lang='de'><h2>Kurzfassung (Deutsch)</h2><p>Clip Engine ist ein privates Werkzeug eines Einzelnen. "
        "Es lädt eigene Clips nur als Entwurf in eigene TikTok-Konten; veröffentlicht wird manuell in der App.</p>"))


@app.get("/public/legal/privacy", response_class=HTMLResponse)
def legal_privacy():
    return _page("Privacy Policy – Clip Engine", (
        "<h1>Privacy Policy</h1><p>Last updated: 30 November 2026</p>"
        "<h2>What is processed</h2><p>When the operator connects a TikTok account, Clip Engine receives from TikTok "
        "an access token, a refresh token, the account's open ID and display name. These are used only to upload "
        "videos as drafts to that same account.</p>"
        "<h2>Storage</h2><p>Tokens are stored on the operator's own server (Hetzner, Germany) and are never shared "
        "with third parties. Rendered clips are deleted automatically after a few days.</p>"
        "<h2>No third-party data</h2><p>Clip Engine does not collect data about TikTok viewers or other users, uses "
        "no tracking and no advertising.</p>"
        "<h2>Deletion</h2><p>Access can be revoked at any time in the TikTok app (Settings → Security → "
        "Apps and services); the stored tokens are then deleted by the operator on request or expire.</p>"
        "<hr lang='de'><h2>Kurzfassung (Deutsch)</h2><p>Gespeichert werden nur die TikTok-Zugangsdaten des eigenen "
        "Kontos auf dem eigenen Server in Deutschland, ausschließlich für den Entwurfs-Upload. Keine Weitergabe, "
        "kein Tracking.</p>"))


@app.get("/public/tiktok/callback", response_class=HTMLResponse)
def tiktok_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    if error or not code:
        msg = html.escape(error_description or error or "kein Code erhalten")
        return _page("TikTok", f"<h1>❌ Verbindung abgebrochen</h1><p>{msg}</p>")
    res = tiktok.exchange_code(code, state)
    if not res["ok"]:
        return _page("TikTok", f"<h1>❌ Fehler</h1><p>{html.escape(res['error'])}</p>")
    chat = str(config.TELEGRAM_CHAT_ID).split(",")[0].strip()
    if telegram.enabled() and chat:
        telegram.send_message(chat, f"✅ TikTok verbunden: <b>{html.escape(res['name'] or '?')}</b> "
                                    f"(Konto „{html.escape(res['account'])}“)")
    return _page("TikTok", f"<h1>✅ TikTok verbunden</h1><p>{html.escape(res['name'] or '')}</p>"
                           "<p>Du kannst dieses Fenster schließen.</p>")


@app.get("/public/{name}.txt", response_class=PlainTextResponse)
def public_verify(name: str):
    """TikTok-URL-Verifizierung: Signaturdatei aus DATA_DIR/verify/ ausliefern."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):
        raise HTTPException(404)
    f = config.VERIFY_DIR / f"{name}.txt"
    if not f.exists():
        raise HTTPException(404)
    return PlainTextResponse(f.read_text().strip())
