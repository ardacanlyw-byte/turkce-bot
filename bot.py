import os
import io
import json
import time
import random
import asyncio
import threading
import datetime
from typing import Optional, Literal

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
from flask import Flask

load_dotenv()

# ───────────────────────── CONFIG ─────────────────────────
TOKEN = os.getenv("TOKEN") or os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))              # your Discord user ID
BACKUP_GUILD_ID = int(os.getenv("BACKUP_GUILD_ID", "0"))  # optional: server for backups
BACKUP_CHANNEL_NAME = "botyedek2"
DATA_FILE = "data.json"

COIN = "🪙"
START_BALANCE = 500
DAILY_BASE = 200        # base daily reward
DAILY_PER_LEVEL = 25    # extra daily coins per level
DAILY_MAX = 3000        # hard daily limit
MAX_BET = 500_000
XP_COOLDOWN = 60        # seconds between XP gains
BRAND_COLOR = 0x5865F2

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
ACTIVE_GAMES = set()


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
    except (ValueError, OverflowError):  # also blocks "inf" / "nan"
        return None


def progress_bar(current: int, total: int, size: int = 12) -> str:
    filled = max(0, min(size, int(size * current / total))) if total else 0
    return "▰" * filled + "▱" * (size - filled)


def level_up_embed(member: discord.Member, old_level: int, u: dict, reward: int) -> discord.Embed:
    need = xp_needed(u["level"])
    e = discord.Embed(color=0xF1C40F, timestamp=discord.utils.utcnow())
    e.set_author(name=f"{member.display_name} leveled up!", icon_url=member.display_avatar.url)
    e.description = (
        f"### ✨ Level {old_level}  ➜  Level {u['level']}\n"
        f"{member.mention}, you're on fire! Keep chatting to climb higher."
    )
    e.add_field(name="🎁 Reward", value=f"{COIN} **+{fmt(reward)}**")
    e.add_field(name="🏅 New level", value=f"**{u['level']}**")
    e.add_field(name="🎯 Next reward", value=f"{COIN} {fmt(level_reward(u['level'] + 1))}")
    e.add_field(
        name="📊 Progress to next level",
        value=f"{progress_bar(u['xp'], need)}  `{fmt(u['xp'])} / {fmt(need)} XP`",
        inline=False,
    )
    e.set_thumbnail(url=member.display_avatar.url)
    e.set_footer(text="Eternal Bot • Levels")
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


def embed(title=None, desc=None, color=BRAND_COLOR) -> discord.Embed:
    return discord.Embed(title=title, description=desc, color=color)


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
    store.dirty = True  # push an initial backup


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
    e = embed(f"{COIN} Balance", f"{member.mention} has {COIN} **{fmt(u['balance'])}**")
    e.set_thumbnail(url=member.display_avatar.url)
    await ctx.send(embed=e)


@bot.hybrid_command(name="daily", description="Claim your daily coins")
async def daily(ctx):
    u = store.user(ctx.author.id)
    now = time.time()
    if now - u["last_daily"] < 86400:
        ready = int(u["last_daily"] + 86400)
        return await ctx.send(embed=embed("⏳ Daily already claimed", f"Come back <t:{ready}:R>.", 0xED4245))
    u["streak"] = u["streak"] + 1 if now - u["last_daily"] < 172800 else 1
    amount = min(DAILY_MAX, DAILY_BASE + u["level"] * DAILY_PER_LEVEL + min(u["streak"], 7) * 20)
    u["balance"] += amount
    u["last_daily"] = now
    store.touch()
    e = embed(
        "🎁 Daily Reward",
        f"You received {COIN} **{fmt(amount)}**!\n🔥 Streak: **{u['streak']}** day(s)\n"
        f"💰 Balance: {COIN} **{fmt(u['balance'])}**",
        0x57F287,
    )
    await ctx.send(embed=e)


@bot.hybrid_command(name="give", aliases=["pay", "send"], description="Send coins to another user")
async def give(ctx, member: discord.Member, amount: str):
    if member.bot or member.id == ctx.author.id:
        return await ctx.send("❌ You can't send coins to yourself or to bots.")
    sender = store.user(ctx.author.id)
    value = parse_amount(amount, sender["balance"])
    if value is None or value <= 0:
        return await ctx.send("❌ Enter a valid amount.")
    if value > sender["balance"]:
        return await ctx.send(f"❌ You only have {COIN} **{fmt(sender['balance'])}**.")
    receiver = store.user(member.id)
    sender["balance"] -= value
    receiver["balance"] += value
    store.touch()
    await ctx.send(embed=embed("💸 Transfer complete", f"{ctx.author.mention} sent {COIN} **{fmt(value)}** to {member.mention}.", 0x57F287))


