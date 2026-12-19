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
FOOTER = "Arthur Leywin"

# ───────────────────────── KEEP-ALIVE (Render) ─────────────────────────
app = Flask(__name__)


@app.route("/")
def home():
    return "Arthur Leywin bot is running"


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
        u.setdefault("inventory", {})
        u.setdefault("buffs", {})
        u.setdefault("guild_points", 0)
        u.setdefault("hunts_won", 0)
        u.setdefault("hunts_total", 0)
        u.setdefault("duel_wins", 0)
        u.setdefault("duel_losses", 0)
        u.setdefault("duel_draws", 0)
        return u


store = Store()
store.load_local()


def fmt(n: int) -> str:
    return f"{n:,}"


def gold_icon() -> str:
    """Betting currency icon: upload an emoji named  gold_coin  (Developer Portal -> Emojis) to replace the default 🪙."""
    return APP_EMOJIS.get("gold_coin", "🪙")


def gold(n: int, sign: str = "") -> str:
    """Money is shown in TBATE's currency: gold coins (100 copper = 1 silver, 100 silver = 1 gold)."""
    return f"{gold_icon()} **{sign}{fmt(n)}** gold"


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
    e = card(member, f"{member.display_name} broke through!", color=GOLD, footer="Levels")
    e.description = (
        f"## ✨ Level {old_level}  ➜  **Level {u['level']}**\n"
        f"{member.mention}, your mana surges. Keep growing stronger!"
    )
    e.add_field(name="🎁 Reward", value=f"{gold(reward, '+')}")
    e.add_field(name="💰 Balance", value=f"{gold(u['balance'])}")
    e.add_field(name="🎯 Next reward", value=f"{gold_icon()} {fmt(level_reward(u['level'] + 1))} gold")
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
        return None, f"❌ Max bet is {gold(MAX_BET)}."
    if bet > u["balance"]:
        return None, f"❌ You only have {gold(u['balance'])}."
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


def enforce_owner_stats():
    """All of the owner's real stats are always maxed (checked every minute)."""
    if not OWNER_ID or not store.loaded:
        return
    u = store.user(OWNER_ID)
    before = repr(u)
    if u["level"] < 100:
        u["level"], u["xp"] = 100, 0
    others = [d.get("balance", 0) for k, d in store.data["users"].items() if k != str(OWNER_ID)]
    u["balance"] = max(u["balance"], max(others, default=0) + 1)   # always the richest
    u["streak"] = max(u["streak"], 365)
    u["guild_points"] = max(u["guild_points"], GUILD_RANKS[-1][1])  # SS-class adventurer
    u["hunts_total"] = max(u["hunts_total"], u["hunts_won"], 999)
    u["hunts_won"] = u["hunts_total"]                              # never lost a hunt
    u["duel_wins"] = max(u["duel_wins"], 999)
    u["duel_losses"] = u["duel_draws"] = 0                         # never lost a duel
    if repr(u) != before:
        store.touch()


@tasks.loop(minutes=1)
async def backup_loop():
    enforce_owner_stats()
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
    if not boss_loop.is_running():
        boss_loop.start()
    await bot.change_presence(activity=discord.Game(name="The Beginning After the End • asc help"))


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
    e = card(member, f"{member.display_name}'s Gold Pouch", color=BRAND_COLOR, footer="Wallet")
    e.description = f"## {gold_icon()} {fmt(u['balance'])} gold"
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
    e = card(ctx.author, "Adventurers' Guild reward", color=GREEN, footer="Daily")
    e.description = f"## 🎁 {gold_icon()} +{fmt(amount)} gold\n{ctx.author.mention}, the guild paid out your daily mission reward!"
    e.add_field(name="💰 Balance", value=f"{gold(u['balance'])}")
    e.add_field(name="🔥 Mission streak", value=f"**{u['streak']}** day(s)")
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
        return await fail(ctx, f"❌ You only have {gold(sender['balance'])}.")
    receiver = store.user(member.id)
    sender["balance"] -= value
    receiver["balance"] += value
    store.touch()
    e = card(ctx.author, "Gold handed over", color=GREEN, footer="Transfer", thumb=False)
    e.set_thumbnail(url=member.display_avatar.url)
    e.description = f"## 💸 {gold_icon()} {fmt(value)} gold\n{ctx.author.mention} ➜ {member.mention}"
    e.add_field(name=f"{ctx.author.display_name}", value=f"{gold_icon()} {fmt(sender['balance'])} gold")
    e.add_field(name=f"{member.display_name}", value=f"{gold_icon()} {fmt(receiver['balance'])} gold")
    await ctx.send(embed=e)


