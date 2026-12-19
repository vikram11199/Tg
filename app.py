import os
import asyncio
import json
import traceback
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters
)
from telethon import TelegramClient, events
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.errors import SessionPasswordNeededError

# ─── CONFIG ───
BOT_TOKEN = "8867647268:AAGnJ8CUuSv4zmhRXl_-K-Dy8Dx1mWGZbnI"
ADMIN_ID = 8781698224

API_ID = 37718717
API_HASH = "481fd5a3111efe80e3a6c5b18ce0e8e8"

CHANNELS_FILE = "channels.json"
SAVE_TO = "me"
SESSION_NAME = "control_bot_session"
# ──────────────

tg_client = None
monitored_chats = {}
bot_app = None

# ─── CHANNEL STORAGE ───
def load_channels():
    if os.path.exists(CHANNELS_FILE):
        try:
            with open(CHANNELS_FILE) as f:
                return json.load(f)
        except:
            return []
    return []

def save_channels(channels):
    with open(CHANNELS_FILE, "w") as f:
        json.dump(channels, f, indent=2)

# ─── TELETHON HANDLER ───
async def new_msg_handler(event):
    try:
        if event.chat_id in monitored_chats:
            title = monitored_chats[event.chat_id]["title"]
            print(f"[*] Naya message: {title}")
            await tg_client.send_message(SAVE_TO, event.message)
            print("[+] Saved to Saved Messages!")
    except Exception as e:
        print(f"[-] Telethon error: {e}")

# ─── WATCHDOG ───
async def watchdog():
    while True:
        try:
            if tg_client and tg_client.is_connected():
                if not await tg_client.is_user_authorized():
                    print("[!] Telethon session expired.")
        except Exception as e:
            print(f"[!] Watchdog error: {e}")
        await asyncio.sleep(300)

# ─── INIT TELETHON ───
async def init_telethon():
    global tg_client
    tg_client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    if os.path.exists(f"{SESSION_NAME}.session"):
        print("[*] Session file found, connecting...")
        await tg_client.connect()
        if await tg_client.is_user_authorized():
            print("[*] Already logged in!")
            tg_client.add_event_handler(new_msg_handler, events.NewMessage())
            return True
        else:
            print("[*] Session expired, login needed.")
            await tg_client.disconnect()
            return False
    print("[*] No session file. Login needed via bot.")
    return False