@bot.hybrid_command(name="level", aliases=["rank", "lvl"], description="Show your level and XP")
async def level(ctx, member: Optional[discord.Member] = None):
    member = member or ctx.author
    u = store.user(member.id)
    need = xp_needed(u["level"])
    bar = f"{progress_bar(u['xp'], need)}  `{fmt(u['xp'])} / {fmt(need)} XP`"
    e = embed(f"📈 {member.display_name}'s Level")
    e.add_field(name="Level", value=str(u["level"]))
    e.add_field(name="XP", value=f"{u['xp']}/{need}")
    e.add_field(name="Next level reward", value=f"{COIN} {fmt(level_reward(u['level'] + 1))}")
    e.add_field(name="Progress", value=bar, inline=False)
    e.set_thumbnail(url=member.display_avatar.url)
    await ctx.send(embed=e)


@bot.hybrid_command(name="leaderboard", aliases=["lb", "top"], description="Richest users")
async def leaderboard(ctx):
    top = sorted(store.data["users"].items(), key=lambda kv: kv[1].get("balance", 0), reverse=True)[:10]
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (uid, d) in enumerate(top):
        prefix = medals[i] if i < 3 else f"`{i + 1}.`"
        lines.append(f"{prefix} <@{uid}> — {COIN} **{fmt(d.get('balance', 0))}**")
    await ctx.send(embed=embed("🏆 Leaderboard", "\n".join(lines) or "Nobody here yet."))


# ───────────────────────── GAMES (OwO style) ─────────────────────────
def safe_name(member) -> str:
    return discord.utils.escape_markdown(member.display_name)


# ── Coinflip ──
COIN_SPIN = os.getenv("COIN_SPIN_EMOJI", "🪙")   # optional: put an animated custom emoji here
SIDES = {"h": "heads", "heads": "heads", "yazı": "heads", "t": "tails", "tails": "tails", "tura": "tails"}


@bot.hybrid_command(name="coinflip", aliases=["cf"], description="Flip a coin and double your bet")
async def coinflip(ctx, bet: str, side: str = "heads"):
    side = SIDES.get(side.lower())
    if not side:
        return await ctx.send("❌ Pick `heads` or `tails` (`h` / `t`).")
    amount, err = check_bet(ctx.author.id, bet)
    if err:
        return await ctx.send(err)
    u = store.user(ctx.author.id)
    u["balance"] -= amount
    store.touch()

    head = f"**{safe_name(ctx.author)}** spent {COIN} **{fmt(amount)}** and chose **{side}**\nThe coin spins... "
    msg = await ctx.send(head + COIN_SPIN)
    await asyncio.sleep(2)

    result = random.choice(["heads", "tails"])
    if result == side:
        u["balance"] += amount * 2
        tail = f"{COIN} and you won {COIN} **{fmt(amount * 2)}**!!"
    else:
        tail = f"{COIN} and you lost it all... :c"
    store.touch()
    await msg.edit(content=head + tail)


# ── Slots ──
SLOT_SPIN = os.getenv("SLOT_SPIN_EMOJI", "🎰")  # optional: animated custom emoji for spinning reels
SLOT_SYMBOLS = ["🍆", "💖", "🍒", "💰", "7️⃣"]
# (symbol, multiplier, chance %)  → total return ≈ 90%
SLOT_PAYOUTS = [("🍆", 1, 20.0), ("💖", 2, 20.0), ("🍒", 3, 5.0), ("💰", 4, 2.5), ("7️⃣", 10, 0.5)]


def roll_slots():
    roll = random.uniform(0, 100)
    acc = 0.0
    for sym, mult, chance in SLOT_PAYOUTS:
        acc += chance
        if roll < acc:
            return [sym, sym, sym], mult
    while True:  # losing spin: anything that is not three of a kind
        reels = random.choices(SLOT_SYMBOLS, k=3)
        if len(set(reels)) > 1:
            return reels, 0


def slot_text(name: str, bet: int, reels, result: str = "") -> str:
    return (
        "**`___SLOTS___`**\n"
        f"` ` {reels[0]} {reels[1]} {reels[2]} ` ` {name} bet {COIN} {fmt(bet)}\n"
        f"`|         |`   {result}\n"
        "`|         |`"
    )