@multi("level", ["rank", "lvl"], "Show your level and XP")
async def level(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    need = xp_needed(u["level"])
    e = card(member, f"{member.display_name}'s Mana Core", color=BRAND_COLOR, footer="Levels")
    e.description = f"## 🏅 Level {u['level']}"
    e.add_field(name="✨ XP", value=f"**{fmt(u['xp'])}** / {fmt(need)}")
    e.add_field(name="🎯 Next reward", value=f"{gold_icon()} {fmt(level_reward(u['level'] + 1))} gold")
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
        lines.append(f"{prefix} <@{uid}> • Lv **{d.get('level', 0)}** — {gold(d.get('balance', 0))}")
    e = card(ctx.author, "Richest of Dicathen", "\n".join(lines) or "Nobody here yet.", color=GOLD, footer="Leaderboard", thumb=False)
    if ctx.guild and ctx.guild.icon:
        e.set_thumbnail(url=ctx.guild.icon.url)
    await ctx.send(embed=e)


# ───────────────────────── GAMES (OwO style, animated) ─────────────────────────
def safe_name(member) -> str:
    return discord.utils.escape_markdown(member.display_name)


WIN_LINES = [
    "and the Beast Glades smiled on you: {amt}!! 🎉",
    "and Sylvie's luck is with you! +{amt} ✨",
    "and you struck gold in the Relictombs: {amt} 💸",
    "and a Dicathen merchant hands over {amt} 🤑",
    "and a Lance would be proud, +{amt} 🔥",
]
LOSE_LINES = [
    "and a mana beast ran off with {amt}... 💀",
    "and the Scythes of Alacrya took {amt} 🕯️",
    "and Agrona's tax collectors seized {amt} 👁️",
    "and the Relictombs swallowed {amt} 🌑",
    "and the guild keeps {amt} for repairs 🏦",
]
REFUND_LINES = [
    "and the guild returned your {amt} 🤝",
    "and Sylvie nudged your {amt} back to you 🐉",
    "and nothing lost, nothing gained ({amt}) 😅",
]


def pick(lines, amount: int) -> str:
    return random.choice(lines).format(amt=gold(amount))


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

        head = f"**{safe_name(ctx.author)}** spent {gold(amount)} and chose **{side}**\nThe coin spins... "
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
        text += f"\n-# 💸 Payout {gold_icon()} {fmt(payout)} gold" + (f" (x{mult})" if mult else "") + f"  •  💰 Balance {gold_icon()} {fmt(balance)} gold"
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

        spinning = f"**{name}** bet {gold(amount)} • *spinning...*"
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
        final = f"**{name}** bet {gold(amount)} {result}"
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
    e.add_field(name="💰 Bet", value=f"{gold_icon()} {fmt(bet)} gold")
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
    e.description = (
        "## 🗡️ Arthur Leywin\n"
        "The reborn king of *The Beginning After the End*, starting over in a world of mana and magic."
    )
    e.add_field(name="🐉 Companion", value="Sylvie")
    e.add_field(name="🏡 Family", value="Reynolds, Alice & Ellie")
    e.add_field(name="🌍 Home", value="Dicathen")
    e.add_field(name="📖 Did you know?", value=random.choice(ARTHUR_FACTS), inline=False)
    e.set_footer(text=f"{FOOTER} • Try asc train, asc sylvie, asc power")
    img = await resolve_image(CHARACTER_IMAGES.get("Arthur Leywin"))
    if img:
        e.set_image(url=img)  # big picture at the bottom, like the timeline
    else:
        e.set_thumbnail(url=bot.user.display_avatar.url)
    await ctx.send(embed=e)


@multi("train", ["tr"], "Train like Arthur to earn gold and XP")
async def train(ctx):
    u = store.user(ctx.author.id)
    now = time.time()
    left = u["last_train"] + TRAIN_COOLDOWN - now
    if left > 0:
        m, sec = divmod(math.ceil(left), 60)
        return await cooldown_reply(ctx, f"🗡️ You're still recovering. Train again in **{m}m {sec}s**.")
    coins = random.randint(100, 400)
    xp = random.randint(20, 50)
    doubled = u["buffs"].pop("weights", False)  # Training Weights: double rewards
    if doubled:
        coins, xp = coins * 2, xp * 2
    u["last_train"] = now
    u["balance"] += coins
    u["guild_points"] += 1
    old_rank = guild_rank(u["guild_points"] - 1)[0]
    old_level, bonus = grant_xp(u, xp)
    store.touch()
    e = card(ctx.author, "Training complete", color=ARTHUR_COLOR, footer="Training")
    e.description = f"## 🗡️ {random.choice(TRAIN_SCENES)}" + ("\n🏋️ **Training Weights** doubled your rewards!" if doubled else "")
    e.add_field(name="🪙 Earned", value=f"{gold(coins, '+')}")
    e.add_field(name="✨ XP", value=f"**+{xp}**")
    e.add_field(name="🪪 Guild points", value="**+1**")
    e.add_field(name="⏭️ Next training", value=f"<t:{int(now + TRAIN_COOLDOWN)}:R>")
    await ctx.send(embed=e)
    if u["level"] > old_level:
        await ctx.send(embed=level_up_embed(ctx.author, old_level, u, bonus))
    new_rank = guild_rank(u["guild_points"])[0]
    if new_rank > old_rank:
        await ctx.send(embed=rank_up_embed(ctx.author, new_rank))


@multi("sylvie", [], "Spend a moment with Sylvie")
async def sylvie(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    e = discord.Embed(color=0x74B9FF, description=random.choice(SYLVIE_LINES).format(u=f"**{member.display_name}**"))
    e.set_author(name="Sylvie", icon_url=bot.user.display_avatar.url)
    img = await resolve_image(CHARACTER_IMAGES.get("Sylvie"))
    if img:
        e.set_image(url=img)  # Sylvie's picture at the bottom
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
HUNT_PLACES = ["the Beast Glades", "a misty mana forest", "an old ruined outpost", "a quiet mountain pass", "a Djinn dungeon"]

# Mana beast classes in TBATE: E, D, C, B, A, AA, S (SS also exists but is almost never seen).
# class: (icon, spawn weight, coin range, xp range, beast names)  — names are from the TBATE wiki
BEAST_CLASSES = {
    "E": ("⚪", 25, (40, 90), (5, 10), ["Snarler", "Fanged Bull"]),
    "D": ("🟤", 24, (80, 160), (8, 15), ["Skitter"]),
    "C": ("🟢", 18, (150, 300), (12, 22), ["wild C-class beast"]),
    "B": ("🔵", 14, (300, 550), (20, 35), ["Sonic Hawk", "Widow Queen", "Black-fanged Wolf"]),
    "A": ("🟣", 10, (600, 1000), (35, 55), ["Silver Coat Bear", "World Lion"]),
    "AA": ("🟠", 6, (1100, 1800), (55, 80), ["Shadow Panther", "Hades Serpent"]),
    "S": ("🔴", 3, (2000, 3500), (90, 150), ["Elderwood Guardian", "Phoenix Wrym", "Ravager", "Iron Hydrax", "Midnight Grizzly"]),
}
BEAST_ORDER = list(BEAST_CLASSES)  # weakest to strongest


def hunt_win_chance(beast_class: str, level: int) -> float:
    """Stronger beasts are harder to beat; a higher level helps. Always between 10% and 95%."""
    idx = BEAST_ORDER.index(beast_class)
    return max(0.10, min(0.95, 0.95 - 0.13 * idx + level * 0.008))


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
# Arthur's abilities (names from the TBATE wiki, short descriptions in my own words)
# (name, icon, description, power range, spawn weight, tag)   tag = "" for normal skills, or the godrune type
SPELLS = [
    ("Burst Step", "💨", "A burst of speed built on the Thyestes art Mirage Walk.", (40, 120), 18, ""),
    ("Burst Blade", "🌪️", "A single wind slash launched from the blade.", (80, 200), 16, ""),
    ("Burst Strike", "👊", "An aether-powered punch almost too fast to see.", (120, 260), 13, ""),
    ("King's Gambit", "♟️", "Split the mind into several thoughts at once.", (100, 250), 9, ""),
    ("Realmheart", "👁️", "A Vivum godrune: see mana and aether, and bend mana with aether.", (100, 220), 9, "🔶 Godrune • Vivum"),
    ("Spatium Godrune", "🌌", "A Spatium godrune: feel, sense and manipulate the space around him.", (150, 300), 7, "🔶 Godrune • Spatium"),
    ("God Step", "🌀", "A Spatium godrune: move almost instantly along aetheric paths.", (200, 400), 7, "🔶 Godrune • Spatium"),
    ("Aroa's Requiem", "⏪", "An Aevum godrune: turn back time on inorganic objects and repair them.", (150, 350), 5, "🔶 Godrune • Aevum"),
    ("Aetheric God Step Sword", "⚔️", "A blade that appears right beside the opponent through God Step.", (300, 550), 5, ""),
    ("Gauntlet Form", "🥊", "Regis slips into his hand and focuses the aether of his core into his fist.", (300, 550), 4, ""),
    ("Destruction", "🔥", "A Vivum godrune of fire and destruction, held jointly with Regis.", (350, 600), 3, "🔶 Godrune • Vivum"),
    ("Sword of Destruction", "🗡️", "Regis enters the aether sword and the blade burns in dark violet flames.", (450, 700), 2, "🔶 Godrune • Vivum"),
    ("Static Void", "⏳", "Freeze time around the target.", (500, 800), 2, ""),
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
# The bot owner is handled separately: see OWNER_POOL below.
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


# The owner only ever gets one of these characters. The numbers are percentages-like weights (they don't have to add up to 100).
OWNER_POOL = {
    "Arthur Leywin": 30,
    "Sylvie": 18,
    "Agrona Vritra": 14,
    "Kezess Indrath": 12,
    "Seris Vritra": 10,
    "Caera Denoir": 10,
    "Varay Aurae": 6,
}


def character_weights(owner_odds: bool):
    if owner_odds:
        return [OWNER_POOL.get(c[0], 0) for c in CHARACTERS]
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


def local_picture(ref: Optional[str]):
    """Turn a 'file:name.jpg' reference into (discord.File, attachment url), looking in images/ first, then next to bot.py."""
    if not ref or not ref.startswith("file:"):
        return None, None
    base = os.path.dirname(os.path.abspath(__file__))
    name = ref[5:]
    path = next((c for c in (os.path.join(base, name), os.path.join(base, os.path.basename(name))) if os.path.exists(c)), None)
    if not path:
        return None, None
    f = discord.File(path, filename=os.path.basename(path))
    return f, f"attachment://{f.filename}"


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
    "a courier who never once got lost", "a lighthouse keeper afraid of the sea",
    "a street chef whose stall always sold out", "a retired mercenary who only took easy jobs",
    "a monk who kept breaking his vow of silence", "a tax collector everyone avoided",
    "a stable hand who was secretly a great rider", "a mapmaker who could not read maps",
]
BIRTHPLACES = [
    "a quiet village in the Kingdom of Sapin", "the busy streets of Xyrus City",
    "the elven forests of Elenoir", "the dwarven halls of Darv", "a border town of Dicathen",
    "a hidden corner of Alacrya",
]
DESTINIES = [  # what your second life could become
    "🗡️ Become a Lance, one of Dicathen's strongest defenders",
    "🎓 Graduate at the top of your class at Xyrus Academy",
    "🎭 Work as an adventurer under a secret alias",
    "🌿 Serve Elenoir as a ranger of the elven forests",
    "⛏️ Forge legendary weapons in the halls of Darv",
    "🕯️ Rise to become a Scythe of Alacrya",
    "🐲 Be taken in by an asura clan on Epheotus",
    "🌌 Earn the title of asura and found a clan of your own",
    "🐺 Bond with a mana beast and fight side by side",
    "🏡 Live a quiet life with your family, far from the war",
    "⚡ Awaken a rare mana core and shock the whole continent",
]
GREY_MEMORIES = [  # facts about King Grey's first life
    "You grew up an orphan in Etharia, in an orphanage beside your friends Nico and Cecilia.",
    "You trained relentlessly under Lady Vera until you were ready to fight for the throne.",
    "You became a master swordsman with reflexes few opponents could match.",
    "You won the crown and ruled as king, respected and feared, but alone.",
    "You died at 38 with a throne, plenty of power and nobody to share it with.",
    "You never once felt the warmth of a real family, and you promised to change that.",
]
KING_GREY_CHANCE = 0.05  # chance (per day) that your past life is King Grey, so you are reborn as Arthur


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


def duel_result(a: discord.Member, b: discord.Member, wager: int = 0) -> discord.Embed:
    ua, ub = store.user(a.id), store.user(b.id)
    sa = ua["level"] * 3 + random.randint(0, 60)
    sb = ub["level"] * 3 + random.randint(0, 60)
    arena = random.choice(DUEL_ARENAS)
    winner = None
    if abs(sa - sb) <= 3:
        ua["duel_draws"] += 1
        ub["duel_draws"] += 1
        verdict, color = "🤝 Neither mage yields. The duel ends in a draw, with mutual respect.", YELLOW
    else:
        winner, wu, lu = (a, ua, ub) if sa > sb else (b, ub, ua)
        wu["duel_wins"] += 1
        lu["duel_losses"] += 1
        if wager:
            lu["balance"] -= wager
            wu["balance"] += wager
        verdict = "🏆 " + random.choice(DUEL_FINISHERS).format(w=f"**{winner.display_name}**")
        color = GREEN
    store.touch()
    e = card(a, "Mana duel", color=color, footer="Duel", thumb=False)
    e.description = f"## ⚔️ {a.display_name}  vs  {b.display_name}\n📍 *{arena}*\n{random.choice(DUEL_OPENERS)}\n\n{verdict}"
    e.add_field(name=f"{a.display_name} • {power_tier(ua['level'])[0][2]} {power_tier(ua['level'])[0][1]}", value=f"💥 **{sa}**")
    e.add_field(name=f"{b.display_name} • {power_tier(ub['level'])[0][2]} {power_tier(ub['level'])[0][1]}", value=f"💥 **{sb}**")
    if wager:
        e.add_field(name="💰 Wager", value=(f"{gold(wager)} returned to both" if winner is None
                                            else f"{gold(wager)} won by **{winner.display_name}**"), inline=False)
    return e


class DuelRequestView(discord.ui.View):
    def __init__(self, challenger: discord.Member, target: discord.Member, wager: int = 0):
        super().__init__(timeout=45)
        self.challenger, self.target, self.wager, self.message = challenger, target, wager, None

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
        if self.wager and (store.user(self.challenger.id)["balance"] < self.wager
                           or store.user(self.target.id)["balance"] < self.wager):
            e = notice("⚠️ One of the fighters can no longer afford the wager. The duel is cancelled.", YELLOW)
            return await interaction.response.edit_message(content=None, embed=e, view=None)
        await interaction.response.edit_message(
            content=None, embed=duel_result(self.challenger, self.target, self.wager), view=None)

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


@multi("spar", ["duel"], "Challenge a member to a mana duel (optional gold wager)")
async def spar(ctx, member: discord.Member, bet: str = "0"):
    if member.bot or member.id == ctx.author.id:
        return await fail(ctx, "❌ Pick another member to duel.")
    mine, theirs = store.user(ctx.author.id), store.user(member.id)
    wager = parse_amount(bet, mine["balance"])
    if wager is None or wager < 0:
        return await fail(ctx, "❌ Enter a valid wager (e.g. `500`, `1k`) or leave it empty.")
    if wager > MAX_BET:
        return await fail(ctx, f"❌ Max wager is {gold(MAX_BET)}.")
    if wager > mine["balance"]:
        return await fail(ctx, f"❌ You only have {gold(mine['balance'])}.")
    if wager > theirs["balance"]:
        return await fail(ctx, f"❌ {member.display_name} only has {gold(theirs['balance'])}.")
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
        + (f"💰 Wager: {gold(wager)} each\n" if wager else "")
        + f"{member.mention}, do you accept? You have 45 seconds."
    )
    view = DuelRequestView(ctx.author, member, wager)
    view.message = await ctx.send(content=member.mention, embed=e, view=view)


@multi("duelstats", ["dstats"], "Show a member's duel record")
async def duelstats(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    w, l, d = u["duel_wins"], u["duel_losses"], u["duel_draws"]
    total = w + l + d
    e = card(member, f"{member.display_name}'s duel record", color=ARTHUR_COLOR, footer="Duel stats")
    e.description = f"## ⚔️ {w}W • {l}L • {d}D"
    e.add_field(name="🥊 Duels", value=f"**{total}**")
    e.add_field(name="📈 Win rate", value=f"**{(w / total * 100) if total else 0:.0f}%**")
    await ctx.send(embed=e)


@multi("duelboard", ["dlb"], "Top duelists by wins")
async def duelboard(ctx):
    top = sorted(store.data["users"].items(), key=lambda kv: kv[1].get("duel_wins", 0), reverse=True)
    top = [(uid, d) for uid, d in top if d.get("duel_wins", 0) > 0][:10]
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (uid, d) in enumerate(top):
        prefix = medals[i] if i < 3 else f"`{i + 1}.`"
        lines.append(f"{prefix} <@{uid}> — **{d.get('duel_wins', 0)}**W • {d.get('duel_losses', 0)}L • {d.get('duel_draws', 0)}D")
    e = card(ctx.author, "Top duelists", "\n".join(lines) or "No duels have been won yet.", color=GOLD, footer="Duel board", thumb=False)
    await ctx.send(embed=e)


@multi("hunt", [], "Hunt mana beasts: the higher the class, the bigger the reward")
async def hunt(ctx):
    u = store.user(ctx.author.id)
    now = time.time()
    left = u["last_hunt"] + HUNT_COOLDOWN - now
    if left > 0:
        m, sec = divmod(math.ceil(left), 60)
        return await cooldown_reply(ctx, f"🏹 The beasts are hiding. Hunt again in **{m}m {sec}s**.")
    u["last_hunt"] = now
    lure = u["buffs"].pop("lure", False)    # Beast Lure: stronger beasts are attracted
    charm = u["buffs"].pop("charm", False)  # Lucky Charm: +15% win chance
    weights = [BEAST_CLASSES[c][1] * (2.5 if lure and c in ("A", "AA", "S") else 1) for c in BEAST_ORDER]
    cls = random.choices(BEAST_ORDER, weights=weights)[0]
    icon, _, coin_range, xp_range, names = BEAST_CLASSES[cls]
    beast = random.choice(names)
    place = random.choice(HUNT_PLACES)
    old_rank = guild_rank(u["guild_points"])[0]
    rank_bonus = 0.02 * old_rank  # a higher guild rank helps against strong beasts
    chance = min(0.95, hunt_win_chance(cls, u["level"]) + rank_bonus + (0.15 if charm else 0))
    won = random.random() < chance
    u["hunts_total"] += 1
    points = 0
    if won:
        coins = int(random.randint(*coin_range) * HUNT_COIN_SCALE)
        xp = random.randint(*xp_range)
        points = GUILD_POINTS[cls]
        u["guild_points"] += points
        u["hunts_won"] += 1
        inv = u["inventory"]
        inv[f"core_{cls}"] = inv.get(f"core_{cls}", 0) + 1
        color = GREEN if cls not in ("AA", "S") else GOLD
        text = f"You defeated a **{cls}-class {beast}** and claimed its beast core!"
    else:
        coins, xp = 0, max(2, xp_range[0] // 3)
        color = RED
        text = f"A **{cls}-class {beast}** was too strong. You escaped with your life, but empty-handed."
    u["balance"] += coins
    old_level, bonus = grant_xp(u, xp)
    store.touch()
    e = card(ctx.author, f"Hunt in {place}", color=color, footer="Hunt")
    e.description = f"## 🏹 {text}"
    e.add_field(name="📊 Beast class", value=f"{icon} **{cls}**")
    bonus_note = f" (rank +{rank_bonus:.0%})" if rank_bonus else ""
    e.add_field(name="⚔️ Win chance", value=f"**{chance:.0%}**{bonus_note}")
    e.add_field(name="🔮 Beast core", value=f"{cls}-class (sell it with `asc sell`)" if won else "None")
    e.add_field(name="🪙 Earned", value=f"{gold(coins, '+')}")
    e.add_field(name="✨ XP", value=f"**+{xp}**")
    e.add_field(name="🪪 Guild points", value=f"**+{points}**")
    used = [n for n, flag in (("🍖 Beast Lure", lure), ("🍀 Lucky Charm", charm)) if flag]
    if used:
        e.add_field(name="🎒 Items used", value=", ".join(used), inline=False)
    e.add_field(name="⏭️ Next hunt", value=f"<t:{int(now + HUNT_COOLDOWN)}:R>")
    img = await resolve_image(BEAST_IMAGES.get(cls))
    if img:
        e.set_thumbnail(url=img)
    await ctx.send(embed=e)
    if u["level"] > old_level:
        await ctx.send(embed=level_up_embed(ctx.author, old_level, u, bonus))
    new_rank = guild_rank(u["guild_points"])[0]
    if new_rank > old_rank:
        await ctx.send(embed=rank_up_embed(ctx.author, new_rank))


@multi("advice", ["wisdom"], "Get a piece of advice Arthur would give")
async def advice(ctx):
    e = discord.Embed(color=ARTHUR_COLOR, description=f"## 💭 {random.choice(ADVICE_LINES)}")
    e.set_author(name="Arthur's advice", icon_url=bot.user.display_avatar.url)
    e.set_footer(text=f"{FOOTER} • Fan-made words")
    await ctx.send(embed=e)


@multi("spell", ["cast"], "Cast one of Arthur's abilities")
async def spell(ctx):
    name, icon, desc, power_range, _, tag = random.choices(SPELLS, weights=[sp[4] for sp in SPELLS])[0]
    power = random.randint(*power_range)
    crit = random.random() < 0.15
    if crit:
        power *= 2
    e = card(ctx.author, f"{ctx.author.display_name} uses an ability", color=0xE17055 if crit else ARTHUR_COLOR, footer="Arthur's abilities")
    e.description = f"## {icon} {name}\n{desc}" + (f"\n**{tag}**" if tag else "") + ("\n💥 **Critical hit!**" if crit else "")
    e.add_field(name="⚡ Power", value=f"**{fmt(power)}**")
    await ctx.send(embed=e)


# ── Arthur's godrunes, all gained with his aether core ──
RUNES = [  # (name, icon, aether type, how he got it / what it does)
    ("God Step", "🌀", "Spatium", "An evolution of Burst Step, unlocked after his fight against the First Djinn Remnant. He moves almost instantly along aetheric paths, even through solid surfaces."),
    ("Spatium Godrune", "🌌", "Spatium", "Lets him feel, sense and manipulate the space around him."),
    ("Aroa's Requiem", "⏪", "Aevum", "Found in the first keystone from the Djinn, studied in the Mirror Room. It turns back time on inorganic objects and repairs them."),
    ("Realmheart", "👁️", "Vivum", "Taken from the second keystone during the fight against the Wraiths. It lets him see mana and aether and bend mana with aether, with purple runes glowing under his eyes and on his arms."),
    ("Destruction", "🔥", "Vivum", "Unlocked while escaping one of the four ancient ruins. It turns his will into fire and destruction, and is volatile, so Regis holds part of it."),
]


# ════════════════ RUNE IMAGES (you fill these in, same method as CHARACTER_IMAGES) ════════════════
# Paste a "Copy Message Link" link (or a direct image link) between the quotes. Order of the 5 runes:
RUNES_IMAGE = "https://discord.com/channels/1571544485182181500/1581318580484444311/1582289775614894133"  # ← the ONE picture for all runes (shown on the overview card). Paste its "Copy Message Link" link here.

# Optional: separate pictures for each rune page (leave all empty if you only use the single picture above)
RUNE_IMAGES = {
    "God Step": "",          # 1
    "Spatium Godrune": "",   # 2
    "Aroa's Requiem": "",    # 3
    "Realmheart": "",        # 4
    "Destruction": "",       # 5
}


def runes_overview_embed(image_url: Optional[str] = None) -> discord.Embed:
    e = discord.Embed(color=ARTHUR_COLOR, timestamp=discord.utils.utcnow())
    e.set_author(name="Arthur Leywin • Godrunes", icon_url=bot.user.display_avatar.url)
    e.description = "## 🔶 Godrunes\nRunes Arthur gained after forging his **aether core**. Pick one below to see it up close."
    for name, icon, kind, text in RUNES:
        e.add_field(name=f"{icon} {name} • {kind}", value=text, inline=False)
    e.add_field(name="⚔️ Combined techniques",
                value="**Aetheric God Step Sword**: a blade that appears beside the opponent through God Step.\n"
                      "**Sword of Destruction**: Regis enters the aether sword and the Destruction rune wraps it in dark violet flames.",
                inline=False)
    e.set_footer(text=f"{FOOTER} • Fan summary")
    if image_url:
        e.set_image(url=image_url)
    return e


async def runes_overview_async() -> discord.Embed:
    return runes_overview_embed(await resolve_image(RUNES_IMAGE))


async def rune_embed(i: int) -> discord.Embed:
    name, icon, kind, text = RUNES[i]
    e = discord.Embed(title=f"{icon} {name}", description=text, color=ARTHUR_COLOR)
    e.add_field(name="🔶 Aether type", value=kind)
    e.set_author(name="Arthur Leywin • Godrunes", icon_url=bot.user.display_avatar.url)
    e.set_footer(text=f"Rune {i + 1}/{len(RUNES)} • Fan summary")
    img = await resolve_image(RUNE_IMAGES.get(name))
    if img:
        e.set_image(url=img)
    return e


class RunesView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=180)
        self.author_id, self.message = author_id, None
        select = discord.ui.Select(
            placeholder="🔶 Choose a rune",
            options=[discord.SelectOption(label="Overview", value="all", emoji="📜")] +
                    [discord.SelectOption(label=r[0], value=str(k), emoji=r[1]) for k, r in enumerate(RUNES)],
        )
        select.callback = self.on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run `/runes` yourself to use this menu.", ephemeral=True)
            return False
        return True

    async def on_select(self, interaction: discord.Interaction):
        v = interaction.data["values"][0]
        e = await runes_overview_async() if v == "all" else await rune_embed(int(v))
        await interaction.response.edit_message(embed=e, view=self)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


@multi("runes", ["godrunes"], "All the godrunes Arthur gained with his aether core")
async def runes(ctx):
    view = RunesView(ctx.author.id)
    view.message = await ctx.send(embed=await runes_overview_async(), view=view)


async def daily_character(member):
    """The character of the day for a member (same result all day). Returns (character tuple, normal chance)."""
    is_owner = member.id == OWNER_ID or await bot.is_owner(member)
    weights = character_weights(owner_odds=is_owner)
    # everybody gets one fixed result per day (the day changes at midnight, Turkey time)
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3))).date()
    rng = random.Random(f"{member.id}:{today}")
    pick_i = rng.choices(range(len(CHARACTERS)), weights=weights)[0]
    normal = character_weights(owner_odds=False)  # the card always shows the normal odds, so the owner's reversed odds stay hidden
    return CHARACTERS[pick_i], normal[pick_i] / sum(normal)


