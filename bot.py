import os
import io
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
        return u


store = Store()
store.load_local()


def fmt(n: int) -> str:
    return f"{n:,}"


def xp_needed(level: int) -> int:
    return 5 * level ** 2 + 50 * level + 100


def level_reward(level: int) -> int:
    return 100 + level * 50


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
    u["xp"] += random.randint(15, 25)
    old_level = u["level"]
    reward_total = 0
    while u["xp"] >= xp_needed(u["level"]):
        u["xp"] -= xp_needed(u["level"])
        u["level"] += 1
        reward = level_reward(u["level"])
        u["balance"] += reward
        reward_total += reward
    store.touch()
    if u["level"] > old_level:
        try:
            await message.channel.send(embed=level_up_embed(message.author, old_level, u, reward_total))
        except discord.HTTPException:
            pass


# ───────────────────────── ECONOMY COMMANDS ─────────────────────────
@bot.hybrid_command(name="money", aliases=["bal", "balance", "cash"], description="Check your coin balance")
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


@bot.hybrid_command(name="daily", description="Claim your daily coins")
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


@bot.hybrid_command(name="give", aliases=["pay", "send"], description="Send coins to another user")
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


@bot.hybrid_command(name="level", aliases=["rank", "lvl"], description="Show your level and XP")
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


@bot.hybrid_command(name="leaderboard", aliases=["lb", "top"], description="Richest users")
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


@bot.hybrid_command(name="cf", aliases=["coinflip"], description="Flip a coin and double your bet")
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


def slot_machine(reels, lever: str = "") -> str:
    """Clean single-row machine: reels split by thin dividers.
    The '##' heading makes the emojis render larger in the embed."""
    return f"## ┃ {reels[0]} ┃ {reels[1]} ┃ {reels[2]} ┃" + (f"　{lever}" if lever else "")


def slot_embed(member, reels, pulled: bool, line: str, color: int = 0x9B59B6,
               bet: int = 0, payout: Optional[int] = None, mult: int = 0, balance: int = 0) -> discord.Embed:
    e = discord.Embed(color=color)
    e.set_author(name=f"{member.display_name} • SLOTS", icon_url=member.display_avatar.url)
    e.description = f"{slot_machine(reels, lever_emoji(pulled))}\n\n{line}"
    if payout is not None:
        e.add_field(name="🎟️ Bet", value=f"{COIN} {fmt(bet)}")
        e.add_field(name="💸 Payout", value=f"{COIN} {fmt(payout)}" + (f" • x{mult}" if mult else ""))
        e.add_field(name="💰 Balance", value=f"{COIN} {fmt(balance)}")
    e.set_footer(text=f"{FOOTER} • Slots")
    return e


@bot.hybrid_command(name="slot", aliases=["slots", "s"], description="Spin the slot machine")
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

        spinning = f"**{name}** bet {COIN} **{fmt(amount)}**\n*The reels are spinning...*"
        msg = await ctx.send(embed=slot_embed(ctx.author, frame(0), False, spinning))  # lever starts up
        if spin:
            stages = [(0, 1.0), (1, 1.0), (2, 1.0)]
        else:  # no animated emoji: flicker the reels, then stop them one by one
            stages = [(0, 0.7), (0, 0.7), (0, 0.7), (1, 0.7), (1, 0.7), (2, 0.7), (2, 0.7)]
        for stopped, delay in stages:
            await asyncio.sleep(delay)
            await safe_edit(msg, embed=slot_embed(ctx.author, frame(stopped), True, spinning))
        await asyncio.sleep(0.8)

        if payout > amount:
            result, color = pick(WIN_LINES, payout), GREEN
        elif payout == amount:
            result, color = pick(REFUND_LINES, payout), YELLOW
        else:
            result, color = pick(LOSE_LINES, amount), RED
        final = f"**{name}** bet {COIN} **{fmt(amount)}** {result}"
        await safe_edit(msg, embed=slot_embed(
            ctx.author, [sym_emoji(r) for r in reels], True, final, color,  # lever stays down
            amount, payout, mult, u["balance"]))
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
CARD_SCALE = 0.5  # make the cards smaller/bigger here (1.0 = old big size)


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


@bot.hybrid_command(name="bj", aliases=["blackjack"], description="Play blackjack against the dealer")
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


# ───────────────────────── OWNER COMMANDS ─────────────────────────
@bot.hybrid_command(name="addmoney", aliases=["addcoins"], description="(Owner) Add coins to a user")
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


@bot.hybrid_command(name="removemoney", aliases=["removecoins"], description="(Owner) Remove coins from a user")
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


@bot.hybrid_command(name="setmoney", description="(Owner) Set a user's balance")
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


