import os
import io
import re
import functools
import math
import json
import time
import random
import asyncio
import threading
import datetime
from typing import Optional

import discord
from PIL import Image, ImageDraw, ImageFont
from discord.ext import commands, tasks
from dotenv import load_dotenv
from flask import Flask

load_dotenv()

# ───────────────────────── CONFIG ─────────────────────────
TOKEN = os.getenv("TOKEN") or os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
BACKUP_GUILD_ID = int(os.getenv("BACKUP_GUILD_ID", "0"))
BACKUP_CHANNEL_NAME = "botyedek2"
DATA_FILE = "data.json"

COIN = "🪙"
START_BALANCE = 500
DAILY_MIN = 700         # lowest daily reward
DAILY_PER_LEVEL = 25
DAILY_MAX = 2500        # highest daily reward
MAX_BET = 275_000
XP_COOLDOWN = 60
BRAND_COLOR = 0x5865F2
GREEN, RED, YELLOW, GOLD = 0x57F287, 0xED4245, 0xFEE75C, 0xF1C40F
FOOTER = "Eternal Bot"

# ───────────────────────── KEEP-ALIVE (Render) ─────────────────────────
app = Flask(__name__)


@app.route("/")
def home():
    return "Eternal Bot is running"


def run_web():
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8080)))


threading.Thread(target=run_web, daemon=True).start()


# ───────────────────────── DATA STORE ─────────────────────────
class Store:
    def __init__(self):
        self.data = {"users": {}, "warns": {}}
        self.dirty = False
        self.loaded = False

    def load_local(self):
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
            except Exception:
                pass
        self.data.setdefault("users", {})
        self.data.setdefault("warns", {})

    def save_local(self):
        try:
            with open(DATA_FILE, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
        except Exception as e:
            print("Local save failed:", e)

    def touch(self):
        self.dirty = True

    def user(self, uid) -> dict:
        u = self.data["users"].setdefault(str(uid), {})
        u.setdefault("balance", START_BALANCE)
        u.setdefault("xp", 0)
        u.setdefault("level", 0)
        u.setdefault("last_daily", 0)
        u.setdefault("streak", 0)
        u.setdefault("last_msg", 0)
        u.setdefault("last_train", 0)
        u.setdefault("last_hunt", 0)
        return u


store = Store()
store.load_local()


def fmt(n: int) -> str:
    return f"{n:,}"


def xp_needed(level: int) -> int:
    return 5 * level ** 2 + 50 * level + 100


def level_reward(level: int) -> int:
    return 100 + level * 50


def grant_xp(u: dict, amount: int):
    """Add XP, handle level-ups and pay level rewards. Returns (old_level, reward_total)."""
    u["xp"] += amount
    old_level, reward_total = u["level"], 0
    while u["xp"] >= xp_needed(u["level"]):
        u["xp"] -= xp_needed(u["level"])
        u["level"] += 1
        reward = level_reward(u["level"])
        u["balance"] += reward
        reward_total += reward
    return old_level, reward_total


def parse_amount(text, balance: int) -> Optional[int]:
    t = str(text).lower().replace(",", "").strip()
    if t == "all":
        return min(balance, MAX_BET)
    if t == "half":
        return balance // 2
    mult = 1
    if t.endswith("k"):
        mult, t = 1_000, t[:-1]
    elif t.endswith("m"):
        mult, t = 1_000_000, t[:-1]
    try:
        return int(float(t) * mult)
    except (ValueError, OverflowError):
        return None


def progress_bar(current: int, total: int, size: int = 12) -> str:
    filled = max(0, min(size, int(size * current / total))) if total else 0
    return "▰" * filled + "▱" * (size - filled)


def wealth_rank(uid) -> int:
    ranked = sorted(store.data["users"].items(), key=lambda kv: kv[1].get("balance", 0), reverse=True)
    for i, (k, _) in enumerate(ranked, 1):
        if k == str(uid):
            return i
    return len(ranked) + 1


# ───────────────────────── MODERN EMBED HELPERS ─────────────────────────
def embed(title=None, desc=None, color=BRAND_COLOR) -> discord.Embed:
    return discord.Embed(title=title, description=desc, color=color)


def card(member, title: str, desc: str = "", color: int = BRAND_COLOR, footer: str = "Economy",
         thumb: bool = True) -> discord.Embed:
    """Consistent modern card: avatar author line, big description, footer + timestamp."""
    e = discord.Embed(description=desc, color=color, timestamp=discord.utils.utcnow())
    e.set_author(name=title, icon_url=member.display_avatar.url)
    if thumb:
        e.set_thumbnail(url=member.display_avatar.url)
    e.set_footer(text=f"{FOOTER} • {footer}")
    return e


def notice(text: str, color: int = RED, title: Optional[str] = None) -> discord.Embed:
    e = discord.Embed(title=title, description=text, color=color)
    e.set_footer(text=FOOTER)
    return e


async def fail(ctx, text: str):
    return await ctx.send(embed=notice(text, RED), ephemeral=True)


def level_up_embed(member: discord.Member, old_level: int, u: dict, reward: int) -> discord.Embed:
    need = xp_needed(u["level"])
    e = card(member, f"{member.display_name} leveled up!", color=GOLD, footer="Levels")
    e.description = (
        f"## ✨ Level {old_level}  ➜  **Level {u['level']}**\n"
        f"{member.mention}, keep chatting to climb higher!"
    )
    e.add_field(name="🎁 Reward", value=f"{COIN} **+{fmt(reward)}**")
    e.add_field(name="💰 Balance", value=f"{COIN} **{fmt(u['balance'])}**")
    e.add_field(name="🎯 Next reward", value=f"{COIN} {fmt(level_reward(u['level'] + 1))}")
    e.add_field(
        name="📊 Progress to next level",
        value=f"{progress_bar(u['xp'], need)}  `{fmt(u['xp'])} / {fmt(need)} XP`",
        inline=False,
    )
    return e


def check_bet(uid: int, text: str):
    u = store.user(uid)
    bet = parse_amount(text, u["balance"])
    if bet is None or bet <= 0:
        return None, "❌ Enter a valid bet (e.g. `100`, `1k`, `half`, `all`)."
    if bet > MAX_BET:
        return None, f"❌ Max bet is {COIN} **{fmt(MAX_BET)}**."
    if bet > u["balance"]:
        return None, f"❌ You only have {COIN} **{fmt(u['balance'])}**."
    return bet, None


# ───────────────────────── BOT SETUP ─────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True


def get_prefix(bot, message):
    if message.content.lower().startswith("asc "):
        return message.content[:4]
    return "asc "


bot = commands.Bot(command_prefix=get_prefix, intents=intents, help_command=None)


@bot.check
async def economy_ready(ctx):
    if not store.loaded:
        raise commands.CheckFailure("Bot is still starting up, try again in a few seconds.")
    return True


def is_owner_check():
    async def pred(ctx):
        if ctx.author.id == OWNER_ID or await bot.is_owner(ctx.author):
            return True
        raise commands.NotOwner()
    return commands.check(pred)


def multi(name: str, aliases=(), description: str = ""):
    """Register one function under its main name AND under every short alias,
    as a prefix command (asc <name>) and as a slash command (/<name>)."""
    def deco(func):
        for n in (name, *aliases):
            @functools.wraps(func)
            async def runner(*args, **kwargs):
                return await func(*args, **kwargs)
            runner.__commands_checks__ = list(getattr(func, "__commands_checks__", []))
            bot.hybrid_command(name=n, description=description)(runner)
        return func
    return deco


# ───────────────────────── ANIMATED EMOJIS ─────────────────────────
# Upload animated GIFs in the Developer Portal → your app → "Emojis" tab,
# name them  slot_spin  and  coin_spin . The bot finds them automatically.
APP_EMOJIS: dict = {}
APP_EMOJI_URLS: dict = {}


async def load_app_emojis():
    try:
        for em in await bot.fetch_application_emojis():
            APP_EMOJIS[em.name] = str(em)
            APP_EMOJI_URLS[em.name] = getattr(em, "url", None)
        print("Application emojis:", ", ".join(APP_EMOJIS) or "none")
    except Exception as e:
        print("Could not load application emojis:", e)


def animated(name: str, env: str) -> Optional[str]:
    return os.getenv(env) or APP_EMOJIS.get(name)


# ───────────────────────── BACKUP SYSTEM ─────────────────────────
def backup_guild() -> Optional[discord.Guild]:
    if BACKUP_GUILD_ID:
        return bot.get_guild(BACKUP_GUILD_ID)
    return bot.guilds[0] if bot.guilds else None


async def get_backup_channel() -> Optional[discord.TextChannel]:
    guild = backup_guild()
    if not guild:
        return None
    ch = discord.utils.get(guild.text_channels, name=BACKUP_CHANNEL_NAME)
    if ch:
        return ch
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, attach_files=True, read_message_history=True
        ),
    }
    try:
        return await guild.create_text_channel(
            BACKUP_CHANNEL_NAME, overwrites=overwrites, reason="Economy backup channel"
        )
    except discord.Forbidden:
        print("Missing permission to create the backup channel (Manage Channels).")
        return None


async def restore_backup():
    ch = await get_backup_channel()
    if ch:
        async for msg in ch.history(limit=30):
            if msg.author.id != bot.user.id:
                continue
            att = next((a for a in msg.attachments if a.filename == "economy_backup.json"), None)
            if att:
                try:
                    store.data = json.loads(await att.read())
                    store.data.setdefault("users", {})
                    store.data.setdefault("warns", {})
                    store.save_local()
                    print(f"Backup restored from {msg.created_at}")
                except Exception as e:
                    print("Backup restore failed:", e)
                break
    store.loaded = True
    store.dirty = True


async def push_backup():
    ch = await get_backup_channel()
    if not ch:
        return
    payload = json.dumps(store.data, indent=2).encode("utf-8")
    stamp = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    await ch.send(
        content=f"💾 Backup • {stamp} • {len(store.data['users'])} users",
        file=discord.File(io.BytesIO(payload), filename="economy_backup.json"),
    )
    mine = [m async for m in ch.history(limit=50) if m.author.id == bot.user.id]
    for old in mine[5:]:
        try:
            await old.delete()
        except discord.HTTPException:
            pass


@tasks.loop(minutes=1)
async def backup_loop():
    if not store.loaded or not store.dirty:
        return
    store.dirty = False
    store.save_local()
    try:
        await push_backup()
    except Exception as e:
        store.dirty = True
        print("Backup failed:", e)


@bot.event
async def setup_hook():
    await bot.tree.sync()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")
    await load_app_emojis()
    if not store.loaded:
        await restore_backup()
    if not backup_loop.is_running():
        backup_loop.start()
    await bot.change_presence(activity=discord.Game(name="asc help | /help"))


