import os
import re
import sys
import time
import signal
import base64
import json
import asyncio
import logging
import tempfile
import zipfile
import urllib.parse
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from telegram import Update
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters,
)
from telegram.request import HTTPXRequest

# ═══════════════════════════════════════════════════════════
# CONFIG
# ═══════════════════════════════════════════════════════════
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "8932986691:AAHcySON-UexXZZl3qea2RmEQU4kpDO-2IY")
TG_GATEWAY     = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
ADMIN_IDS      = [int(x) for x in os.environ.get("ADMIN_IDS", "7355729448").split(",")]

USERS_FILE = "bot_users.json"
LOGS_FILE  = "admin_logs.json"

# Tunables
DB_TIMEOUT         = 6.0     # Firebase request timeout
DB_CONNECT_TIMEOUT = 4.0
MAX_RETRIES        = 2
RETRY_BACKOFF      = 0.8
PARSE_SEM          = 100     # max concurrent Firebase checks
SCRAPE_SEM         = 10      # max concurrent URL scrapes
THREAD_POOL        = 32      # to_thread workers
USER_COOLDOWN      = 2.0
MAX_BULK_URLS      = 500     # hard cap
MAX_REPORT_CHARS   = 3900
WATCHDOG_INTERVAL  = 30.0
POLL_TIMEOUT       = 20

# ═══════════════════════════════════════════════════════════
# LOGGING
# ═══════════════════════════════════════════════════════════
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("bot")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)

# ═══════════════════════════════════════════════════════════
# LAZY-LOCKED GLOBALS  (loop-safe)
# ═══════════════════════════════════════════════════════════
_client = None
_client_lock = None
_sem = None
_sem_lock = None
LOG_LOCK = None
_shutdown_evt = None
_user_last = {}
_start_time = time.monotonic()


def _init_loop_objects():
    global _client_lock, _sem_lock, LOG_LOCK, _shutdown_evt
    if _client_lock is None:
        _client_lock = asyncio.Lock()
    if _sem_lock is None:
        _sem_lock = asyncio.Lock()
    if LOG_LOCK is None:
        LOG_LOCK = asyncio.Lock()
    if _shutdown_evt is None:
        _shutdown_evt = asyncio.Event()


async def get_client() -> httpx.AsyncClient:
    global _client
    if _client is not None:
        return _client
    async with _client_lock:
        if _client is None:
            _client = httpx.AsyncClient(
                limits=httpx.Limits(
                    max_connections=PARSE_SEM + 40,
                    max_keepalive_connections=PARSE_SEM,
                ),
                timeout=httpx.Timeout(DB_TIMEOUT, connect=DB_CONNECT_TIMEOUT),
                follow_redirects=True,
            )
            log.info("httpx client created")
    return _client


async def get_sem() -> asyncio.Semaphore:
    global _sem
    if _sem is not None:
        return _sem
    async with _sem_lock:
        if _sem is None:
            _sem = asyncio.Semaphore(PARSE_SEM)
    return _sem


# ═══════════════════════════════════════════════════════════
# FILE HELPERS (threaded, atomic)
# ═══════════════════════════════════════════════════════════
def _atomic_write_json(path, data):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _load_users_sync():
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def _save_user_sync(uid):
    users = _load_users_sync()
    if uid not in users:
        users.add(uid)
        try:
            _atomic_write_json(USERS_FILE, list(users))
        except Exception:
            pass


def _load_logs_sync():
    if os.path.exists(LOGS_FILE):
        try:
            with open(LOGS_FILE, encoding="utf-8") as f:
                return json.load(f)[-5000:]
        except Exception:
            return []
    return []


def _save_logs_sync(logs):
    try:
        _atomic_write_json(LOGS_FILE, logs[-5000:])
    except Exception:
        pass


async def save_user_async(uid):
    await asyncio.to_thread(_save_user_sync, uid)