@bot.hybrid_command(name="kick", description="Kick a member")
@commands.guild_only()
@commands.has_permissions(kick_members=True)
@commands.bot_has_permissions(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    await member.kick(reason=f"{ctx.author}: {reason}")
    await ctx.send(embed=mod_card(member, "Member kicked", f"👢 **{member}** was kicked.\n**Reason:** {reason}", YELLOW))


@bot.hybrid_command(name="ban", description="Ban a member")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    await member.ban(reason=f"{ctx.author}: {reason}", delete_message_days=0)
    await ctx.send(embed=mod_card(member, "Member banned", f"🔨 **{member}** was banned.\n**Reason:** {reason}", RED))


@bot.hybrid_command(name="unban", description="Unban a user by ID")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def unban(ctx, user: discord.User):
    try:
        await ctx.guild.unban(user)
    except discord.NotFound:
        return await fail(ctx, "❌ That user is not banned.")
    await ctx.send(embed=notice(f"✅ **{user}** was unbanned.", GREEN))


@bot.hybrid_command(name="timeout", aliases=["mute"], description="Timeout a member (minutes)")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
@commands.bot_has_permissions(moderate_members=True)
async def timeout(ctx, member: discord.Member, minutes: int, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    if not 1 <= minutes <= 40320:
        return await fail(ctx, "❌ Minutes must be between 1 and 40320 (28 days).")
    await member.timeout(datetime.timedelta(minutes=minutes), reason=f"{ctx.author}: {reason}")
    await ctx.send(embed=mod_card(member, "Member timed out", f"🔇 {member.mention} for **{minutes}** minute(s).\n**Reason:** {reason}", YELLOW))


@bot.hybrid_command(name="untimeout", aliases=["unmute"], description="Remove a member's timeout")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
@commands.bot_has_permissions(moderate_members=True)
async def untimeout(ctx, member: discord.Member):
    await member.timeout(None)
    await ctx.send(embed=mod_card(member, "Timeout removed", f"🔊 {member.mention} can talk again.", GREEN))


@bot.hybrid_command(name="purge", aliases=["clear"], description="Delete recent messages (1-100)")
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


@bot.hybrid_command(name="warn", description="Warn a member")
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


@bot.hybrid_command(name="warnings", aliases=["warns"], description="Show a member's warnings")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def warnings(ctx, member: discord.Member):
    warns = store.data["warns"].get(str(ctx.guild.id), {}).get(str(member.id), [])
    if not warns:
        return await ctx.send(embed=notice(f"✅ {member.mention} has no warnings.", GREEN))
    lines = [f"`{i + 1}.` {w['reason']} — <@{w['mod']}> • <t:{w['time']}:R>" for i, w in enumerate(warns[-10:])]
    await ctx.send(embed=mod_card(member, f"Warnings for {member.display_name}", "\n".join(lines), YELLOW))


@bot.hybrid_command(name="clearwarns", description="Clear all warnings of a member")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def clearwarns(ctx, member: discord.Member):
    store.data["warns"].get(str(ctx.guild.id), {}).pop(str(member.id), None)
    store.touch()
    await ctx.send(embed=mod_card(member, "Warnings cleared", f"🧼 All warnings of {member.mention} were removed.", GREEN))


@bot.hybrid_command(name="slowmode", description="Set channel slowmode in seconds (0 = off)")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def slowmode(ctx, seconds: int):
    if not 0 <= seconds <= 21600:
        return await fail(ctx, "❌ Seconds must be between 0 and 21600.")
    await ctx.channel.edit(slowmode_delay=seconds)
    await ctx.send(embed=notice(f"🐢 Slowmode set to **{seconds}s**." if seconds else "🐇 Slowmode disabled.", GREEN))


@bot.hybrid_command(name="lock", description="Lock this channel for @everyone")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def lock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=False)
    await ctx.send(embed=notice("🔒 Channel locked.", YELLOW))


@bot.hybrid_command(name="unlock", description="Unlock this channel for @everyone")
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
            ("money [user]", "Check your wallet", "Cüzdanını gösterir"),
            ("daily", "Claim your daily coins (once per 24h, capped)", "Günlük coinini al (24 saatte bir, sınırlı)"),
            ("give <user> <amount>", "Send coins to another user", "Başka bir kullanıcıya coin gönder"),
            ("level [user]", "Show level and XP progress", "Seviye ve XP durumunu gösterir"),
            ("leaderboard", "Top 10 richest users", "En zengin 10 kullanıcı"),
        ],
    },
    "games": {
        "emoji": "🎮", "en": "Games", "tr": "Oyunlar",
        "cmds": [
            ("cf <bet> [h/t]", "Flip a coin, double your bet", "Yazı tura at, bahsini ikiye katla"),
            ("slot <bet>", "Spin the slot machine", "Slot makinesini çevir"),
            ("bj <bet>", "Blackjack: react 👊 to hit, 🛑 to stand", "Blackjack: 👊 kart çek, 🛑 dur"),
        ],
    },
    "moderation": {
        "emoji": "🛡️", "en": "Moderation", "tr": "Moderasyon",
        "cmds": [
            ("kick <user> [reason]", "Kick a member", "Üyeyi sunucudan atar"),
            ("ban <user> [reason]", "Ban a member", "Üyeyi yasaklar"),
            ("unban <user id>", "Unban a user", "Yasağı kaldırır"),
            ("timeout <user> <minutes>", "Timeout a member", "Üyeyi susturur"),
            ("untimeout <user>", "Remove a timeout", "Susturmayı kaldırır"),
            ("purge <1-100>", "Delete recent messages", "Son mesajları siler"),
            ("warn <user> [reason]", "Warn a member", "Üyeyi uyarır"),
            ("warnings <user>", "Show a member's warnings", "Üyenin uyarılarını gösterir"),
            ("clearwarns <user>", "Clear a member's warnings", "Üyenin uyarılarını temizler"),
            ("slowmode <seconds>", "Set channel slowmode", "Kanal yavaş modunu ayarlar"),
            ("lock / unlock", "Lock or unlock the channel", "Kanalı kilitler / açar"),
        ],
    },
    "owner": {
        "emoji": "👑", "en": "Owner", "tr": "Sahip",
        "cmds": [
            ("addmoney <user> <amount>", "Add any amount of coins", "İstediğin miktarda coin ekler"),
            ("removemoney <user> <amount>", "Remove coins", "Coin siler"),
            ("setmoney <user> <amount>", "Set a user's balance", "Kullanıcının bakiyesini ayarlar"),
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
            e.description = "\n".join(
                f"**`asc {c[0]}`**\n└ {c[1] if en else c[2]}" for c in data["cmds"]
            )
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


@bot.hybrid_command(name="help", aliases=["commands"], description="Show the command list (English / Türkçe)")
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
    bot.run(TOKEN)