@multi("character", ["who"], "Find out which character you are")
async def character(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    (name, icon, faction, trait), chance = await daily_character(member)
    e = card(member, f"{member.display_name} is...", color=ARTHUR_COLOR, footer="Character")
    e.description = f"## {icon} {name}\n**{faction}** • {trait}"
    e.add_field(name="🎲 Chance", value=f"{chance:.1%} • {rarity_label(chance)}")
    e.set_footer(text=f"{FOOTER} • Character • Changes every day")
    img = await resolve_image(CHARACTER_IMAGES.get(name))
    if img:
        e.set_thumbnail(url=None)  # no small avatar, the big character picture goes at the bottom
        e.set_image(url=img)
    await ctx.send(embed=e)


@multi("reborn", [], "See your past life and your new life (changes daily)")
async def reborn(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3))).date()
    rng = random.Random(f"{member.id}:reborn:{today}")  # one result per person per day
    (_, tier, icon), _ = power_tier(store.user(member.id)["level"])
    is_owner = member.id == OWNER_ID or await bot.is_owner(member)  # the owner is always reborn as King Grey
    if is_owner or rng.random() < KING_GREY_CHANCE:
        memories = rng.sample(GREY_MEMORIES, 2)
        e = card(member, f"{member.display_name}'s second life", color=GOLD, footer="Reborn • Changes every day")
        e.description = (
            "## 👑 King Grey  ➜  🗡️ Arthur Leywin\n"
            "You remember everything from your first life:\n"
            f"• {memories[0]}\n• {memories[1]}\n\n"
            "This time you wake up as **Arthur Leywin**, with a family, friends and a life worth protecting."
        )
        e.add_field(name="🌍 Past world", value="Etharia, a futuristic Earth")
        e.add_field(name="🏡 Reborn in", value="Ashber, Dicathen")
        e.add_field(name="🏅 Rank", value=f"{icon} {tier}")
        e.add_field(name="🎯 Destiny", value="🗡️ Become a Lance, then an asura and head of your own Leywin Clan", inline=False)
    else:
        past = rng.choice(PAST_LIVES)
        place = rng.choice(BIRTHPLACES)
        e = card(member, f"{member.display_name}'s second life", color=ARTHUR_COLOR, footer="Reborn • Changes every day")
        e.description = f"## ✨ Reborn!\nIn your past life you were **{past}**."
        e.add_field(name="🌍 Born in", value=place)
        e.add_field(name="🏅 Rank", value=f"{icon} {tier}")
        e.add_field(name="🎯 Destiny", value=rng.choice(DESTINIES), inline=False)
    await ctx.send(embed=e)