# ─── BOT HANDLERS ───
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Access Denied.")
        return
    global tg_client
    is_logged_in = False
    if tg_client and tg_client.is_connected():
        is_logged_in = await tg_client.is_user_authorized()
    kb = []
    if not is_logged_in:
        kb.append([InlineKeyboardButton("🔑 Login to Telegram", callback_data="login")])
    else:
        kb.append([InlineKeyboardButton("➕ Add Channel", callback_data="add")])
        kb.append([InlineKeyboardButton("📋 List Channels", callback_data="list")])
        kb.append([InlineKeyboardButton("🗑 Remove Channel", callback_data="remove")])
        kb.append([InlineKeyboardButton("📥 Save Recent (15)", callback_data="recent")])
    await update.message.reply_text(
        f"🤖 **Advanced Channel Saver Bot**\n\nStatus: {'✅ Logged in' if is_logged_in else '❌ Not logged in'}\n\nChoose an option:",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode="Markdown"
    )

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.from_user.id != ADMIN_ID:
        await query.message.reply_text("⛔ Access Denied.")
        return
    data = query.data
    if data == "login":
        context.user_data['mode'] = 'login_phone'
        await query.message.reply_text("📱 Apna phone number bhejo (country code ke saath, jaise `+918435032489`):")
    elif data == "add":
        context.user_data['mode'] = 'add'
        await query.message.reply_text("🔗 Channel link bhejo (public ya private `t.me/+...`):")
    elif data == "list":
        channels = load_channels()
        if not channels:
            await query.message.reply_text("📭 Koi channel saved nahi hai.")
            return
        text = "📋 **Saved Channels:**\n\n"
        for i, ch in enumerate(channels, 1):
            text += f"{i}. `{ch['link']}` — *{ch.get('title', 'Unknown')}*\n"
        await query.message.reply_text(text, parse_mode="Markdown")
    elif data == "remove":
        channels = load_channels()
        if not channels:
            await query.message.reply_text("📭 Koi channel saved nahi hai.")
            return
        kb = []
        for i, ch in enumerate(channels):
            kb.append([InlineKeyboardButton(f"🗑 {ch.get('title', ch['link'])[:30]}", callback_data=f"del_{i}")])
        kb.append([InlineKeyboardButton("🔙 Back", callback_data="back")])
        await query.message.reply_text("Kaunsa channel remove karna hai?", reply_markup=InlineKeyboardMarkup(kb))
    elif data.startswith("del_"):
        idx = int(data.split("_")[1])
        channels = load_channels()
        if idx < len(channels):
            removed = channels.pop(idx)
            save_channels(channels)
            for chat_id, info in list(monitored_chats.items()):
                if info["link"] == removed["link"]:
                    del monitored_chats[chat_id]
            await query.message.reply_text(f"✅ Removed: {removed['link']}")
    elif data == "recent":
        channels = load_channels()
        if not channels:
            await query.message.reply_text("📭 Koi channel saved nahi hai.")
            return
        kb = []
        for i, ch in enumerate(channels):
            kb.append([InlineKeyboardButton(f"📥 {ch.get('title', ch['link'])[:30]}", callback_data=f"rec_{i}")])
        kb.append([InlineKeyboardButton("🔙 Back", callback_data="back")])
        await query.message.reply_text("Kaunsa channel ke recent 15 messages save karne hain?", reply_markup=InlineKeyboardMarkup(kb))
    elif data.startswith("rec_"):
        idx = int(data.split("_")[1])
        channels = load_channels()
        if idx < len(channels):
            ch = channels[idx]
            entity = monitored_chats.get(ch.get("chat_id"))
            if not entity:
                entity = await join_channel(ch["link"])
                if isinstance(entity, str):
                    await query.message.reply_text(f"❌ Error: {entity}")
                    return
            msg = await query.message.reply_text(f"⏳ Saving last 15 messages from {ch.get('title', 'channel')}...")
            count = await save_recent(entity, limit=15)
            if isinstance(count, str):
                await msg.edit_text(f"❌ {count}")
            else:
                await msg.edit_text(f"✅ {count} messages saved to Saved Messages!")
    elif data == "back":
        await start(query, context)

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id != ADMIN_ID:
        await update.message.reply_text("⛔ Access Denied.")
        return
    mode = context.user_data.get('mode')
    text = update.message.text.strip()
    if mode == 'login_phone':
        phone = text
        context.user_data['phone'] = phone
        context.user_data['mode'] = 'login_otp'
        global tg_client
        tg_client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
        await tg_client.connect()
        try:
            result = await tg_client.send_code_request(phone)
            context.user_data['phone_code_hash'] = result.phone_code_hash
            await update.message.reply_text("📩 OTP bhej diya gaya. Ab OTP daalo:")
        except Exception as e:
            await update.message.reply_text(f"❌ Error: {e}")
            context.user_data['mode'] = None
    elif mode == 'login_otp':
        otp = text
        phone = context.user_data.get('phone')
        phone_code_hash = context.user_data.get('phone_code_hash')
        try:
            await tg_client.sign_in(phone, code=otp, phone_code_hash=phone_code_hash)
            context.user_data['mode'] = None
            await update.message.reply_text("✅ Login successful! Ab `/start` se menu kholo.")
            tg_client.add_event_handler(new_msg_handler, events.NewMessage())
            await load_saved_channels()
        except SessionPasswordNeededError:
            context.user_data['mode'] = 'login_password'
            await update.message.reply_text("🔒 2FA password daalo:")
        except Exception as e:
            await update.message.reply_text(f"❌ Login failed: {e}")
            context.user_data['mode'] = None
    elif mode == 'login_password':
        password = text
        try:
            await tg_client.sign_in(password=password)
            context.user_data['mode'] = None
            await update.message.reply_text("✅ Login successful! Ab `/start` se menu kholo.")
            tg_client.add_event_handler(new_msg_handler, events.NewMessage())
            await load_saved_channels()
        except Exception as e:
            await update.message.reply_text(f"❌ Password failed: {e}")
            context.user_data['mode'] = None
    elif mode == 'add' or text.startswith('http') or text.startswith('@') or 't.me/' in text:
        link = text
        if not link.startswith('http') and not link.startswith('@'):
            link = "https://t.me/" + link.lstrip('@')
        msg = await update.message.reply_text(f"⏳ Joining `{link}`...", parse_mode="Markdown")
        entity = await join_channel(link)
        if isinstance(entity, str):
            await msg.edit_text(f"❌ {entity}")
            context.user_data['mode'] = None
            return
        channels = load_channels()
        channels.append({"link": link, "title": entity.title, "chat_id": entity.id})
        save_channels(channels)
        context.user_data['mode'] = None
        await msg.edit_text(f"✅ Joined **{entity.title}**\n\n📥 Ab recent 15 messages save kar raha hoon...")
        count = await save_recent(entity, limit=15)
        if isinstance(count, str):
            await msg.edit_text(f"❌ {count}")
        else:
            await msg.edit_text(f"✅ **{entity.title}** joined!\n📥 {count} messages saved to Saved Messages!\n\n🔥 Ab se naye messages bhi save honge.")
    else:
        await update.message.reply_text("❓ Samajh nahi aaya. `/start` se menu kholo.")