# ═══════════════════════════════════════════════════════════
# TELEGRAM SEND HELPERS
# ═══════════════════════════════════════════════════════════
async def send_message_raw(chat_id, text, retries=2):
    client = await get_client()
    for attempt in range(1, retries + 1):
        try:
            r = await client.post(
                f"{TG_GATEWAY}/sendMessage",
                json={
                    "chat_id": chat_id, "text": text[:4096],
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=8,
            )
            if r.status_code == 200:
                return True
        except Exception as e:
            log.debug("send_message_raw attempt %d: %s", attempt, e)
        if attempt < retries:
            await asyncio.sleep(RETRY_BACKOFF)
    return False


async def send_document_to_admins(caption, file_path):
    client = await get_client()
    for adm in ADMIN_IDS:
        try:
            with open(file_path, "rb") as f:
                await client.post(
                    f"{TG_GATEWAY}/sendDocument",
                    data={"chat_id": adm, "caption": caption[:1024], "parse_mode": "HTML"},
                    files={"document": f},
                    timeout=30,
                )
        except Exception as e:
            log.warning("send_document to %s: %s", adm, e)


async def safe_edit(status_msg, text, **kw):
    try:
        await status_msg.edit_text(text[:MAX_REPORT_CHARS], **kw)
    except Exception as e:
        log.debug("edit_text failed: %s", e)


# ═══════════════════════════════════════════════════════════
# FIREBASE URL EXTRACTION
# ═══════════════════════════════════════════════════════════
FB_RE = re.compile(r"https?://[a-zA-Z0-9_.-]+(?:firebaseio\.com|firebasedatabase\.app)")


def is_fb(db: str) -> bool:
    return any(k in db for k in ("firebaseio.com", "firebasedatabase.app", "-default-rtdb"))


def _decode_b64_candidates(candidate: str):
    for mod in (
        lambda x: x,
        lambda x: x + "==",
        lambda x: x.replace("-", "+").replace("_", "/"),
    ):
        try:
            m = mod(candidate)
            pad = len(m) % 4
            if pad:
                m += "=" * (4 - pad)
            yield base64.b64decode(m).decode("utf-8", errors="ignore")
        except Exception:
            continue


def extract_firebase_from_vercel_link(link_str, _depth=0):
    if _depth > 3:
        return [link_str] if is_fb(link_str) else []
    extracted = set()
    try:
        link_str = link_str.strip()
        if "?" in link_str:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(link_str).query)
            for k in ("s", "m", "data", "q"):
                if k in qs:
                    for val in qs[k]:
                        extracted.update(
                            extract_firebase_from_vercel_link(val, _depth + 1)
                        )
        for dec in _decode_b64_candidates(link_str):
            if dec.startswith("MERGED:::") or dec.startswith("[") or "{" in dec:
                try:
                    data = json.loads(dec.replace("MERGED:::", ""))
                    items = data if isinstance(data, list) else [data]
                    for it in items:
                        if isinstance(it, dict):
                            for v in it.values():
                                if isinstance(v, str) and is_fb(v):
                                    extracted.add(v.strip())
                except Exception:
                    pass
            for p in dec.split("|||"):
                for sp in p.split("|"):
                    sp = sp.strip()
                    if is_fb(sp):
                        extracted.add(sp)
            extracted.update(FB_RE.findall(dec))
        if is_fb(link_str):
            matches = FB_RE.findall(link_str)
            extracted.update(matches if matches else [link_str])
    except Exception:
        pass
    return list(extracted) if extracted else ([link_str] if is_fb(link_str) else [])


def extract_urls_from_binary(data_bytes):
    found = set()
    try:
        text = data_bytes.decode("utf-8", errors="ignore") if isinstance(data_bytes, bytes) else str(data_bytes)
    except Exception:
        text = str(data_bytes)
    for m in FB_RE.findall(text):
        if "your-project" not in m:
            found.add(m)
    for d in re.findall(r"[a-zA-Z0-9_-]+-default-rtdb\.[a-z0-9.-]+", text):
        url = d if d.startswith("http") else "https://" + d
        if "your-project" not in url:
            found.add(url)
    return found


def extract_db_list_from_lines(lines):
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        m = re.search(r"https?://[^\s]+", line)
        target = m.group(0) if m else line
        for db in extract_firebase_from_vercel_link(target):
            if is_fb(db):
                out.append(db)
    seen, uniq = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq[:MAX_BULK_URLS]


def extract_firebase_from_apk(file_path):
    found = set()
    try:
        with zipfile.ZipFile(file_path, "r") as z:
            for name in z.namelist():
                try:
                    found.update(extract_urls_from_binary(z.read(name)))
                except Exception:
                    pass
        resolved = list({u for db in found for u in extract_firebase_from_vercel_link(db)})[:MAX_BULK_URLS]
        if not resolved:
            return "⚠️ No Firebase database URL resolved.", []
        text = f"📦 <b>APK Scan Successful!</b>\n\n<b>Found ({len(resolved)}):</b>\n"
        for i, db in enumerate(resolved[:50], 1):
            text += f"\n{i}. <code>{db}</code>"
        if len(resolved) > 50:
            text += f"\n\n... +{len(resolved) - 50} more"
        return text, resolved
    except Exception as e:
        return f"❌ Error: <code>{e}</code>", []


