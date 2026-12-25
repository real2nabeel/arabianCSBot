"""Player reports from the game server (/calladmin in game).

The game writes them to the players database (call_reports, call_report_entries). Every few seconds the new and changed
ones are read: each report is one message in CALL_REPORTS_CHANNEL_ID, edited as things happen, with buttons to take it
or close it. The staff role is pinged when no admin was on the server, or when a second player reports the same one.
A blank channel ID turns the cog off, and a channel @everyone can view is refused.
"""
import asyncio
import logging
import re
from datetime import timedelta, timezone

import discord
from discord.ext import commands, tasks

from utils.constants import (
    CALL_REPORTS_CHANNEL_ID, CALL_REPORTS_PING_ROLE_ID, CALL_REPORTS_POLL_SECONDS, CALL_REPORTS_STAFF_ROLE_IDS,
    DB_NAME_BANS, GUILD_ID,
)
from utils.embeds import make_embed

logger = logging.getLogger(__name__)

PING_MAX_AGE = timedelta(minutes=15)   # nobody is pinged for older reports, e.g. after the bot was off
OPEN = {"open", "taken"}
COLOURS = {"open": discord.Colour.red(), "taken": discord.Colour.orange(),
           "handled": discord.Colour.green(), "false": discord.Colour.light_grey()}
VERBS = {"taken": "Taken", "handled": "Handled", "false": "Closed as a false report"}
STEAM_RE = re.compile(r"^STEAM_[0-5]:([01]):(\d+)$")
NO_ACCESS = {1044, 1049, 1142, 1143, 1146}   # MySQL: no rights, or no such database or table
REPORT_COLUMNS = ("id, created_at, updated_at, map_name, target_auth, target_name, target_key, admins_online, "
                  "reporters, status, staff_name, staff_via, rev")


def clean(text, limit=100):
    """Text typed by players, safe to show in a message."""
    text = "".join(c if c.isprintable() else " " for c in str(text or ""))
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text))[:limit].strip() or "-"


def steam_profile(auth):
    """Steam profile link for a Steam ID, None for other IDs."""
    match = STEAM_RE.match(auth or "")
    if not match:
        return None
    return f"https://steamcommunity.com/profiles/{76561197960265728 + int(match[2]) * 2 + int(match[1])}"


def needs_ping(report, now):
    """No admin was on, or several players reported the same one; only while it is open and new."""
    return (report["status"] == "open"
            and (report["admins_online"] == 0 or report["reporters"] >= 2)
            and now - report["updated_at"].replace(tzinfo=timezone.utc) < PING_MAX_AGE)


def build_embed(report, entries, history):
    """``history``: hours played, bans, last_ban, earlier; a value that is None is left out."""
    status = report["status"]
    embed = make_embed(section="Player reports", title=f"Report: {clean(report['target_name'], 80)}",
                       color=COLOURS[status], timestamp=report["created_at"].replace(tzinfo=timezone.utc))
    profile = steam_profile(report["target_auth"])
    embed.add_field(name="Player", value=f"`{report['target_auth']}`" + (f"\n[Steam profile]({profile})" if profile else ""))
    embed.add_field(name="Map", value=clean(report["map_name"]))
    embed.add_field(name="Admins in game", value=str(report["admins_online"] or "None"))

    lines = [f"**{clean(e['reason'])}** by {clean(e['reporter_name'], 40)} (`{e['reporter_auth']}`)" for e in entries]
    shown = lines[:6] + ([f"and {len(lines) - 6} more"] if len(lines) > 6 else [])
    embed.add_field(name="Reported for", value="\n".join(shown)[:1024] or "-", inline=False)

    past = []
    if history.get("hours") is not None:
        past.append(f"Playtime: {history['hours']} h")
    if history.get("bans") is not None:
        past.append(f"Earlier bans: {history['bans']}" + (f" (last: {clean(history['last_ban'])})" if history["bans"] else ""))
    past.append(f"Earlier reports: {history['earlier']}")
    embed.add_field(name="History", value="\n".join(past), inline=False)

    if status == "open":
        text = "Open"
    else:
        where = "in game" if report["staff_via"] == "game" else "on Discord"
        text = f"{VERBS[status]} by {clean(report['staff_name'], 40)} {where}"
    embed.add_field(name="Status", value=text, inline=False)
    embed.set_footer(text=f"Report {report['id']}")
    return embed


