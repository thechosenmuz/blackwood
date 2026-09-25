import os
import sys
import json
import time
import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
NITRADO_TOKEN = os.environ["NITRADO_TOKEN"]
NITRADO_SERVICE_ID = os.environ["NITRADO_SERVICE_ID"]

# Never poll faster than every 5 minutes: keeps Nitrado API usage tiny and
# respects Discord's limit of 2 channel renames per 10 minutes.
UPDATE_SECONDS = max(int(os.getenv("UPDATE_SECONDS", "300")), 300)

API_URL = f"https://api.nitrado.net/services/{NITRADO_SERVICE_ID}/gameservers"
CONFIG_PATH = os.getenv("CONFIG_PATH", "config.json")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dayz-bot")

intents = discord.Intents(guilds=True)
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

# {guild_id (str): channel_id (int)}  -- which channel /install created per server
config: dict[str, int] = {}

backoff_until = 0.0


def load_config():
    global config
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            config = json.load(f)


def save_config():
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f)


class RateLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__(f"Rate limited, retry in {retry_after}s")
        self.retry_after = retry_after


async def get_channel_name() -> str:
    """Ask the Nitrado API for server status and build the channel name."""
    headers = {"Authorization": f"Bearer {NITRADO_TOKEN}"}
    timeout = aiohttp.ClientTimeout(total=15)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(API_URL, headers=headers) as resp:
            if resp.status == 429:
                raise RateLimited(int(resp.headers.get("Retry-After", 900)))
            resp.raise_for_status()
            data = await resp.json()

    gs = data["data"]["gameserver"]

    if gs.get("status") != "started":
        return "🔴 Offline"

    query = gs.get("query") or {}
    players = query.get("player_current") or 0
    slots = query.get("player_max") or gs.get("slots") or 0
    return f"🟢 Online {players}/{slots}"


@tasks.loop(seconds=UPDATE_SECONDS)
async def update_channel():
    global backoff_until

    if not config:
        return  # nobody has run /install yet

    if time.monotonic() < backoff_until:
        log.info("Still backing off from Nitrado rate limit, skipping this cycle")
        return

    try:
        new_name = await get_channel_name()
    except RateLimited as e:
        backoff_until = time.monotonic() + e.retry_after
        log.warning("Nitrado rate limit hit. Pausing for %s seconds.", e.retry_after)
        return
    except Exception as e:
        # Nitrado's API throws the odd 500/502/504 -- don't flip to Offline for that.
        log.warning("Nitrado API error, keeping current channel name(s): %s", e)
        return

    for guild_id, channel_id in list(config.items()):
        try:
            channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        except discord.DiscordException as e:
            log.error("Could not find channel %s for guild %s: %s", channel_id, guild_id, e)
            continue

        if channel.name == new_name:
            continue

        try:
            await channel.edit(name=new_name, reason="DayZ player count update")
            log.info("Channel renamed to: %s", new_name)
        except discord.Forbidden:
            log.error("Missing permission on channel %s. Needs 'Manage Channels'.", channel_id)
        except discord.HTTPException as e:
            log.error("Failed to rename channel %s: %s", channel_id, e)


@update_channel.before_loop
async def before_update():
    await client.wait_until_ready()


# ---------- Slash commands ----------

@tree.command(name="install", description="Create the auto-updating DayZ player count voice channel here")
@app_commands.checks.has_permissions(administrator=True)
async def install(interaction: discord.Interaction):
    guild = interaction.guild
    if str(guild.id) in config:
        await interaction.response.send_message(
            "This server already has a player count channel set up. "
            "Use `/uninstall` first if you want to recreate it.",
            ephemeral=True,
        )
        return

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(connect=False, view_channel=True)
    }
    channel = await guild.create_voice_channel(
        "🟢 Online 0/0",
        overwrites=overwrites,
        reason=f"DayZ player count channel requested by {interaction.user}",
    )

    config[str(guild.id)] = channel.id
    save_config()

    await interaction.response.send_message(
        f"Done — {channel.mention} will now show live player counts, updating every "
        f"{UPDATE_SECONDS // 60} minutes.",
        ephemeral=True,
    )


@tree.command(name="uninstall", description="Stop updating and delete the DayZ player count channel")
@app_commands.checks.has_permissions(administrator=True)
async def uninstall(interaction: discord.Interaction):
    guild_id = str(interaction.guild.id)
    channel_id = config.pop(guild_id, None)
    save_config()

    if not channel_id:
        await interaction.response.send_message("No player count channel is set up here.", ephemeral=True)
        return

    channel = client.get_channel(channel_id)
    if channel:
        await channel.delete(reason=f"DayZ bot uninstalled by {interaction.user}")

    await interaction.response.send_message("Removed the player count channel.", ephemeral=True)


@tree.command(name="restart", description="Restart the bot process")
@app_commands.checks.has_permissions(administrator=True)
async def restart(interaction: discord.Interaction):
    await interaction.response.send_message("Restarting…", ephemeral=True)
    log.info("Restart requested by %s", interaction.user)
    os.execv(sys.executable, [sys.executable] + sys.argv)


@tree.command(name="status", description="Check the bot's connection and last update")
async def status(interaction: discord.Interaction):
    guild_id = str(interaction.guild.id)
    channel_id = config.get(guild_id)
    if not channel_id:
        await interaction.response.send_message("Not set up in this server yet — run `/install`.", ephemeral=True)
        return
    channel = client.get_channel(channel_id)
    name = channel.name if channel else "unknown"
    await interaction.response.send_message(f"Tracking channel: **{name}**", ephemeral=True)


@install.error
@uninstall.error
@restart.error
async def admin_only_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("You need Administrator permission to do that.", ephemeral=True)
    else:
        log.error("Command error: %s", error)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong.", ephemeral=True)


@client.event
async def on_ready():
    load_config()
    await tree.sync()
    log.info("Logged in as %s, tracking %d server(s)", client.user, len(config))
    if not update_channel.is_running():
        update_channel.start()


client.run(DISCORD_TOKEN)