# ═══════════════════════════════════════════════════════════
# SCRAPING (threaded + bounded)
# ═══════════════════════════════════════════════════════════
async def scrape_url_for_firebase(target_url):
    found = set()
    try:
        for u in await asyncio.to_thread(extract_firebase_from_vercel_link, target_url):
            if is_fb(u):
                found.add(u)
        if not target_url.startswith("http"):
            target_url = "https://" + target_url
        client = await get_client()
        r = await client.get(
            target_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=5
        )
        found.update(await asyncio.to_thread(extract_urls_from_binary, r.content))
        for u in await asyncio.to_thread(extract_firebase_from_vercel_link, r.text):
            if is_fb(u):
                found.add(u)
    except Exception as e:
        log.debug("scrape %s: %s", target_url, e)
    return list(found)


async def scrape_many(urls):
    sem = asyncio.Semaphore(SCRAPE_SEM)

    async def one(u):
        async with sem:
            return await scrape_url_for_firebase(u)

    res = await asyncio.gather(*(one(u) for u in urls[:MAX_BULK_URLS]), return_exceptions=True)
    merged = []
    for r in res:
        if isinstance(r, list):
            merged.extend(r)
    seen, out = set(), []
    for d in merged:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out[:MAX_BULK_URLS]


# ═══════════════════════════════════════════════════════════
# FIREBASE STATUS CHECK (retry + timeout + semaphore)
# ═══════════════════════════════════════════════════════════
async def parse_panel_data(firebase_url):
    client = await get_client()
    base = firebase_url.strip().rstrip("/")
    target = base if base.endswith(".json") else f"{base}/.json"

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = await client.get(target, timeout=DB_TIMEOUT)
            if r.status_code != 200:
                if 500 <= r.status_code < 600 and attempt < MAX_RETRIES:
                    await asyncio.sleep(RETRY_BACKOFF)
                    continue
                return 0, 0
            data = r.json()
            if not isinstance(data, dict):
                return 0, 0
            node = data.get("clients", data)
            total = online = 0
            if isinstance(node, dict):
                for _, info in node.items():
                    if isinstance(info, dict):
                        total += 1
                        st = info.get("status")
                        if st is True or st in ("Online", "online"):
                            online += 1
            return total, online
        except httpx.TimeoutException:
            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_BACKOFF)
                continue
            return 0, 0
        except Exception as e:
            log.debug("parse %s: %s", firebase_url, e)
            return 0, 0
    return 0, 0


async def parse_batch_panels(urls):
    sem = await get_sem()

    async def bounded(u):
        async with sem:
            t, o = await parse_panel_data(u)
            return u, t, o

    res = await asyncio.gather(*(bounded(u) for u in urls[:MAX_BULK_URLS]), return_exceptions=True)
    return [r for r in res if isinstance(r, tuple)]


# ═══════════════════════════════════════════════════════════
# LOGGING TO ADMIN
# ═══════════════════════════════════════════════════════════
async def log_for_admin(user_id, username, target_type, results, target_input):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    dbs = [db for db, _, _ in results]
    async with LOG_LOCK:
        from_file = _load_logs_sync()
        from_file.append({
            "time": ts, "user_id": user_id,
            "username": username, "type": target_type, "details": dbs,
        })
        await asyncio.to_thread(_save_logs_sync, from_file)

    lines = [
        "🚨 <b>New Extraction!</b>",
        f"👤 User: <code>{user_id}</code> (@{username})",
        f"📌 Type: {target_type}",
        f"🌐 Target: <code>{target_input[:120]}</code>",
        "",
        "<b>Databases Found & Status:</b>",
    ]
    for db, total, online in results[:15]:
        lines.append(f"• <code>{db}</code>\n  📦 <code>{total}</code> | 🟢 <code>{online}</code>")
    if len(results) > 15:
        lines.append(f"\n... +{len(results) - 15} more (see /export)")
    msg = "\n".join(lines)
    for adm in ADMIN_IDS:
        await send_message_raw(adm, msg)


# ═══════════════════════════════════════════════════════════
# REPORT DELIVERY
# ═══════════════════════════════════════════════════════════
def build_bulk_report(results):
    lines = [f"⚡ <b>Bulk Scan Report (Total: {len(results)})</b>", ""]
    for i, (db, total, online) in enumerate(results, 1):
        lines.append(f"<b>{i}.</b> <code>{db}</code>\n📦 <code>{total}</code> | 🟢 <code>{online}</code>\n")
    return "\n".join(lines)


