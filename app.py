import os
import re
import asyncio
import time
import base64
import json
import tempfile
import zipfile
import urllib.parse
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

TELEGRAM_TOKEN = "8932986691:AAHcySON-UexXZZl3qea2RmEQU4kpDO-2IY"
TG_GATEWAY = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
ADMIN_IDS = [7355729448]

USERS_FILE = "bot_users.json"
LOGS_FILE = "admin_logs.json"
ADMIN_LOGS = []
LOG_LOCK = asyncio.Lock()

_client = None
_sem = None


def get_client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
            timeout=httpx.Timeout(2.5, connect=2.0),
            follow_redirects=True,
        )
    return _client


def get_sem():
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(120)
    return _sem


def load_users():
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE) as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def save_user(uid):
    users = load_users()
    if uid not in users:
        users.add(uid)
        try:
            with open(USERS_FILE, "w") as f:
                json.dump(list(users), f)
        except Exception:
            pass


def load_logs():
    global ADMIN_LOGS
    if os.path.exists(LOGS_FILE):
        try:
            with open(LOGS_FILE) as f:
                ADMIN_LOGS = json.load(f)[-5000:]
        except Exception:
            ADMIN_LOGS = []


def save_logs():
    try:
        with open(LOGS_FILE, "w") as f:
            json.dump(ADMIN_LOGS[-5000:], f)
    except Exception:
        pass


async def send_message_raw(chat_id, text):
    try:
        await get_client().post(f"{TG_GATEWAY}/sendMessage", json={
            "chat_id": chat_id, "text": text,
            "parse_mode": "HTML", "disable_web_page_preview": True,
        }, timeout=8)
    except Exception:
        pass


async def send_document_to_admins(caption, file_path):
    try:
        for adm in ADMIN_IDS:
            with open(file_path, "rb") as f:
                await get_client().post(
                    f"{TG_GATEWAY}/sendDocument",
                    data={"chat_id": adm, "caption": caption, "parse_mode": "HTML"},
                    files={"document": f}, timeout=30,
                )
    except Exception as e:
        print(f"send_document: {e}")


async def parse_panel_data(firebase_url):
    try:
        base = firebase_url.strip().rstrip("/")
        target = base if base.endswith(".json") else f"{base}/.json"
        r = await get_client().get(target)
        if r.status_code != 200:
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
    except Exception:
        return 0, 0


async def parse_batch_panels(urls):
    sem = get_sem()

    async def bounded(u):
        async with sem:
            t, o = await parse_panel_data(u)
            return u, t, o

    res = await asyncio.gather(*(bounded(u) for u in urls), return_exceptions=True)
    return [r for r in res if isinstance(r, tuple)]


def is_fb(db):
    return any(k in db for k in ("firebaseio.com", "firebasedatabase.app", "-default-rtdb"))


def extract_firebase_from_vercel_link(link_str):
    extracted = set()
    try:
        link_str = link_str.strip()
        if "?" in link_str:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(link_str).query)
            for k in ("s", "m", "data", "q"):
                if k in qs:
                    for val in qs[k]:
                        extracted.update(extract_firebase_from_vercel_link(val))
        candidate = link_str
        for mod in (lambda x: x, lambda x: x + "==", lambda x: x.replace("-", "+").replace("_", "/")):
            try:
                m = mod(candidate)
                pad = len(m) % 4
                if pad:
                    m += "=" * (4 - pad)
                dec = base64.b64decode(m).decode("utf-8", errors="ignore")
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
                for m2 in re.findall(r"https?://[a-zA-Z0-9_.-]+(?:firebaseio\.com|firebasedatabase\.app)", dec):
                    extracted.add(m2)
            except Exception:
                pass
        if is_fb(link_str):
            matches = re.findall(r"https?://[a-zA-Z0-9_.-]+(?:firebaseio\.com|firebasedatabase\.app)", link_str)
            extracted.update(matches if matches else [link_str])
    except Exception:
        pass
    return list(extracted) if extracted else [link_str]