# ───────────────────────── XP / LEVELS ─────────────────────────
@bot.listen("on_message")
async def xp_listener(message: discord.Message):
    if message.author.bot or not message.guild or not store.loaded:
        return
    if message.content.lower().startswith("asc "):
        return
    u = store.user(message.author.id)
    now = time.time()
    if now - u["last_msg"] < XP_COOLDOWN:
        return
    u["last_msg"] = now
    old_level, reward_total = grant_xp(u, random.randint(15, 25))
    store.touch()
    if u["level"] > old_level:
        try:
            await message.channel.send(embed=level_up_embed(message.author, old_level, u, reward_total))
        except discord.HTTPException:
            pass


# ───────────────────────── ECONOMY COMMANDS ─────────────────────────
@multi("money", ["bal", "balance", "cash"], "Check your coin balance")
async def money(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    need = xp_needed(u["level"])
    e = card(member, f"{member.display_name}'s Wallet", color=BRAND_COLOR, footer="Wallet")
    e.description = f"## {COIN} {fmt(u['balance'])}"
    e.add_field(name="🏆 Rank", value=f"**#{wealth_rank(member.id)}**")
    e.add_field(name="🏅 Level", value=f"**{u['level']}**")
    e.add_field(name="🔥 Streak", value=f"**{u['streak']}** day(s)")
    e.add_field(
        name="📊 XP",
        value=f"{progress_bar(u['xp'], need)}  `{fmt(u['xp'])} / {fmt(need)}`",
        inline=False,
    )
    await ctx.send(embed=e)


@multi("daily", [], "Claim your daily coins")
async def daily(ctx):
    u = store.user(ctx.author.id)
    now = time.time()
    if now - u["last_daily"] < 86400:
        ready = int(u["last_daily"] + 86400)
        e = card(ctx.author, "Daily already claimed", color=RED, footer="Daily")
        e.description = f"⏳ Come back <t:{ready}:R>\n🔔 Ready at <t:{ready}:t>"
        return await ctx.send(embed=e)
    u["streak"] = u["streak"] + 1 if now - u["last_daily"] < 172800 else 1
    amount = random.randint(DAILY_MIN, DAILY_MAX)
    u["balance"] += amount
    u["last_daily"] = now
    store.touch()
    s = min(u["streak"], 7)
    e = card(ctx.author, "Daily Reward", color=GREEN, footer="Daily")
    e.description = f"## 🎁 {COIN} +{fmt(amount)}\n{ctx.author.mention}, here's your daily reward!"
    e.add_field(name="💰 Balance", value=f"{COIN} **{fmt(u['balance'])}**")
    e.add_field(name="🔥 Streak", value=f"**{u['streak']}** day(s)")
    e.add_field(name="⏭️ Next daily", value=f"<t:{int(now + 86400)}:R>")
    e.add_field(name="📅 Weekly streak bonus", value=f"{progress_bar(s, 7, 7)}  `{s}/7`", inline=False)
    await ctx.send(embed=e)


@multi("give", ["pay", "send"], "Send coins to another user")
async def give(ctx, member: discord.Member, amount: str):
    if member.bot or member.id == ctx.author.id:
        return await fail(ctx, "❌ You can't send coins to yourself or to bots.")
    sender = store.user(ctx.author.id)
    value = parse_amount(amount, sender["balance"])
    if value is None or value <= 0:
        return await fail(ctx, "❌ Enter a valid amount.")
    if value > sender["balance"]:
        return await fail(ctx, f"❌ You only have {COIN} **{fmt(sender['balance'])}**.")
    receiver = store.user(member.id)
    sender["balance"] -= value
    receiver["balance"] += value
    store.touch()
    e = card(ctx.author, "Transfer complete", color=GREEN, footer="Transfer", thumb=False)
    e.set_thumbnail(url=member.display_avatar.url)
    e.description = f"## 💸 {COIN} {fmt(value)}\n{ctx.author.mention} ➜ {member.mention}"
    e.add_field(name=f"{ctx.author.display_name}", value=f"{COIN} {fmt(sender['balance'])}")
    e.add_field(name=f"{member.display_name}", value=f"{COIN} {fmt(receiver['balance'])}")
    await ctx.send(embed=e)


@multi("level", ["rank", "lvl"], "Show your level and XP")
async def level(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    need = xp_needed(u["level"])
    e = card(member, f"{member.display_name}'s Level", color=BRAND_COLOR, footer="Levels")
    e.description = f"## 🏅 Level {u['level']}"
    e.add_field(name="✨ XP", value=f"**{fmt(u['xp'])}** / {fmt(need)}")
    e.add_field(name="🎯 Next reward", value=f"{COIN} {fmt(level_reward(u['level'] + 1))}")
    e.add_field(name="🏆 Rank", value=f"**#{wealth_rank(member.id)}**")
    e.add_field(name="📊 Progress", value=f"{progress_bar(u['xp'], need)}  `{int(u['xp'] / need * 100)}%`", inline=False)
    await ctx.send(embed=e)


@multi("leaderboard", ["lb", "top"], "Richest users")
async def leaderboard(ctx):
    top = sorted(store.data["users"].items(), key=lambda kv: kv[1].get("balance", 0), reverse=True)[:10]
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (uid, d) in enumerate(top):
        prefix = medals[i] if i < 3 else f"`{i + 1}.`"
        lines.append(f"{prefix} <@{uid}> • Lv **{d.get('level', 0)}** — {COIN} **{fmt(d.get('balance', 0))}**")
    e = card(ctx.author, "Richest Users", "\n".join(lines) or "Nobody here yet.", color=GOLD, footer="Leaderboard", thumb=False)
    if ctx.guild and ctx.guild.icon:
        e.set_thumbnail(url=ctx.guild.icon.url)
    await ctx.send(embed=e)


# ───────────────────────── GAMES (OwO style, animated) ─────────────────────────
def safe_name(member) -> str:
    return discord.utils.escape_markdown(member.display_name)


WIN_LINES = [
    "and you won {amt}!! 🎉",
    "and luck is on your side! +{amt} ✨",
    "and it's a win! You pocket {amt} 💸",
    "and you nailed it! {amt} is yours 🔥",
    "and the coins rain down: {amt} 🤑",
]
LOSE_LINES = [
    "and you lost {amt}... 💀",
    "and it's gone. Bye bye {amt} 👋",
    "and luck wasn't with you this time... -{amt} 😔",
    "and the house takes {amt} 🏦",
    "and that's a miss. -{amt} 🥀",
]
REFUND_LINES = [
    "and you got your {amt} back 😮‍💨",
    "and broke even, {amt} returned 🤝",
    "and nothing lost, nothing gained ({amt}) 😅",
]


def pick(lines, amount: int) -> str:
    return random.choice(lines).format(amt=f"{COIN} **{fmt(amount)}**")


async def safe_edit(msg, **kw):
    try:
        await msg.edit(**kw)
    except discord.HTTPException:
        pass


# ── Game guard: per-game cooldown (cf, slot and bj each have their own timer) ──
GAME_COOLDOWN = 10  # seconds a user must wait after a game ends, separately for each game
BUSY: dict = {}   # {(user_id, game): start time}
GAME_EST = {"slot": 6, "cf": 5}  # rough animation length in seconds (bj has no fixed length)
LAST_GAME: dict = {}  # {(user_id, game): timestamp}


def game_gate(uid: int, game: str) -> Optional[str]:
    started = BUSY.get((uid, game))
    if started is not None:
        est = GAME_EST.get(game)
        if est:
            secs = math.ceil(max(0, started + est - time.time()) + GAME_COOLDOWN)
            return f"⏳ Your **{game}** game is still running. Try again in about **{secs}s**."
        return (f"⏳ Your **{game}** game is still running. "
                f"When it ends, wait **{GAME_COOLDOWN}s** before playing it again.")
    left = LAST_GAME.get((uid, game), 0) + GAME_COOLDOWN - time.time()
    if left > 0:
        return f"⏳ Wait **{math.ceil(left)}s** before playing **{game}** again."
    return None


async def cooldown_reply(ctx, text: str):
    """Cooldown warning with the remaining seconds; it deletes itself after 6 seconds."""
    await ctx.send(embed=notice(text, RED), delete_after=6)


def game_end(uid: int, game: str):
    BUSY.pop((uid, game), None)
    LAST_GAME[(uid, game)] = time.time()


# ── Coinflip  →  asc cf <bet> [h/t] ──
SIDES = {"h": "heads", "heads": "heads", "yazı": "heads", "t": "tails", "tails": "tails", "tura": "tails"}
COIN_FRAMES = ["🪙", "🌑", "🪙", "🌕"]  # fallback "spin" if no animated emoji is uploaded


@multi("cf", ["coinflip"], "Flip a coin and double your bet")
async def coinflip(ctx, bet: str, side: str = "heads"):
    uid = ctx.author.id
    wait = game_gate(uid, "cf")
    if wait:
        return await cooldown_reply(ctx, wait)
    side = SIDES.get(side.lower())
    if not side:
        return await fail(ctx, "❌ Pick `heads` or `tails` (`h` / `t`).")
    amount, err = check_bet(uid, bet)
    if err:
        return await fail(ctx, err)

    BUSY[(uid, "cf")] = time.time()
    try:
        u = store.user(uid)
        u["balance"] -= amount
        result = random.choice(["heads", "tails"])
        if result == side:  # settle first, animate after (a crash can never eat the bet)
            u["balance"] += amount * 2
            tail = f"**{result}!** " + pick(WIN_LINES, amount * 2)
        else:
            tail = f"**{result}!** " + pick(LOSE_LINES, amount)
        store.touch()

        head = f"**{safe_name(ctx.author)}** spent {COIN} **{fmt(amount)}** and chose **{side}**\nThe coin spins... "
        spin = animated("coin_spin", "COIN_SPIN_EMOJI")
        if spin:
            msg = await ctx.send(head + spin)
            await asyncio.sleep(2.5)
        else:
            msg = await ctx.send(head + COIN_FRAMES[0])
            for frame in COIN_FRAMES[1:] + COIN_FRAMES[:2]:
                await asyncio.sleep(0.7)
                await safe_edit(msg, content=head + frame)
            await asyncio.sleep(0.5)
        await safe_edit(msg, content=head + tail)
    finally:
        game_end(uid, "cf")


# ── Slots  →  asc slot <bet> ──
# (symbol, multiplier, chance %)  → total return = 90%
SLOT_PAYOUTS = [("🍆", 1, 20.0), ("💖", 2, 20.0), ("🍒", 3, 5.0), ("💰", 4, 2.5), ("7️⃣", 10, 0.5)]
SLOT_SYMBOLS = [sym for sym, _, _ in SLOT_PAYOUTS]
assert abs(sum(m * c for _, m, c in SLOT_PAYOUTS) / 100 - 0.90) < 1e-9

# Optional still symbols: upload emojis with these names in the Developer Portal → Emojis.
# If one is missing, the bot falls back to the normal Discord emoji.
SLOT_EMOJI_NAMES = {
    "🍆": "slot_eggplant",
    "💖": "slot_heart",
    "🍒": "slot_cherry",
    "💰": "slot_money",
    "7️⃣": "slot_seven",
}


def sym_emoji(sym: str) -> str:
    return APP_EMOJIS.get(SLOT_EMOJI_NAMES.get(sym, ""), sym)


def lever_emoji(pulled: bool) -> str:
    """Optional emojis: slot_lever_up / slot_lever_down. Fallback: 🕹️"""
    return APP_EMOJIS.get("slot_lever_down" if pulled else "slot_lever_up", "🕹️")


def roll_slots():
    roll = random.uniform(0, 100)
    acc = 0.0
    for sym, mult, chance in SLOT_PAYOUTS:
        acc += chance
        if roll < acc:
            return [sym, sym, sym], mult
    while True:
        reels = random.choices(SLOT_SYMBOLS, k=3)
        if len(set(reels)) > 1:
            return reels, 0


def slot_text(reels, pulled: bool, line: str, payout: Optional[int] = None, mult: int = 0,
              balance: int = 0) -> str:
    """Plain message (no embed): reel row with dividers + lever, then the result line."""
    text = f"━━🎰 **SLOTS** 🎰━━\n### ┃ {reels[0]} ┃ {reels[1]} ┃ {reels[2]} ┃　{lever_emoji(pulled)}\n{line}"
    if payout is not None:
        text += f"\n-# 💸 Payout {COIN} {fmt(payout)}" + (f" (x{mult})" if mult else "") + f"  •  💰 Balance {COIN} {fmt(balance)}"
    return text


@multi("slot", ["slots", "s"], "Spin the slot machine")
async def slots(ctx, bet: str):
    uid = ctx.author.id
    wait = game_gate(uid, "slot")
    if wait:
        return await cooldown_reply(ctx, wait)
    amount, err = check_bet(uid, bet)
    if err:
        return await fail(ctx, err)

    BUSY[(uid, "slot")] = time.time()
    try:
        u = store.user(uid)
        u["balance"] -= amount
        reels, mult = roll_slots()
        payout = amount * mult
        u["balance"] += payout
        store.touch()

        name = safe_name(ctx.author)
        spin = animated("slot_spin", "SLOT_SPIN_EMOJI")

        def cell(i: int, stopped: int) -> str:
            if i < stopped:
                return sym_emoji(reels[i])
            return spin or sym_emoji(random.choice(SLOT_SYMBOLS))  # animated emoji, or flickering symbols

        def frame(stopped: int):
            return [cell(i, stopped) for i in range(3)]

        spinning = f"**{name}** bet {COIN} **{fmt(amount)}** • *spinning...*"
        msg = await ctx.send(slot_text(frame(0), False, spinning))  # lever starts up
        if spin:
            stages = [(0, 1.0), (1, 1.0), (2, 1.0)]
        else:  # no animated emoji: flicker the reels, then stop them one by one
            stages = [(0, 0.7), (0, 0.7), (0, 0.7), (1, 0.7), (1, 0.7), (2, 0.7), (2, 0.7)]
        for stopped, delay in stages:
            await asyncio.sleep(delay)
            await safe_edit(msg, content=slot_text(frame(stopped), True, spinning))
        await asyncio.sleep(0.8)

        if payout > amount:
            result, color = pick(WIN_LINES, payout), GREEN
        elif payout == amount:
            result, color = pick(REFUND_LINES, payout), YELLOW
        else:
            result, color = pick(LOSE_LINES, amount), RED
        final = f"**{name}** bet {COIN} **{fmt(amount)}** {result}"
        await safe_edit(msg, content=slot_text(
            [sym_emoji(r) for r in reels], True, final, payout, mult, u["balance"]))  # lever stays down
    finally:
        game_end(uid, "slot")


# ── Blackjack  →  asc bj <bet> ──
CARD_RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
CARD_SUITS = ["♠", "♥", "♦", "♣"]
BJ_HIT, BJ_STAND = "👊", "🛑"
BJ_COLOR = 0x4FC3F7


def make_deck():
    deck = [(r, s) for r in CARD_RANKS for s in CARD_SUITS]
    random.shuffle(deck)
    return deck


def card_value(rank: str) -> int:
    if rank == "A":
        return 11
    if rank in ("J", "Q", "K"):
        return 10
    return int(rank)


def hand_value(cards) -> int:
    total = sum(card_value(r) for r, _ in cards)
    aces = sum(1 for r, _ in cards if r == "A")
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


# ── Card renderer (Pillow): draws real playing cards as an image ──
CARD_SCALE = 0.35  # make the cards smaller/bigger here (1.0 = old big size)


def u(v: float) -> int:
    return max(1, int(round(v * CARD_SCALE)))


CARD_W, CARD_H, CARD_STEP = u(96), u(136), u(58)
_FONTS: dict = {}


def _font(size: int):
    if size not in _FONTS:
        try:
            _FONTS[size] = ImageFont.load_default(size=size)
        except TypeError:  # very old Pillow
            _FONTS[size] = ImageFont.load_default()
    return _FONTS[size]


def _draw_suit(d, suit: str, cx: float, cy: float, s: float, col):
    if suit == "♥":
        for dx in (-0.27, 0.27):
            d.ellipse((cx + dx * s - 0.3 * s, cy - 0.2 * s - 0.3 * s, cx + dx * s + 0.3 * s, cy - 0.2 * s + 0.3 * s), fill=col)
        d.polygon([(cx - 0.52 * s, cy - 0.02 * s), (cx + 0.52 * s, cy - 0.02 * s), (cx, cy + 0.64 * s)], fill=col)
    elif suit == "♦":
        d.polygon([(cx, cy - 0.64 * s), (cx + 0.44 * s, cy), (cx, cy + 0.64 * s), (cx - 0.44 * s, cy)], fill=col)
    elif suit == "♠":
        for dx in (-0.27, 0.27):
            d.ellipse((cx + dx * s - 0.3 * s, cy + 0.1 * s - 0.3 * s, cx + dx * s + 0.3 * s, cy + 0.1 * s + 0.3 * s), fill=col)
        d.polygon([(cx - 0.52 * s, cy + 0.02 * s), (cx + 0.52 * s, cy + 0.02 * s), (cx, cy - 0.66 * s)], fill=col)
        d.polygon([(cx, cy + 0.1 * s), (cx - 0.2 * s, cy + 0.66 * s), (cx + 0.2 * s, cy + 0.66 * s)], fill=col)
    else:  # ♣
        for dx, dy in ((0, -0.3), (-0.3, 0.1), (0.3, 0.1)):
            d.ellipse((cx + dx * s - 0.24 * s, cy + dy * s - 0.24 * s, cx + dx * s + 0.24 * s, cy + dy * s + 0.24 * s), fill=col)
        d.polygon([(cx, cy + 0.05 * s), (cx - 0.2 * s, cy + 0.66 * s), (cx + 0.2 * s, cy + 0.66 * s)], fill=col)


def _draw_card(img, x: int, y: int, rank: str, suit: str, back: bool = False):
    d = ImageDraw.Draw(img)
    box = (x, y, x + CARD_W, y + CARD_H)
    if back:
        d.rounded_rectangle(box, u(10), fill=(43, 76, 155, 255), outline=(255, 255, 255, 255), width=u(3))
        d.rounded_rectangle((x + u(9), y + u(9), x + CARD_W - u(9), y + CARD_H - u(9)), u(6),
                            outline=(150, 180, 240, 255), width=max(1, u(2)))
        for gx in range(x + u(24), x + CARD_W - u(12), u(24)):
            for gy in range(y + u(26), y + CARD_H - u(14), u(26)):
                r = u(9)
                d.polygon([(gx, gy - r), (gx + r, gy), (gx, gy + r), (gx - r, gy)], fill=(95, 130, 215, 255))
        return
    d.rounded_rectangle(box, u(10), fill=(255, 255, 255, 255), outline=(185, 185, 190, 255), width=max(1, u(2)))
    col = (205, 30, 45, 255) if suit in "♥♦" else (25, 25, 32, 255)
    d.text((x + u(8), y + u(3)), rank, font=_font(u(30)), fill=col)
    _draw_suit(d, suit, x + u(18), y + u(55), u(14), col)
    _draw_suit(d, suit, x + CARD_W * 0.56, y + CARD_H * 0.58, u(34), col)


def render_table(player, dealer, hide_dealer: bool) -> io.BytesIO:
    pad, label_h = u(10), u(22)
    n = max(len(player), len(dealer))
    width = max(u(260), pad * 2 + CARD_W + (n - 1) * CARD_STEP)
    height = pad + label_h + CARD_H + u(8) + label_h + CARD_H + pad
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    gray = (150, 155, 165, 255)
    y1 = pad + label_h
    y2 = y1 + CARD_H + u(8) + label_h
    d.text((pad, pad), "DEALER", font=_font(u(16)), fill=gray)
    d.text((pad, y1 + CARD_H + u(8)), "YOU", font=_font(u(16)), fill=gray)
    for i, (r, s) in enumerate(dealer):
        _draw_card(img, pad + i * CARD_STEP, y1, r, s, back=(hide_dealer and i == 1))
    for i, (r, s) in enumerate(player):
        _draw_card(img, pad + i * CARD_STEP, y2, r, s)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf
# ── end card renderer ──


def bj_embed(member, bet, player, dealer, status, reveal=False, color=BJ_COLOR):
    e = discord.Embed(color=color, description=f"🎲 ~ {status}")
    e.set_author(name=f"{member.display_name}, you bet {fmt(bet)} to play blackjack",
                 icon_url=member.display_avatar.url)
    dealer_score = hand_value(dealer) if reveal else f"{card_value(dealer[0][0])}+?"
    e.add_field(name="🎩 Dealer", value=f"`{dealer_score}`")
    e.add_field(name=f"👤 {member.display_name}", value=f"`{hand_value(player)}`")
    e.add_field(name="💰 Bet", value=f"{COIN} {fmt(bet)}")
    e.set_image(url="attachment://table.png")
    file = discord.File(render_table(player, dealer, hide_dealer=not reveal), filename="table.png")
    return e, file


async def bj_edit(msg, *args, **kw):
    e, f = bj_embed(*args, **kw)
    await safe_edit(msg, embed=e, attachments=[f])


@multi("bj", ["blackjack"], "Play blackjack against the dealer")
async def blackjack(ctx, bet: str):
    uid = ctx.author.id
    wait = game_gate(uid, "bj")
    if wait:
        return await cooldown_reply(ctx, wait)
    amount, err = check_bet(uid, bet)
    if err:
        return await fail(ctx, err)

    BUSY[(uid, "bj")] = time.time()
    try:
        u = store.user(uid)
        u["balance"] -= amount
        store.touch()

        deck = make_deck()
        player = [deck.pop(), deck.pop()]
        dealer = [deck.pop(), deck.pop()]
        pv, dv = hand_value(player), hand_value(dealer)
        if pv == 21 or dv == 21:  # natural blackjack check
            if pv == dv:
                payout, status, color = amount, "Both have blackjack, " + pick(REFUND_LINES, amount), YELLOW
            elif pv == 21:
                payout = int(amount * 2.5)
                status, color = "BLACKJACK, " + pick(WIN_LINES, payout), GREEN
            else:
                payout, status, color = 0, "Dealer has blackjack, " + pick(LOSE_LINES, amount), RED
            u["balance"] += payout
            store.touch()
            e, f = bj_embed(ctx.author, amount, player, dealer, status, True, color)
            return await ctx.send(embed=e, file=f)

        e, f = bj_embed(ctx.author, amount, player, dealer, "game in progress")
        msg = await ctx.send(embed=e, file=f)
        try:
            await msg.add_reaction(BJ_HIT)
            await msg.add_reaction(BJ_STAND)
        except discord.HTTPException:
            pass

        def check(p: discord.RawReactionActionEvent):
            return p.message_id == msg.id and p.user_id == uid and str(p.emoji) in (BJ_HIT, BJ_STAND)

        # Player turn: react 👊 to hit, 🛑 to stand (removing a reaction also counts)
        while hand_value(player) < 21:
            waits = {
                asyncio.create_task(bot.wait_for("raw_reaction_add", check=check)),
                asyncio.create_task(bot.wait_for("raw_reaction_remove", check=check)),
            }
            done, pending = await asyncio.wait(waits, timeout=60, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if not done or str(done.pop().result().emoji) == BJ_STAND:
                break
            player.append(deck.pop())
            if hand_value(player) < 21:
                await bj_edit(msg, ctx.author, amount, player, dealer, "game in progress")

        # Dealer turn (animated: flip the hidden card, then draw one card at a time)
        pv = hand_value(player)
        if pv <= 21:
            await bj_edit(msg, ctx.author, amount, player, dealer, "dealer reveals... 👀", True)
            await asyncio.sleep(1)
            while hand_value(dealer) < 17:
                dealer.append(deck.pop())
                await bj_edit(msg, ctx.author, amount, player, dealer, "dealer draws... 🃏", True)
                await asyncio.sleep(1)
        dv = hand_value(dealer)

        if pv > 21:
            payout, status, color = 0, "You bust, " + pick(LOSE_LINES, amount), RED
        elif dv > 21:
            payout, status, color = amount * 2, "Dealer bust, " + pick(WIN_LINES, amount * 2), GREEN
        elif pv > dv:
            payout, status, color = amount * 2, f"{pv} beats {dv}, " + pick(WIN_LINES, amount * 2), GREEN
        elif pv == dv:
            payout, status, color = amount, "Push, " + pick(REFUND_LINES, amount), YELLOW
        else:
            payout, status, color = 0, f"Dealer's {dv} beats {pv}, " + pick(LOSE_LINES, amount), RED
        u["balance"] += payout
        store.touch()
        await bj_edit(msg, ctx.author, amount, player, dealer, status, True, color)
    finally:
        game_end(uid, "bj")


# ───────────────────────── ARTHUR LEYWIN COMMANDS ─────────────────────────
# Fan commands themed on Arthur Leywin (The Beginning After the End). All texts are original.
ARTHUR_COLOR = 0x6C5CE7
ARTHUR_FACTS = [
    "Arthur is reborn into a new world as the son of Reynolds and Alice Leywin.",
    "In his past life he was King Grey, a ruler who knew every battlefield but not a quiet family life.",
    "Dicathen is the continent he grows up on, and he spends his new life protecting it.",
    "His bond with Sylvie is one of the warmest parts of his story.",
    "He grows up with a little sister, Ellie, who looks up to him.",
]
SYLVIE_LINES = [
    "Sylvie curls up next to {u} and refuses to move. 🐉",
    "Sylvie nudges {u}'s hand until they get head pats. 💙",
    "Sylvie yawns and falls asleep on {u}'s lap. 😴",
    "Sylvie tilts her head at {u} as if she understood everything. ✨",
    "Sylvie lights up when {u} walks in and hurries over. 🌟",
    "Sylvie keeps watch while {u} rests. 🛡️",
]
TRAIN_SCENES = [
    "You practiced mana control in the forest until sunset.",
    "You sparred with a training dummy until it fell apart.",
    "You ran laps with a heavy pack, as Arthur would.",
    "You meditated for hours and felt your mana settle.",
    "You trained with Sylvie watching and cheering you on.",
    "You worked on your footwork until every step was clean.",
]
TRAIN_COOLDOWN = 1800  # 30 minutes
POWER_TIERS = [
    (0, "Novice Mage", "🌱"),
    (5, "Apprentice", "📘"),
    (10, "Adept", "🔷"),
    (20, "Elite", "⚔️"),
    (35, "Lance", "🗡️"),
    (50, "Asura", "🐉"),
]


def power_tier(lvl: int):
    idx = max(i for i, t in enumerate(POWER_TIERS) if lvl >= t[0])
    nxt = POWER_TIERS[idx + 1] if idx + 1 < len(POWER_TIERS) else None
    return POWER_TIERS[idx], nxt


@multi("arthur", ["leywin"], "Info card about Arthur Leywin")
async def arthur(ctx):
    e = discord.Embed(color=ARTHUR_COLOR, timestamp=discord.utils.utcnow())
    e.set_author(name="Arthur Leywin", icon_url=bot.user.display_avatar.url)
    e.set_thumbnail(url=bot.user.display_avatar.url)
    e.description = (
        "## 🗡️ Arthur Leywin\n"
        "The reborn king of *The Beginning After the End*, starting over in a world of mana and magic."
    )
    e.add_field(name="🐉 Companion", value="Sylvie")
    e.add_field(name="🏡 Family", value="Reynolds, Alice & Ellie")
    e.add_field(name="🌍 Home", value="Dicathen")
    e.add_field(name="📖 Did you know?", value=random.choice(ARTHUR_FACTS), inline=False)
    e.set_footer(text=f"{FOOTER} • Try asc train, asc sylvie, asc power")
    await ctx.send(embed=e)


@multi("train", ["tr"], "Train like Arthur to earn coins and XP")
async def train(ctx):
    u = store.user(ctx.author.id)
    now = time.time()
    left = u["last_train"] + TRAIN_COOLDOWN - now
    if left > 0:
        m, sec = divmod(math.ceil(left), 60)
        return await cooldown_reply(ctx, f"🗡️ You're still recovering. Train again in **{m}m {sec}s**.")
    coins = random.randint(100, 400)
    xp = random.randint(20, 50)
    u["last_train"] = now
    u["balance"] += coins
    old_level, bonus = grant_xp(u, xp)
    store.touch()
    e = card(ctx.author, "Training complete", color=ARTHUR_COLOR, footer="Training")
    e.description = f"## 🗡️ {random.choice(TRAIN_SCENES)}"
    e.add_field(name="🪙 Earned", value=f"{COIN} **+{fmt(coins)}**")
    e.add_field(name="✨ XP", value=f"**+{xp}**")
    e.add_field(name="⏭️ Next training", value=f"<t:{int(now + TRAIN_COOLDOWN)}:R>")
    await ctx.send(embed=e)
    if u["level"] > old_level:
        await ctx.send(embed=level_up_embed(ctx.author, old_level, u, bonus))


@multi("sylvie", [], "Spend a moment with Sylvie")
async def sylvie(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    e = discord.Embed(color=0x74B9FF, description=random.choice(SYLVIE_LINES).format(u=f"**{member.display_name}**"))
    e.set_author(name="Sylvie", icon_url=bot.user.display_avatar.url)
    await ctx.send(embed=e)


@multi("power", ["pw"], "Show your mage rank (based on your level)")
async def power(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    (start, name, icon), nxt = power_tier(u["level"])
    e = card(member, f"{member.display_name}'s Power", color=ARTHUR_COLOR, footer="Power")
    e.description = f"## {icon} {name}"
    e.add_field(name="🏅 Level", value=f"**{u['level']}**")
    if nxt:
        span = nxt[0] - start
        e.add_field(name="🎯 Next rank", value=f"{nxt[2]} {nxt[1]} at Lv **{nxt[0]}**")
        e.add_field(name="📊 Progress", value=f"{progress_bar(u['level'] - start, span)}  `{u['level'] - start}/{span}`", inline=False)
    else:
        e.add_field(name="🏆 Status", value="Top rank reached!")
    await ctx.send(embed=e)


# ── More Arthur Leywin fan commands (all texts are original) ──
HUNT_COOLDOWN = 2700  # 45 minutes
SPAR_COOLDOWN = 20
SPAR_LAST: dict = {}
HUNT_PLACES = ["the Beast Glades", "a misty mana forest", "an old ruined outpost", "a quiet mountain pass"]
HUNT_WIN = [
    "You tracked down a mana beast and brought back its core.",
    "You cleared a nest of beasts and collected their drops.",
    "You scouted ahead, found a hidden stash and carried it home.",
]
HUNT_SMALL = [
    "The hunt was short, but you found a few things worth selling.",
    "You only found small beasts, yet it was still a decent trip.",
]
HUNT_NONE = [
    "The area was silent. Nothing showed up today.",
    "You waited for hours, but the beasts stayed away.",
]
ADVICE_LINES = [
    "Strength starts with knowing what you want to protect.",
    "Rest is part of training. Even kings need sleep.",
    "A fresh start is a gift. Use it better than the last one.",
    "Don't fear a stronger opponent, study them.",
    "Your family doesn't need a hero, only someone who comes home.",
    "Small steps every day beat one giant leap once a year.",
    "Control matters more than power. Anyone can be loud.",
    "Trust your companions. Nobody wins alone.",
]
SPELLS = [
    ("Flame Lance", "🔥"), ("Wind Slash", "🌪️"), ("Stone Spike", "🪨"), ("Water Whip", "🌊"),
    ("Lightning Step", "⚡"), ("Mana Burst", "💥"), ("Frost Wall", "❄️"), ("Shadow Veil", "🌑"),
]
CHARACTERS = [  # (name, icon, faction, trait) — short summaries in my own words, checked against the TBATE wiki
    # Dicathen
    ("Arthur Leywin", "🗡️", "Dicathen", "The reborn King Grey: the strongest Lance, wielder of an aether core and head of the Leywin Clan, bonded to Sylvie, who calls him Papa."),
    ("Sylvie", "🐉", "Dicathen", "Arthur's bonded companion and the daughter of Sylvia and Agrona, and granddaughter of Kezess and Myre. She calls Arthur Papa and protects him fiercely."),
    ("Regis", "🐺", "Dicathen", "Arthur's sentient asuran weapon, a sarcastic wolf-like companion grown from Acclorite, with a personality blended from Arthur, Sylvie, Sylvia and Uto."),
    ("Ellie Leywin", "🎀", "Dicathen", "Arthur's younger sister: playful, tomboyish and sharp-tongued, she idolizes him and fights with an enchanted bow."),
    ("Reynolds Leywin", "🛡️", "Dicathen", "Arthur's father, a former adventurer: relaxed on the surface, wise and deeply caring underneath."),
    ("Alice Leywin", "💐", "Dicathen", "Arthur's warm, motherly mother, worn thin by worry for her children as the war drags on."),
    ("Tessia Eralith", "🌿", "Dicathen", "The elven princess and Arthur's childhood friend: lonely and shy at first, brighter with Arthur and bolder after awakening."),
    ("Virion Eralith", "🏹", "Dicathen", "Tessia's grandfather and Arthur's first magic instructor: stoic-looking, but carefree, brash and kind-hearted."),
    ("Varay Aurae", "❄️", "Dicathen • Lance", "The leader of the Lances, once counted as the strongest: the 'Ice Queen', dutiful, competitive and loyal."),
    ("Bairon Wykes", "⚡", "Dicathen • Lance", "A somber, critical lightning Lance known as Thunderlord, blunt about his contempt."),
    ("Alea Triscan", "🌱", "Dicathen • Lance", "A polite, friendly and encouraging elven Lance with sharp intuition."),
    ("Aya Grephin", "🌫️", "Dicathen • Lance", "Codename Phantasm: an elven Lance with a deliberately alluring voice, the Lances' interrogation specialist, who hides in illusion and sound."),
    ("Olfred Warend", "🪨", "Dicathen • Lance", "Codename Balrog: the oldest Lance, a strict and guarded dwarf with magma magic whose undying loyalty belongs to Rahdeas."),
    ("Mica Earthborn", "⛏️", "Dicathen • Lance", "A childish-looking dwarf Lance: playful, chirpy and fond of talking about herself in the third person."),
    # Alacrya
    ("Agrona Vritra", "👁️", "Alacrya • High Sovereign", "A calm, intelligent and manipulative basilisk, fascinated by lesser beings and by aether."),
    ("Cecilia, the Legacy", "🔮", "Alacrya", "Nico's former fiancée, cold as a child until he and Grey befriended her, reincarnated by Agrona into Tessia's body."),
    ("Seris Vritra", "🕯️", "Alacrya • Scythe of Sehz-Clar", "Cold, elegant and stoic on the surface, but devoted to Alacrya's people and her own, and later a rebel against Agrona."),
    ("Cadell Vritra", "🖤", "Alacrya • Scythe", "Agrona's loyal right hand, widely seen as the strongest Scythe, proud and without regard for lesser life."),
    ("Dragoth Vritra", "🛡️", "Alacrya • Scythe of Vechor", "Cocky, laid-back and the most popular Scythe in Alacrya, quick to laugh and quick to fight."),
    ("Melzri Vritra", "🗡️", "Alacrya • Scythe of Etril", "Moody and hot-headed with a cruel streak, yet devoted to the Scythes she sees as family."),
    ("Viessa Vritra", "🌀", "Alacrya • Scythe of Truacia", "Composed and analytical, unreadable and ruthless in battle; she helped train Nico."),
    ("Nico Sever", "🩸", "Alacrya • Scythe", "Arthur's best friend from his past life, now cold, cruel and quick to anger."),
    ("Uto", "🌑", "Alacrya • Retainer", "Dragoth's retainer: a tall, lean sadist who enjoys watching his victims suffer."),
    ("Caera Denoir", "🌙", "Alacrya • Highblood", "A Vritra-blooded noble and Soulfire swordswoman who becomes Arthur's closest companion in Alacrya."),
    # Asuras
    ("Kezess Indrath", "🐲", "Asura • Indrath Clan", "The benevolent-but-strict king of the asuras and ruler of Epheotus, who demands the utmost respect."),
    ("Sylvia", "🐉", "Asura • Indrath Clan", "Sylvie's mother, Kezess and Myre's daughter and a mother figure to Arthur: kind, patient and warm, unlike the rest of her clan, who values every life."),
    ("Myre", "💧", "Asura • Indrath Clan", "Kezess's queen: kind and helpful, a Vivum healer and a demanding trainer who mentored Arthur."),
    ("Windsom", "🌬️", "Asura • Indrath Clan", "Cold, aloof and fanatically loyal to Kezess, with open contempt for the lesser races."),
    ("Aldir", "🦅", "Asura • Thyestes Clan", "A calm, soft-spoken warrior who rarely uses violence, and who eventually rebels against Kezess out of conscience."),
    ("Kordri", "🥋", "Asura • Thyestes Clan", "A stoic, calm and wise master of combat arts, and Arthur's second mentor."),
    ("Mordain Asclepius", "🔥", "Asura • Asclepius Clan", "A calm, patient and polite phoenix prince, the opposite of Kezess."),
    ("Wren Kain IV", "🛠️", "Asura • Kain Clan", "An eccentric, unorthodox artifact-maker who loves golems and sides with Aldir against Kezess."),
]

# How important each character is to the story, from 1 to 10 (10 = most important). Edit freely.
# Normal users: the MORE important, the RARER the character (chance is proportional to 11 - importance).
# The bot owner gets the opposite and much stronger (see OWNER_BOOST): Arthur is by far the most likely.
CHARACTER_IMPORTANCE = {
    "Arthur Leywin": 10,
    "Sylvie": 9,
    "Regis": 8,
    "Ellie Leywin": 7,
    "Reynolds Leywin": 7,
    "Alice Leywin": 7,
    "Tessia Eralith": 8,
    "Virion Eralith": 6,
    "Varay Aurae": 6,
    "Bairon Wykes": 5,
    "Alea Triscan": 4,
    "Aya Grephin": 4,
    "Olfred Warend": 4,
    "Mica Earthborn": 5,
    "Agrona Vritra": 9,
    "Cecilia, the Legacy": 7,
    "Seris Vritra": 7,
    "Cadell Vritra": 7,
    "Dragoth Vritra": 5,
    "Melzri Vritra": 5,
    "Viessa Vritra": 5,
    "Nico Sever": 8,
    "Uto": 4,
    "Caera Denoir": 7,
    "Kezess Indrath": 8,
    "Sylvia": 7,
    "Myre": 5,
    "Windsom": 6,
    "Aldir": 6,
    "Kordri": 6,
    "Mordain Asclepius": 5,
    "Wren Kain IV": 5,
}


OWNER_BOOST = 8  # higher = the owner gets the most important characters (Arthur first) more often
# Owner-only fine tuning (normal users are not affected): 1 = unchanged, above 1 = more likely, below 1 = less likely.
OWNER_ADJUST = {
    "Nico Sever": 0.3,
    "Seris Vritra": 3,
    "Caera Denoir": 3,
}


def character_weights(owner_odds: bool):
    if owner_odds:
        return [CHARACTER_IMPORTANCE[c[0]] ** OWNER_BOOST * OWNER_ADJUST.get(c[0], 1) for c in CHARACTERS]
    return [11 - CHARACTER_IMPORTANCE[c[0]] for c in CHARACTERS]


def rarity_label(p: float) -> str:
    if p < 0.02:
        return "🌟 Legendary"
    if p < 0.03:
        return "💜 Epic"
    if p < 0.04:
        return "💙 Rare"
    return "⚪ Common"

# ════════════════ IMAGES (you fill these in) ════════════════
# Put an image link between the quotes. Two kinds of links work:
#   1) BEST: in your private image channel, right-click (or long-press) the message that holds the picture
#      → "Copy Message Link". Upload the picture as a file, not as a pasted link. The bot reads the
#      picture straight from that message, so it never expires. The bot needs access to that channel.
#   2) Any normal direct image link (https://.../picture.png).
# Leave "" to keep the default (the user's avatar on character cards, no picture on timeline eras).
CHARACTER_IMAGES = {
    # ── Dicathen ──
    "Arthur Leywin": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581323898635690005",  # 8
    "Sylvie": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581324417076564011",  # 9
    "Regis": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581398230804209804",  # added later
    "Ellie Leywin": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581324817917812779",  # 10
    "Reynolds Leywin": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581325340700188756",  # 11
    "Alice Leywin": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581325608011440249",  # 12
    "Tessia Eralith": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581325894444781818",  # 13
    "Virion Eralith": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581326216735101052",  # 14
    "Varay Aurae": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581326890109505738",  # 15
    "Bairon Wykes": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581327166719926364",  # 16
    "Alea Triscan": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581327339810455565",  # 17
    "Aya Grephin": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581327849292435456",  # 18
    "Olfred Warend": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581328254369792060",  # 19
    "Mica Earthborn": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581328331972808786",  # 20
    # ── Alacrya ──
    "Agrona Vritra": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581328699658338507",  # 21
    "Cecilia, the Legacy": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581329884003700919",  # 22
    "Seris Vritra": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581330098546810917",  # 23
    "Cadell Vritra": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581330308392030238",  # 24
    "Dragoth Vritra": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581330615477993482",  # 25
    "Melzri Vritra": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581330831165620325",  # 26
    "Viessa Vritra": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581331201241776319",  # 27
    "Nico Sever": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581331493970645197",  # 28
    "Uto": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581331723751268524",  # 29
    "Caera Denoir": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581331984578388019",  # 30
    # ── Asura ──
    "Kezess Indrath": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581332274278830322",  # 31
    "Sylvia": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581333192508710973",  # 32
    "Myre": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581332627321786478",  # 33
    "Windsom": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581333380920901883",  # 34
    "Aldir": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581333543370358934",  # 35
    "Kordri": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581333750057271426",  # 36
    "Mordain Asclepius": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581333997945094147",  # 37
    "Wren Kain IV": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581334202232606910",  # 38
}
# Timeline images are set inside ERAS below: look for the  "image": ""  line of each era.

IMAGE_CACHE: dict = {}  # message link -> (picture url, time fetched)
IMAGE_TTL = 12 * 3600   # Discord file links expire after about 24h, so refresh them regularly


async def resolve_image(ref: Optional[str]) -> Optional[str]:
    """Turn a message link or a direct link from the lists above into a picture URL (or None)."""
    if not ref:
        return None
    m = re.match(r"https?://(?:\w+\.)?discord(?:app)?\.com/channels/(?:\d+|@me)/(\d+)/(\d+)", ref)
    if not m:
        return ref  # a normal image link
    cached = IMAGE_CACHE.get(ref)
    if cached and time.time() - cached[1] < IMAGE_TTL:
        return cached[0]
    try:
        channel = bot.get_channel(int(m.group(1))) or await bot.fetch_channel(int(m.group(1)))
        message = await channel.fetch_message(int(m.group(2)))
        att = next((a for a in message.attachments if (a.content_type or "").startswith("image")), None)
        if att:
            IMAGE_CACHE[ref] = (att.url, time.time())
            return att.url
    except Exception as e:
        print("Image fetch failed:", ref, e)
    return None

PAST_LIVES = [
    "a retired royal tea taster", "a night-shift castle guard", "a travelling bard with no voice",
    "a stray cat's personal assistant", "a blacksmith who only made spoons", "a very serious librarian",
    "a farmer who talked to his crops", "a court jester nobody laughed at",
]


DUEL_ARENAS = ["the Beast Glades", "the Xyrus Academy arena", "a ruined Dicathen outpost", "an Asura courtyard in the clouds"]
DUEL_OPENERS = [
    "Mana crackles across the arena as both fighters size each other up.",
    "The crowd falls silent. Two mages step forward.",
    "Wind carries the scent of mana as the duel begins.",
]
DUEL_FINISHERS = [
    "{w} reads the fight better and lands the final strike.",
    "{w} breaks through the guard and ends it cleanly.",
    "{w} keeps a cool head and wins the exchange.",
]


def duel_result(a: discord.Member, b: discord.Member) -> discord.Embed:
    ua, ub = store.user(a.id), store.user(b.id)
    sa = ua["level"] * 3 + random.randint(0, 60)
    sb = ub["level"] * 3 + random.randint(0, 60)
    arena = random.choice(DUEL_ARENAS)
    if abs(sa - sb) <= 3:
        verdict, color = "🤝 Neither mage yields. The duel ends in a draw, with mutual respect.", YELLOW
    else:
        winner = a if sa > sb else b
        verdict = "🏆 " + random.choice(DUEL_FINISHERS).format(w=f"**{winner.display_name}**")
        color = GREEN
    e = card(a, "Mana duel", color=color, footer="Duel", thumb=False)
    e.description = f"## ⚔️ {a.display_name}  vs  {b.display_name}\n📍 *{arena}*\n{random.choice(DUEL_OPENERS)}\n\n{verdict}"
    e.add_field(name=f"{a.display_name} • {power_tier(ua['level'])[0][2]} {power_tier(ua['level'])[0][1]}", value=f"💥 **{sa}**")
    e.add_field(name=f"{b.display_name} • {power_tier(ub['level'])[0][2]} {power_tier(ub['level'])[0][1]}", value=f"💥 **{sb}**")
    return e


class DuelRequestView(discord.ui.View):
    def __init__(self, challenger: discord.Member, target: discord.Member):
        super().__init__(timeout=45)
        self.challenger, self.target, self.message = challenger, target, None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in (self.target.id, self.challenger.id):
            await interaction.response.send_message("This challenge is not for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept duel", emoji="⚔️", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.target.id:
            return await interaction.response.send_message(
                f"Only {self.target.display_name} can accept this challenge.", ephemeral=True)
        self.stop()
        await interaction.response.edit_message(content=None, embed=duel_result(self.challenger, self.target), view=None)

    @discord.ui.button(label="Decline", emoji="🏳️", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.target.id:
            return await interaction.response.send_message(
                f"Only {self.target.display_name} can decline this challenge.", ephemeral=True)
        self.stop()
        e = notice(f"🏳️ **{self.target.display_name}** declined the challenge. Maybe next time.", YELLOW)
        await interaction.response.edit_message(content=None, embed=e, view=None)

    @discord.ui.button(label="Cancel", emoji="🚫", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.challenger.id:
            return await interaction.response.send_message(
                f"Only {self.challenger.display_name} can cancel this challenge.", ephemeral=True)
        self.stop()
        e = notice(f"🚫 **{self.challenger.display_name}** withdrew the challenge.", YELLOW)
        await interaction.response.edit_message(content=None, embed=e, view=None)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content=None, embed=notice("⌛ The challenge expired without an answer.", YELLOW), view=None)
            except discord.HTTPException:
                pass


@multi("spar", ["duel"], "Challenge a member to a mana duel (just for fun)")
async def spar(ctx, member: discord.Member):
    if member.bot or member.id == ctx.author.id:
        return await fail(ctx, "❌ Pick another member to duel.")
    left = SPAR_LAST.get(ctx.author.id, 0) + SPAR_COOLDOWN - time.time()
    if left > 0:
        return await cooldown_reply(ctx, f"⚔️ Catch your breath. Challenge again in **{math.ceil(left)}s**.")
    SPAR_LAST[ctx.author.id] = time.time()
    arena = random.choice(DUEL_ARENAS)
    e = card(ctx.author, "Duel challenge", color=ARTHUR_COLOR, footer="Duel", thumb=False)
    e.set_thumbnail(url=member.display_avatar.url)
    e.description = (
        f"## ⚔️ A challenge has been issued!\n"
        f"**{ctx.author.display_name}** challenges **{member.display_name}** to a mana duel in *{arena}*.\n"
        f"{member.mention}, do you accept? You have 45 seconds."
    )
    view = DuelRequestView(ctx.author, member)
    view.message = await ctx.send(content=member.mention, embed=e, view=view)


@multi("hunt", [], "Hunt mana beasts for coins and XP")
async def hunt(ctx):
    u = store.user(ctx.author.id)
    now = time.time()
    left = u["last_hunt"] + HUNT_COOLDOWN - now
    if left > 0:
        m, sec = divmod(math.ceil(left), 60)
        return await cooldown_reply(ctx, f"🏹 The beasts are hiding. Hunt again in **{m}m {sec}s**.")
    u["last_hunt"] = now
    roll = random.random()
    place = random.choice(HUNT_PLACES)
    if roll < 0.55:
        coins, xp, text, color = random.randint(250, 700), random.randint(25, 60), random.choice(HUNT_WIN), GREEN
    elif roll < 0.85:
        coins, xp, text, color = random.randint(80, 200), random.randint(10, 25), random.choice(HUNT_SMALL), YELLOW
    else:
        coins, xp, text, color = 0, 5, random.choice(HUNT_NONE), RED
    u["balance"] += coins
    old_level, bonus = grant_xp(u, xp)
    store.touch()
    e = card(ctx.author, f"Hunt in {place}", color=color, footer="Hunt")
    e.description = f"## 🏹 {text}"
    e.add_field(name="🪙 Earned", value=f"{COIN} **+{fmt(coins)}**")
    e.add_field(name="✨ XP", value=f"**+{xp}**")
    e.add_field(name="⏭️ Next hunt", value=f"<t:{int(now + HUNT_COOLDOWN)}:R>")
    await ctx.send(embed=e)
    if u["level"] > old_level:
        await ctx.send(embed=level_up_embed(ctx.author, old_level, u, bonus))


@multi("advice", ["wisdom"], "Get a piece of advice Arthur would give")
async def advice(ctx):
    e = discord.Embed(color=ARTHUR_COLOR, description=f"## 💭 {random.choice(ADVICE_LINES)}")
    e.set_author(name="Arthur's advice", icon_url=bot.user.display_avatar.url)
    e.set_footer(text=f"{FOOTER} • Fan-made words")
    await ctx.send(embed=e)


@multi("spell", ["cast"], "Cast a random spell")
async def spell(ctx):
    name, icon = random.choice(SPELLS)
    dmg = random.randint(50, 300)
    crit = random.random() < 0.15
    if crit:
        dmg *= 2
    e = card(ctx.author, f"{ctx.author.display_name} casts a spell", color=0xE17055 if crit else ARTHUR_COLOR, footer="Spell")
    e.description = f"## {icon} {name}" + ("\n💥 **Critical hit!**" if crit else "")
    e.add_field(name="Damage", value=f"**{fmt(dmg)}**")
    await ctx.send(embed=e)


@multi("character", ["who"], "Find out which character you are")
async def character(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    is_owner = member.id == OWNER_ID or await bot.is_owner(member)
    weights = character_weights(owner_odds=is_owner)
    # everybody gets one fixed result per day (the day changes at midnight, Turkey time)
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3))).date()
    rng = random.Random(f"{member.id}:{today}")
    pick_i = rng.choices(range(len(CHARACTERS)), weights=weights)[0]
    name, icon, faction, trait = CHARACTERS[pick_i]
    normal = character_weights(owner_odds=False)  # the card always shows the normal odds, so the owner's reversed odds stay hidden
    chance = normal[pick_i] / sum(normal)
    e = card(member, f"{member.display_name} is...", color=ARTHUR_COLOR, footer="Character")
    e.description = f"## {icon} {name}\n**{faction}** • {trait}"
    e.add_field(name="🎲 Chance", value=f"{chance:.1%} • {rarity_label(chance)}")
    e.set_footer(text=f"{FOOTER} • Character • Changes every day")
    img = await resolve_image(CHARACTER_IMAGES.get(name))
    if img:
        e.set_thumbnail(url=img)  # character picture instead of the avatar
    await ctx.send(embed=e)


@multi("reborn", [], "See your past life and your new rank")
async def reborn(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    past = random.Random(member.id * 7 + 1).choice(PAST_LIVES)
    (_, tier, icon), _ = power_tier(store.user(member.id)["level"])
    e = card(member, f"{member.display_name}'s second life", color=ARTHUR_COLOR, footer="Reborn")
    e.description = f"## ✨ Reborn!\nIn your past life you were **{past}**.\nNow you are {icon} **{tier}**."
    await ctx.send(embed=e)


# ── Arthur's life timeline (fan summary, written in my own words) ──
ERAS = [
    {
        "name": "Before the isekai", "icon": "👑", "color": 0x95A5A6,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581320299738177537",  # ← ERA 1/7: Before the isekai  (paste its image link between the quotes)
        "text": "Before everything, he lived as **King Grey**, a ruler who won through skill and discipline. "
                "He had power and respect, but never the simple warmth of a real family.",
        "people": "Few close ones, mostly rivals and allies", "mood": "Strong, but lonely",
    },
    {
        "name": "Reborn", "icon": "🌱", "color": 0x2ECC71,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581320938480476353",  # ← ERA 2/7: Reborn  (paste its image link between the quotes)
        "text": "He opens his eyes in a new world as **Arthur Leywin**, son of Reynolds and Alice, "
                "with his old memories intact. This time he wants to live differently and protect the people he loves.",
        "people": "Reynolds, Alice", "mood": "Grateful and determined",
    },
    {
        "name": "Note", "icon": "🎭", "color": 0x27AE60,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581321668389765120",  # ← ERA 3/7: Note  (paste its image link between the quotes)
        "text": "He is known to the Xyrus Adventurers' Guild by the alias **Note**. "
                "He takes on jobs, keeps growing stronger and learns how big and dangerous the world of Dicathen really is, with Sylvie at his side.",
        "people": "Sylvie", "mood": "Careful and quietly ambitious",
    },
    {
        "name": "Academy days", "icon": "🎓", "color": 0x3498DB,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581322187615510530",  # ← ERA 4/7: Academy days  (paste its image link between the quotes)
        "text": "At the academy he meets new friends and rivals, tests his skills against talented mages "
                "and starts to stand out far beyond his age.",
        "people": "Tessia and his classmates", "mood": "Focused and hopeful",
    },
    {
        "name": "The Lance", "icon": "🗡️", "color": 0xF1C40F,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581322600355856426",  # ← ERA 5/7: The Lance  (paste its image link between the quotes)
        "text": "He becomes a **Lance** under the code name **Godspell**, a defender of Dicathen who still relies on his mana core, "
                "and carries the weight of a war that keeps growing.",
        "people": "The other Lances, Sylvie, Tessia", "mood": "Powerful, but burdened",
    },
    {
        "name": "After Sylvie's sacrifice", "icon": "💔", "color": 0x6C3483, "spoiler": True,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581322929726033920",  # ← ERA 6/7: After Sylvie's sacrifice  (paste its image link between the quotes)
        "text": "Sylvie gives up her physical body to save him during the fight with Cadell and Nico's reincarnation. "
                "His mana core is left shattered and his body is now part-asura. "
                "In the **Relictombs**, guided by Sylvia's message, he forges an **aether core** from the fragments of his broken mana core, "
                "something even the Indrath asuras had failed to do. Clear-headed and resolved, he vows never to lose anyone again.",
        "people": "Regis, Sylvie (in her stone), Sylvia's message", "mood": "Clear-headed and resolved",
    },
    {
        "name": "Asura of the Leywin Clan", "icon": "🌌", "color": 0x1ABC9C, "spoiler": True,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581323487883174006",  # ← ERA 7/7: Asura of the Leywin Clan  (paste its image link between the quotes)
        "text": "After mastering Fate, he is named an **asura** by the Council of the Great Eight, "
                "the first of an entirely new race, the **archons**. The **Leywin Clan** joins the Great Eight with Arthur as its head.",
        "people": "Sylvie, Regis and his family", "mood": "Powerful and at peace with his path",
    },
]


def era_embed(i: int, image_url: Optional[str] = None) -> discord.Embed:
    era = ERAS[i]
    e = discord.Embed(title=f"{era['icon']} {era['name']}", color=era["color"])
    spoil = era.get("spoiler")
    e.description = f"||{era['text']}||" if spoil else era["text"]
    e.add_field(name="👥 Key people", value=f"||{era['people']}||" if spoil else era["people"])
    e.add_field(name="💭 Mood", value=f"||{era['mood']}||" if spoil else era["mood"])
    note = "⚠️ Spoiler: tap the black bars to reveal • " if spoil else ""
    e.set_footer(text=f"{note}Era {i + 1}/{len(ERAS)} • Fan summary")
    e.set_author(name="Arthur Leywin • Timeline", icon_url=bot.user.display_avatar.url)
    if image_url:
        e.set_image(url=image_url)
    return e


async def era_embed_async(i: int) -> discord.Embed:
    return era_embed(i, await resolve_image(ERAS[i].get("image")))


class TimelineView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=180)
        self.author_id, self.i, self.message = author_id, 0, None
        self.refresh()

    def refresh(self):
        self.clear_items()
        sel = discord.ui.Select(
            placeholder="📜 Choose an era",
            options=[discord.SelectOption(label=e["name"], value=str(k), emoji=e["icon"], default=k == self.i)
                     for k, e in enumerate(ERAS)],
            row=0,
        )
        sel.callback = self.on_select
        prev = discord.ui.Button(emoji="◀️", style=discord.ButtonStyle.secondary, disabled=self.i == 0, row=1)
        nxt = discord.ui.Button(emoji="▶️", style=discord.ButtonStyle.secondary,
                                disabled=self.i == len(ERAS) - 1, row=1)
        prev.callback, nxt.callback = self.on_prev, self.on_next
        for item in (sel, prev, nxt):
            self.add_item(item)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run `/timeline` yourself to use this menu.", ephemeral=True)
            return False
        return True

    async def _show(self, interaction: discord.Interaction):
        self.refresh()
        await interaction.response.edit_message(embed=await era_embed_async(self.i), view=self)

    async def on_select(self, interaction: discord.Interaction):
        self.i = int(interaction.data["values"][0])
        await self._show(interaction)

    async def on_prev(self, interaction: discord.Interaction):
        self.i = max(0, self.i - 1)
        await self._show(interaction)

    async def on_next(self, interaction: discord.Interaction):
        self.i = min(len(ERAS) - 1, self.i + 1)
        await self._show(interaction)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


@multi("timeline", ["eras", "life"], "Arthur Leywin's life, era by era")
async def timeline(ctx):
    view = TimelineView(ctx.author.id)
    view.message = await ctx.send(embed=await era_embed_async(0), view=view)


# ───────────────────────── OWNER COMMANDS ─────────────────────────
@multi("addmoney", ["addcoins"], "(Owner) Add coins to a user")
@is_owner_check()
async def addmoney(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await fail(ctx, "❌ Amount must be positive.")
    u = store.user(member.id)
    u["balance"] += amount
    store.touch()
    e = card(member, "Coins added", color=GREEN, footer="Owner")
    e.description = f"## 👑 {COIN} +{fmt(amount)}\n{member.mention}\n💰 New balance: {COIN} **{fmt(u['balance'])}**"
    await ctx.send(embed=e)


@multi("removemoney", ["removecoins"], "(Owner) Remove coins from a user")
@is_owner_check()
async def removemoney(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await fail(ctx, "❌ Amount must be positive.")
    u = store.user(member.id)
    u["balance"] = max(0, u["balance"] - amount)
    store.touch()
    e = card(member, "Coins removed", color=RED, footer="Owner")
    e.description = f"## 👑 {COIN} -{fmt(amount)}\n{member.mention}\n💰 New balance: {COIN} **{fmt(u['balance'])}**"
    await ctx.send(embed=e)


@multi("setmoney", [], "(Owner) Set a user's balance")
@is_owner_check()
async def setmoney(ctx, member: discord.Member, amount: int):
    if amount < 0:
        return await fail(ctx, "❌ Amount can't be negative.")
    store.user(member.id)["balance"] = amount
    store.touch()
    e = card(member, "Balance set", color=BRAND_COLOR, footer="Owner")
    e.description = f"## 👑 {COIN} {fmt(amount)}\n{member.mention}"
    await ctx.send(embed=e)


# ───────────────────────── MODERATION ─────────────────────────
def can_act(ctx, target: discord.Member) -> Optional[str]:
    if target.id == ctx.author.id:
        return "❌ You can't do that to yourself."
    if target.id == ctx.guild.owner_id:
        return "❌ You can't do that to the server owner."
    if ctx.author.id != ctx.guild.owner_id and target.top_role >= ctx.author.top_role:
        return "❌ That user's role is equal to or higher than yours."
    if target.top_role >= ctx.guild.me.top_role:
        return "❌ That user's role is equal to or higher than mine."
    return None


def mod_card(member, title, desc, color):
    e = card(member, title, desc, color, footer="Moderation")
    return e


@multi("kick", [], "Kick a member")
@commands.guild_only()
@commands.has_permissions(kick_members=True)
@commands.bot_has_permissions(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    await member.kick(reason=f"{ctx.author}: {reason}")
    await ctx.send(embed=mod_card(member, "Member kicked", f"👢 **{member}** was kicked.\n**Reason:** {reason}", YELLOW))


@multi("ban", [], "Ban a member")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    await member.ban(reason=f"{ctx.author}: {reason}", delete_message_days=0)
    await ctx.send(embed=mod_card(member, "Member banned", f"🔨 **{member}** was banned.\n**Reason:** {reason}", RED))


@multi("unban", [], "Unban a user by ID")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def unban(ctx, user: discord.User):
    try:
        await ctx.guild.unban(user)
    except discord.NotFound:
        return await fail(ctx, "❌ That user is not banned.")
    await ctx.send(embed=notice(f"✅ **{user}** was unbanned.", GREEN))


@multi("mute", [], "Mute (timeout) a member for some minutes")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
@commands.bot_has_permissions(moderate_members=True)
async def mute_cmd(ctx, member: discord.Member, minutes: int, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    if not 1 <= minutes <= 40320:
        return await fail(ctx, "❌ Minutes must be between 1 and 40320 (28 days).")
    await member.timeout(datetime.timedelta(minutes=minutes), reason=f"{ctx.author}: {reason}")
    await ctx.send(embed=mod_card(member, "Member muted", f"🔇 {member.mention} for **{minutes}** minute(s).\n**Reason:** {reason}", YELLOW))


@multi("unmute", [], "Unmute a member")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
@commands.bot_has_permissions(moderate_members=True)
async def unmute_cmd(ctx, member: discord.Member):
    await member.timeout(None)
    await ctx.send(embed=mod_card(member, "Member unmuted", f"🔊 {member.mention} can talk again.", GREEN))


@multi("purge", ["clear"], "Delete recent messages (1-100)")
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
@commands.bot_has_permissions(manage_messages=True)
async def purge(ctx, amount: int):
    if not 1 <= amount <= 100:
        return await fail(ctx, "❌ Amount must be between 1 and 100.")
    await ctx.defer(ephemeral=True)
    limit = amount if ctx.interaction else amount + 1
    deleted = await ctx.channel.purge(limit=limit)
    count = len(deleted) - (0 if ctx.interaction else 1)
    await ctx.send(f"🧹 Deleted **{max(count, 0)}** message(s).", ephemeral=True, delete_after=5)


@multi("warn", [], "Warn a member")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def warn(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    warns = store.data["warns"].setdefault(str(ctx.guild.id), {}).setdefault(str(member.id), [])
    warns.append({"reason": reason, "mod": ctx.author.id, "time": int(time.time())})
    store.touch()
    await ctx.send(embed=mod_card(member, "Member warned", f"⚠️ {member.mention} now has **{len(warns)}** warning(s).\n**Reason:** {reason}", YELLOW))


@multi("warnings", ["warns"], "Show a member's warnings")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def warnings(ctx, member: discord.Member):
    warns = store.data["warns"].get(str(ctx.guild.id), {}).get(str(member.id), [])
    if not warns:
        return await ctx.send(embed=notice(f"✅ {member.mention} has no warnings.", GREEN))
    lines = [f"`{i + 1}.` {w['reason']} — <@{w['mod']}> • <t:{w['time']}:R>" for i, w in enumerate(warns[-10:])]
    await ctx.send(embed=mod_card(member, f"Warnings for {member.display_name}", "\n".join(lines), YELLOW))


@multi("clearwarns", [], "Clear all warnings of a member")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def clearwarns(ctx, member: discord.Member):
    store.data["warns"].get(str(ctx.guild.id), {}).pop(str(member.id), None)
    store.touch()
    await ctx.send(embed=mod_card(member, "Warnings cleared", f"🧼 All warnings of {member.mention} were removed.", GREEN))


@multi("slowmode", [], "Set channel slowmode in seconds (0 = off)")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def slowmode(ctx, seconds: int):
    if not 0 <= seconds <= 21600:
        return await fail(ctx, "❌ Seconds must be between 0 and 21600.")
    await ctx.channel.edit(slowmode_delay=seconds)
    await ctx.send(embed=notice(f"🐢 Slowmode set to **{seconds}s**." if seconds else "🐇 Slowmode disabled.", GREEN))


@multi("lock", [], "Lock this channel for @everyone")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def lock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=False)
    await ctx.send(embed=notice("🔒 Channel locked.", YELLOW))


@multi("unlock", [], "Unlock this channel for @everyone")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def unlock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=None)
    await ctx.send(embed=notice("🔓 Channel unlocked.", GREEN))


# ───────────────────────── HELP PANEL (EN / TR) ─────────────────────────
HELP = {
    "economy": {
        "emoji": "💰", "en": "Economy", "tr": "Ekonomi",
        "cmds": [
            ("money [user]", "Check your wallet", "Cüzdanını gösterir", ["bal", "balance", "cash"]),
            ("daily", "Claim your daily coins (700-2,500, once per 24h)", "Günlük coinini al (700-2.500, 24 saatte bir)", []),
            ("give <user> <amount>", "Send coins to another user", "Başka bir kullanıcıya coin gönder", ["pay", "send"]),
            ("level [user]", "Show level and XP progress", "Seviye ve XP durumunu gösterir", ["rank", "lvl"]),
            ("leaderboard", "Top 10 richest users", "En zengin 10 kullanıcı", ["lb", "top"]),
        ],
    },
    "games": {
        "emoji": "🎮", "en": "Games", "tr": "Oyunlar",
        "cmds": [
            ("cf <bet> [h/t]", "Flip a coin, double your bet", "Yazı tura at, bahsini ikiye katla", ["coinflip"]),
            ("slot <bet>", "Spin the slot machine", "Slot makinesini çevir", ["slots", "s"]),
            ("bj <bet>", "Blackjack: react 👊 to hit, 🛑 to stand", "Blackjack: 👊 kart çek, 🛑 dur", ["blackjack"]),
        ],
    },
    "arthur": {
        "emoji": "🗡️", "en": "Arthur Leywin", "tr": "Arthur Leywin",
        "cmds": [
            ("arthur", "Info card about Arthur Leywin", "Arthur Leywin hakkında bilgi kartı", ["leywin"]),
            ("train", "Train like Arthur: coins + XP (every 30 min)", "Arthur gibi antrenman yap: coin + XP (30 dakikada bir)", ["tr"]),
            ("sylvie [user]", "Spend a moment with Sylvie", "Sylvie ile biraz vakit geçir", []),
            ("power [user]", "Show your mage rank (from your level)", "Büyücü rütbeni gösterir (seviyene göre)", ["pw"]),
            ("timeline", "Arthur's life, era by era (use the menu or ◀ ▶)", "Arthur'un hayatı, dönem dönem (menü veya ◀ ▶)", ["eras", "life"]),
            ("hunt", "Hunt mana beasts: coins + XP (every 45 min)", "Mana canavarı avla: coin + XP (45 dakikada bir)", []),
            ("spar <user>", "Challenge a member to a mana duel (they must accept)", "Bir üyeye mana düellosu teklif et (kabul etmeli)", ["duel"]),
            ("spell", "Cast a random spell", "Rastgele bir büyü yap", ["cast"]),
            ("advice", "Advice Arthur would give", "Arthur'un vereceği bir tavsiye", ["wisdom"]),
            ("character [user]", "Which character are you today? (changes daily; story-important ones are rarer)", "Bugün hangi karaktersin? (her gün değişir; hikayede önemli olanlar daha nadir)", ["who"]),
            ("reborn [user]", "Your past life and new rank", "Geçmiş hayatın ve yeni rütben", []),
        ],
    },
    "moderation": {
        "emoji": "🛡️", "en": "Moderation", "tr": "Moderasyon",
        "cmds": [
            ("kick <user> [reason]", "Kick a member", "Üyeyi sunucudan atar", []),
            ("ban <user> [reason]", "Ban a member", "Üyeyi yasaklar", []),
            ("unban <user id>", "Unban a user", "Yasağı kaldırır", []),
            ("mute <user> <minutes> [reason]", "Mute a member", "Üyeyi susturur", []),
            ("unmute <user>", "Unmute a member", "Susturmayı kaldırır", []),
            ("purge <1-100>", "Delete recent messages", "Son mesajları siler", ["clear"]),
            ("warn <user> [reason]", "Warn a member", "Üyeyi uyarır", []),
            ("warnings <user>", "Show a member's warnings", "Üyenin uyarılarını gösterir", ["warns"]),
            ("clearwarns <user>", "Clear a member's warnings", "Üyenin uyarılarını temizler", []),
            ("slowmode <seconds>", "Set channel slowmode", "Kanal yavaş modunu ayarlar", []),
            ("lock", "Lock the channel", "Kanalı kilitler", []),
            ("unlock", "Unlock the channel", "Kanalın kilidini açar", []),
        ],
    },
    "utility": {
        "emoji": "📚", "en": "Utility", "tr": "Genel",
        "cmds": [
            ("help", "Show this menu", "Bu menüyü gösterir", ["commands"]),
        ],
    },
    "owner": {
        "emoji": "👑", "en": "Owner", "tr": "Sahip",
        "cmds": [
            ("addmoney <user> <amount>", "Add any amount of coins", "İstediğin miktarda coin ekler", ["addcoins"]),
            ("removemoney <user> <amount>", "Remove coins", "Coin siler", ["removecoins"]),
            ("setmoney <user> <amount>", "Set a user's balance", "Kullanıcının bakiyesini ayarlar", []),
        ],
    },
}


class HelpView(discord.ui.View):
    def __init__(self, author_id: int, is_owner: bool):
        super().__init__(timeout=180)
        self.author_id, self.is_owner = author_id, is_owner
        self.lang, self.cat = "en", "overview"
        self.message = None
        self.refresh()

    def cats(self):
        return [k for k in HELP if k != "owner" or self.is_owner]

    def refresh(self):
        self.clear_items()
        lang_select = discord.ui.Select(
            placeholder="🌐 Language / Dil",
            options=[
                discord.SelectOption(label="English", value="en", emoji="🇬🇧", default=self.lang == "en"),
                discord.SelectOption(label="Türkçe", value="tr", emoji="🇹🇷", default=self.lang == "tr"),
            ],
            row=0,
        )
        lang_select.callback = self.on_lang
        cat_options = [
            discord.SelectOption(
                label="Overview" if self.lang == "en" else "Genel Bakış",
                value="overview", emoji="📚", default=self.cat == "overview",
            )
        ]
        for k in self.cats():
            cat_options.append(
                discord.SelectOption(label=HELP[k][self.lang], value=k, emoji=HELP[k]["emoji"], default=self.cat == k)
            )
        cat_select = discord.ui.Select(
            placeholder="📂 Category" if self.lang == "en" else "📂 Kategori", options=cat_options, row=1
        )
        cat_select.callback = self.on_cat
        self.add_item(lang_select)
        self.add_item(cat_select)

    def make_embed(self) -> discord.Embed:
        en = self.lang == "en"
        if self.cat == "overview":
            e = embed(
                "📚 Eternal Bot — Help" if en else "📚 Eternal Bot — Yardım",
                (
                    "Use commands with `asc <command>` or `/<command>`.\n"
                    "Pick a category below to see its commands."
                    if en else
                    "Komutları `asc <komut>` veya `/<komut>` şeklinde kullan.\n"
                    "Komutları görmek için aşağıdan bir kategori seç."
                ),
            )
            for k in self.cats():
                e.add_field(
                    name=f"{HELP[k]['emoji']} {HELP[k][self.lang]}",
                    value=f"{len(HELP[k]['cmds'])} " + ("commands" if en else "komut"),
                )
            e.add_field(
                name="✨ " + ("How do I earn coins?" if en else "Nasıl coin kazanırım?"),
                value=(
                    f"Chat to gain XP. Every level-up pays more {COIN}. Claim `daily` and play games!"
                    if en else
                    f"Sohbet ederek XP kazan. Her seviye atlayışında daha fazla {COIN} alırsın. `daily` al ve oyun oyna!"
                ),
                inline=False,
            )
        else:
            data = HELP[self.cat]
            e = embed(f"{data['emoji']} {data[self.lang]}")
            short_label = "Short" if en else "Kısa"
            lines = []
            for usage, desc_en, desc_tr, aliases in data["cmds"]:
                line = f"**`asc {usage}`**\n└ {desc_en if en else desc_tr}"
                if aliases:
                    line += f"\n└ ⚡ {short_label}: " + " • ".join(f"`{a}`" for a in aliases)
                lines.append(line)
            e.description = "\n".join(lines)
        e.set_footer(text="asc <command> • /<command>")
        return e

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run `/help` yourself to use this menu.", ephemeral=True)
            return False
        return True

    async def on_lang(self, interaction: discord.Interaction):
        self.lang = interaction.data["values"][0]
        self.refresh()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    async def on_cat(self, interaction: discord.Interaction):
        self.cat = interaction.data["values"][0]
        self.refresh()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


@multi("help", ["commands"], "Show the command list (English / Türkçe)")
async def help_cmd(ctx):
    owner = ctx.author.id == OWNER_ID or await bot.is_owner(ctx.author)
    view = HelpView(ctx.author.id, owner)
    view.message = await ctx.send(embed=view.make_embed(), view=view)


# ───────────────────────── ERRORS ─────────────────────────
@bot.event
async def on_command_error(ctx, error):
    error = getattr(error, "original", error)
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingPermissions):
        msg = "❌ You don't have permission to use this command."
    elif isinstance(error, commands.BotMissingPermissions):
        msg = "❌ I'm missing permissions: " + ", ".join(error.missing_permissions)
    elif isinstance(error, commands.NotOwner):
        msg = "❌ Only the bot owner can use this command."
    elif isinstance(error, commands.MissingRequiredArgument):
        msg = f"❌ Missing argument: `{error.param.name}`. Try `asc help`."
    elif isinstance(error, (commands.BadArgument, commands.BadLiteralArgument)):
        msg = "❌ Invalid argument. Try `asc help`."
    elif isinstance(error, commands.NoPrivateMessage):
        msg = "❌ This command only works in servers."
    elif isinstance(error, commands.CheckFailure):
        msg = f"❌ {error}" if str(error) else "❌ You can't use this command."
    else:
        print("Unhandled error:", repr(error))
        msg = "❌ Something went wrong."
    try:
        await ctx.send(embed=notice(msg, RED), ephemeral=True)
    except discord.HTTPException:
        pass


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Missing TOKEN environment variable.")
    try:
        bot.run(TOKEN)
    except discord.HTTPException as e:
        if e.status == 429:
            # Render's shared IP is temporarily rate limited by Discord/Cloudflare. Restarting right away only makes
            # the ban last longer, so wait 15 minutes first (the web server keeps running), then exit so Render retries.
            print("Discord is rate limiting this IP (429). Waiting 15 minutes before the next login attempt...")
            time.sleep(900)
            raise SystemExit(1)
        raise