@bot.hybrid_command(name="slots", aliases=["slot", "s"], description="Spin the slot machine")
async def slots(ctx, bet: str):
    amount, err = check_bet(ctx.author.id, bet)
    if err:
        return await ctx.send(err)
    u = store.user(ctx.author.id)
    u["balance"] -= amount
    store.touch()

    reels, mult = roll_slots()
    payout = amount * mult
    u["balance"] += payout
    store.touch()

    name = safe_name(ctx.author)
    msg = await ctx.send(slot_text(name, amount, [SLOT_SPIN] * 3))
    await asyncio.sleep(1)
    await msg.edit(content=slot_text(name, amount, [reels[0], SLOT_SPIN, reels[2]]))
    await asyncio.sleep(1)
    result = f"and won {COIN} {fmt(payout)}" if payout else "and won nothing... :c"
    await msg.edit(content=slot_text(name, amount, reels, result))


# ── Blackjack ──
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


def show_hand(cards, hide_second=False) -> str:
    shown = [f"`{r}{s}`" for r, s in cards]
    if hide_second:
        shown[1] = "`??`"
    return " ".join(shown)


def bj_embed(member, bet, player, dealer, status, reveal=False, color=BJ_COLOR) -> discord.Embed:
    e = discord.Embed(color=color)
    e.set_author(name=f"{member.display_name}, you bet {fmt(bet)} to play blackjack",
                 icon_url=member.display_avatar.url)
    dealer_score = hand_value(dealer) if reveal else f"{card_value(dealer[0][0])}+?"
    e.add_field(name=f"Dealer `[{dealer_score}]`", value=show_hand(dealer, hide_second=not reveal))
    e.add_field(name=f"{member.display_name} `[{hand_value(player)}]`", value=show_hand(player))
    e.add_field(name="​", value=f"🎲 ~ {status}", inline=False)
    return e