async def join_channel(link):
    try:
        if "t.me/+" in link or "joinchat/" in link:
            invite_hash = link.split("/")[-1].replace("+", "")
            result = await tg_client(ImportChatInviteRequest(invite_hash))
            entity = result.chats[0]
        else:
            username = link.split("/")[-1].replace("@", "")
            entity = await tg_client.get_entity(username)
            await tg_client(JoinChannelRequest(entity))
        monitored_chats[entity.id] = {"title": entity.title, "link": link, "entity": entity}
        return entity
    except Exception as e:
        return f"Error: {e}"

async def save_recent(entity, limit=15):
    count = 0
    try:
        async for msg in tg_client.iter_messages(entity, limit=limit):
            await tg_client.send_message(SAVE_TO, msg)
            count += 1
            await asyncio.sleep(1.2)
    except Exception as e:
        return f"Error: {e}"
    return count

async def load_saved_channels():
    channels = load_channels()
    for ch in channels:
        try:
            link = ch["link"]
            if "t.me/+" in link or "joinchat/" in link:
                invite_hash = link.split("/")[-1].replace("+", "")
                result = await tg_client(ImportChatInviteRequest(invite_hash))
                entity = result.chats[0]
            else:
                username = link.split("/")[-1].replace("@", "")
                entity = await tg_client.get_entity(username)
            monitored_chats[entity.id] = {"title": entity.title, "link": link, "entity": entity}
            print(f"[+] Loaded: {entity.title}")
        except Exception as e:
            print(f"[-] Could not load {ch.get('link')}: {e}")

def main():
    global bot_app
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    print("[*] Starting bot...")
    loop.run_until_complete(init_telethon())
    loop.create_task(watchdog())

    bot_app = ApplicationBuilder().token(BOT_TOKEN).concurrent_updates(True).build()
    bot_app.add_handler(CommandHandler("start", start))
    bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    bot_app.add_handler(CallbackQueryHandler(handle_callback))

    print("[*] Bot polling start...")
    bot_app.run_polling(drop_pending_updates=True, timeout=30)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        with open("error.log", "w") as f:
            f.write(traceback.format_exc())
        raise