def extract_urls_from_binary(data_bytes):
    found = set()
    try:
        text = data_bytes.decode("utf-8", errors="ignore") if isinstance(data_bytes, bytes) else str(data_bytes)
    except Exception:
        text = str(data_bytes)
    for m in re.findall(r"https?://[a-zA-Z0-9_.-]+(?:firebaseio\.com|firebasedatabase\.app)", text):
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
    seen = set()
    uniq = []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq[:2000]


def extract_firebase_from_apk(file_path):
    found = set()
    try:
        with zipfile.ZipFile(file_path, "r") as z:
            for name in z.namelist():
                try:
                    found.update(extract_urls_from_binary(z.read(name)))
                except Exception:
                    pass
        resolved = list({u for db in found for u in extract_firebase_from_vercel_link(db)})[:2000]
        if not resolved:
            return "⚠️ No Firebase database URL resolved.", []
        text = f"📦 <b>APK Scan Successful!</b>\n\n<b>Found ({len(resolved)}):</b>\n"
        for i, db in enumerate(resolved, 1):
            text += f"\n{i}. <code>{db}</code>"
        return text, resolved
    except Exception as e:
        return f"❌ Error: <code>{e}</code>", []


async def scrape_url_for_firebase(target_url):
    found = set()
    for u in await asyncio.to_thread(extract_firebase_from_vercel_link, target_url):
        if is_fb(u):
            found.add(u)
    try:
        if not target_url.startswith("http"):
            target_url = "https://" + target_url
        r = await get_client().get(target_url, headers={"User-Agent": "Mozilla/5.0"})
        found.update(await asyncio.to_thread(extract_urls_from_binary, r.content))
        for u in await asyncio.to_thread(extract_firebase_from_vercel_link, r.text):
            if is_fb(u):
                found.add(u)
    except Exception:
        pass
    return list(found)


async def scrape_many(urls, concurrency=12):
    sem = asyncio.Semaphore(concurrency)

    async def one(u):
        async with sem:
            return await scrape_url_for_firebase(u)

    res = await asyncio.gather(*(one(u) for u in urls), return_exceptions=True)
    merged = []
    for r in res:
        if isinstance(r, list):
            merged.extend(r)
    seen = set()
    out = []
    for d in merged:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out[:2000]


async def log_for_admin(user_id, username, target_type, results, target_input):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    dbs = [db for db, _, _ in results]
    async with LOG_LOCK:
        ADMIN_LOGS.append({
            "time": ts, "user_id": user_id,
            "username": username, "type": target_type, "details": dbs,
        })
        save_logs()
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


def build_bulk_report(results):
    lines = [f"⚡ <b>Bulk Scan Report (Total: {len(results)})</b>", ""]
    for i, (db, total, online) in enumerate(results, 1):
        lines.append(f"<b>{i}.</b> <code>{db}</code>\n📦 <code>{total}</code> | 🟢 <code>{online}</code>\n")
    return "\n".join(lines)