def build_view(report):
    """Buttons for what can still be done; none once it is closed."""
    if report["status"] not in OPEN:
        return None
    view = discord.ui.View(timeout=None)
    if report["status"] == "open":
        view.add_item(ReportButton("taken", report["id"]))
    view.add_item(ReportButton("handled", report["id"]))
    view.add_item(ReportButton("false", report["id"]))
    return view


class ReportButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"callreport:(?P<status>taken|handled|false):(?P<id>[0-9]+)"):
    """The report is in the button's ID, so buttons keep working after a restart."""
    LABELS = {"taken": ("Take", discord.ButtonStyle.primary), "handled": ("Handled", discord.ButtonStyle.success),
              "false": ("False report", discord.ButtonStyle.secondary)}

    def __init__(self, status, report_id):
        self.status, self.report_id = status, int(report_id)
        label, style = self.LABELS[status]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"callreport:{status}:{report_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["status"], match["id"])

    async def callback(self, interaction):
        cog = interaction.client.get_cog("CallReports")
        if cog is None:
            await interaction.response.send_message("Reports are off right now.", ephemeral=True)
            return
        await cog.press(interaction, self.report_id, self.status)


class CallReports(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.posted = {}   # report id -> {"message_id", "rev", "pinged"}
        self.bans_readable = True
        self.lock = asyncio.Lock()   # the timer and a button never handle the same report at once
        self.last_error = None

    async def cog_load(self):
        if not CALL_REPORTS_CHANNEL_ID:
            return
        if not GUILD_ID or not CALL_REPORTS_PING_ROLE_ID:
            raise ValueError("GUILD_ID and CALL_REPORTS_PING_ROLE_ID are required for player reports")
        await self.bot.db_bot.execute(
            "CREATE TABLE IF NOT EXISTS call_report_messages ("
            "report_id INT UNSIGNED NOT NULL PRIMARY KEY, message_id BIGINT UNSIGNED NOT NULL, "
            "rev INT UNSIGNED NOT NULL, pinged BOOLEAN NOT NULL DEFAULT 0) CHARACTER SET utf8mb4")
        rows = await self.bot.db_bot.fetch_all(
            "SELECT report_id, message_id, rev, pinged FROM call_report_messages ORDER BY report_id DESC LIMIT 1000")
        self.posted = {r["report_id"]: {k: r[k] for k in ("message_id", "rev", "pinged")} for r in rows}
        self.bot.add_dynamic_items(ReportButton)
        self.check.change_interval(seconds=CALL_REPORTS_POLL_SECONDS)
        self.check.start()

    async def cog_unload(self):
        self.check.cancel()
        self.bot.remove_dynamic_items(ReportButton)

    @tasks.loop(seconds=5)
    async def check(self):
        try:
            await self.post_changes()
            self.last_error = None
        except Exception as e:   # the database or Discord is away: try again next time
            error = f"{type(e).__name__}: {e}"
            if error != self.last_error:   # not every few seconds
                logger.warning("Player reports: %s", error)
            self.last_error = error

    @check.before_loop
    async def before_check(self):
        await self.bot.wait_until_ready()

    async def channel(self):
        channel = self.bot.get_channel(CALL_REPORTS_CHANNEL_ID) or await self.bot.fetch_channel(CALL_REPORTS_CHANNEL_ID)
        if channel.permissions_for(channel.guild.default_role).view_channel:
            raise RuntimeError("not posting: everyone can view the channel")
        return channel

    async def post_changes(self):
        async with self.lock:
            reports = await self.bot.db_players.fetch_all(
                f"SELECT {REPORT_COLUMNS} FROM call_reports WHERE updated_at > UTC_TIMESTAMP() - INTERVAL 1 DAY ORDER BY id")
            failed = None
            for report in reports:
                known = self.posted.get(report["id"])
                if known is None or known["rev"] != report["rev"]:
                    try:
                        await self.show(report)
                    except Exception as e:   # one bad report must not hold up the others
                        failed = e
            if failed:
                raise failed

    async def show(self, report):
        """Post the report, or bring its message up to date."""
        channel = await self.channel()
        entries = await self.bot.db_players.fetch_all(
            "SELECT reporter_auth, reporter_name, reason FROM call_report_entries WHERE report_id = %s ORDER BY created_at",
            (report["id"],))
        embed, view = build_embed(report, entries, await self.history(report)), build_view(report)
        known = self.posted.get(report["id"])
        ping = not (known and known["pinged"]) and needs_ping(report, discord.utils.utcnow())
        why = (f"{report['reporters']} players reported the same player" if report["reporters"] >= 2
               else "New report and no admin is on the server")
        text = f"<@&{CALL_REPORTS_PING_ROLE_ID}> {why}"
        mentions = discord.AllowedMentions(everyone=False, users=False, replied_user=False,
                                           roles=[discord.Object(CALL_REPORTS_PING_ROLE_ID)])
        if known is None:
            extra = {"view": view} if view else {}
            message = await channel.send(content=text if ping else None, embed=embed, allowed_mentions=mentions, **extra)
            message_id = message.id
        else:
            message_id = known["message_id"]
            message = channel.get_partial_message(message_id)
            try:
                await message.edit(embed=embed, view=view)
                if ping:   # editing a message does not notify anyone
                    await message.reply(text, allowed_mentions=mentions)
            except discord.NotFound:
                pass   # deleted by hand: leave it
        await self.remember(report["id"], message_id, report["rev"], bool(ping or (known and known["pinged"])))

    async def remember(self, report_id, message_id, rev, pinged):
        self.posted[report_id] = {"message_id": message_id, "rev": rev, "pinged": pinged}
        await self.bot.db_bot.execute(
            "INSERT INTO call_report_messages (report_id, message_id, rev, pinged) VALUES (%s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE message_id = VALUES(message_id), rev = VALUES(rev), pinged = VALUES(pinged)",
            (report_id, message_id, rev, pinged))

    async def history(self, report):
        auth = report["target_auth"]
        history = {"hours": None, "bans": None, "last_ban": None}
        row = await self.bot.db_players.fetch_one(
            "SELECT COUNT(*) AS n FROM call_reports WHERE target_auth = %s AND id < %s", (auth, report["id"]))
        history["earlier"] = row["n"]
        if report["target_key"]:
            row = await self.bot.db_history.fetch_one(
                "SELECT `Played Time` AS seconds FROM rank_system WHERE `Player` = %s", (report["target_key"],))
            history["hours"] = int((row or {}).get("seconds") or 0) // 3600
        if self.bans_readable:
            try:
                rows = await self.bot.db_players.fetch_all(
                    f"SELECT ban_reason FROM `{DB_NAME_BANS}`.amx_bans WHERE player_id = %s ORDER BY ban_created DESC", (auth,))
                history["bans"] = len(rows)
                history["last_ban"] = rows[0]["ban_reason"] if rows else None
            except Exception as e:
                if not e.args or e.args[0] not in NO_ACCESS:
                    raise
                self.bans_readable = False   # show the rest without it
                logger.warning("Player reports: earlier bans are not shown, no access to them (%s)", e.args[0])
        return history

    async def press(self, interaction, report_id, status):
        """A button: take or close the report, then update its message."""
        allowed = CALL_REPORTS_STAFF_ROLE_IDS or {CALL_REPORTS_PING_ROLE_ID}
        if not any(role.id in allowed for role in getattr(interaction.user, "roles", [])):
            await interaction.response.send_message("Only admins can do this.", ephemeral=True)
            return
        await interaction.response.defer()
        staff = "".join(c for c in interaction.user.display_name if c.isprintable())[:31].strip() or interaction.user.name[:31]
        row = await self.bot.db_players.fetch_one("CALL report_set(%s, %s, %s, 'discord')", (report_id, status, staff))
        if not row or not row["changed"]:
            if row and row["status"]:
                text = f"{VERBS.get(row['status'], 'Changed')} already by {clean(row['staff_name'], 40)}."
            else:
                text = "That report does not exist any more."
            await interaction.followup.send(text, ephemeral=True)
        await self.post_changes()


async def setup(bot):
    await bot.add_cog(CallReports(bot))