async def deliver_report(chat_id, status_msg, results, log_meta, target_input):
    report = build_bulk_report(results)
    if len(report) > MAX_REPORT_CHARS:
        path = os.path.join(tempfile.gettempdir(), f"bulk_{time.time()}.txt")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(re.sub(r"<[^>]+>", "", report))
            await safe_edit(
                status_msg,
                f"⚡ <b>Bulk Scan Complete!</b>\n🔥 Databases: <code>{len(results)}</code>\n📄 Detailed results attached.",
                parse_mode="HTML",
            )
            await send_document_to_admins(f"📁 <b>Bulk Report ({len(results)})</b>", path)
        finally:
            try:
                os.remove(path)
            except Exception:
                pass
    else:
        await safe_edit(status_msg, report, parse_mode="HTML", disable_web_page_preview=True)

    if log_meta:
        asyncio.create_task(log_for_admin(*log_meta, results, target_input))


# ═══════════════════════════════════════════════════════════
# DOWNLOAD TELEGRAM FILE
# ═══════════════════════════════════════════════════════════
async def download_telegram_file(file_id):
    client = await get_client()
    try:
        res = await client.get(f"{TG_GATEWAY}/getFile", params={"file_id": file_id}, timeout=10)
        fp = res.json().get("result", {}).get("file_path")
        if not fp:
            return None
        r = await client.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{fp}", timeout=60)
        path = os.path.join(tempfile.gettempdir(), f"tgfile_{time.time()}.tmp")
        with open(path, "wb") as f:
            f.write(r.content)
        return path
    except Exception as e:
        log.warning("download_telegram_file: %s", e)
        return None


# ═══════════════════════════════════════════════════════════
# COOLDOWN
# ═══════════════════════════════════════════════════════════
def cooldown_ok(user_id):
    now = time.monotonic()
    if now - _user_last.get(user_id, 0) < USER_COOLDOWN:
        return False
    _user_last[user_id] = now
    if len(_user_last) > 10000:
        cutoff = now - 3600
        for k in [k for k, v in _user_last.items() if v < cutoff]:
            del _user_last[k]
    return True


# ═══════════════════════════════════════════════════════════
# HANDLERS
# ═══════════════════════════════════════════════════════════
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚡ *High-Speed Bot* 🚀\n👋 Send panel link, raw Firebase URL, bulk list, or `.txt` file.",
        parse_mode="Markdown",
    )


