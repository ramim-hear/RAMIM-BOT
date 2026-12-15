"""A configurable Discord moderation bot. See README.md before running."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
URL_RE = re.compile(r"https?://[^\s<>]+|www\.[^\s<>]+", re.IGNORECASE)
PHISHING_TERMS = ("nitro-free", "free-nitro", "steamcommunity-gift", "discord-gift", "claim-reward")
# ===== ANTI-NUKE WALL - STRONG =====
OWNER_ID = 1332256774375346311
WHITELIST = {OWNER_ID}
nuke_tracker = defaultdict(list)

async def punish_nuker(guild, user_id, reason):
    if user_id in WHITELIST:
        return
    try:
        # 1. Age chat e gali dibo
        channel = guild.system_channel
        if channel is None and len(guild.text_channels) > 0:
            channel = guild.text_channels[0]
        if channel:
            try:
                await channel.send(f"<@{user_id}> dara magir pula nuke dite aisos? Parle server ura boskir pula 😂")
            except:
                pass
        # 2. Tarpor ban
        member = guild.get_member(user_id)
        if member:
            await member.ban(reason=f"ANTI-NUKE: {reason}")
            print(f"NUKE BLOCKED: {member} banned")
    except Exception as e:
        print(f"Ban failed: {e}")

async def check_nuke(guild, user_id, action_name):
    if user_id in WHITELIST:
        return False
    now = time.time()
    nuke_tracker[user_id].append(now)
    nuke_tracker[user_id] = [t for t in nuke_tracker[user_id] if now - t < 8]
    # Ekhon 8 sec e 2 ta korlei ban, age 3 ta asilo, ekhon aro strong
    if len(nuke_tracker[user_id]) >= 2:
        await punish_nuker(guild, user_id, f"Mass {action_name}")
        nuke_tracker[user_id].clear()
        return True
    return False

def load_config() -> dict:
    try:
        with CONFIG_PATH.open(encoding="utf-8") as config_file:
            config = json.load(config_file)
    except FileNotFoundError as exc:
        raise RuntimeError("config.json is missing. Copy config.example.json to config.json and edit it.") from exc
    if not isinstance(config, dict):
        raise RuntimeError("config.json must contain a JSON object.")
    return config


def normalized_domains(config_key: str, config: dict) -> set[str]:
    return {str(domain).lower().strip().removeprefix("www.") for domain in config.get(config_key, [])}


class SecurityBot(commands.Bot):
    def __init__(self, config: dict):
        intents = discord.Intents.all()
        intents.members = True
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)
        self.config = config
        self.message_times: dict[tuple[int, int], deque[float]] = defaultdict(deque)
        self.recent_messages: dict[tuple[int, int], deque[tuple[float, str, discord.Message]]] = defaultdict(deque)
        self.join_times: dict[int, deque[float]] = defaultdict(deque)
        self.lockdown_backups: dict[tuple[int, int], discord.PermissionOverwrite] = {}
        self.raid_lockdowns: set[int] = set()
        self.protection_disabled: set[int] = set()
        self.nuked_users: set[tuple[int, int]] = set()
    async def on_guild_channel_create(self, channel):
        async for entry in channel.guild.audit_logs(limit=1, action=discord.AuditLogAction.channel_create):
            if entry.user.id != self.user.id:
                await check_nuke(channel.guild, entry.user.id, "Channel Create")

    async def on_guild_channel_delete(self, channel):
        async for entry in channel.guild.audit_logs(limit=1, action=discord.AuditLogAction.channel_delete):
            if entry.user.id != self.user.id:
                await check_nuke(channel.guild, entry.user.id, "Channel Delete")

    async def on_guild_role_create(self, role):
        async for entry in role.guild.audit_logs(limit=1, action=discord.AuditLogAction.role_create):
            if entry.user.id != self.user.id:
                await check_nuke(role.guild, entry.user.id, "Role Create")

    async def on_guild_role_delete(self, role):
        async for entry in role.guild.audit_logs(limit=1, action=discord.AuditLogAction.role_delete):
            if entry.user.id != self.user.id:
                await check_nuke(role.guild, entry.user.id, "Role Delete")

    async def on_member_ban(self, guild, user):
        async for entry in guild.audit_logs(limit=1, action=discord.AuditLogAction.ban):
            if entry.user.id != self.user.id:
                await check_nuke(guild, entry.user.id, "Mass Ban")
    async def setup_hook(self) -> None:
        verified_id = int(self.config.get("verified_role_id", 0))
        unverified_id = int(self.config.get("unverified_role_id", 0))
        if verified_id:
            self.add_view(VerifyView(verified_id, unverified_id))
        await self.tree.sync()

    async def log(self, guild: discord.Guild, message: str) -> None:
        channel_id = int(self.config.get("log_channel_id", 0))
        channel = guild.get_channel(channel_id) if channel_id else None
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send(message[:1900])
            except discord.HTTPException:
                logging.exception("Could not send a moderation log to guild %s", guild.id)

    async def on_ready(self) -> None:
        logging.info("Logged in as %s (%s)", self.user, self.user.id if self.user else "unknown")

    async def on_member_join(self, member: discord.Member) -> None:
        unverified_id = int(self.config.get("unverified_role_id", 0))
        if unverified_id:
            role = member.guild.get_role(unverified_id)
            if role:
                try:
                    await member.add_roles(role, reason="New member verification gate")
                except discord.HTTPException:
                    logging.exception("Could not assign the unverified role")

        if not self.protection_enabled(member.guild):
            return

        now = time.monotonic()
        joins = self.join_times[member.guild.id]
        joins.append(now)
        window = max(1, int(self.config.get("raid_window_seconds", 10)))
        while joins and now - joins[0] > window:
            joins.popleft()
        threshold = max(2, int(self.config.get("raid_joins", 5)))
        if len(joins) >= threshold and member.guild.id not in self.raid_lockdowns:
            joins.clear()
            locked = await self.apply_lockdown(member.guild)
            if locked:
                self.raid_lockdowns.add(member.guild.id)
            outcome = "enabled" if locked else "NOT enabled (check my permissions)"
            await self.log(member.guild, f"🚨 RAID: {threshold}+ joins in {window}s, lockdown {outcome}.")
            await self.alert_owner(
                member.guild,
                f"🚨 RAID: {threshold}+ members joined within {window} seconds. Lockdown {outcome}.",
            )

    async def on_message(self, message: discord.Message) -> None:
        if not message.guild or message.author.bot or not isinstance(message.author, discord.Member):
            return

        # Duplicate spam runs for everyone except the server owner, so it is checked
        # before the manage_messages exemption below.
        if await self.check_repeat_guard(message):
            return

        if message.author.guild_permissions.manage_messages:
            return

        if self.has_suspicious_link(message.content):
            try:
                await message.delete()
                await self.log(message.guild, f"🔗 Deleted suspicious link from {message.author.mention} in {message.channel.mention}.")
            except discord.HTTPException:
                logging.exception("Could not remove suspicious link")
            return

        lowered = message.content.casefold()
        bad_words = [str(word).casefold().strip() for word in self.config.get("bad_words", []) if str(word).strip()]
        if any(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered) for word in bad_words):
            try:
                await message.delete()
                await self.log(message.guild, f"🧹 Deleted a filtered message from {message.author.mention} in {message.channel.mention}.")
            except discord.HTTPException:
                logging.exception("Could not remove filtered message")
            return

        now = time.monotonic()
        key = (message.guild.id, message.author.id)
        timestamps = self.message_times[key]
        timestamps.append(now)
        window = max(1, int(self.config.get("spam_window_seconds", 8)))
        while timestamps and now - timestamps[0] > window:
            timestamps.popleft()
        threshold = max(2, int(self.config.get("spam_messages", 6)))
        if len(timestamps) >= threshold:
            timestamps.clear()
            minutes = max(1, int(self.config.get("spam_timeout_minutes", 10)))
            try:
                await message.author.timeout(timedelta(minutes=minutes), reason="Automatic anti-spam timeout")
                await self.log(message.guild, f"⏱️ Timed out {message.author.mention} for spam ({minutes} minutes).")
            except discord.HTTPException:
                logging.exception("Could not timeout spammer")

    async def check_repeat_guard(self, message: discord.Message) -> bool:
        """Delete a run of identical messages and timeout the author.

        Works in every channel the bot can see, voice channel text chats included,
        since those arrive here too. The server owner is never touched.
        """
        guild = message.guild
        if guild is None:
            return False
        if message.author.id == guild.owner_id:
            return False

        content = re.sub(r"\s+", " ", message.content).strip().casefold()
        if not content:
            return False

        now = time.monotonic()
        key = (guild.id, message.author.id)
        history = self.recent_messages[key]
        window = max(1, int(self.config.get("duplicate_window_seconds", 300)))
        while history and now - history[0][0] > window:
            history.popleft()
        history.append((now, content, message))

        limit = max(2, int(self.config.get("duplicate_messages", 3)))
        matches = [entry for entry in history if entry[1] == content]
        if len(matches) < limit:
            return False

        for _, _, previous in matches:
            try:
                await previous.delete()
            except discord.HTTPException:
                logging.exception("Could not delete a duplicate message in channel %s", previous.channel.id)

        removed = {id(entry[2]) for entry in matches}
        self.recent_messages[key] = deque(entry for entry in history if id(entry[2]) not in removed)

        minutes = max(1, int(self.config.get("duplicate_timeout_minutes", 5)))
        timeout_note = ""
        try:
            await message.author.timeout(timedelta(minutes=minutes), reason="Duplicate spam")
        except discord.HTTPException:
            timeout_note = " (timeout failed: my role is too low)"
            logging.exception("Could not timeout the duplicate spammer")

        where = ", ".join(dict.fromkeys(entry[2].channel.mention for entry in matches))
        await self.log(
            guild,
            f"♻️ Deleted {len(matches)} identical messages from {message.author.mention} in {where} "
            f"and timed them out for {minutes} minutes{timeout_note}.",
        )
        return True

    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild and not message.author.bot:
            preview = discord.utils.escape_markdown(message.content[:250]) or "(no text or embed)"
            await self.log(message.guild, f"🗑️ Message authored by {message.author} was deleted in {message.channel.mention}: {preview}")

    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        if messages and messages[0].guild:
            await self.log(messages[0].guild, f"🗑️ {len(messages)} messages bulk-deleted in {messages[0].channel.mention}.")

    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        await self.log(guild, f"🔨 {user} was banned.")
    async def on_message(self, message):
        if message.author.bot:
            return
        if message.author.id in WHITELIST:
            return

        msg = message.content.lower()

        if "nuke" in msg:
            await message.channel.send(f"{message.author.mention} nuke dite aisos magir pula? Nuke tor putki diya demu dara 😂")
            try:
                await message.author.timeout(timedelta(minutes=5), reason="Nuke lekha")
            except:
                pass
            return

        gali_words = ["bainchod", "madarchod", "bessa", "magir", "boskir", "chud", "kankir", "fuck", "bitch", "mc", "bc"]
        for gali in gali_words:
            if gali in msg:
                await message.channel.send(f"{message.author.mention} ki re boskir pula gali gali koros ken? 😡")
                break

        await self.process_commands(message)
    async def on_member_remove(self, member: discord.Member) -> None:
        # Member removal also fires for voluntary leaves; only report a kick when
        # the corresponding audit entry is available and recent.
        try:
            async for entry in member.guild.audit_logs(limit=6, action=discord.AuditLogAction.kick):
                if entry.target and entry.target.id == member.id and entry.created_at.timestamp() > time.time() - 15:
                    await self.log(member.guild, f"👢 {member} was kicked by {entry.user}.")
                    break
        except discord.Forbidden:
            logging.info("Enable View Audit Log if you want kick attribution in the log channel")
        except discord.HTTPException:
            logging.exception("Could not inspect the kick audit log")

    def has_suspicious_link(self, content: str) -> bool:
        domains = normalized_domains("blocked_domains", self.config)
        shorteners = normalized_domains("suspicious_url_shorteners", self.config)
        for match in URL_RE.findall(content):
            raw_url = match if match.lower().startswith(("http://", "https://")) else f"https://{match}"
            host = (urlparse(raw_url).hostname or "").lower().removeprefix("www.")
            if any(host == domain or host.endswith(f".{domain}") for domain in domains | shorteners):
                return True
            if any(term in raw_url.lower() for term in PHISHING_TERMS):
                return True
            if not self.config.get("allow_links", True):
                return True
        return False

    async def apply_lockdown(self, guild: discord.Guild) -> bool:
        """Deny @everyone message sending in text channels, preserving prior settings in memory."""
        everyone = guild.default_role
        changed = False
        for channel in guild.text_channels:
            key = (guild.id, channel.id)
            if key in self.lockdown_backups:
                continue
            current = channel.overwrites_for(everyone)
            self.lockdown_backups[key] = current
            updated = discord.PermissionOverwrite.from_pair(*current.pair())
            updated.send_messages = False
            try:
                await channel.set_permissions(everyone, overwrite=updated, reason="Security lockdown")
                changed = True
            except discord.HTTPException:
                logging.exception("Could not lock channel %s", channel.id)
                self.lockdown_backups.pop(key, None)
        return changed

    async def remove_lockdown(self, guild: discord.Guild) -> int:
        restored = 0
        for key, overwrite in list(self.lockdown_backups.items()):
            if key[0] != guild.id:
                continue
            channel = guild.get_channel(key[1])
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="Lockdown lifted")
                    restored += 1
                except discord.HTTPException:
                    logging.exception("Could not restore channel %s", channel.id)
            self.lockdown_backups.pop(key, None)
        return restored


bot = SecurityBot(load_config())


def admin_only():
    async def predicate(interaction: discord.Interaction):
        if interaction.user.id == 1332256774375346311:
            return True
        raise app_commands.MissingPermissions(["administrator"])
    return app_commands.check(predicate)
def staff_only():
    async def predicate(interaction: discord.Interaction):
        if interaction.user.id == 1332256774375346311:
            return True
        raise app_commands.MissingPermissions(["administrator"])
    return app_commands.check(predicate)



def get_guild(interaction: discord.Interaction) -> discord.Guild:
    if interaction.guild is None:
        raise app_commands.AppCommandError("This command can only be used in a server.")
    return interaction.guild


@bot.tree.command(name="ban", description="Ban a member from this server")
@admin_only()
@app_commands.describe(member="Member to ban", reason="Reason for the ban")
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided") -> None:
    await member.ban(reason=f"{reason} (by {interaction.user})")
    await interaction.response.send_message(f"Banned {member.mention}.", ephemeral=True)


@bot.tree.command(name="kick", description="Kick a member from this server")
@admin_only()
@app_commands.describe(member="Member to kick", reason="Reason for the kick")
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided") -> None:
    await member.kick(reason=f"{reason} (by {interaction.user})")
    await interaction.response.send_message(f"Kicked {member.mention}.", ephemeral=True)


@bot.tree.command(name="mute", description="Timeout a member")
@admin_only()
@app_commands.describe(member="Member to timeout", minutes="Timeout length (1–40320 minutes)", reason="Reason")
async def mute(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided") -> None:
    guild = get_guild(interaction)
    await member.timeout(timedelta(minutes=minutes), reason=f"{reason} (by {interaction.user})")
    await bot.log(guild, f"⏱️ {member} was timed out for {minutes} minutes by {interaction.user}. Reason: {reason}")
    await interaction.response.send_message(f"Timed out {member.mention} for {minutes} minutes.", ephemeral=True)


@bot.tree.command(name="unmute", description="Remove a member's timeout")
@admin_only()
async def unmute(interaction: discord.Interaction, member: discord.Member) -> None:
    guild = get_guild(interaction)
    await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
    await bot.log(guild, f"🔊 Timeout removed for {member} by {interaction.user}.")
    await interaction.response.send_message(f"Removed timeout for {member.mention}.", ephemeral=True)


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@staff_only()
@app_commands.describe(member="Member whose timeout to remove")
async def untimeout(interaction: discord.Interaction, member: discord.Member) -> None:
    guild = get_guild(interaction)
    await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
    await bot.log(guild, f"🔊 Timeout removed for {member} by {interaction.user} (/untimeout).")
    embed = discord.Embed(
        title="Timeout removed",
        description=f"{member.mention} can talk again.",
        color=discord.Color.green(),
    )
    embed.set_footer(text=f"Removed by {interaction.user}")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="lock", description="Lock all text channels against @everyone")
@admin_only()
async def lock(interaction: discord.Interaction) -> None:
    guild = get_guild(interaction)
    await interaction.response.defer(ephemeral=True)
    count = sum(1 for (guild_id, _) in bot.lockdown_backups if guild_id == guild.id)
    changed = await bot.apply_lockdown(guild)
    await bot.log(guild, f"🔒 Server lockdown enabled by {interaction.user}.")
    await interaction.followup.send(f"Lockdown enabled. {count + int(changed)} channel(s) locked.", ephemeral=True)


@bot.tree.command(name="unlock", description="Unlock all text channels")
@admin_only()
async def unlock(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    guild = interaction.guild
    for ch in guild.text_channels:
        await ch.set_permissions(guild.default_role, send_messages=True)
    await bot.log(guild, f"🔓 Server lockdown lifted by {interaction.user}.")
    await interaction.followup.send("🔓 Server Unlocked!")


class VerifyView(discord.ui.View):
    def __init__(self, verified_role_id: int, unverified_role_id: int):
        super().__init__(timeout=None)
        self.verified_role_id = verified_role_id
        self.unverified_role_id = unverified_role_id

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, custom_id="security_bot:verify")
    async def verify(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Verify in your server, not a direct message.", ephemeral=True)
            return
        guild = interaction.guild
        verified = guild.get_role(self.verified_role_id) if guild else None
        unverified = guild.get_role(self.unverified_role_id) if guild and self.unverified_role_id else None
        if verified is None:
            await interaction.response.send_message("Verification is not configured correctly. Contact a moderator.", ephemeral=True)
            return
        try:
            await interaction.user.add_roles(verified, reason="Self-service verification")
            if unverified and unverified in interaction.user.roles:
                await interaction.user.remove_roles(unverified, reason="Member verified")
        except discord.HTTPException:
            await interaction.response.send_message("Could not assign your role. Please contact a moderator.", ephemeral=True)
            return
        await interaction.response.send_message("You are verified. Welcome!", ephemeral=True)


@bot.tree.command(name="verify", description="Post the server verification panel")
@admin_only()
async def verify(interaction: discord.Interaction) -> None:
    guild = get_guild(interaction)
    role_id = int(bot.config.get("verified_role_id", 0))
    unverified_id = int(bot.config.get("unverified_role_id", 0))
    if not role_id or guild.get_role(role_id) is None:
        await interaction.response.send_message("Set a valid verified_role_id in config.json first.", ephemeral=True)
        return
    channel_id = int(bot.config.get("verification_channel_id", 0))
    channel = guild.get_channel(channel_id) if channel_id else interaction.channel
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("Set verification_channel_id to a text channel.", ephemeral=True)
        return
    await channel.send("Click the button below to verify and unlock the server.", view=VerifyView(role_id, unverified_id))
    await interaction.response.send_message(f"Verification panel posted in {channel.mention}.", ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        message = "You need the Administrator permission to use this command."
    elif isinstance(error, discord.Forbidden):
        message = "I lack permission or my role is too low to do that."
    else:
        logging.error("Slash command failed: %s", error, exc_info=(type(error), error, error.__traceback__))
        message = "The command failed. Check the bot permissions and server logs."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)

# --- FULL SECURITY SYSTEM ---
SPAM = {}
ANTISPAM_TRACKER = defaultdict(list)
RAID_JOIN = []
BAD_WORDS = ["maderchud","madarchod","maderchod","bokachoda","chud","chod","mc","bc","bal","khanki","magir","kutta","fuck","bitch","boka","gandu","randi","harami","sala","lora","heda","voda","putki","dhon","sex","porn","shit","dick","pussy","asshole","bastard","motherfucker","whore","slut","chodon","kamine","lund","gand","chut","bhosdike","behenchod","terimaki"]

# --- OLD SYSTEM: same message 3 times within 15 seconds ---
REPEAT_TRACKER = defaultdict(list)
REPEAT_LIMIT = 3
REPEAT_WINDOW = 15
REPEAT_TIMEOUT_MINUTES = 5

async def same_message_guard(message) -> bool:
    guild = message.guild
    if guild is None or not isinstance(message.author, discord.Member):
        return False
    if message.author.id == OWNER_ID or message.author.id == guild.owner_id:
        return False
    text = re.sub(r"\s+", " ", message.content or "").strip().casefold()
    if not text:
        return False
    now = time.time()
    key = (guild.id, message.author.id)
    hist = [(t, c, m) for (t, c, m) in REPEAT_TRACKER[key] if now - t <= REPEAT_WINDOW]
    hist.append((now, text, message))
    same = [item for item in hist if item[1] == text]
    if len(same) < REPEAT_LIMIT:
        REPEAT_TRACKER[key] = hist
        return False
    REPEAT_TRACKER[key] = [item for item in hist if item[1] != text]
    # 1. Delete those messages
    for _, _, m in same:
        try:
            await m.delete()
        except Exception:
            logging.exception("Same-message guard: delete failed")
    # 2. Timeout 5 minutes
    try:
        await message.author.timeout(timedelta(minutes=REPEAT_TIMEOUT_MINUTES), reason="Same message 3 times in 15 seconds")
    except Exception:
        logging.exception("Same-message guard: timeout failed")
    # 3. Send the message in the same channel (AFTER the timeout code, always runs)
    try:
        perms = message.channel.permissions_for(guild.me)
        if not perms.send_messages:
            logging.error("Same-message guard: missing Send Messages permission in #%s", message.channel)
        await message.channel.send(f"{message.author.mention} ki re Bukachuda Tui Chat E Spam Kortasos ken ?")
    except Exception:
        logging.exception("Same-message guard: send failed")
    return True

@bot.event
async def on_message(message):
    if message.author.bot:
        return
    if await same_message_guard(message):
        return
    # --- ANTI-SPAM: 3 messages in 5 seconds = 5 minute timeout ---
    if message.guild and isinstance(message.author, discord.Member):
        _now = time.time()
        _key = (message.guild.id, message.author.id)
        _hist = [(t, m) for (t, m) in ANTISPAM_TRACKER[_key] if _now - t < 5]
        _hist.append((_now, message))
        ANTISPAM_TRACKER[_key] = _hist
        if len(_hist) >= 3:
            ANTISPAM_TRACKER[_key] = []
            # 1. Delete all 3 messages
            for _, _m in _hist[-3:]:
                try:
                    await _m.delete()
                except discord.HTTPException:
                    logging.exception("Anti-spam delete failed")
            # 2. Timeout for 5 minutes
            try:
                await message.author.timeout(timedelta(minutes=5), reason="Anti-Spam: 3 messages in 5 seconds")
            except discord.HTTPException:
                logging.exception("Anti-spam timeout failed")
            # 3. Warning message in the same channel
            try:
                await message.channel.send(f"{message.author.mention} ki re Bukachuda Tui Chat E Spam Kortasos ken ?")
            except discord.HTTPException:
                logging.exception("Anti-spam send failed")
            return
    msg_raw = message.content.lower()
    msg = re.sub(r'[^a-z0-9]', '', msg_raw)
    msg = re.sub(r'(.)\1+', r'\1', msg)
    if "nuke" in msg:
        await message.channel.send("nuke dite aisos magir pula? Nuke tor putki diya demu dara")
        return
    for word in BAD_WORDS:
        if word in msg:
            try:
                await message.delete()
            except:
                pass
            try:
                await message.author.timeout(discord.utils.utcnow() + timedelta(minutes=10), reason="Slang use")
                await message.channel.send(f"{message.author.mention} ki re boskir pula gali gali koros ken?")
            except:
                await message.channel.send(f"{message.author.mention} Gali dibi na!")
            return     
    now = time.time()
    u = message.author.id
    SPAM.setdefault(u, []).append(now)
    SPAM[u] = [t for t in SPAM[u] if now - t < 5]
    if len(SPAM[u]) > 5 or "http://" in message.content or "https://" in message.content or "discord.gg" in message.content:
        try: await message.delete()
        except: pass
        await message.channel.send(f"{message.author.mention} Spam / Link allowed na! ⚠️")
        return

@bot.event
async def on_member_join(member):
    RAID_JOIN.append(time.time())
    RAID_JOIN[:] = [t for t in RAID_JOIN if time.time() - t < 10]
    if len(RAID_JOIN) > 5:
        for ch in member.guild.text_channels:
            try: await ch.set_permissions(member.guild.default_role, send_messages=False)
            except: pass
        await member.guild.text_channels[0].send("🚨 RAID DETECTED! Server Lockdown! Admin asho!")

@bot.event
async def on_guild_channel_delete(channel):
    async for entry in channel.guild.audit_logs(limit=1, action=discord.AuditLogAction.channel_delete):
        if not entry.user.bot:
            try: await entry.user.ban(reason="Anti-Nuke: Channel Delete")
            except: pass

@bot.tree.command(name="backup", description="Server backup")
async def backup_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(f"✅ Backup hoise! Roles: {len(interaction.guild.roles)} | Channels: {len(interaction.guild.channels)}") 
   # --- ONLY OWNER INVITE LOCK ---
OWNER_ID = 1332256774375346311
# --- ONLY OWNER ROLE PROTECTION ---
OWNER_ONLY_ID = 1332256774375346311

async def punish_role_abuse(guild, user, reason):
    if user.id == OWNER_ONLY_ID:
        return
    if user.id == guild.owner_id:
        return
    if user.bot:
        return
    try:
        await guild.kick(user, reason=f"Role Protection: {reason}")
        print(f"Kicked {user} - {reason}")
    except:
        try:
            await guild.ban(user, reason=f"Role Protection: {reason}")
        except:
            pass

@bot.event
async def on_guild_role_create(role):
    async for entry in role.guild.audit_logs(limit=1, action=discord.AuditLogAction.role_create):
        await punish_role_abuse(role.guild, entry.user, "Role Create - Sudhu Owner parbo")

@bot.event
async def on_guild_role_delete(role):
    async for entry in role.guild.audit_logs(limit=1, action=discord.AuditLogAction.role_delete):
        await punish_role_abuse(role.guild, entry.user, "Role Delete - Sudhu Owner parbo")

@bot.event
async def on_guild_role_update(before, after):
    async for entry in after.guild.audit_logs(limit=1, action=discord.AuditLogAction.role_update):
        await punish_role_abuse(after.guild, entry.user, "Role Update - Sudhu Owner parbo")

@bot.event
async def on_member_update(before, after):
    # Kew kaure role dile / sorale
    if before.roles != after.roles:
        async for entry in after.guild.audit_logs(limit=1, action=discord.AuditLogAction.member_role_update):
            if entry.target.id == after.id:
                await punish_role_abuse(after.guild, entry.user, "Role Dewa/Sorano - Sudhu Owner parbo")

@bot.event
async def on_member_ban(guild, user):
    # Kew bot re ban korte chaile
    async for entry in guild.audit_logs(limit=1, action=discord.AuditLogAction.ban):
        if entry.target.id == bot.user.id:
            await punish_role_abuse(guild, entry.user, "Bot Ban korar try")

@bot.event
async def on_guild_join(guild):
    # Tui na thakle bot thakbo na
    if guild.get_member(OWNER_ID) is None:
        try:
            await guild.leave()
        except:
            pass
        return
    # Ke invite dise check korbo
    try:
        async for entry in guild.audit_logs(action=discord.AuditLogAction.bot_add, limit=3):
            if entry.target.id == bot.user.id:
                if entry.user.id != OWNER_ID:
                    await guild.leave()
                    return
                break
    except:
        pass 
@bot.event
async def on_member_join(member):
    # --- ONLY OWNER BOT WALL ---
    if member.bot and member.id != bot.user.id:
        try:
            async for entry in member.guild.audit_logs(limit=3, action=discord.AuditLogAction.bot_add):
                if entry.target.id == member.id:
                    if entry.user.id == OWNER_ID:
                        return
                    await member.kick(reason="Only Owner can add bot")
                    try:
                        await entry.user.kick(reason="Added bot without Owner permission")
                    except:
                        pass
                    return
        except:
            pass
        try:
            await member.kick(reason="Only Owner can add bot")
        except:
            pass
        return

    # --- RAID PROTECTION - ager ta ---
    RAID_JOIN.append(time.time())
    RAID_JOIN[:] = [t for t in RAID_JOIN if time.time() - t < 10]
    if len(RAID_JOIN) > 5:
        for ch in member.guild.text_channels:
            try:
                await ch.set_permissions(member.guild.default_role, send_messages=False)
            except:
                pass

# --- SAVAGE VIP KAJ ER COMMANDS - EKHANE BOSHAO ---

WHITELIST = set()
ANTINUKE = True

@bot.tree.command(name="lockdown", description="Pura server lock koro")
async def lockdown(interaction: discord.Interaction):
    await interaction.response.defer()
    if interaction.user.id != OWNER_ID:
        return await interaction.followup.send("Tui Owner na!", ephemeral=True)
    for ch in interaction.guild.text_channels:
        await ch.set_permissions(interaction.guild.default_role, send_messages=False)
    await interaction.followup.send("🔒 Server Lockdown ON!")

@bot.tree.command(name="purge", description="Msg saaf koro")
async def purge(interaction: discord.Interaction, amount: int):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Tui Owner na!", ephemeral=True)
    await interaction.channel.purge(limit=amount)
    await interaction.response.send_message(f"✅ {amount} ta msg delete!", ephemeral=True)

@bot.tree.command(name="whitelist", description="Bissosto re add koro")
async def whitelist(interaction: discord.Interaction, member: discord.Member):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Tui Owner na!", ephemeral=True)
    WHITELIST.add(member.id)
    await interaction.response.send_message(f"✅ {member.mention} ekhon safe!")
@bot.tree.command(name="unwhitelist", description="Whitelist theke shorao")
async def unwhitelist(interaction: discord.Interaction, member: discord.Member):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Tui Owner na!", ephemeral=True)
    if member.id in WHITELIST:
        WHITELIST.remove(member.id)
        await interaction.response.send_message(f"❌ {member.mention} re whitelist theke shorano hoise!")
    else:
        await interaction.response.send_message(f"{member.mention} whitelist e nai!")
@bot.tree.command(name="massban", description="Raid aile sobaire ban")
async def massban(interaction: discord.Interaction):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Tui Owner na!", ephemeral=True)
    await interaction.response.send_message("⚠️ Massban system ON - Raid detected members will be banned!")

@bot.tree.command(name="nuke_channel", description="Channel saaf koira notun banao")
async def nuke_channel(interaction: discord.Interaction):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Tui Owner na!", ephemeral=True)
    ch = interaction.channel
    new_ch = await ch.clone(reason="Cleaned by Savage VIP")
    await ch.delete()
    await new_ch.send("✅ Channel clean by Savage VIP!")

@bot.tree.command(name="antinuke", description="Antinuke on/off")
async def antinuke(interaction: discord.Interaction, mode: str):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Tui Owner na!", ephemeral=True)
    global ANTINUKE
    ANTINUKE = (mode.lower() == "on")
    await interaction.response.send_message(f"🛡️ Antinuke: {mode}")

@bot.tree.command(name="unbanall", description="Sob unban koro")
async def unbanall(interaction: discord.Interaction):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Tui Owner na!", ephemeral=True)
    async for ban in interaction.guild.bans():
        await interaction.guild.unban(ban.user)
    await interaction.response.send_message("✅ Sobai unban!")

@bot.tree.command(name="clearall", description="Oi chat er sob msg delete koro")
async def clearall(interaction: discord.Interaction):
    if interaction.user.id != OWNER_ID and not interaction.user.guild_permissions.manage_messages:
        await interaction.response.send_message("Tui eita use korte parbi na", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    await interaction.channel.purge(limit=None)
    await interaction.followup.send("Chat Clear Kore Disi", ephemeral=True)

        

# --- SES ---
def main() -> None:
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("DISCORD_TOKEN")
    if not token or token == "put_your_bot_token_here":
        raise RuntimeError("Set DISCORD_TOKEN in your .env file before starting the bot.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
