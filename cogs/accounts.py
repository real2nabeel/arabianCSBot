"""Game accounts on Discord: /link, /unlink, /rank and in-game rank roles.

A player with a game account types /discord in game and gets a 6-character
code (valid 10 minutes). /link <code> here ties that account to the member.
Linked members get one role for their rank tier this season (Bronze I ..
Legend, see utils/tiers.py), kept up to date every few minutes; Unranked
members get none. Tier roles are found by name (any capitalisation), or made
with /rankroles create (server owner and RANK_ROLES_USER_IDS), which remembers
them so they can be renamed afterwards.
"""

import re

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.constants import RANK_ROLE_SYNC_MINUTES, RANK_ROLES_USER_IDS
from utils.embeds import make_embed
from utils.tiers import TIER_NAMES, row_tier, tier_name

CODE_RE = re.compile(r"^[A-Z0-9]{6}$")


TIER_COLUMNS = "username, discord_id, level, rounds, min_rounds, place, ranked"


def _role_key(name):
    """Tier name as roles are matched: any capitalisation and spacing."""
    return " ".join(name.lower().split())


class Accounts(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.sync_roles.change_interval(minutes=RANK_ROLE_SYNC_MINUTES)
        self.sync_roles.start()

    def cog_unload(self):
        self.sync_roles.cancel()

    @property
    def players(self):
        return self.bot.db_players

    @property
    def seasonal(self):
        return self.bot.db_live

    # ------------------------------------------------------------------ #
    # /link, /unlink
    # ------------------------------------------------------------------ #
    @app_commands.command(name="link", description="Link your game account (type /discord in game for a code)")
    @app_commands.describe(code="The 6-character code from /discord in game")
    async def link(self, interaction: discord.Interaction, code: str):
        await interaction.response.defer(ephemeral=True)
        code = code.strip().upper()
        if not CODE_RE.match(code):
            await interaction.followup.send("That is not a valid code. Type /discord in game to get one.", ephemeral=True)
            return

        mine = await self.players.fetch_one(
            "SELECT username FROM accounts WHERE discord_id = %s", (interaction.user.id,))
        if mine:
            await interaction.followup.send(
                f"Your Discord is already linked to **{mine['username']}**. Use /unlink first.", ephemeral=True)
            return

        # Taking the code and using it is one statement, so a code works once.
        row = await self.players.fetch_one(
            "DELETE FROM discord_codes WHERE code = %s AND expires_at > UTC_TIMESTAMP() RETURNING account_id",
            (code,))
        if not row:
            await interaction.followup.send(
                "That code is wrong or expired. Type /discord in game for a new one.", ephemeral=True)
            return

        try:
            done = await self.players.execute(
                "UPDATE accounts SET discord_id = %s WHERE id = %s AND discord_id IS NULL",
                (interaction.user.id, row["account_id"]))
        except Exception:  # unique discord_id: linked from another code meanwhile
            done = 0
        if not done:
            await interaction.followup.send("That account is already linked to a Discord.", ephemeral=True)
            return

        account = await self.seasonal.fetch_one(
            f"SELECT {TIER_COLUMNS} FROM account_tiers WHERE account_id = %s", (row["account_id"],))
        await self._sync_member(interaction.guild, interaction.user.id, row_tier(account) if account else 0)
        name = account["username"] if account else "your account"
        await interaction.followup.send(f"Linked to **{name}**. Your rank role follows your in-game rank title.",
                                        ephemeral=True)

    @app_commands.command(name="unlink", description="Unlink your game account from your Discord")
    async def unlink(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        done = await self.players.execute(
            "UPDATE accounts SET discord_id = NULL WHERE discord_id = %s", (interaction.user.id,))
        if not done:
            await interaction.followup.send("Your Discord is not linked to a game account.", ephemeral=True)
            return
        await self._sync_member(interaction.guild, interaction.user.id, 0)
        await interaction.followup.send("Unlinked. Your rank role was removed.", ephemeral=True)

    # ------------------------------------------------------------------ #
    # /rank
    # ------------------------------------------------------------------ #
    @app_commands.command(name="rank", description="Rank title of a game account this season (yours if left empty)")
    @app_commands.describe(username="Account username", member="A member with a linked account")
    async def rank(self, interaction: discord.Interaction, username: str = None,
                   member: discord.Member = None):
        await interaction.response.defer()
        if username:
            row = await self.seasonal.fetch_one(
                f"SELECT {TIER_COLUMNS} FROM account_tiers WHERE username = %s", (username,))
            missing = f"No account named **{username}**."
        else:
            who = member or interaction.user
            row = await self.seasonal.fetch_one(
                f"SELECT {TIER_COLUMNS} FROM account_tiers WHERE discord_id = %s", (who.id,))
            missing = ("You have not linked a game account. Type /discord in game, then /link here."
                       if who == interaction.user else f"**{who.display_name}** has not linked a game account.")
        if not row:
            await interaction.followup.send(missing, ephemeral=True)
            return

        tier = row_tier(row)
        rounds, need = int(row["rounds"]), int(row["min_rounds"])
        embed = make_embed(section="Game account", title=f"🎖️ {row['username']}",
                           description=f"**{tier_name(tier)}** this season")
        embed.add_field(name="🎮 Level", value=str(row["level"]), inline=True)
        if tier:
            embed.add_field(name="🏆 Place", value=f"{int(row['place'])} of {int(row['ranked'])} ranked", inline=True)
        else:
            embed.add_field(name="⏳ Rounds", value=f"{min(rounds, need)} / {need} to get a rank title", inline=True)
        if row["discord_id"]:
            embed.add_field(name="Discord", value=f"<@{row['discord_id']}>", inline=False)
        await interaction.followup.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------ #
    # /rankroles create  (server owner and RANK_ROLES_USER_IDS)
    # ------------------------------------------------------------------ #
    rankroles = app_commands.Group(name="rankroles", description="In-game rank roles")

    @rankroles.command(name="create", description="Create the missing rank title roles")
    async def rankroles_create(self, interaction: discord.Interaction):
        if interaction.user.id != interaction.guild.owner_id and interaction.user.id not in RANK_ROLES_USER_IDS:
            await interaction.response.send_message("You are not allowed to do this.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        known = await self._rank_roles(guild)
        made = []
        try:
            # Best first: a new role goes in at the bottom, so Legend ends up on top.
            for tier in range(len(TIER_NAMES), 0, -1):
                if guild.get_role(known.get(tier, 0)):
                    await self.bot.db_bot.set_rank_role(guild.id, tier, known[tier])
                    continue
                role = await guild.create_role(name=tier_name(tier), hoist=True, reason="Rank title role")
                await self.bot.db_bot.set_rank_role(guild.id, tier, role.id)
                made.append(role.name)
        except discord.Forbidden:
            await interaction.followup.send("I need the Manage Roles permission.", ephemeral=True)
            return
        await interaction.followup.send(
            (f"Created {len(made)} roles: {', '.join(made)}. Move them below my role so I can hand them out."
             if made else "All rank roles exist already."), ephemeral=True)
        await self._sync_guild(guild)

    # ------------------------------------------------------------------ #
    # Role sync
    # ------------------------------------------------------------------ #
    @tasks.loop(minutes=5)
    async def sync_roles(self):
        for guild in self.bot.guilds:
            try:
                await self._sync_guild(guild)
            except Exception as e:  # keep the loop alive; try again next time
                print(f"rank role sync failed in {guild.id}: {e}")

    @sync_roles.before_loop
    async def _before_sync(self):
        await self.bot.wait_until_ready()

    async def _sync_guild(self, guild):
        roles = await self._rank_roles(guild)
        if not roles:
            return
        rows = await self.seasonal.fetch_all(
            f"SELECT {TIER_COLUMNS} FROM account_tiers WHERE discord_id IS NOT NULL")
        wanted = {int(r["discord_id"]): row_tier(r) for r in rows}
        holders = {m.id for rid in roles.values() if (role := guild.get_role(rid)) for m in role.members}
        for member_id in holders | wanted.keys():
            await self._sync_member(guild, member_id, wanted.get(member_id, 0), roles)

    async def _rank_roles(self, guild):
        """tier -> role id: roles saved by /rankroles create, else a role with the tier's name."""
        saved = await self.bot.db_bot.list_rank_roles(guild.id)
        roles = {tier: rid for tier, rid in saved.items() if 1 <= tier <= len(TIER_NAMES) and guild.get_role(rid)}
        by_name = {_role_key(r.name): r.id for r in guild.roles}
        for tier, name in enumerate(TIER_NAMES, start=1):
            if tier not in roles and _role_key(name) in by_name:
                roles[tier] = by_name[_role_key(name)]
        return roles

    async def _sync_member(self, guild, member_id, tier, roles=None):
        """Give the member the role of their tier and take any other tier role away (Unranked: none)."""
        if roles is None:
            roles = await self._rank_roles(guild)
        member = guild.get_member(member_id)
        if member is None or not roles:
            return
        target = guild.get_role(roles.get(tier, 0))
        extra = [r for r in member.roles if r.id in roles.values() and r != target]
        try:
            if extra:
                await member.remove_roles(*extra, reason="Rank title changed")
            if target and target not in member.roles:
                await member.add_roles(target, reason="Rank title")
        except discord.HTTPException:
            pass


async def setup(bot):
    await bot.add_cog(Accounts(bot))