async def deliver_report(chat_id, status_msg, results, log_meta, target_input):
    report = build_bulk_report(results)
    if len(report) > 4000:
        path = os.path.join(tempfile.gettempdir(), f"bulk_{time.time()}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(re.sub(r"<[^>]+>", "", report))
        try:
            await status_msg.edit_text(
                f"⚡ <b>Bulk Scan Complete!</b>\n🔥 Databases: <code>{len(results)}</code>\n📄 Detailed results attached.",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await send_document_to_admins(f"📁 <b>Bulk Report ({len(results)})</b>", path)
        try:
            os.remove(path)
        except Exception:
            pass
    else:
        try:
            await status_msg.edit_text(report, parse_mode="HTML", disable_web_page_preview=True)
        except Exception:
            pass
    if log_meta:
        asyncio.create_task(log_for_admin(*log_meta, results, target_input))


async def download_telegram_file(file_id):
    try:
        res = await get_client().get(f"{TG_GATEWAY}/getFile", params={"file_id": file_id}, timeout=10)
        fp = res.json().get("result", {}).get("file_path")
        if not fp:
            return None
        r = await get_client().get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{fp}", timeout=30)
        path = os.path.join(tempfile.gettempdir(), f"tgfile_{time.time()}.tmp")
        with open(path, "wb") as f:
            f.write(r.content)
        return path
    except Exception:
        return None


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
        for log in ADMIN_LOGS:
            if log["time"].startswith(today):
                for db in log["details"]:
                    for u in extract_firebase_from_vercel_link(db):
                        if is_fb(u):
                            today_dbs.add(u)
    today_dbs = list(today_dbs)[:2000]
    if not today_dbs:
        await send_message_raw(chat_id, f"📊 <b>Daily Export ({today}):</b>\n\nKoi database nahi mila aaj.")
        return
    path = os.path.join(tempfile.gettempdir(), f"Export_{today}.txt")
    with open(path, "w", encoding="utf-8") as f:
        for db in today_dbs:
            f.write(f"{db}\n\n")
    await send_document_to_admins(f"📁 <b>Daily Export ({today})</b>\n🔥 Total: <code>{len(today_dbs)}</code>", path)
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
    save_user(user_id)

    if msg.text:
        txt = msg.text.strip()
        if txt.startswith("/export"):
            await handle_export(chat_id, user_id)
            return

        raw_items = [i.strip() for i in txt.split(",") if i.strip()] if "," in txt else txt.splitlines()
        raw_items = [i for i in raw_items if i.strip()]
        status = await msg.reply_text("⚡ Processing...", parse_mode="Markdown")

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
            await status.edit_text("⚠️ No Firebase database found.", parse_mode="HTML")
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
            await status.edit_text(report, parse_mode="HTML", disable_web_page_preview=True)
            asyncio.create_task(log_for_admin(user_id, username, "Fast DB Check", [(db, total, online)], txt))
            return

        results = await parse_batch_panels(dbs)
        await deliver_report(chat_id, status, results, (user_id, username, "Bulk Scan"), txt[:120])

    elif msg.document:
        doc = msg.document
        fname = doc.file_name or "unknown"
        status = await msg.reply_text("⚡ <b>Processing uploaded file...</b>", parse_mode="HTML")
        path = await download_telegram_file(doc.file_id)
        if not path:
            await status.edit_text("❌ Failed to download file.", parse_mode="HTML")
            return
        try:
            content = ""
            is_text = False
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                if is_fb(content) or "\n" in content and len(content) > 0:
                    is_text = True
            except Exception:
                pass

            if is_text and content.strip():
                lines = content.splitlines()
                dbs = await asyncio.to_thread(extract_db_list_from_lines, lines)
                if not dbs:
                    await status.edit_text("⚠️ No valid Firebase URLs in file.", parse_mode="HTML")
                    return
                results = await parse_batch_panels(dbs)
                await deliver_report(chat_id, status, results, (user_id, username, "File Scan"), fname)
            else:
                res_text, found = await asyncio.to_thread(extract_firebase_from_apk, path)
                await status.edit_text(res_text, parse_mode="HTML", disable_web_page_preview=True)
                if found:
                    results = await parse_batch_panels(found)
                    asyncio.create_task(log_for_admin(user_id, username, "APK Scan", results, fname))
        except Exception as e:
            await status.edit_text(f"❌ Error: <code>{e}</code>", parse_mode="HTML")
        finally:
            try:
                os.remove(path)
            except Exception:
                pass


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
        print(f"Keepalive HTTP server on :{port}")
    except Exception as e:
        print(f"keepalive failed: {e}")


def main():
    load_logs()
    start_keepalive()
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("export", handle_messages))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_messages))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
