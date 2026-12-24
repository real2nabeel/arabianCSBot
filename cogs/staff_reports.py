"""Posts reports that jobs on the host leave for the staff.

A job writes STAFF_REPORTS_DIR/<name>.json: {"title", "text", "alert": bool, "fields": [{"name", "value"}]}. Every few
minutes each new one is posted to STAFF_REPORTS_CHANNEL_ID, oldest first, and moved to posted/. A blank channel ID turns
the cog off, and a channel @everyone can view is refused.
"""
import json
import os

import discord
from discord.ext import commands, tasks

from utils.constants import STAFF_REPORTS_CHANNEL_ID, STAFF_REPORTS_DIR

ALERT, QUIET = 0xE67E22, 0x95A5A6
MAX_TOTAL = 5900   # Discord allows 6000 characters in one embed


def build_embed(report):
    """The report as an embed, cut to Discord's limits."""
    embed = discord.Embed(title=str(report.get("title") or "Report")[:256],
                          description=str(report.get("text") or "")[:4000] or None,
                          color=ALERT if report.get("alert") else QUIET)
    for field in (report.get("fields") or [])[:25]:
        name, value = str(field.get("name") or "-")[:256], str(field.get("value") or "-")[:1024]
        if len(embed) + len(name) + len(value) > MAX_TOTAL:
            embed.set_footer(text="Cut short: too long for one message.")
            break
        embed.add_field(name=name, value=value, inline=False)
    return embed


def waiting(folder):
    """Report files that have not been posted, oldest first."""
    if not os.path.isdir(folder):
        return []
    return [os.path.join(folder, n) for n in sorted(os.listdir(folder)) if n.endswith(".json")]


class StaffReports(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        if STAFF_REPORTS_CHANNEL_ID:
            self.check.start()

    def cog_unload(self):
        self.check.cancel()

    @tasks.loop(minutes=5)
    async def check(self):
        try:
            await self.post_waiting()
        except Exception as e:
            print(f"[staff reports] {type(e).__name__}: {e}")

    @check.before_loop
    async def before_check(self):
        await self.bot.wait_until_ready()

    async def post_waiting(self):
        files = waiting(STAFF_REPORTS_DIR)
        if not files:
            return
        channel = (self.bot.get_channel(STAFF_REPORTS_CHANNEL_ID)
                   or await self.bot.fetch_channel(STAFF_REPORTS_CHANNEL_ID))
        if channel.permissions_for(channel.guild.default_role).view_channel:
            print("[staff reports] not posting: everyone can view the channel")
            return
        done = os.path.join(STAFF_REPORTS_DIR, "posted")
        os.makedirs(done, exist_ok=True)
        for path in files:
            try:
                with open(path, encoding="utf8") as f:
                    report = json.load(f)
                embed = build_embed(report)
            except (OSError, ValueError, AttributeError) as e:
                print(f"[staff reports] skipping {os.path.basename(path)}: {type(e).__name__}")
                os.replace(path, path + ".bad")
                continue
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            os.replace(path, os.path.join(done, os.path.basename(path)))


async def setup(bot):
    await bot.add_cog(StaffReports(bot))