@bot.hybrid_command(name="blackjack", aliases=["bj"], description="Play blackjack against the dealer")
async def blackjack(ctx, bet: str):
    if ctx.author.id in ACTIVE_GAMES:
        return await ctx.send("❌ You already have a blackjack game running.")
    amount, err = check_bet(ctx.author.id, bet)
    if err:
        return await ctx.send(err)
    u = store.user(ctx.author.id)
    u["balance"] -= amount
    store.touch()
    ACTIVE_GAMES.add(ctx.author.id)

    deck = make_deck()
    player = [deck.pop(), deck.pop()]
    dealer = [deck.pop(), deck.pop()]
    msg = None
    try:
        pv, dv = hand_value(player), hand_value(dealer)
        if pv == 21 or dv == 21:  # natural blackjack check
            if pv == dv:
                payout, status, color = amount, "Both have blackjack, push!", 0xFEE75C
            elif pv == 21:
                payout = int(amount * 2.5)
                status, color = f"BLACKJACK! You won {COIN} {fmt(payout)}", 0x57F287
            else:
                payout, status, color = 0, f"Dealer has blackjack! You lost {COIN} {fmt(amount)}", 0xED4245
            u["balance"] += payout
            store.touch()
            return await ctx.send(embed=bj_embed(ctx.author, amount, player, dealer, status, True, color))

        msg = await ctx.send(embed=bj_embed(ctx.author, amount, player, dealer, "game in progress"))
        try:
            await msg.add_reaction(BJ_HIT)
            await msg.add_reaction(BJ_STAND)
        except discord.HTTPException:
            pass

        def check(p: discord.RawReactionActionEvent):
            return p.message_id == msg.id and p.user_id == ctx.author.id and str(p.emoji) in (BJ_HIT, BJ_STAND)

        # Player turn: react 👊 to hit, 🛑 to stand (removing a reaction also counts, like OwO)
        while hand_value(player) < 21:
            waits = {
                asyncio.create_task(bot.wait_for("raw_reaction_add", check=check)),
                asyncio.create_task(bot.wait_for("raw_reaction_remove", check=check)),
            }
            done, pending = await asyncio.wait(waits, timeout=60, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if not done or str(done.pop().result().emoji) == BJ_STAND:
                break  # stand (or timed out → auto stand)
            player.append(deck.pop())
            if hand_value(player) < 21:
                await msg.edit(embed=bj_embed(ctx.author, amount, player, dealer, "game in progress"))

        # Dealer turn
        pv = hand_value(player)
        if pv <= 21:
            while hand_value(dealer) < 17:
                dealer.append(deck.pop())
        dv = hand_value(dealer)

        if pv > 21:
            payout, status, color = 0, f"You bust! You lost {COIN} {fmt(amount)}", 0xED4245
        elif dv > 21:
            payout, status, color = amount * 2, f"Dealer bust! You won {COIN} {fmt(amount * 2)}", 0x57F287
        elif pv > dv:
            payout, status, color = amount * 2, f"You won {COIN} {fmt(amount * 2)}", 0x57F287
        elif pv == dv:
            payout, status, color = amount, "Push! Your bet was returned", 0xFEE75C
        else:
            payout, status, color = 0, f"Dealer wins! You lost {COIN} {fmt(amount)}", 0xED4245
        u["balance"] += payout
        store.touch()
        await msg.edit(embed=bj_embed(ctx.author, amount, player, dealer, status, True, color))
    finally:
        ACTIVE_GAMES.discard(ctx.author.id)


# ───────────────────────── OWNER COMMANDS ─────────────────────────
@bot.hybrid_command(name="addmoney", aliases=["addcoins"], description="(Owner) Add coins to a user")
@is_owner_check()
async def addmoney(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await ctx.send("❌ Amount must be positive.")
    u = store.user(member.id)
    u["balance"] += amount
    store.touch()
    await ctx.send(embed=embed("👑 Coins added", f"Added {COIN} **{fmt(amount)}** to {member.mention}.\nNew balance: {COIN} **{fmt(u['balance'])}**", 0x57F287))


@bot.hybrid_command(name="removemoney", aliases=["removecoins"], description="(Owner) Remove coins from a user")
@is_owner_check()
async def removemoney(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await ctx.send("❌ Amount must be positive.")
    u = store.user(member.id)
    u["balance"] = max(0, u["balance"] - amount)
    store.touch()
    await ctx.send(embed=embed("👑 Coins removed", f"Removed {COIN} **{fmt(amount)}** from {member.mention}.\nNew balance: {COIN} **{fmt(u['balance'])}**"))


@bot.hybrid_command(name="setmoney", description="(Owner) Set a user's balance")
@is_owner_check()
async def setmoney(ctx, member: discord.Member, amount: int):
    if amount < 0:
        return await ctx.send("❌ Amount can't be negative.")
    store.user(member.id)["balance"] = amount
    store.touch()
    await ctx.send(embed=embed("👑 Balance set", f"{member.mention} now has {COIN} **{fmt(amount)}**."))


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


@bot.hybrid_command(name="kick", description="Kick a member")
@commands.guild_only()
@commands.has_permissions(kick_members=True)
@commands.bot_has_permissions(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await ctx.send(err)
    await member.kick(reason=f"{ctx.author}: {reason}")
    await ctx.send(embed=embed("👢 Member kicked", f"{member} was kicked.\n**Reason:** {reason}", 0xFEE75C))


@bot.hybrid_command(name="ban", description="Ban a member")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await ctx.send(err)
    await member.ban(reason=f"{ctx.author}: {reason}", delete_message_days=0)
    await ctx.send(embed=embed("🔨 Member banned", f"{member} was banned.\n**Reason:** {reason}", 0xED4245))


@bot.hybrid_command(name="unban", description="Unban a user by ID")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def unban(ctx, user: discord.User):
    try:
        await ctx.guild.unban(user)
    except discord.NotFound:
        return await ctx.send("❌ That user is not banned.")
    await ctx.send(embed=embed("✅ User unbanned", f"{user} was unbanned.", 0x57F287))


@bot.hybrid_command(name="timeout", aliases=["mute"], description="Timeout a member (minutes)")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
@commands.bot_has_permissions(moderate_members=True)
async def timeout(ctx, member: discord.Member, minutes: int, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await ctx.send(err)
    if not 1 <= minutes <= 40320:
        return await ctx.send("❌ Minutes must be between 1 and 40320 (28 days).")
    await member.timeout(datetime.timedelta(minutes=minutes), reason=f"{ctx.author}: {reason}")
    await ctx.send(embed=embed("🔇 Member timed out", f"{member.mention} for **{minutes}** minute(s).\n**Reason:** {reason}", 0xFEE75C))


@bot.hybrid_command(name="untimeout", aliases=["unmute"], description="Remove a member's timeout")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
@commands.bot_has_permissions(moderate_members=True)
async def untimeout(ctx, member: discord.Member):
    await member.timeout(None)
    await ctx.send(embed=embed("🔊 Timeout removed", f"{member.mention} can talk again.", 0x57F287))


@bot.hybrid_command(name="purge", aliases=["clear"], description="Delete recent messages (1-100)")
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
@commands.bot_has_permissions(manage_messages=True)
async def purge(ctx, amount: int):
    if not 1 <= amount <= 100:
        return await ctx.send("❌ Amount must be between 1 and 100.")
    await ctx.defer(ephemeral=True)
    limit = amount if ctx.interaction else amount + 1  # prefix: also delete the command message
    deleted = await ctx.channel.purge(limit=limit)
    count = len(deleted) - (0 if ctx.interaction else 1)
    await ctx.send(f"🧹 Deleted **{max(count, 0)}** message(s).", ephemeral=True, delete_after=5)


@bot.hybrid_command(name="warn", description="Warn a member")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def warn(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    err = can_act(ctx, member)
    if err:
        return await ctx.send(err)
    warns = store.data["warns"].setdefault(str(ctx.guild.id), {}).setdefault(str(member.id), [])
    warns.append({"reason": reason, "mod": ctx.author.id, "time": int(time.time())})
    store.touch()
    await ctx.send(embed=embed("⚠️ Member warned", f"{member.mention} now has **{len(warns)}** warning(s).\n**Reason:** {reason}", 0xFEE75C))


@bot.hybrid_command(name="warnings", aliases=["warns"], description="Show a member's warnings")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def warnings(ctx, member: discord.Member):
    warns = store.data["warns"].get(str(ctx.guild.id), {}).get(str(member.id), [])
    if not warns:
        return await ctx.send(f"✅ {member.mention} has no warnings.")
    lines = [f"`{i + 1}.` {w['reason']} — <@{w['mod']}> • <t:{w['time']}:R>" for i, w in enumerate(warns[-10:])]
    await ctx.send(embed=embed(f"⚠️ Warnings for {member.display_name}", "\n".join(lines), 0xFEE75C))


@bot.hybrid_command(name="clearwarns", description="Clear all warnings of a member")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def clearwarns(ctx, member: discord.Member):
    store.data["warns"].get(str(ctx.guild.id), {}).pop(str(member.id), None)
    store.touch()
    await ctx.send(embed=embed("🧼 Warnings cleared", f"All warnings of {member.mention} were removed.", 0x57F287))


@bot.hybrid_command(name="slowmode", description="Set channel slowmode in seconds (0 = off)")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def slowmode(ctx, seconds: int):
    if not 0 <= seconds <= 21600:
        return await ctx.send("❌ Seconds must be between 0 and 21600.")
    await ctx.channel.edit(slowmode_delay=seconds)
    await ctx.send(f"🐢 Slowmode set to **{seconds}s**." if seconds else "🐇 Slowmode disabled.")


@bot.hybrid_command(name="lock", description="Lock this channel for @everyone")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def lock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=False)
    await ctx.send("🔒 Channel locked.")


@bot.hybrid_command(name="unlock", description="Unlock this channel for @everyone")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def unlock(ctx):
    await ctx.channel.set_permissions(ctx.guild.default_role, send_messages=None)
    await ctx.send("🔓 Channel unlocked.")


# ───────────────────────── HELP PANEL (EN / TR) ─────────────────────────
HELP = {
    "economy": {
        "emoji": "💰", "en": "Economy", "tr": "Ekonomi",
        "cmds": [
            ("money [user]", "Check your coin balance", "Coin bakiyeni gösterir"),
            ("daily", "Claim your daily coins (once per 24h, capped)", "Günlük coinini al (24 saatte bir, sınırlı)"),
            ("give <user> <amount>", "Send coins to another user", "Başka bir kullanıcıya coin gönder"),
            ("level [user]", "Show level and XP progress", "Seviye ve XP durumunu gösterir"),
            ("leaderboard", "Top 10 richest users", "En zengin 10 kullanıcı"),
        ],
    },
    "games": {
        "emoji": "🎮", "en": "Games", "tr": "Oyunlar",
        "cmds": [
            ("coinflip <bet> [h/t]", "Flip a coin, double your bet", "Yazı tura at, bahsini ikiye katla"),
            ("slots <bet>", "Spin the slot machine", "Slot makinesini çevir"),
            ("blackjack <bet>", "Blackjack: react 👊 to hit, 🛑 to stand", "Blackjack: 👊 kart çek, 🛑 dur"),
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
        await ctx.send(msg, ephemeral=True)
    except discord.HTTPException:
        pass


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Missing TOKEN environment variable.")
    bot.run(TOKEN)
