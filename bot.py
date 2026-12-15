import os
import re
import functools
import sys
import html
import time
import asyncio
import logging
import sqlite3
import threading
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

from telegram import (
    Update,
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeChat,
    ReplyKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestUsers,
    KeyboardButtonRequestChat,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(name)s %(levelname)s %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps the token out of logs
log = logging.getLogger("idfinder")

# ------------------------------------------------------------------ config
TOKEN = os.environ.get("BOT_TOKEN", "")
try:
    OWNER_ID = int(os.environ.get("OWNER_ID") or 0)  # your own Telegram user ID
except ValueError:
    OWNER_ID = 0
DB_PATH = os.environ.get("DB_PATH", "bot.db")
try:
    COOLDOWN = float(os.environ.get("COOLDOWN") or 0.8)  # seconds between actions per user
except ValueError:
    COOLDOWN = 0.8

FORCE_CHANNEL = os.environ.get("FORCE_CHANNEL", "").strip()  # e.g. @mychannel or -100123456789
FORCE_LINK = os.environ.get("FORCE_LINK", "").strip()  # join link, needed for private channels
if FORCE_CHANNEL:
    if FORCE_CHANNEL.isdigit():
        FORCE_CHANNEL = "-100" + FORCE_CHANNEL
    elif not FORCE_CHANNEL.startswith(("@", "-")):
        FORCE_CHANNEL = "@" + FORCE_CHANNEL

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

GREEN, WHITE, BLUE, YELLOW = "🟩", "⬜", "🟦", "🟨"

# Look of the coloured bar (owner sets it globally, group admins can override per group)
COLORS = {
    "white": "⬜",
    "black": "⬛",
    "red": "🟥",
    "orange": "🟧",
    "yellow": "🟨",
    "green": "🟩",
    "blue": "🟦",
    "purple": "🟪",
    "brown": "🟫",
}
DAILY = ["🟥", "🟧", "🟨", "🟩", "🟦", "🟪", "🟫", "⬛", "⬜"]
IST = timezone(timedelta(hours=5, minutes=30))
_scope = ContextVar("scope", default=0)  # 0 = private chats / global, else a group's chat ID

MENU = ReplyKeyboardMarkup(
    [
        [
            KeyboardButton("👤 User", request_users=KeyboardButtonRequestUsers(1)),
            KeyboardButton(
                "🤖 Bot", request_users=KeyboardButtonRequestUsers(2, user_is_bot=True)
            ),
        ],
        [
            KeyboardButton(
                "👥 Group",
                request_chat=KeyboardButtonRequestChat(3, chat_is_channel=False),
            ),
            KeyboardButton(
                "📢 Channel",
                request_chat=KeyboardButtonRequestChat(4, chat_is_channel=True),
            ),
        ],
        [KeyboardButton("🪪 My ID")],
    ],
    resize_keyboard=True,
    input_field_placeholder="Send an ID, @username or a forwarded message",
)


# ---------------------------------------------------------------- database
def q(sql, args=(), fetch=False):
    con = sqlite3.connect(DB_PATH, timeout=10)
    try:
        cur = con.execute(sql, args)
        rows = cur.fetchall() if fetch else None
        con.commit()
        return rows
    finally:
        con.close()


def init_db():
    q("PRAGMA journal_mode=WAL")
    q(
        "CREATE TABLE IF NOT EXISTS users ("
        "id INTEGER PRIMARY KEY, name TEXT, active INTEGER DEFAULT 1, joined INTEGER)"
    )
    q(
        "CREATE TABLE IF NOT EXISTS pending ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, target_id INTEGER, text TEXT, created INTEGER)"
    )
    q(
        "CREATE TABLE IF NOT EXISTS history ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, target_id INTEGER, "
        "label TEXT, kind TEXT, ts INTEGER)"
    )
    q("CREATE INDEX IF NOT EXISTS idx_history_user ON history (user_id, id)")
    q(
        "CREATE TABLE IF NOT EXISTS favs ("
        "user_id INTEGER, target_id INTEGER, label TEXT, PRIMARY KEY (user_id, target_id))"
    )
    q(
        "CREATE TABLE IF NOT EXISTS settings ("
        "scope INTEGER, key TEXT, value TEXT, PRIMARY KEY (scope, key))"
    )
    q(
        "CREATE TABLE IF NOT EXISTS chats ("
        "id INTEGER PRIMARY KEY, title TEXT, type TEXT, active INTEGER DEFAULT 1, added INTEGER)"
    )


def get_setting(scope: int, key: str, default=None):
    """A group's own value wins, then the global one, then the default."""
    rows = q("SELECT value FROM settings WHERE scope=? AND key=?", (scope, key), fetch=True)
    if not rows and scope != 0:
        rows = q("SELECT value FROM settings WHERE scope=0 AND key=?", (key,), fetch=True)
    return rows[0][0] if rows else default


def set_setting(scope: int, key: str, value):
    q(
        "INSERT OR REPLACE INTO settings (scope, key, value) VALUES (?, ?, ?)",
        (scope, key, str(value)),
    )


def bar_style(scope: int):
    mode = get_setting(scope, "bar_mode", "auto")
    try:
        length = int(get_setting(scope, "bar_len", 8))
    except ValueError:
        length = 8
    return mode, max(4, min(length, 12))


def save_user(u) -> bool:
    """Store/refresh a user. Returns True if this is the first time we see them."""
    is_new = not q("SELECT 1 FROM users WHERE id=?", (u.id,), fetch=True)
    q(
        "INSERT INTO users (id, name, active, joined) VALUES (?, ?, 1, ?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, active=1",
        (u.id, u.full_name, int(time.time())),
    )
    return is_new


def log_lookup(requester_id: int, target_id: int, label: str, kind: str):
    q(
        "INSERT INTO history (user_id, target_id, label, kind, ts) VALUES (?, ?, ?, ?, ?)",
        (requester_id, target_id, label, kind, int(time.time())),
    )


# ------------------------------------------------------------------- style
def e(text) -> str:
    return html.escape(str(text or ""))


def box(title: str, body: str = "", color: str = WHITE, scope=None) -> str:
    """Every bot message uses this look: a quote bar on the side, a row of coloured
    squares on top, a bold title, then the text.
    Bar modes: auto (colour by message type), white (always white), daily (one colour
    per day, changes at midnight IST), or one fixed colour."""
    mode, length = bar_style(_scope.get() if scope is None else scope)
    if mode == "white":
        color = WHITE
    elif mode == "daily":
        color = DAILY[datetime.now(IST).date().toordinal() % len(DAILY)]
    elif mode in COLORS:
        color = COLORS[mode]
    inner = f"{color * length}\n<b>{e(title)}</b>"
    if body:
        inner += f"\n\n{body}"
    return f"<blockquote>{inner}</blockquote>"


async def reply_box(update: Update, title: str, body: str = "", color: str = WHITE, rows=None):
    kb = InlineKeyboardMarkup(rows) if rows else None
    return await update.effective_message.reply_html(
        box(title, body, color), reply_markup=kb, link_preview_options=NO_PREVIEW
    )


def account_age(uid: int) -> str:
    """Very rough guess from the ID number. Telegram does not publish creation dates."""
    ranges = [
        (100_000_000, "2013-2014"),
        (500_000_000, "2015-2017"),
        (1_000_000_000, "2018-2019"),
        (2_000_000_000, "2020-2021"),
        (5_000_000_000, "2021"),
        (6_000_000_000, "2021-2022"),
        (7_000_000_000, "2022-2024"),
        (8_000_000_000, "2024-2025"),
    ]
    for limit, label in ranges:
        if uid < limit:
            return label
    return "2025-2026"


def welcome(name: str, is_owner: bool) -> str:
    body = (
        "Send me anything and I will find the ID.\n\n"
        "📌 <b>What you can do:</b>\n"
        "• Tap a button: User / Bot / Group / Channel\n"
        "• Send a numeric <b>ID</b>\n"
        "• Send a <b>@username</b> or t.me link\n"
        "• <b>Forward</b> any message to me\n"
        "• Send a <b>message link</b> to get chat ID + message ID\n"
        "• Send a photo, sticker, video or file to get its <b>file_id</b>\n"
        "• In a group, reply to anyone with <code>/id</code>\n"
        "• Inline: type my @username in any chat\n\n"
        "⭐ /fav   🕘 /history\n"
        "You can forward my result cards to anyone ➡️"
    )
    if is_owner:
        body += (
            "\n\n👑 <b>Owner:</b> /msg · /pending · /cancel · /broadcast · /stats · /groups\n"
            "🎨 /bar changes the look of my messages"
        )
    return box(f"HEY {name.upper()}", body, GREEN)


# ------------------------------------------------------------------- cards
def user_card(uid: int, name: str = "", username: str = "", bio: str = "", tg_user=None):
    # Only bots can have a username ending in "bot"
    is_bot = bool(getattr(tg_user, "is_bot", False)) or username.lower().endswith("bot")
    shown = e(name) or ("Bot" if is_bot else "User")
    name_label = "Bot Name" if is_bot else "Name"
    lines = [
        f'✨ <b>{name_label}:</b> <a href="tg://user?id={uid}">{shown}</a>',
        f"🆔 <b>ID:</b> <code>{uid}</code>",
    ]
    if username:
        lines.append(f"🔗 <b>Username:</b> @{e(username)}")
    lines.append(f"📅 <b>Account age:</b> ≈ {account_age(uid)} <i>(rough guess)</i>")
    if tg_user is not None:
        if getattr(tg_user, "is_premium", None):
            lines.append("💎 <b>Premium:</b> Yes")
        if getattr(tg_user, "language_code", None):
            lines.append(f"🌐 <b>Language:</b> {e(tg_user.language_code)}")
    if bio:
        lines.append(f"📝 <b>Bio:</b> {e(bio)}")
    if not username:
        lines.append("\n👆 Tap the name to open the profile")
    text = box("BOT INFO" if is_bot else "USER INFO", "\n".join(lines), GREEN)

    # With a username the t.me link always works. Without one we need tg://user?id,
    # which Telegram only accepts for users the bot has seen (reply_card handles a refusal).
    go_url = f"https://t.me/{username}" if username else f"tg://user?id={uid}"
    rows = [[InlineKeyboardButton("🤖 Go to Bot" if is_bot else "👤 Go to Profile", url=go_url)]]
    qr_data = f"qr|t|{username}" if username else f"qr|u|{uid}"
    rows.append(
        [
            InlineKeyboardButton("📷 QR", callback_data=qr_data),
            InlineKeyboardButton("🖼 Photo", callback_data=f"ph|{uid}"),
            InlineKeyboardButton("⭐ Save", callback_data=f"fv|{uid}"),
        ]
    )
    return text, rows


def chat_card(
    cid: int,
    title: str = "",
    username: str = "",
    kind: str = "chat",
    link: str = "",
    members=None,
    admins=None,
    desc: str = "",
    hidden: bool = False,
):
    icons = {"channel": "📢", "supergroup": "👥", "group": "👥"}
    icon = icons.get(kind, "💬")
    label = "GROUP" if kind in ("group", "supergroup") else kind.upper()

    if hidden:
        body = (
            "🔒 <b>Private chat.</b> Details are shown only to its members.\n"
            f"🆔 <b>ID:</b> <code>{cid}</code>"
        )
        return box(f"{label} INFO", body, WHITE), []

    lines = [
        f"✨ <b>{label.title()} Name:</b> {e(title) or 'Unknown'}",
        f"🆔 <b>ID:</b> <code>{cid}</code>",
        f"🏷 <b>Type:</b> {e(kind)}",
    ]
    if username:
        lines.append(f"🔗 <b>Username:</b> @{e(username)}")
        link = f"https://t.me/{username}"
    if members is not None:
        lines.append(f"👥 <b>Members:</b> {members}")
    if admins:
        lines.append("👮 <b>Admins:</b> " + e(", ".join(admins)))
    if desc:
        lines.append(f"📝 <b>About:</b> {e(desc[:200])}")
    if link:
        lines.append(f"🔗 <b>Link:</b> <code>{e(link)}</code>")
    else:
        lines.append(
            "🔒 No link available (the bot must be an admin with invite permission)."
        )
    text = box(f"{label} INFO", "\n".join(lines), GREEN)

    rows = []
    if link:
        rows.append([InlineKeyboardButton(f"{icon} Go to {label.title()}", url=link)])
        prefix = "https://t.me/"
        if link.startswith(prefix) and len(link) - len(prefix) <= 50:
            rows.append(
                [
                    InlineKeyboardButton("📷 QR", callback_data=f"qr|t|{link[len(prefix):]}"),
                    InlineKeyboardButton("⭐ Save", callback_data=f"fv|{cid}"),
                ]
            )
            return text, rows
    rows.append([InlineKeyboardButton("⭐ Save", callback_data=f"fv|{cid}")])
    return text, rows


async def reply_card(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, rows):
    """Send a result card. Telegram rejects tg://user buttons for users the bot has
    never seen (BUTTON_USER_INVALID), so on BadRequest we resend without that button.
    The tappable name stays inside the text."""
    msg = update.effective_message
    group_row = []
    if getattr(context.bot, "username", None) and update.effective_chat.type == "private":
        group_row = [
            [
                InlineKeyboardButton(
                    "➕ Add me to your group",
                    url=f"https://t.me/{context.bot.username}?startgroup=true",
                )
            ]
        ]

    def build(r):
        r = list(r) + group_row
        return InlineKeyboardMarkup(r) if r else None

    try:
        await msg.reply_html(text, reply_markup=build(rows), link_preview_options=NO_PREVIEW)
    except BadRequest as ex:
        log.warning("Card with buttons rejected (%s). Retrying without profile button.", ex)
        safe = [r for r in rows if not any((b.url or "").startswith("tg://") for b in r)]
        await msg.reply_html(text, reply_markup=build(safe), link_preview_options=NO_PREVIEW)
    except Forbidden:
        log.info("Cannot send in chat %s", update.effective_chat.id)


# ----------------------------------------------------------------- lookups
async def send_user(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    uid: int,
    tg_user=None,
    fallback=None,
):
    name = username = bio = ""
    try:
        c = await context.bot.get_chat(uid)
        name = c.full_name or c.title or ""
        username = c.username or ""
        bio = c.bio or ""
    except Exception as ex:
        log.info("get_chat(%s) failed: %s", uid, ex)
    if not name and tg_user is not None:
        name = tg_user.full_name or ""
        username = username or (tg_user.username or "")
    if not name and fallback:
        name, username = fallback[0], username or fallback[1]
    requester = update.effective_user.id if update.effective_user else 0
    log_lookup(requester, uid, name or str(uid), "user")
    text, rows = user_card(uid, name, username, bio, tg_user)
    await reply_card(update, context, text, rows)


async def member_status(context, cid: int, uid: int):
    try:
        return (await context.bot.get_chat_member(cid, uid)).status
    except Exception:
        return None


async def send_chat(update: Update, context: ContextTypes.DEFAULT_TYPE, cid: int):
    requester = update.effective_user.id if update.effective_user else 0
    title = username = link = desc = ""
    kind = "chat"
    members = None
    admins = []
    hidden = False
    try:
        c = await context.bot.get_chat(cid)
        title, username, kind = c.title or "", c.username or "", c.type
        desc = c.description or ""

        # Private chats: only show details (and the invite link) to people who are in them.
        is_admin = requester == OWNER_ID
        if not username and requester != OWNER_ID:
            status = await member_status(context, cid, requester)
            if status not in ("creator", "administrator", "member", "restricted"):
                hidden = True
            is_admin = status in ("creator", "administrator")
        elif username:
            is_admin = True  # public chat: its info is public anyway

        if not hidden:
            try:
                members = await context.bot.get_chat_member_count(cid)
            except Exception:
                pass
            if is_admin:
                link = c.invite_link or ""
                try:
                    ad = await context.bot.get_chat_administrators(cid)
                    admins = [a.user.full_name for a in ad if not a.user.is_bot][:10]
                except Exception:
                    pass
    except Exception as ex:
        log.info("get_chat(%s) failed: %s", cid, ex)
        hidden = True  # bot is not in this chat, so there is nothing safe to show but the ID
    if not hidden:
        log_lookup(requester, cid, title or str(cid), kind)
    text, rows = chat_card(cid, title, username, kind, link, members, admins, desc, hidden)
    await reply_card(update, context, text, rows)


async def show_origin(update: Update, context: ContextTypes.DEFAULT_TYPE, o):
    if o.type == "user":
        await send_user(update, context, o.sender_user.id, tg_user=o.sender_user)
    elif o.type == "chat":
        await send_chat(update, context, o.sender_chat.id)
    elif o.type == "channel":
        await send_chat(update, context, o.chat.id)
        cid = str(o.chat.id)
        if o.chat.username:
            post = f"https://t.me/{o.chat.username}/{o.message_id}"
        elif cid.startswith("-100"):
            post = f"https://t.me/c/{cid[4:]}/{o.message_id}"
        else:
            post = ""
        body = f"💬 <b>Post ID:</b> <code>{o.message_id}</code>"
        if post:
            body += f"\n🔗 <b>Post link:</b> <code>{e(post)}</code>"
        await reply_box(update, "CHANNEL POST", body, GREEN)
    else:
        await reply_box(
            update,
            "HIDDEN USER",
            "This user hides their account in forwards, so the ID is not available.",
            WHITE,
        )


# ---------------------------------------------------------------- handlers
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return await reply_box(
            update,
            "ID FINDER",
            "Reply to anyone with <code>/id</code> to get their ID.\n"
            "Or send <code>/id &lt;id | @username | link&gt;</code>.\n\n"
            "👮 Group admins: /bar changes my look in this group.",
            GREEN,
        )
    u = update.effective_user
    save_user(u)

    # Queued message(s) for this user: deliver ONLY the message, no welcome text.
    rows = q(
        "SELECT id, text FROM pending WHERE target_id=? ORDER BY id", (u.id,), fetch=True
    )
    if rows:
        for pid, body in rows:
            await update.effective_message.reply_text(body)
            q("DELETE FROM pending WHERE id=?", (pid,))
        if OWNER_ID:
            try:
                await context.bot.send_message(
                    OWNER_ID,
                    box(
                        "DELIVERED",
                        f"{len(rows)} queued message(s) reached <code>{u.id}</code>",
                        GREEN,
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        return

    await update.effective_message.reply_html(
        welcome(u.first_name or "there", u.id == OWNER_ID), reply_markup=MENU
    )


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    arg = " ".join(context.args or []).strip()
    if arg and arg != "🪪 My ID":  # /id <id | @username | link> also works inside groups
        return await lookup(update, context, arg)
    r = m.reply_to_message
    if r:
        if r.forward_origin:
            await show_origin(update, context, r.forward_origin)
        elif r.sender_chat:
            await send_chat(update, context, r.sender_chat.id)
        elif r.from_user:
            await send_user(update, context, r.from_user.id, tg_user=r.from_user)
        await reply_box(
            update,
            "MESSAGE INFO",
            f"💬 <b>Message ID:</b> <code>{r.message_id}</code>\n"
            f"💭 <b>Chat ID:</b> <code>{r.chat_id}</code>",
            GREEN,
        )
        return
    await send_user(update, context, update.effective_user.id, tg_user=update.effective_user)
    if update.effective_chat.type != "private":
        await send_chat(update, context, update.effective_chat.id)


async def users_shared(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for x in update.effective_message.users_shared.users:
        name = " ".join(
            p for p in (getattr(x, "first_name", None), getattr(x, "last_name", None)) if p
        )
        await send_user(
            update,
            context,
            x.user_id,
            fallback=(name, getattr(x, "username", None) or ""),
        )


async def chat_shared(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_chat(update, context, update.effective_message.chat_shared.chat_id)


async def forwarded(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_origin(update, context, update.effective_message.forward_origin)


FILE_KINDS = [
    ("photo", "PHOTO"),
    ("sticker", "STICKER"),
    ("video", "VIDEO"),
    ("animation", "GIF"),
    ("video_note", "VIDEO NOTE"),
    ("voice", "VOICE"),
    ("audio", "AUDIO"),
    ("document", "DOCUMENT"),
]


async def file_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    for attr, label in FILE_KINDS:
        obj = getattr(m, attr, None)
        if not obj:
            continue
        if attr == "photo":
            obj = obj[-1]  # largest size
        body = (
            f"📁 <b>Type:</b> {label}\n\n"
            f"🆔 <b>file_id</b>\n<code>{e(obj.file_id)}</code>\n\n"
            f"🔑 <b>file_unique_id</b>\n<code>{e(obj.file_unique_id)}</code>"
        )
        return await reply_box(update, "FILE INFO", body, GREEN)


MSG_LINK = re.compile(r"(?:https?://)?t\.me/(c/)?([A-Za-z0-9_]+)/(\d+)(?:/(\d+))?")
USERNAME = re.compile(r"(?:(?<!\w)@|t\.me/)([A-Za-z0-9_]{4,32})")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await lookup(update, context, (update.effective_message.text or "").strip())


async def lookup(update: Update, context: ContextTypes.DEFAULT_TYPE, t: str):
    msg = update.effective_message

    if t == "🪪 My ID":
        return await my_id(update, context)

    if re.fullmatch(r"-?\d{5,15}", t):
        n = int(t)
        if n < 0:
            return await send_chat(update, context, n)
        return await send_user(update, context, n)

    mm = MSG_LINK.search(t)
    if mm:
        private, ident, mid, mid2 = mm.groups()
        mid = mid2 or mid  # topic links look like /chat/topic/message
        if private:
            if not ident.isdigit():
                return await reply_box(update, "INVALID LINK", "This message link looks wrong.")
            cid = int("-100" + ident)
        else:
            try:
                cid = (await context.bot.get_chat("@" + ident)).id
            except Exception:
                return await reply_box(
                    update, "NOT FOUND", "Username not found, or it is private."
                )
        await reply_box(
            update,
            "MESSAGE LINK",
            f"💭 <b>Chat ID:</b> <code>{cid}</code>\n💬 <b>Message ID:</b> <code>{mid}</code>",
            GREEN,
        )
        return await send_chat(update, context, cid)

    if "t.me/+" in t or "t.me/joinchat" in t:
        return await reply_box(
            update,
            "INVITE LINK",
            "Invite links hide the chat ID.\nForward a message from that chat to me instead.",
        )

    m = USERNAME.search(t)
    if m:
        try:
            c = await context.bot.get_chat("@" + m.group(1))
        except Exception:
            return await reply_box(update, "NOT FOUND", "Username not found, or it is private.")
        if c.type == "private":
            return await send_user(update, context, c.id)
        return await send_chat(update, context, c.id)

    await update.effective_message.reply_html(
        box(
            "UNKNOWN INPUT",
            "Send an ID, a @username, a t.me link or a forwarded message, or use the buttons below.",
            WHITE,
        ),
        reply_markup=MENU if update.effective_chat.type == "private" else None,
    )


# ---------------------------------------------- history, favourites, callbacks
async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = q(
        "SELECT target_id, label, kind FROM history WHERE user_id=? ORDER BY id DESC LIMIT 10",
        (update.effective_user.id,),
        fetch=True,
    )
    if not rows:
        return await reply_box(update, "HISTORY", "No lookups yet.", WHITE)
    lines = [f"• {e(label)} · <code>{tid}</code>" for tid, label, _ in rows]
    await reply_box(update, "LAST LOOKUPS", "\n".join(lines), BLUE)


async def fav_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = q(
        "SELECT target_id, label FROM favs WHERE user_id=? ORDER BY rowid DESC LIMIT 30",
        (update.effective_user.id,),
        fetch=True,
    )
    if not rows:
        return await reply_box(
            update, "FAVOURITES", "Nothing saved yet. Tap ⭐ Save on any result card.", WHITE
        )
    lines = [f"⭐ {e(label)} · <code>{tid}</code>" for tid, label in rows]
    lines.append("\nRemove one: /unfav &lt;id&gt;")
    await reply_box(update, "FAVOURITES", "\n".join(lines), BLUE)


async def unfav_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = context.args[0] if context.args else ""
    if not arg.lstrip("-").isdigit():
        return await reply_box(update, "USAGE", "/unfav &lt;id&gt;", WHITE)
    q("DELETE FROM favs WHERE user_id=? AND target_id=?", (update.effective_user.id, int(arg)))
    await reply_box(update, "REMOVED", "Removed from favourites (if it was there).", GREEN)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    data = qy.data or ""
    kind, _, rest = data.partition("|")
    if not qy.message:
        return await qy.answer()
    chat_id = qy.message.chat_id

    if kind == "qr":
        k, _, v = rest.partition("|")
        link = f"tg://user?id={v}" if k == "u" else f"https://t.me/{v}"
        url = "https://api.qrserver.com/v1/create-qr-code/?size=500x500&margin=10&data=" + quote(
            link, safe=""
        )
        try:
            await context.bot.send_photo(chat_id, url, caption=f"📷 {link}")
            await qy.answer()
        except Exception as ex:
            log.warning("QR failed: %s", ex)
            await qy.answer("QR service is not responding. Try again later.", show_alert=True)

    elif kind == "ph":
        try:
            photos = await context.bot.get_user_profile_photos(int(rest), limit=1)
            if photos.total_count:
                await context.bot.send_photo(
                    chat_id, photos.photos[0][-1].file_id, caption="🖼 Profile photo"
                )
                await qy.answer()
            else:
                await qy.answer("No profile photo available (none, or hidden).", show_alert=True)
        except Exception:
            await qy.answer("No profile photo available (none, or hidden).", show_alert=True)

    elif kind == "fv":
        tid = int(rest)
        row = q(
            "SELECT label FROM history WHERE user_id=? AND target_id=? ORDER BY id DESC LIMIT 1",
            (qy.from_user.id, tid),
            fetch=True,
        )
        label = row[0][0] if row else str(tid)
        q(
            "INSERT OR REPLACE INTO favs (user_id, target_id, label) VALUES (?, ?, ?)",
            (qy.from_user.id, tid, label),
        )
        await qy.answer("⭐ Saved. See /fav")

    elif kind == "chk":  # "I've joined" button; the gate already verified membership
        await qy.answer("✅ Verified. Welcome!")
        await context.bot.send_message(
            chat_id,
            welcome(qy.from_user.first_name or "there", qy.from_user.id == OWNER_ID),
            parse_mode=ParseMode.HTML,
            reply_markup=MENU,
        )
    else:
        await qy.answer()


async def inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    iq = update.inline_query
    u = iq.from_user
    uname = f"\n🔗 <b>Username:</b> @{e(u.username)}" if u.username else ""
    mine = box(
        "MY ID",
        f'✨ <b>Name:</b> <a href="tg://user?id={u.id}">{e(u.full_name)}</a>\n'
        f"🆔 <b>ID:</b> <code>{u.id}</code>{uname}",
        GREEN,
    )
    results = [
        InlineQueryResultArticle(
            id="me",
            title="📇 Share my ID",
            description=str(u.id),
            input_message_content=InputTextMessageContent(mine, parse_mode=ParseMode.HTML),
        )
    ]
    t = iq.query.strip()
    if re.fullmatch(r"\d{5,15}", t):
        other = box(
            "USER LINK",
            f'🆔 <b>ID:</b> <code>{t}</code>\n'
            f'🔗 <a href="tg://user?id={t}">Open profile</a>',
            GREEN,
        )
        results.append(
            InlineQueryResultArticle(
                id="num",
                title=f"🔗 Profile link for {t}",
                description="Tappable link to this user",
                input_message_content=InputTextMessageContent(other, parse_mode=ParseMode.HTML),
            )
        )
    await iq.answer(results, cache_time=0, is_personal=True)


# ------------------------------------------------ gate: cooldown + force join
_last_action = {}


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    _scope.set(chat.id if chat and chat.type != "private" else 0)  # which look to use

    u = update.effective_user
    if not u or u.is_bot or u.id == OWNER_ID:
        return
    if not (update.message or update.callback_query) or not chat:
        return
    private = chat.type == "private"
    if not private:  # in groups only commands are throttled, normal chat is never touched
        text = (update.message.text or "") if update.message else ""
        if not text.startswith("/"):
            return

    # anti-spam cooldown
    now = time.monotonic()
    if now - _last_action.get(u.id, 0) < COOLDOWN:
        if update.callback_query:
            await update.callback_query.answer("⏳ Slow down a little.")
        raise ApplicationHandlerStop
    if len(_last_action) > 10000:
        _last_action.clear()
    _last_action[u.id] = now

    # force join (private chats only)
    if not private or not FORCE_CHANNEL:
        return
    try:
        cm = await context.bot.get_chat_member(FORCE_CHANNEL, u.id)
        joined = cm.status not in ("left", "kicked") and getattr(cm, "is_member", True)
    except Exception as ex:
        log.warning("Force-join check failed (is the bot an admin of %s?): %s", FORCE_CHANNEL, ex)
        return  # fail open, so a config mistake never locks everyone out
    if joined:
        return

    rows = []
    join_url = FORCE_LINK or (
        f"https://t.me/{FORCE_CHANNEL[1:]}" if FORCE_CHANNEL.startswith("@") else ""
    )
    if join_url:
        rows.append([InlineKeyboardButton("📢 Join channel", url=join_url)])
    rows.append([InlineKeyboardButton("✅ I have joined", callback_data="chk")])
    if update.callback_query:
        await update.callback_query.answer("Join the channel first, then tap again.", show_alert=True)
    else:
        await update.effective_message.reply_html(
            box("JOIN REQUIRED", "Please join our channel to use this bot, then tap the button below.", WHITE),
            reply_markup=InlineKeyboardMarkup(rows),
        )
    raise ApplicationHandlerStop


async def track(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Remember everyone who messages the bot in private, and tell the owner about new users."""
    u = update.effective_user
    if not u or u.is_bot or update.effective_chat.type != "private":
        return
    if save_user(u) and OWNER_ID and u.id != OWNER_ID:
        total = q("SELECT COUNT(*) FROM users", fetch=True)[0][0]
        uname = f"@{e(u.username)}" if u.username else "no username"
        body = (
            f'<a href="tg://user?id={u.id}">{e(u.full_name)}</a> {uname}\n'
            f"ID <code>{u.id}</code> · total users {total}"
        )
        try:
            await context.bot.send_message(
                OWNER_ID, box("NEW USER", body, GREEN), parse_mode=ParseMode.HTML
            )
        except Exception as ex:
            log.info("Could not notify owner: %s", ex)


# ------------------------------------------------------------ owner tools
def owner_only(fn):
    @functools.wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user or update.effective_user.id != OWNER_ID:
            return  # silently ignore everyone else
        return await fn(update, context)

    return wrapper


@owner_only
async def msg_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    parts = (m.text or "").split(None, 2)
    if len(parts) < 3 or not parts[1].isdigit():
        return await reply_box(update, "USAGE", "/msg &lt;user_id&gt; &lt;message&gt;", WHITE)
    uid, body = int(parts[1]), parts[2]

    if q("SELECT 1 FROM users WHERE id=? AND active=1", (uid,), fetch=True):
        try:
            await context.bot.send_message(uid, body)
            return await reply_box(
                update, "SENT", f"Delivered now to <code>{uid}</code> (already started the bot).", GREEN
            )
        except (Forbidden, BadRequest):
            q("UPDATE users SET active=0 WHERE id=?", (uid,))

    q(
        "INSERT INTO pending (target_id, text, created) VALUES (?, ?, ?)",
        (uid, body, int(time.time())),
    )
    await reply_box(
        update,
        "QUEUED",
        f"For <code>{uid}</code>. It will be delivered the moment they start the bot.",
        YELLOW,
    )


@owner_only
async def pending_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = q("SELECT id, target_id, text FROM pending ORDER BY id", fetch=True)
    if not rows:
        return await reply_box(update, "QUEUE", "No queued messages.", WHITE)
    lines = [f"#{i} → <code>{t}</code>: {e(b[:40])}" for i, t, b in rows[:50]]
    lines.append("\nCancel one: /cancel &lt;number&gt;")
    await reply_box(update, "QUEUED MESSAGES", "\n".join(lines), YELLOW)


@owner_only
async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].lstrip("#").isdigit():
        return await reply_box(update, "USAGE", "/cancel &lt;number&gt;", WHITE)
    q("DELETE FROM pending WHERE id=?", (int(context.args[0].lstrip("#")),))
    await reply_box(update, "REMOVED", "Removed from the queue (if it existed).", GREEN)


@owner_only
async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    total = q("SELECT COUNT(*) FROM users", fetch=True)[0][0]
    active = q("SELECT COUNT(*) FROM users WHERE active=1", fetch=True)[0][0]
    queued = q("SELECT COUNT(*) FROM pending", fetch=True)[0][0]
    looks = q("SELECT COUNT(*) FROM history", fetch=True)[0][0]
    groups = q("SELECT COUNT(*) FROM chats WHERE active=1", fetch=True)[0][0]
    await reply_box(
        update,
        "BOT STATS",
        f"👥 Users: {total}\n✅ Active: {active}\n🚫 Blocked: {total - active}\n"
        f"💬 Groups: {groups}\n🕓 Queued: {queued}\n🔎 Lookups: {looks}",
        BLUE,
    )


@owner_only
async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.effective_message
    src = m.reply_to_message
    parts = (m.text or "").split(None, 1)
    body = parts[1] if len(parts) > 1 else ""
    if not src and not body:
        return await reply_box(
            update,
            "USAGE",
            "/broadcast &lt;text&gt;\nOr reply to any message (photo, video, text) with /broadcast",
            WHITE,
        )

    ids = [r[0] for r in q("SELECT id FROM users WHERE active=1", fetch=True)]
    status = await reply_box(update, "BROADCAST", f"Sending to {len(ids)} users...", YELLOW)
    src_ref = (src.chat_id, src.message_id) if src else None
    # Background task: a long broadcast must not block every other user.
    context.application.create_task(_run_broadcast(context.bot, ids, src_ref, body, status))


async def _run_broadcast(bot, ids, src_ref, body, status):
    ok = fail = 0
    try:
        for uid in ids:
            for _ in range(2):
                try:
                    if src_ref:
                        await bot.copy_message(uid, src_ref[0], src_ref[1])
                    else:
                        await bot.send_message(uid, body)
                    ok += 1
                    break
                except RetryAfter as ex:
                    wait = ex.retry_after
                    wait = wait.total_seconds() if hasattr(wait, "total_seconds") else wait
                    await asyncio.sleep(wait + 1)
                except Forbidden:
                    q("UPDATE users SET active=0 WHERE id=?", (uid,))
                    fail += 1
                    break
                except Exception:
                    fail += 1
                    break
            else:
                fail += 1
            await asyncio.sleep(0.05)  # stay under Telegram's ~30 msgs/sec limit
    except Exception:
        log.exception("Broadcast crashed")
    try:
        await status.edit_text(
            box("BROADCAST DONE", f"✅ Delivered: {ok}\n🚫 Failed / blocked: {fail}", GREEN, scope=0),
            parse_mode=ParseMode.HTML,
        )
    except Exception as ex:
        log.info("Could not edit broadcast status: %s", ex)


# ----------------------------------------------------- groups and the look
async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bot added to / removed from a group (or a user blocked / unblocked the bot)."""
    cm = update.my_chat_member
    chat, status = cm.chat, cm.new_chat_member.status

    if chat.type == "private":
        if status in ("kicked", "left"):
            q("UPDATE users SET active=0 WHERE id=?", (chat.id,))
        elif status == "member":
            q("UPDATE users SET active=1 WHERE id=?", (chat.id,))
        return

    if status in ("member", "administrator"):
        prev = q("SELECT active FROM chats WHERE id=?", (chat.id,), fetch=True)
        notify = not prev or prev[0][0] == 0
        q(
            "INSERT INTO chats (id, title, type, active, added) VALUES (?, ?, ?, 1, ?) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title, type=excluded.type, active=1",
            (chat.id, chat.title or "", chat.type, int(time.time())),
        )
        if notify and OWNER_ID:
            total = q("SELECT COUNT(*) FROM chats WHERE active=1", fetch=True)[0][0]
            by = cm.from_user
            who = f'<a href="tg://user?id={by.id}">{e(by.full_name)}</a>'
            if by.username:
                who += f" @{e(by.username)}"
            body = (
                f"{e(chat.title)}\nID <code>{chat.id}</code> · {e(chat.type)}\n"
                f"Added by {who}\ntotal groups {total}"
            )
            try:
                await context.bot.send_message(
                    OWNER_ID, box("NEW GROUP", body, GREEN, scope=0), parse_mode=ParseMode.HTML
                )
            except Exception as ex:
                log.info("Could not notify owner: %s", ex)
    elif status in ("left", "kicked"):
        q("UPDATE chats SET active=0 WHERE id=?", (chat.id,))


@owner_only
async def groups_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = q("SELECT id, title FROM chats WHERE active=1 ORDER BY added DESC LIMIT 40", fetch=True)
    if not rows:
        return await reply_box(update, "GROUPS", "The bot is not in any group yet.", WHITE)
    lines = [f"• {e(title) or 'Untitled'} · <code>{cid}</code>" for cid, title in rows]
    await reply_box(update, "GROUPS", "\n".join(lines), BLUE)


BAR_HELP = (
    "/bar white · always white, never changes\n"
    "/bar daily · a different colour every day\n"
    "/bar auto · colour by message type\n"
    "/bar green · blue · red · yellow · orange · purple · brown · black\n"
    "/bar len 8 · bar length (4 to 12)\n"
    "/bar reset · groups only: follow the global look again"
)


async def bar_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner (private chat) sets the global look. Group admins set that group's look."""
    chat, u = update.effective_chat, update.effective_user
    is_group = chat.type != "private"
    scope = chat.id if is_group else 0

    sc = update.effective_message.sender_chat
    anonymous_admin = bool(sc and sc.id == chat.id)  # admin posting as the group itself
    if is_group and u.id != OWNER_ID and not anonymous_admin:
        if await member_status(context, chat.id, u.id) not in ("creator", "administrator"):
            return await reply_box(update, "ADMINS ONLY", "Only group admins can change my look here.", WHITE)
    elif not is_group and u.id != OWNER_ID:
        return  # in private chat this is an owner command, ignore everyone else

    args = [a.lower() for a in (context.args or [])]
    if args and args[0] == "len" and len(args) > 1 and args[1].isdigit() and 4 <= int(args[1]) <= 12:
        set_setting(scope, "bar_len", int(args[1]))
    elif args and args[0] == "reset" and is_group:
        q("DELETE FROM settings WHERE scope=?", (scope,))
    elif args and args[0] in ("auto", "white", "daily", *COLORS):
        set_setting(scope, "bar_mode", args[0])
    elif args:
        return await reply_box(update, "BAR OPTIONS", BAR_HELP, WHITE)

    mode, length = bar_style(scope)
    where = "this group" if is_group else "everywhere (default)"
    head = "Look updated." if args else "Current look."
    await reply_box(
        update,
        "LOOK",
        f"{head}\n🎨 Mode: <b>{mode}</b>\n📏 Length: <b>{length}</b>\n📍 Applies to: {where}\n\n{BAR_HELP}",
        GREEN,
    )


# ------------------------------------------------------------------ errors
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, Conflict):
        log.warning(
            "Conflict: another instance is using this bot token. "
            "Stop the other copy (local run, old Render service) or revoke the token in BotFather."
        )
        return
    if isinstance(context.error, Forbidden):  # bot was kicked / muted / blocked
        log.info("Forbidden: %s", context.error)
        return
    if isinstance(context.error, NetworkError):  # includes timeouts; Telegram retries itself
        log.warning("Network problem: %s", context.error)
        return
    log.error("Unhandled error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_html(
                box("ERROR", "Something went wrong. Please try again.", WHITE)
            )
        except Exception:
            pass


# ------------------------------------------------------------------- setup
def start_health_server():
    """Render Web Services need an open port. Harmless elsewhere (no PORT set)."""
    port = os.environ.get("PORT")
    if not port:
        return

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = HTTPServer(("0.0.0.0", int(port)), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("Health server listening on port %s", port)


async def post_init(app: Application):
    public = [
        BotCommand("start", "Open the menu"),
        BotCommand("id", "Your ID (reply to someone in a group for theirs)"),
        BotCommand("history", "Your last lookups"),
        BotCommand("fav", "Your saved favourites"),
    ]
    in_groups = [
        BotCommand("id", "Reply to someone, or /id <id | @username>"),
        BotCommand("bar", "Group admins: change my look here"),
    ]
    try:
        await app.bot.set_my_commands(public)
        await app.bot.set_my_commands(in_groups, scope=BotCommandScopeAllGroupChats())
        if OWNER_ID:
            owner = public + [
                BotCommand("msg", "Queue / send a message to an ID"),
                BotCommand("pending", "Show queued messages"),
                BotCommand("cancel", "Remove a queued message"),
                BotCommand("broadcast", "Message every user"),
                BotCommand("stats", "Bot statistics"),
                BotCommand("groups", "Groups the bot is in"),
                BotCommand("bar", "Change the look of my messages"),
            ]
            await app.bot.set_my_commands(owner, scope=BotCommandScopeChat(OWNER_ID))
    except Exception as ex:
        log.info("Could not set command list: %s", ex)


def build_app() -> Application:
    app = Application.builder().token(TOKEN).post_init(post_init).build()

    app.add_handler(TypeHandler(Update, gate), group=-2)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, track), group=-1)

    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(CommandHandler("fav", fav_cmd))
    app.add_handler(CommandHandler("unfav", unfav_cmd))
    app.add_handler(CommandHandler("msg", msg_cmd))
    app.add_handler(CommandHandler("pending", pending_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("groups", groups_cmd))
    app.add_handler(CommandHandler("bar", bar_cmd))

    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(InlineQueryHandler(inline_query))

    app.add_handler(MessageHandler(filters.StatusUpdate.USERS_SHARED, users_shared))
    app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, chat_shared))
    app.add_handler(MessageHandler(filters.FORWARDED & filters.ChatType.PRIVATE, forwarded))
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE
            & (
                filters.PHOTO
                | filters.Sticker.ALL
                | filters.VIDEO
                | filters.ANIMATION
                | filters.VIDEO_NOTE
                | filters.VOICE
                | filters.AUDIO
                | filters.Document.ALL
            ),
            file_info,
        )
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_text)
    )
    app.add_error_handler(on_error)
    return app


def main():
    if not TOKEN:
        sys.exit("BOT_TOKEN environment variable is not set.")
    if not OWNER_ID:
        log.warning("OWNER_ID is not set, so owner commands and new-user alerts are disabled.")
    init_db()
    start_health_server()
    build_app().run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