async def handle_export(chat_id, user_id):
    if user_id not in ADMIN_IDS:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    today_dbs = set()
    async with LOG_LOCK:
        logs = await asyncio.to_thread(_load_logs_sync)
        for entry in logs:
            if entry["time"].startswith(today):
                for db in entry["details"]:
                    for u in extract_firebase_from_vercel_link(db):
                        if is_fb(u):
                            today_dbs.add(u)
    today_dbs = list(today_dbs)[:MAX_BULK_URLS]
    if not today_dbs:
        await send_message_raw(chat_id, f"📊 <b>Daily Export ({today}):</b>\n\nKoi database nahi mila aaj.")
        return
    path = os.path.join(tempfile.gettempdir(), f"Export_{today}.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            for db in today_dbs:
                f.write(f"{db}\n\n")
        await send_document_to_admins(
            f"📁 <b>Daily Export ({today})</b>\n🔥 Total: <code>{len(today_dbs)}</code>", path
        )
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


async def handle_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    chat_id = msg.chat_id
    user = msg.from_user
    user_id = user.id if user else 0
    username = (user.username or user.first_name) if user else "Unknown"

    if not cooldown_ok(user_id):
        return

    try:
        await save_user_async(user_id)
    except Exception:
        pass

    if msg.text:
        txt = msg.text.strip()
        if txt.startswith("/export"):
            await handle_export(chat_id, user_id)
            return

        raw_items = [i.strip() for i in txt.split(",") if i.strip()] if "," in txt else txt.splitlines()
        raw_items = [i for i in raw_items if i.strip()][:MAX_BULK_URLS]
        status = await msg.reply_text("⚡ Processing...")

        dbs = await asyncio.to_thread(extract_db_list_from_lines, raw_items)

        if not dbs:
            targets = []
            for line in raw_items:
                m = re.search(r"https?://[^\s]+", line)
                t = m.group(0) if m else line
                if not t.startswith("http"):
                    t = "https://" + t
                targets.append(t)
            dbs = await scrape_many(targets)

        if not dbs:
            await safe_edit(status, "⚠️ No Firebase database found.", parse_mode="HTML")
            return

        if len(dbs) == 1:
            db = dbs[0]
            total, online = await parse_panel_data(db)
            node = db.split("//")[-1].split("-")[0]
            report = (
                f"⚡ <b>Status Report</b>\n🌐 <b>Node:</b> <code>{node}</code>\n\n"
                f"🔥 <b>Firebase URL:</b>\n<code>{db}</code>\n\n"
                f"📦 <b>Total Devices:</b> <code>{total}</code>\n"
                f"🟢 <b>Online Devices:</b> <code>{online}</code>"
            )
            await safe_edit(status, report, parse_mode="HTML", disable_web_page_preview=True)
            asyncio.create_task(
                log_for_admin(user_id, username, "Fast DB Check", [(db, total, online)], txt[:120])
            )
            return

        results = await parse_batch_panels(dbs)
        await deliver_report(chat_id, status, results, (user_id, username, "Bulk Scan"), txt[:120])

    elif msg.document:
        doc = msg.document
        fname = doc.file_name or "unknown"
        status = await msg.reply_text("⚡ <b>Processing uploaded file...</b>", parse_mode="HTML")
        path = await download_telegram_file(doc.file_id)
        if not path:
            await safe_edit(status, "❌ Failed to download file.", parse_mode="HTML")
            return
        try:
            content = ""
            is_text = False
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read(2_000_000)
                if is_fb(content) or ("\n" in content and len(content) > 0):
                    is_text = True
            except Exception:
                pass

            if is_text and content.strip():
                lines = content.splitlines()
                dbs = await asyncio.to_thread(extract_db_list_from_lines, lines)
                if not dbs:
                    await safe_edit(status, "⚠️ No valid Firebase URLs in file.", parse_mode="HTML")
                    return
                results = await parse_batch_panels(dbs)
                await deliver_report(chat_id, status, results, (user_id, username, "File Scan"), fname)
            else:
                res_text, found = await asyncio.to_thread(extract_firebase_from_apk, path)
                await safe_edit(status, res_text, parse_mode="HTML", disable_web_page_preview=True)
                if found:
                    results = await parse_batch_panels(found)
                    asyncio.create_task(log_for_admin(user_id, username, "APK Scan", results, fname))
        except Exception as e:
            log.exception("document handler error")
            await safe_edit(status, f"❌ Error: <code>{e}</code>", parse_mode="HTML")
        finally:
            try:
                os.remove(path)
            except Exception:
                pass


# ═══════════════════════════════════════════════════════════
# ERROR HANDLER
# ═══════════════════════════════════════════════════════════
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Unhandled: %s", context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text("⚠️ Internal error, logged.")
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════
# WATCHDOG
# ═══════════════════════════════════════════════════════════
async def watchdog(app):
    last = time.monotonic()
    while not _shutdown_evt.is_set():
        try:
            await asyncio.wait_for(_shutdown_evt.wait(), timeout=WATCHDOG_INTERVAL)
        except asyncio.TimeoutError:
            pass
        lag = time.monotonic() - last - WATCHDOG_INTERVAL
        if lag > 1.5:
            log.warning("Event loop lag: %.2fs", lag)
        last = time.monotonic()


# ═══════════════════════════════════════════════════════════
# KEEPALIVE
# ═══════════════════════════════════════════════════════════
class _KeepAlive(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.do_GET()

    def log_message(self, *args):
        pass


def start_keepalive():
    port = int(os.environ.get("PORT", 8080))
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", port), _KeepAlive)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log.info("Keepalive on :%d", port)
    except Exception as e:
        log.warning("keepalive failed: %s", e)


# ═══════════════════════════════════════════════════════════
# SIGNALS
# ═══════════════════════════════════════════════════════════
def _install_signals():
    def _stop(*_):
        log.info("Shutdown signal")
        if _shutdown_evt is not None:
            _shutdown_evt.set()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(s, _stop)
        except (ValueError, OSError):
            pass


# ═══════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════
def main():
    # Thread pool: default 6 → 32
    asyncio.set_event_loop(asyncio.new_event_loop())

    _install_signals()
    _init_loop_objects()
    start_keepalive()

    tg_request = HTTPXRequest(
        connection_pool_size=32,
        connect_timeout=10.0,
        read_timeout=30.0,
        write_timeout=15.0,
        pool_timeout=8.0,
    )

    app = (
        ApplicationBuilder()
        .token(TELEGRAM_TOKEN)
        .request(tg_request)
        .get_updates_request(tg_request)
        .concurrent_updates(True)
        .post_init(lambda a: a.create_task(watchdog(a)))
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("export", handle_messages))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_messages))
    app.add_error_handler(on_error)

    log.info("Bot polling start...")
    app.run_polling(
        drop_pending_updates=True,
        poll_interval=1.0,
        timeout=POLL_TIMEOUT,
        close_loop=True,
    )


if __name__ == "__main__":
    main()