# ── Arthur's life timeline (fan summary, written in my own words) ──
ERAS = [
    {
        "name": "Before the isekai", "icon": "👑", "color": 0x95A5A6,
        "image": "https://discord.com/channels/1571544485182181500/1581318580484444311/1581320299738177537",  # ← ERA 1/7: Before the isekai  (paste its image link between the quotes)
        "text": "Born an orphan in **Etharia**, a futuristic Earth, **Grey** grew up in an orphanage beside his friends "
                "**Nico** and **Cecilia**. Years of relentless training made him a master swordsman and finally a **king**, "
                "but he died at 38 with power and respect, and no family to share them with.",
        "people": "Nico, Cecilia, Lady Vera", "mood": "Strong, but lonely",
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


# ───────────────────────── ADVENTURERS' GUILD, SHOP, BOSS, PROFILE ─────────────────────────
HUNT_COIN_SCALE = 0.7  # hunts also drop a beast core now, so the direct gold reward is a bit smaller
GUILD_POINTS = {"E": 1, "D": 2, "C": 3, "B": 5, "A": 8, "AA": 12, "S": 20}
CORE_PRICES = {"E": 25, "D": 50, "C": 100, "B": 200, "A": 400, "AA": 800, "S": 1600}

# Adventurers' Guild ranks: (class, points needed, card theme, icon). They match the seven guild card pictures.
GUILD_RANKS = [
    ("E", 0, "copper", "🟤"), ("D", 10, "copper", "🟤"), ("C", 30, "blue", "🔵"), ("B", 70, "blue", "🔵"),
    ("A", 150, "purple", "🟣"), ("S", 300, "purple", "🟣"), ("SS", 600, "purple", "🟣"),
]


def guild_rank(points: int):
    idx = max(i for i, r in enumerate(GUILD_RANKS) if points >= r[1])
    nxt = GUILD_RANKS[idx + 1] if idx + 1 < len(GUILD_RANKS) else None
    return idx, GUILD_RANKS[idx], nxt


def rank_up_embed(member, idx: int) -> discord.Embed:
    cls, _, colour, icon = GUILD_RANKS[idx]
    e = card(member, "Guild rank up!", color=GOLD, footer="Adventurers' Guild")
    e.description = f"## {icon} {cls}-class Adventurer\n{member.mention}, the guild upgrades your card to **{colour}**!"
    e.add_field(name="⚔️ Hunt bonus", value=f"**+{2 * idx}%** win chance")
    return e


# ── shop ──
SHOP_ITEMS = {
    "potion": {"name": "Mana Potion", "icon": "🧪", "price": 400, "desc": "Instantly resets your hunt and training cooldowns."},
    "lure": {"name": "Beast Lure", "icon": "🍖", "price": 600, "desc": "Your next hunt is far more likely to attract A, AA and S class beasts."},
    "charm": {"name": "Lucky Charm", "icon": "🍀", "price": 500, "desc": "+15% win chance on your next hunt."},
    "weights": {"name": "Training Weights", "icon": "🏋️", "price": 350, "desc": "Double gold and XP on your next training."},
}


def item_key(text: str) -> Optional[str]:
    t = text.lower().strip()
    if len(t) < 3:
        return None
    for k, v in SHOP_ITEMS.items():
        if t == k or t in v["name"].lower():
            return k
    return None


def core_class(text: str) -> Optional[str]:
    t = text.upper().replace("-CLASS", "").replace("CLASS", "").replace("CORE", "").strip()
    return t if t in BEAST_CLASSES else None


@multi("shop", [], "See what the guild shop sells")
async def shop(ctx):
    e = discord.Embed(color=ARTHUR_COLOR, timestamp=discord.utils.utcnow())
    e.set_author(name="Adventurers' Guild Shop", icon_url=bot.user.display_avatar.url)
    e.description = "## 🛒 Guild Shop\nSpend your gold on items that help your hunts and training."
    for k, v in SHOP_ITEMS.items():
        e.add_field(name=f"{v['icon']} {v['name']} • {gold(v['price'])}", value=f"{v['desc']}\n`asc buy {k}`", inline=False)
    e.set_footer(text=f"{FOOTER} • Sell beast cores with asc sell")
    file, url = local_picture(SHOP_IMAGE)
    if not file:
        url = await resolve_image(SHOP_IMAGE) if SHOP_IMAGE and not SHOP_IMAGE.startswith("file:") else None
    if url:
        e.set_image(url=url)
    await ctx.send(embed=e, file=file) if file else await ctx.send(embed=e)


@multi("buy", [], "Buy an item from the guild shop")
async def buy(ctx, item: str, amount: int = 1):
    key = item_key(item)
    if not key:
        return await fail(ctx, "❌ That item isn't sold here. Try `asc shop`.")
    if not 1 <= amount <= 20:
        return await fail(ctx, "❌ You can buy between 1 and 20 at a time.")
    v = SHOP_ITEMS[key]
    u = store.user(ctx.author.id)
    total = v["price"] * amount
    if total > u["balance"]:
        return await fail(ctx, f"❌ That costs {gold(total)}, but you only have {gold(u['balance'])}.")
    u["balance"] -= total
    u["inventory"][key] = u["inventory"].get(key, 0) + amount
    store.touch()
    e = card(ctx.author, "Purchase complete", color=GREEN, footer="Shop", thumb=False)
    e.description = f"## {v['icon']} {v['name']} ×{amount}\nPaid {gold(total)}. Use it with `asc use {key}`."
    e.add_field(name="💰 Balance", value=gold(u["balance"]))
    await ctx.send(embed=e)


@multi("inventory", ["inv", "bag"], "See your items and beast cores")
async def inventory(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    inv = u["inventory"]
    items = [f"{v['icon']} **{v['name']}** ×{inv[k]}" for k, v in SHOP_ITEMS.items() if inv.get(k, 0) > 0]
    cores, value = [], 0
    for cls in BEAST_ORDER:
        n = inv.get(f"core_{cls}", 0)
        if n > 0:
            value += n * CORE_PRICES[cls]
            cores.append(f"{BEAST_CLASSES[cls][0]} **{cls}-class core** ×{n} • {gold(CORE_PRICES[cls])} each")
    e = card(member, f"{member.display_name}'s inventory", color=ARTHUR_COLOR, footer="Inventory")
    e.description = "## 🎒 Inventory"
    e.add_field(name="🧪 Items", value="\n".join(items) or "None. Visit `asc shop`.", inline=False)
    e.add_field(name="🔮 Beast cores", value="\n".join(cores) or "None. Win a `hunt` to get one.", inline=False)
    if cores:
        e.add_field(name="💎 Core value", value=gold(value))
    active = [SHOP_ITEMS[k]["icon"] + " " + SHOP_ITEMS[k]["name"] for k in u["buffs"] if u["buffs"][k] and k in SHOP_ITEMS]
    if active:
        e.add_field(name="✨ Active", value=", ".join(active), inline=False)
    await ctx.send(embed=e)


@multi("sell", [], "Sell beast cores for gold (e.g. `sell S`, `sell all`)")
async def sell(ctx, what: str = "all", amount: str = "all"):
    u = store.user(ctx.author.id)
    inv = u["inventory"]
    if what.lower() == "all":
        targets = [(cls, inv.get(f"core_{cls}", 0)) for cls in BEAST_ORDER if inv.get(f"core_{cls}", 0) > 0]
    else:
        cls = core_class(what)
        if not cls:
            return await fail(ctx, "❌ Say which core to sell, like `asc sell S`, `asc sell B 2` or `asc sell all`.")
        have = inv.get(f"core_{cls}", 0)
        if have <= 0:
            return await fail(ctx, f"❌ You have no {cls}-class cores.")
        if amount.lower() == "all":
            n = have
        else:
            try:
                n = int(amount)
            except ValueError:
                return await fail(ctx, "❌ The amount must be a number or `all`.")
            if not 1 <= n <= have:
                return await fail(ctx, f"❌ You only have {have} {cls}-class core(s).")
        targets = [(cls, n)]
    if not targets:
        return await fail(ctx, "❌ You have no beast cores to sell.")
    total, lines = 0, []
    for cls, n in targets:
        inv[f"core_{cls}"] = inv.get(f"core_{cls}", 0) - n
        if inv[f"core_{cls}"] <= 0:
            inv.pop(f"core_{cls}", None)
        earned = n * CORE_PRICES[cls]
        total += earned
        lines.append(f"{BEAST_CLASSES[cls][0]} {cls}-class core ×{n}: {gold(earned)}")
    u["balance"] += total
    store.touch()
    e = card(ctx.author, "Cores sold", color=GREEN, footer="Shop", thumb=False)
    e.description = f"## 💎 {gold(total, '+')}\n" + "\n".join(lines)
    e.add_field(name="💰 Balance", value=gold(u["balance"]))
    await ctx.send(embed=e)


@multi("use", [], "Use an item from your inventory")
async def use(ctx, *, item: str):
    key = item_key(item)
    if not key:
        return await fail(ctx, "❌ I don't know that item. Check `asc inventory`.")
    u = store.user(ctx.author.id)
    v = SHOP_ITEMS[key]
    if u["inventory"].get(key, 0) <= 0:
        return await fail(ctx, f"❌ You don't have a {v['name']}. Buy one with `asc buy {key}`.")
    if key == "potion":
        u["last_hunt"] = 0
        u["last_train"] = 0
        text = "Your hunt and training cooldowns are reset. Go get stronger!"
    else:
        if u["buffs"].get(key):
            return await fail(ctx, f"❌ Your {v['name']} is already active.")
        u["buffs"][key] = True
        text = {"lure": "Your next hunt will attract stronger beasts.",
                "charm": "Your next hunt has +15% win chance.",
                "weights": "Your next training gives double rewards."}[key]
    u["inventory"][key] -= 1
    if u["inventory"][key] <= 0:
        u["inventory"].pop(key, None)
    store.touch()
    e = card(ctx.author, "Item used", color=ARTHUR_COLOR, footer="Inventory", thumb=False)
    e.description = f"## {v['icon']} {v['name']}\n{text}"
    await ctx.send(embed=e)


# ── guild card ──
@multi("guild", ["gr"], "Show your Adventurers' Guild card")
async def guild(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    idx, (cls, need, colour, icon), nxt = guild_rank(u["guild_points"])
    e = card(member, f"{member.display_name}'s guild card", color=GOLD if idx >= 5 else ARTHUR_COLOR, footer="Adventurers' Guild")
    e.description = f"## {icon} {cls}-class Adventurer\n*{colour.capitalize()} card*"
    e.add_field(name="🪪 Guild points", value=f"**{u['guild_points']}**")
    e.add_field(name="⚔️ Hunt bonus", value=f"**+{2 * idx}%** win chance")
    e.add_field(name="🏹 Hunts won", value=f"**{u['hunts_won']}/{u['hunts_total']}**")
    if nxt:
        span = nxt[1] - need
        e.add_field(name=f"📈 Next: {nxt[3]} {nxt[0]}-class", value=f"{progress_bar(u['guild_points'] - need, span)}  `{u['guild_points']}/{nxt[1]}`", inline=False)
    else:
        e.add_field(name="🏆 Status", value="Top rank reached!", inline=False)
    ref = GUILD_IMAGES.get(cls)
    file, url = local_picture(ref)
    if not file:
        url = await resolve_image(ref) if ref and not ref.startswith("file:") else None
    if url:
        e.set_thumbnail(url=None)
        e.set_image(url=url)
    await ctx.send(embed=e, file=file) if file else await ctx.send(embed=e)


# ── server boss ──
BOSS_CHANNEL_ID = int(os.getenv("BOSS_CHANNEL_ID", "1583231158592995348"))  # channel where bosses appear on their own
BOSS_DURATION = 3600       # a boss stays for one hour
BOSS_HP = 15000
BOSS_POOL = 20000          # gold shared by everyone who hit the boss, by damage dealt
BOSS_ATTACK_COOLDOWN = 300
BOSS_NAMES = BEAST_CLASSES["S"][4]
BOSS: Optional[dict] = None
BOSS_LAST: dict = {}


def boss_embed(title: str = "S-class boss") -> discord.Embed:
    b = BOSS
    e = discord.Embed(color=0xC0392B, timestamp=discord.utils.utcnow())
    e.set_author(name=title, icon_url=bot.user.display_avatar.url)
    e.description = f"## 🔴 {b['name']}\n{progress_bar(max(0, b['hp']), b['max'], 16)}  `{fmt(max(0, b['hp']))} / {fmt(b['max'])} HP`"
    e.add_field(name="⏳ Leaves", value=f"<t:{int(b['ends'])}:R>")
    e.add_field(name="💰 Prize pool", value=gold(BOSS_POOL))
    top = sorted(b["dmg"].items(), key=lambda kv: kv[1], reverse=True)[:3]
    if top:
        e.add_field(name="🏆 Top damage", value="\n".join(f"<@{uid}> — **{fmt(d)}**" for uid, d in top), inline=False)
    e.set_footer(text=f"{FOOTER} • Attack with asc attack")
    return e


async def boss_embed_full(title: str = "S-class boss") -> discord.Embed:
    e = boss_embed(title)
    img = await resolve_image(BOSS_IMAGES.get(BOSS["name"]))
    if img:
        e.set_image(url=img)
    return e


async def end_boss(victory: bool):
    global BOSS
    b, BOSS = BOSS, None
    if not b:
        return
    channel = bot.get_channel(b["channel"])
    if victory:
        total = sum(b["dmg"].values()) or 1
        lines = []
        for uid, d in sorted(b["dmg"].items(), key=lambda kv: kv[1], reverse=True):
            reward = max(100, int(BOSS_POOL * d / total))
            u = store.user(uid)
            u["balance"] += reward
            u["guild_points"] += 15
            lines.append(f"<@{uid}> — {fmt(d)} dmg → {gold(reward)}")
        store.touch()
        e = discord.Embed(color=GOLD, title=f"🏆 {b['name']} has been defeated!",
                          description="\n".join(lines[:20]) + "\n\n🪪 Everyone who fought earned **+15** guild points.")
    else:
        e = discord.Embed(color=RED, title=f"💨 {b['name']} escaped!",
                          description="Nobody dealt enough damage in time. The beast vanished into the Beast Glades.")
    if channel:
        try:
            await channel.send(embed=e)
        except discord.HTTPException:
            pass


async def spawn_boss(channel) -> bool:
    global BOSS
    if BOSS:
        return False
    BOSS = {"name": random.choice(BOSS_NAMES), "hp": BOSS_HP, "max": BOSS_HP,
            "ends": time.time() + BOSS_DURATION, "dmg": {}, "channel": channel.id}
    e = await boss_embed_full("⚠️ An S-class beast appears!")
    try:
        await channel.send(embed=e)
    except discord.HTTPException:
        pass
    return True


@tasks.loop(minutes=30)
async def boss_loop():
    if not store.loaded or not BOSS_CHANNEL_ID:
        return
    if BOSS and time.time() > BOSS["ends"]:
        await end_boss(False)
    if BOSS is None and random.random() < 0.3:
        channel = bot.get_channel(BOSS_CHANNEL_ID)
        if channel:
            await spawn_boss(channel)


@multi("boss", [], "See the current server boss")
async def boss(ctx):
    if BOSS and time.time() > BOSS["ends"]:
        await end_boss(False)
    if not BOSS:
        return await ctx.send(embed=notice("🔴 No S-class beast is around right now. Keep an eye on the channel!", YELLOW))
    await ctx.send(embed=await boss_embed_full())


@multi("attack", ["atk"], "Attack the server boss")
async def attack(ctx):
    if BOSS and time.time() > BOSS["ends"]:
        await end_boss(False)
    if not BOSS:
        return await fail(ctx, "⚔️ There is no boss to attack right now.")
    uid = ctx.author.id
    left = BOSS_LAST.get(uid, 0) + BOSS_ATTACK_COOLDOWN - time.time()
    if left > 0:
        m, sec = divmod(math.ceil(left), 60)
        return await cooldown_reply(ctx, f"⚔️ You're catching your breath. Attack again in **{m}m {sec}s**.")
    BOSS_LAST[uid] = time.time()
    u = store.user(uid)
    dmg = random.randint(250, 600) + u["level"] * 12
    crit = random.random() < 0.10
    if crit:
        dmg *= 2
    BOSS["hp"] -= dmg
    BOSS["dmg"][uid] = BOSS["dmg"].get(uid, 0) + dmg
    e = await boss_embed_full(f"{ctx.author.display_name} attacks!")
    e.insert_field_at(0, name="💥 Damage", value=f"**{fmt(dmg)}**" + (" • **Critical!**" if crit else ""))
    await ctx.send(embed=e)
    if BOSS["hp"] <= 0:
        await end_boss(True)


@multi("spawnboss", [], "(Owner) Summon a server boss in this channel")
@is_owner_check()
async def spawnboss(ctx):
    if not await spawn_boss(ctx.channel):
        return await fail(ctx, "❌ A boss is already active.")


# ── profile card ──
@multi("profile", ["pf", "me"], "Your adventurer profile card")
async def profile(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    is_owner = member.id == OWNER_ID or await bot.is_owner(member)
    level, xp, streak = u["level"], u["xp"], u["streak"]
    balance, wealth = u["balance"], wealth_rank(member.id)
    gp, won, total = u["guild_points"], u["hunts_won"], u["hunts_total"]
    dw, dl, dd = u["duel_wins"], u["duel_losses"], u["duel_draws"]
    if is_owner:  # the owner's profile always shows the maximum values (display only, nothing is changed in the data)
        level, streak = 100, max(streak, 365)
        balance = max([balance] + [d.get("balance", 0) for d in store.data["users"].values()])
        wealth, gp = 1, GUILD_RANKS[-1][1]
        won = total = 999
        dw, dl, dd = 999, 0, 0
    need = xp_needed(level)
    xp = need if is_owner else xp
    (_, tier, ticon), _ = power_tier(level)
    idx, (cls, _, colour, gicon), _ = guild_rank(gp)
    (cname, cicon, faction, trait), _chance = await daily_character(member)
    e = card(member, f"{member.display_name}'s profile", color=ARTHUR_COLOR, footer="Profile")
    e.description = f"## {cicon} Today: {cname}\n*{faction}*"
    e.add_field(name="💰 Gold", value=gold(balance))
    e.add_field(name="🏆 Wealth rank", value=f"**#{wealth}**")
    e.add_field(name="🔥 Streak", value=f"**{streak}** day(s)")
    e.add_field(name=f"🏅 Level {level}", value=f"{progress_bar(xp, need)}  `{fmt(xp)}/{fmt(need)}`", inline=False)
    e.add_field(name="🔮 Mage rank", value=f"{ticon} {tier}")
    e.add_field(name="🪪 Guild rank", value=f"{gicon} {cls}-class ({colour})")
    e.add_field(name="🏹 Hunts won", value=f"**{won}/{total}**")
    e.add_field(name="⚔️ Duels", value=f"**{dw}**W • {dl}L • {dd}D")
    img = await resolve_image(CHARACTER_IMAGES.get(cname))
    if img:
        e.set_thumbnail(url=img)
    await ctx.send(embed=e)


# ════════════════ NEW IMAGE SLOTS (all optional, paste a "Copy Message Link" link between the quotes) ════════════════
# Guild card art per adventurer rank (7: E, D, C, B, A, S, SS), shown on `asc guild`
GUILD_IMAGES = {  # "file:..." means a picture stored in the bot's images/ folder; a message link works too
    "E": "file:images/guild_E.jpg",
    "D": "file:images/guild_D.jpg",
    "C": "file:images/guild_C.jpg",
    "B": "file:images/guild_B.jpg",
    "A": "file:images/guild_A.jpg",
    "S": "file:images/guild_S.jpg",
    "SS": "file:images/guild_SS.jpg",
}
# One picture per S-class boss (5), shown when the boss appears and on `asc boss` / `asc attack`
BOSS_IMAGES = {
    "Elderwood Guardian": "",  # 8
    "Phoenix Wrym": "",        # 9
    "Ravager": "",             # 10
    "Iron Hydrax": "",         # 11
    "Midnight Grizzly": "",    # 12
}
# One picture per beast class (7), shown as a small picture on the hunt card
BEAST_IMAGES = {
    "E": "",   # 13
    "D": "",   # 14
    "C": "",   # 15
    "B": "",   # 16
    "A": "",   # 17
    "AA": "",  # 18
    "S": "",   # 19
}
SHOP_IMAGE = "file:images/shop.png"  # one banner picture for `asc shop` (stored in the images folder)


# ───────────────────────── OWNER COMMANDS ─────────────────────────
@multi("addmoney", ["addcoins"], "(Owner) Add coins to a user")
@is_owner_check()
async def addmoney(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await fail(ctx, "❌ Amount must be positive.")
    u = store.user(member.id)
    u["balance"] += amount
    store.touch()
    e = card(member, "Gold granted", color=GREEN, footer="Owner")
    e.description = f"## 👑 {gold_icon()} +{fmt(amount)} gold\n{member.mention}\n💰 New balance: {gold(u['balance'])}"
    await ctx.send(embed=e)


@multi("removemoney", ["removecoins"], "(Owner) Remove coins from a user")
@is_owner_check()
async def removemoney(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await fail(ctx, "❌ Amount must be positive.")
    u = store.user(member.id)
    u["balance"] = max(0, u["balance"] - amount)
    store.touch()
    e = card(member, "Gold taken", color=RED, footer="Owner")
    e.description = f"## 👑 {gold_icon()} -{fmt(amount)} gold\n{member.mention}\n💰 New balance: {gold(u['balance'])}"
    await ctx.send(embed=e)


@multi("setmoney", [], "(Owner) Set a user's balance")
@is_owner_check()
async def setmoney(ctx, member: discord.Member, amount: int):
    if amount < 0:
        return await fail(ctx, "❌ Amount can't be negative.")
    store.user(member.id)["balance"] = amount
    store.touch()
    e = card(member, "Pouch set", color=BRAND_COLOR, footer="Owner")
    e.description = f"## 👑 {gold_icon()} {fmt(amount)} gold\n{member.mention}"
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
    await ctx.send(embed=mod_card(member, "Member exiled", f"👢 **{member}** was exiled from the server.\n**Reason:** {reason}", YELLOW))


@multi("ban", [], "Ban a member")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await fail(ctx, err)
    await member.ban(reason=f"{ctx.author}: {reason}", delete_message_days=0)
    await ctx.send(embed=mod_card(member, "Member banished", f"🔨 **{member}** was banished to the edge of Alacrya.\n**Reason:** {reason}", RED))


@multi("unban", [], "Unban a user by ID")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def unban(ctx, user: discord.User):
    try:
        await ctx.guild.unban(user)
    except discord.NotFound:
        return await fail(ctx, "❌ That user is not banned.")
    await ctx.send(embed=notice(f"✅ **{user}** was pardoned (unbanned).", GREEN))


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
    await ctx.send(embed=mod_card(member, "Member silenced", f"🔇 {member.mention} was silenced for **{minutes}** minute(s).\n**Reason:** {reason}", YELLOW))


@multi("unmute", [], "Unmute a member")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
@commands.bot_has_permissions(moderate_members=True)
async def unmute_cmd(ctx, member: discord.Member):
    await member.timeout(None)
    await ctx.send(embed=mod_card(member, "Silence lifted", f"🔊 {member.mention} can talk again.", GREEN))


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
    await ctx.send(embed=mod_card(member, "Warning from the Lances", f"⚠️ {member.mention} now has **{len(warns)}** warning(s).\n**Reason:** {reason}", YELLOW))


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
    await ctx.send(embed=mod_card(member, "Slate wiped clean", f"🧼 All warnings of {member.mention} were removed.", GREEN))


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
    await ctx.send(embed=notice("🔒 The gates are sealed. This channel is locked.", YELLOW))


@multi("unlock", [], "Unlock this channel for @everyone")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def unlock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=None)
    await ctx.send(embed=notice("🔓 The gates are open. This channel is unlocked.", GREEN))


# ───────────────────────── HELP PANEL (EN / TR) ─────────────────────────
HELP = {
    "economy": {
        "emoji": "💰", "en": "Guild & Economy", "tr": "Lonca & Ekonomi",
        "cmds": [
            ("money [user]", "Check your wallet", "Cüzdanını gösterir", ["bal", "balance", "cash"]),
            ("daily", "Claim your daily coins (700-2,500, once per 24h)", "Günlük coinini al (700-2.500, 24 saatte bir)", []),
            ("give <user> <amount>", "Send coins to another user", "Başka bir kullanıcıya coin gönder", ["pay", "send"]),
            ("level [user]", "Show level and XP progress", "Seviye ve XP durumunu gösterir", ["rank", "lvl"]),
            ("leaderboard", "Top 10 richest users", "En zengin 10 kullanıcı", ["lb", "top"]),
        ],
    },
    "games": {
        "emoji": "🎮", "en": "Casino Games", "tr": "Kumar Oyunları",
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
            ("hunt", "Hunt mana beasts (E to S class): higher class = bigger reward, every 45 min", "Mana canavarı avla (E-S sınıfı): yüksek sınıf = büyük ödül, 45 dakikada bir", []),
            ("spar <user> [bet]", "Challenge a member to a mana duel, with an optional gold wager", "Bir üyeye mana düellosu teklif et, isteğe bağlı altın bahisle", ["duel"]),
            ("runes", "All the godrunes Arthur gained with his aether core (pick one to see its picture)", "Arthur'un aether çekirdeğiyle kazandığı tüm rünler (resmini görmek için birini seç)", ["godrunes"]),
            ("spell", "Cast one of Arthur's abilities (Burst Step, God Step, Static Void...)", "Arthur'un yeteneklerinden birini kullan (Burst Step, God Step, Static Void...)", ["cast"]),
            ("advice", "Advice Arthur would give", "Arthur'un vereceği bir tavsiye", ["wisdom"]),
            ("character [user]", "Which character are you today? (changes daily; story-important ones are rarer)", "Bugün hangi karaktersin? (her gün değişir; hikayede önemli olanlar daha nadir)", ["who"]),
            ("reborn [user]", "Your past life, second life and destiny (changes daily, 5% chance of King Grey ➜ Arthur)", "Geçmiş hayatın, ikinci hayatın ve kaderin (günlük değişir, %5 King Grey ➜ Arthur şansı)", []),
        ],
    },
    "adventure": {
        "emoji": "🎒", "en": "Adventurers' Guild", "tr": "Maceracılar Loncası",
        "cmds": [
            ("guild [user]", "Your Adventurers' Guild card (E to SS rank)", "Maceracılar Loncası kartın (E'den SS'ye rütbe)", ["gr"]),
            ("profile [user]", "Your full adventurer profile", "Tüm maceracı profilin", ["pf", "me"]),
            ("shop", "See what the guild shop sells", "Lonca dükkanında satılanlara bak", []),
            ("buy <item> [amount]", "Buy an item from the shop", "Dükkandan eşya satın al", []),
            ("inventory [user]", "Your items and beast cores", "Eşyaların ve canavar çekirdeklerin", ["inv", "bag"]),
            ("sell <class|all> [amount]", "Sell beast cores for gold", "Canavar çekirdeklerini altına çevir", []),
            ("use <item>", "Use an item from your inventory", "Envanterinden bir eşya kullan", []),
            ("boss", "See the current S-class server boss", "Sunucudaki S sınıfı boss'a bak", []),
            ("attack", "Attack the boss (every 5 minutes)", "Boss'a saldır (5 dakikada bir)", ["atk"]),
            ("duelstats [user]", "Duel wins, losses and draws", "Düello galibiyet, yenilgi ve beraberlikleri", ["dstats"]),
            ("duelboard", "Top duelists", "En iyi düellocular", ["dlb"]),
        ],
    },
    "moderation": {
        "emoji": "🛡️", "en": "Lances (Moderation)", "tr": "Lance'ler (Moderasyon)",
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
            ("spawnboss", "Summon a server boss in this channel", "Bu kanala bir sunucu boss'u çağır", []),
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
                "📚 Arthur Leywin — Help" if en else "📚 Arthur Leywin — Yardım",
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
                name="✨ " + ("How do I earn gold?" if en else "Nasıl altın kazanırım?"),
                value=(
                    f"Chat to grow your mana core and earn XP. Every level-up pays more gold. Claim `daily`, go on a `hunt`, `train` and play games!"
                    if en else
                    f"Sohbet ederek mana çekirdeğini geliştir ve XP kazan. Her seviye atlayışında daha fazla altın alırsın. `daily` al, `hunt`a çık, `train` yap ve oyun oyna!"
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
        msg = "🛡️ Only a Lance has the authority to use this command."
    elif isinstance(error, commands.BotMissingPermissions):
        msg = "❌ I'm missing permissions: " + ", ".join(error.missing_permissions)
    elif isinstance(error, commands.NotOwner):
        msg = "👑 Only the master of this bot may use this command."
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
