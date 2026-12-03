"""REAPER Discord activity bot."""

import os
import sqlite3
import asyncio
from datetime import datetime, timezone, timedelta
from contextlib import redirect_stdout

import discord
from discord import app_commands
from discord.ext import tasks
from reaper_ooc_scan import scan_ooc

from dotenv import load_dotenv

# --------------------------------------------------
# LOAD CONFIG
# --------------------------------------------------

load_dotenv()

token = os.getenv("DISCORD_TOKEN")

if not token:
    raise SystemExit(
        "Missing DISCORD_BOT_TOKEN. "
        "Check your local .env file."
    )

# --------------------------------------------------
# VARIABLES
# --------------------------------------------------
CS_CHANNEL_ID = int(os.getenv("CS_CHANNEL_ID"))
ADMIN_CHANNEL_ID = int(os.getenv("ADMIN_CHANNEL_ID"))

EXCLUDED_CHANNEL_IDS = {
    int(value.strip())
    for value in os.getenv("EXCLUDED_CHANNEL_IDS", "").split(",")
    if value.strip()
}

EXCLUDED_MEMBER_IDS = {
    int(value.strip())
    for value in os.getenv("EXCLUDED_MEMBER_IDS", "").split(",")
    if value.strip()
}

IC_CATEGORY_IDS = {
    int(value.strip())
    for value in os.getenv("IC_CATEGORY_IDS", "").split(",")
    if value.strip()
}

OOC_CATEGORY_IDS = {
    int(value.strip())
    for value in os.getenv("OOC_CATEGORY_IDS", "").split(",")
    if value.strip()
}
TEST_GUILD_ID = int(os.getenv("TEST_GUILD_ID"))

ADMIN_ROLE_NAME = os.getenv("ADMIN_ROLE_NAME", "").strip()

if not ADMIN_ROLE_NAME:
    raise SystemExit(
        "Set ADMIN_ROLE_NAME in your .env file, for example: admin."
    )

STAFF_ROLE_NAME = os.getenv("STAFF_ROLE_NAME", "").strip()

if not STAFF_ROLE_NAME:
    raise SystemExit(
        "Set STAFF_ROLE_NAME in your .env file, for example: staff."
    )


# HARD CODED NUMBERS
OOC_REQUIRED_POSTS = 5
OOC_LAST_CHECKED = None

ACTIVITY_SCAN_OK = {"IC": False, "OOC": False}
ACTIVITY_SCAN_LOCK = asyncio.Lock()

# --------------------------------------------------
# DISCORD INTENTS
# --------------------------------------------------

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


# --------------------------------------------------
# GET ADMIN ROLE SO ONLY ADMIN CAN USE SLASH COMMANDS
# --------------------------------------------------
def is_approved_admin(interaction: discord.Interaction) -> bool:
    # Only allow commands from the configured server.
    if interaction.guild_id != TEST_GUILD_ID:
        return False

    if not isinstance(interaction.user, discord.Member):
        return False

    # Both roles have full access to REAPER commands.
    allowed_roles = {
        ADMIN_ROLE_NAME.casefold(),
        STAFF_ROLE_NAME.casefold()
    }

    return any(
        role.name.casefold() in allowed_roles
        for role in interaction.user.roles
    )

# --------------------------------------------------
# DATABASE SETUP
# --------------------------------------------------

def setup_database():
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS members (
            discord_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL,
            display_name TEXT NOT NULL,
            joined_at TEXT,
            last_seen_at TEXT NOT NULL,
            in_server INTEGER NOT NULL DEFAULT 1,
            sheet_checked INTEGER NOT NULL DEFAULT 0,
            sheet_found INTEGER NOT NULL DEFAULT 0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ic_activity (
            discord_id INTEGER PRIMARY KEY,
            message_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ooc_activity (
            message_id INTEGER PRIMARY KEY,
            discord_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    # Add character-sheet submission date to existing databases.
    columns = {
        row[1]
        for row in cursor.execute("PRAGMA table_info(members)")
    }

    if "sheet_submitted_at" not in columns:
        cursor.execute("""
            ALTER TABLE members
            ADD COLUMN sheet_submitted_at TEXT
        """)

    connection.commit()
    connection.close()


# --------------------------------------------------
# SAVE MEMBER
# --------------------------------------------------

def save_member(member):
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cursor.execute("""
        INSERT INTO members (
            discord_id,
            username,
            display_name,
            joined_at,
            last_seen_at,
            in_server
        )
        VALUES (?, ?, ?, ?, ?, 1)

        ON CONFLICT(discord_id) DO UPDATE SET
            username = excluded.username,
            display_name = excluded.display_name,
            joined_at = excluded.joined_at,
            last_seen_at = excluded.last_seen_at,
            in_server = 1
    """, (
        member.id,
        member.name,
        member.display_name,
        member.joined_at.isoformat() if member.joined_at else None,
        datetime.now(timezone.utc).isoformat()
    ))

    connection.commit()
    connection.close()

# --------------------------------------------------
# RESET MEMBER ACTIVITY
# --------------------------------------------------
def mark_all_members_inactive():
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cursor.execute("""
        UPDATE members
        SET in_server = 0
    """)
    connection.commit()
    connection.close()

# --------------------------------------------------
# CLASSIFY MEMBERS
# --------------------------------------------------

def classify_member(discord_id):
    member_data = get_member_data(discord_id)

    if member_data is None:
        return None, None

    joined_at_text, sheet_found, in_server = member_data

    if not in_server:
        return None, None

    joined_at = datetime.fromisoformat(joined_at_text)
    now = datetime.now(timezone.utc)

    days_in_server = (
        now - joined_at
    ).total_seconds() / 86400

    # New-member grace period
    if days_in_server < 7:
        return None, None

    # Character-sheet requirement
    if not sheet_found:
        return (
            "PURGE",
            "No character sheet found after 7-day grace period."
        )

    # Latest IC post OR latest character-sheet submission
    ic_age = get_ic_age_days(discord_id)

    # Approaching the 14-day deadline
    if ic_age is not None and 13 <= ic_age < 14:
        return (
            "WATCH",
            "IC DEADLINE APPROACHING: "
            f"Last activity was {ic_age:.1f} days ago."
        )

    # Normal IC requirement met
    if ic_age is not None and ic_age < 13:
        return None, None

    # OOC activity check
    ooc_count = count_recent_ooc_posts(discord_id)

    if ooc_count < OOC_REQUIRED_POSTS:
        if ic_age is None:
            reason = (
                "No qualifying IC activity found; "
                f"{ooc_count} OOC posts in the last 14 days."
            )
        else:
            reason = (
                f"Last qualifying activity was {ic_age:.1f} days ago; "
                f"{ooc_count} OOC posts in the last 14 days."
            )

        return "SORT", reason

    # Extended IC inactivity allowance
    if ic_age is None:
        return (
            "PURGE",
            "No qualifying IC or character-sheet activity date found; "
            f"OOC requirement met with {ooc_count} posts."
        )

    if ic_age < 42:
        return (
            "WATCH",
            f"Last qualifying activity was {ic_age:.1f} days ago; "
            f"OOC requirement met with {ooc_count} posts."
        )

    return (
        "PURGE",
        f"Last qualifying activity was {ic_age:.1f} days ago; "
        "42-day extended allowance exceeded."
    )
# --------------------------------------------------
# SHOW MEMBERS THAT HAVE LEFT
# --------------------------------------------------
def show_inactive_members():
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()
    cursor.execute("""
        SELECT discord_id, username
        FROM members
        WHERE in_server = 0
    """)

    inactive_members = cursor.fetchall()

    for discord_id, username in inactive_members:
        print(
            f"Not currently in server: "
            f"{discord_id} | {username}"
        )
    connection.close()


# --------------------------------------------------
# Scanner Helper Function
# --------------------------------------------------
def get_activity_kind(channel):
    """Classify activity while ignoring excluded placeholder channels."""

    # Messages in a thread use the containing text/forum channel.
    parent = (
        channel.parent
        if isinstance(channel, discord.Thread)
        else channel
    )

    if not isinstance(
        parent,
        (discord.TextChannel, discord.ForumChannel),
    ):
        return None

    # Exclusions take priority over all IC/OOC selections.
    if parent.id in EXCLUDED_CHANNEL_IDS:
        return None

    # Character sheets and admin reports are handled separately.
    if parent.id in (CS_CHANNEL_ID, ADMIN_CHANNEL_ID):
        return None

    # An individually selected OOC channel takes precedence
    # over the category containing it.
    if parent.id in OOC_CATEGORY_IDS:
        return "OOC"

    if parent.category_id in IC_CATEGORY_IDS:
        return "IC"

    if parent.category_id in OOC_CATEGORY_IDS:
        return "OOC"

    return None
# --------------------------------------------------
# IC CHARACTER COUNT
# --------------------------------------------------
def count_ic_characters(content):
    if not content:
        return 0

    # Remove whitespaces
    content = "".join(content.split())

    # Remove common Discord markdown formatting markers
    formatting_markers = ["*", "_", "~", "`", ">"]
    for marker in formatting_markers:
        content = content.replace(marker, "")

    return len(content)

# --------------------------------------------------
# QUALIFYING MESSAGE COUNT
# --------------------------------------------------
def qualifies_ic_message(content):
    return count_ic_characters(content) >= 10

# --------------------------------------------------
# SAVE QUALIFYING IC MESSAGE
# --------------------------------------------------

def save_ic_activity(message):
    connection = sqlite3.connect("reaper.db")

    try:
        with connection:
            connection.execute("""
                INSERT INTO ic_activity (
                    discord_id,
                    message_id,
                    channel_id,
                    created_at
                )

                SELECT discord_id, ?, ?, ?
                FROM members
                WHERE discord_id = ?
                  AND in_server = 1

                ON CONFLICT(discord_id) DO UPDATE SET
                    message_id = excluded.message_id,
                    channel_id = excluded.channel_id,
                    created_at = excluded.created_at

                WHERE excluded.message_id > ic_activity.message_id
            """, (
                message.id,
                message.channel.id,
                message.created_at.isoformat(),
                message.author.id
            ))

    finally:
        connection.close()

# --------------------------------------------------
# GET IC MESSAGE AGE
# --------------------------------------------------
def get_ic_age_days(discord_id):
    connection = sqlite3.connect("reaper.db")

    try:
        row = connection.execute("""
            SELECT
                m.sheet_submitted_at,
                ic.created_at
            FROM members AS m

            LEFT JOIN ic_activity AS ic
                ON m.discord_id = ic.discord_id

            WHERE m.discord_id = ?
        """, (discord_id,)).fetchone()

    finally:
        connection.close()

    if row is None:
        return None

    sheet_date, ic_date = row

    activity_dates = []

    if sheet_date:
        activity_dates.append(
            datetime.fromisoformat(sheet_date)
        )

    if ic_date:
        activity_dates.append(
            datetime.fromisoformat(ic_date)
        )

    if not activity_dates:
        return None

    latest_activity = max(activity_dates)

    age = datetime.now(timezone.utc) - latest_activity

    return age.total_seconds() / 86400

# --------------------------------------------------
# SAVES OOC MESSAGE
# --------------------------------------------------
def save_ooc_activity(message):
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cursor.execute("""
        INSERT OR IGNORE INTO ooc_activity (
            message_id,
            discord_id,
            channel_id,
            created_at
        )
        VALUES (?, ?, ?, ?)
    """, (
        message.id,
        message.author.id,
        message.channel.id,
        message.created_at.isoformat()
    ))

    connection.commit()
    connection.close()

# --------------------------------------------------
# COUNTS OOC MESSAGES IN A GIVEN TIME PERIOD
# --------------------------------------------------

def count_recent_ooc_posts(discord_id):
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cutoff = datetime.now(timezone.utc) - timedelta(days=14)

    cursor.execute("""
        SELECT COUNT(*)
        FROM ooc_activity
        WHERE discord_id = ?
        AND created_at >= ?
    """, (
        discord_id,
        cutoff.isoformat()
    ))

    count = cursor.fetchone()[0]

    connection.close()

    return count

# --------------------------------------------------
# FIND CHARACTER SHEET AND MARK IT FOUND
# --------------------------------------------------

def mark_sheet_found(discord_id, submitted_at):
    if submitted_at is None:
        print(f"CS DATE MISSING | Member ID: {discord_id}")
        return

    connection = sqlite3.connect("reaper.db")

    try:
        with connection:
            connection.execute("""
                UPDATE members
                SET sheet_checked = 1,
                    sheet_found = 1,
                    sheet_submitted_at = ?
                WHERE discord_id = ?
                  AND (
                      sheet_submitted_at IS NULL
                      OR sheet_submitted_at < ?
                  )
            """, (
                submitted_at.isoformat(),
                discord_id,
                submitted_at.isoformat()
            ))

    finally:
        connection.close()
# --------------------------------------------------
# GETTING MEMBER DATA
# --------------------------------------------------

def get_member_data(discord_id):
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cursor.execute("""
        SELECT
            joined_at,
            sheet_found,
            in_server
        FROM members
        WHERE discord_id = ?
    """, (discord_id,))

    row = cursor.fetchone()

    connection.close()

    return row

# --------------------------------------------------
# CLEANS DEPARTED MEMBER LIST IF BOT RESTARTS
# -------------------------------------------------
def cleanup_departed_members(guild):
    # Do not delete records using an unavailable or incomplete list.
    if (
        guild.id != TEST_GUILD_ID
        or guild.unavailable
        or not guild.chunked
    ):
        print(
            "Member cleanup skipped: "
            "complete configured-server member list unavailable."
        )
        return

    current_ids = {
        member.id
        for member in guild.members
        if not member.bot
    }

    connection = sqlite3.connect("reaper.db")

    try:
        saved_ids = {
            row[0]
            for row in connection.execute("""
                SELECT discord_id FROM members
                UNION
                SELECT discord_id FROM ic_activity
                UNION
                SELECT discord_id FROM ooc_activity
            """)
        }

    finally:
        connection.close()

    departed_ids = saved_ids - current_ids

    for discord_id in departed_ids:
        delete_member_records(discord_id)

    print(
        f"MEMBERSHIP CLEANUP | "
        f"Removed records for {len(departed_ids)} departed members."
    )

# --------------------------------------------------
# BUILDS THE ACTIVITY LIST IN MEMORY
# -------------------------------------------------

def build_activity_lists():
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cursor.execute("""
        SELECT
            discord_id,
            username,
            display_name,
            joined_at
        FROM members
        WHERE in_server = 1
    """)

    members = cursor.fetchall()
    connection.close()

    purge_list = []
    sort_list = []
    watch_list = []

    for discord_id, username, display_name, joined_at in members:

        # Exempt members from all activity report lists
        if discord_id in EXCLUDED_MEMBER_IDS:
            continue

        classification, reason = classify_member(discord_id)

        if classification is None:
            continue

        entry = {
            "discord_id": discord_id,
            "username": username,
            "display_name": display_name,
            "joined_at": joined_at,
            "reason": reason
        }

        if classification == "PURGE":
            purge_list.append(entry)

        elif classification == "SORT":
            sort_list.append(entry)

        elif classification == "WATCH":
            watch_list.append(entry)

    return purge_list, sort_list, watch_list

# --------------------------------------------------
# BUILDS AND SENDS THE ACTIVITY REPORT TO ADMIN CHANNEL
# --------------------------------------------------
def format_activity_report():
    purge_list, sort_list, watch_list = build_activity_lists()

    lines = []

    lines.append("=== REAPER ROLE CALL ===")
    lines.append("")

    #Keep this for now, removed once tested
    #if OOC_LAST_CHECKED is not None:
       # lines.append(
           # "OOC checked through (UTC): "
           # f"{OOC_LAST_CHECKED:%Y-%m-%d %H:%M}"
        #)

   # lines.append(
        #f"OOC counts use raw messages and are capped "
        #f"at {OOC_REQUIRED_POSTS}+."
    #)

    lines.append("PURGE")
    if purge_list:
        for member in purge_list:
            lines.append(
                f"- {member['display_name']} | {member['reason']}"
            )
    else:
        lines.append("- None")

    lines.append("")

    lines.append("SORT")
    if sort_list:
        for member in sort_list:
            lines.append(
                f"- {member['display_name']} | {member['reason']}"
            )
    else:
        lines.append("- None")

    lines.append("")

    lines.append("WATCH")
    if watch_list:
        for member in watch_list:
            lines.append(
                f"- {member['display_name']} | {member['reason']}"
            )
    else:
        lines.append("- None")

    return "\n".join(lines)

# --------------------------------------------------
# INITIAL SCANS
# --------------------------------------------------
async def initial_scan_ic(guild):
    return await scan_activity_history(
        guild,
        kind="IC",
        days=42
    )


async def initial_scan_ooc(guild):
    global OOC_LAST_CHECKED

    async with ACTIVITY_SCAN_LOCK:
        ACTIVITY_SCAN_OK["OOC"] = False

        try:
            if guild.id != TEST_GUILD_ID:
                raise RuntimeError(
                    "Wrong server for the OOC scan."
                )

            if IC_CATEGORY_IDS & OOC_CATEGORY_IDS:
                raise RuntimeError(
                    "IC and OOC categories must not overlap."
                )

            result = await scan_ooc(
                guild=guild,
                db_path="reaper.db",
                category_ids=OOC_CATEGORY_IDS,
                excluded_channel_ids=(
                        {CS_CHANNEL_ID, ADMIN_CHANNEL_ID}
                        | EXCLUDED_CHANNEL_IDS
                ),
                keep_posts=OOC_REQUIRED_POSTS,
            )

        except (
            discord.HTTPException,
            discord.ClientException,
            sqlite3.Error,
            RuntimeError,
            ValueError,
        ) as error:
            print(f"OOC SCAN INCOMPLETE: {error}")
            return False

        OOC_LAST_CHECKED = result["checked_through"]
        ACTIVITY_SCAN_OK["OOC"] = True

        print(
            f"OOC check complete | "
            f"Histories: {result['histories']} | "
            f"Messages examined: {result['processed']} | "
            f"Stored records: {result['stored']}"
        )

        return True


async def initial_scan_character_sheets(guild):
    channel = guild.get_channel(CS_CHANNEL_ID)

    if channel is None:
        print("Character Sheet channel not found.")
        return

    print("Starting Character Sheet scan...")

    # Normal text channel
    if isinstance(channel, discord.TextChannel):
        async for message in channel.history(limit=None):
            if message.author.bot:
                continue

            mark_sheet_found(message.author.id, message.created_at)

    # Forum channel
    elif isinstance(channel, discord.ForumChannel):

        # Active/open forum posts
        for thread in channel.threads:
            owner_id = thread.owner_id

            if owner_id is not None:
                mark_sheet_found(owner_id, thread.created_at)

        # Archived forum posts
        async for thread in channel.archived_threads(limit=None):
            owner_id = thread.owner_id

            if owner_id is not None:
                mark_sheet_found(owner_id, thread.created_at)

    else:
        print(
            f"Unsupported Character Sheet channel type: "
            f"{type(channel).__name__}"
        )

    print("Character Sheet scan complete.")


# --------------------------------------------------
# THIS SENDS THE REPORT TO ADMIN CHANNEL
# --------------------------------------------------
async def send_activity_report():
    channel = client.get_channel(ADMIN_CHANNEL_ID)

    if not all(ACTIVITY_SCAN_OK.values()):
        raise RuntimeError(
            "Activity scans are incomplete or still running."
        )
    if channel is None:
        print("Admin report channel not found.")
        return

    report = format_activity_report()

    await channel.send(report)

    print("Activity report sent.")


# TEMPORARY PRINT CLASSIFICATIONS
def show_member_classifications():
    connection = sqlite3.connect("reaper.db")
    cursor = connection.cursor()

    cursor.execute("""
        SELECT
            discord_id,
            display_name
        FROM members
        WHERE in_server = 1
    """)

    members = cursor.fetchall()

    connection.close()

    print("\n--- ACTIVITY CLASSIFICATION ---")

    for discord_id, display_name in members:
        classification, reason = classify_member(discord_id)

        if classification is not None:
            print(
                f"{classification} | "
                f"{display_name} | "
                f"{reason}"
            )

    print("-------------------------------\n")

def show_activity_lists():
    purge_list, sort_list, watch_list = build_activity_lists()

    print("\n========== PURGE ==========")

    for member in purge_list:
        print(
            f"{member['display_name']} | "
            f"{member['reason']}"
        )

    print("\n========== SORT ==========")

    for member in sort_list:
        print(
            f"{member['display_name']} | "
            f"{member['reason']}"
        )

    print("\n========== WATCH ==========")

    for member in watch_list:
        print(
            f"{member['display_name']} | "
            f"{member['reason']}"
        )

    print("===========================\n")


# --------------------------------------------------
# HANDLES BOTH IC AND OOC HISTORIES
# --------------------------------------------------
async def scan_activity_history(guild, kind, days):
    async with ACTIVITY_SCAN_LOCK:
        ACTIVITY_SCAN_OK[kind] = False
        location = "scan setup"

        scan_started = datetime.now(timezone.utc)
        cutoff = scan_started - timedelta(days=days)

        try:
            # Check that we are scanning the configured server.
            if guild.id != TEST_GUILD_ID:
                raise RuntimeError(
                    "Scan requested for the wrong server."
                )

            if guild.me is None:
                raise RuntimeError(
                    "REAPER's server membership is unavailable."
                )

            if IC_CATEGORY_IDS & OOC_CATEGORY_IDS:
                raise RuntimeError(
                    "A category is configured as both IC and OOC."
                )

            category_ids = (
                IC_CATEGORY_IDS
                if kind == "IC"
                else OOC_CATEGORY_IDS
            )

            if not category_ids:
                raise RuntimeError(
                    f"No {kind} categories configured."
                )

            for category_id in category_ids:
                category = guild.get_channel(category_id)

                if not isinstance(category, discord.CategoryChannel):
                    raise RuntimeError(
                        f"Category {category_id} was not found."
                    )

            # Find the relevant text channels and forum containers.
            parents = {
                channel.id: channel
                for channel in guild.channels
                if get_activity_kind(channel) == kind
            }

            if not parents:
                raise RuntimeError(
                    f"No {kind} text/forum channels found."
                )

            # A source is a place with an actual message history.
            sources = {}

            for parent in parents.values():
                location = f"{parent.name} ({parent.id})"
                permissions = parent.permissions_for(guild.me)

                if not (
                    permissions.view_channel
                    and permissions.read_message_history
                ):
                    raise RuntimeError(
                        "Missing View Channel or Read Message History."
                    )

                # Normal text channels have their own history.
                # Forum containers do not.
                if isinstance(parent, discord.TextChannel):
                    sources[parent.id] = parent

            # Find accessible active threads, regardless of their age.
            location = "active thread discovery"

            for thread in await guild.active_threads():
                if thread.parent_id in parents:
                    sources[thread.id] = thread

            # Find archived threads and forum posts.
            # Do NOT filter these by their creation date.
            for parent in parents.values():
                location = (
                    f"archived threads in {parent.name} ({parent.id})"
                )

                print(
                    f"{kind}: discovering threads in {parent.name}"
                )

                async for thread in parent.archived_threads(
                    limit=None
                ):
                    sources[thread.id] = thread

                # Also include archived private threads REAPER joined.
                # Private threads belong to normal text channels.
                if (
                    isinstance(parent, discord.TextChannel)
                    and not parent.is_news()
                ):
                    async for thread in parent.archived_threads(
                        limit=None,
                        private=True,
                        joined=True
                    ):
                        sources[thread.id] = thread

            # Catch threads unarchived while discovery was running.
            location = "active thread recheck"

            for thread in await guild.active_threads():
                if thread.parent_id in parents:
                    sources[thread.id] = thread

            # Read recent messages from each discovered source.
            processed = 0

            for source in sources.values():
                location = f"{source.name} ({source.id})"
                permissions = source.permissions_for(guild.me)

                if not (
                    permissions.view_channel
                    and permissions.read_message_history
                ):
                    raise RuntimeError(
                        "Cannot read this message history."
                    )

                print(f"Scanning {kind}: {location}")

                async for message in source.history(
                    limit=None,
                    after=cutoff,
                    before=scan_started,
                    oldest_first=True
                ):
                    if (
                        message.author.bot
                        or message.webhook_id is not None
                    ):
                        continue

                    # Ignore Discord system notices.
                    if message.is_system():
                        continue

                    if kind == "IC":
                        if not qualifies_ic_message(message.content):
                            continue

                        save_ic_activity(message)

                    else:
                        # OOC remains unqualified logging for now.
                        save_ooc_activity(message)

                    processed += 1

            ACTIVITY_SCAN_OK[kind] = True

            print(
                f"{kind} scan complete: "
                f"{len(sources)} histories checked; "
                f"{processed} messages processed."
            )

            return True

        except (
            discord.HTTPException,
            discord.ClientException,
            sqlite3.Error,
            RuntimeError
        ) as error:
            print(
                f"{kind} SCAN INCOMPLETE at {location}: {error}"
            )

            return False

# --------------------------------------------------
# DELETE DEPARTED MEMEBR RECORDS
# --------------------------------------------------
def delete_member_records(discord_id: int):
    connection = sqlite3.connect("reaper.db")

    try:
        with connection:
            connection.execute(
                "DELETE FROM ic_activity WHERE discord_id = ?",
                (discord_id,)
            )

            connection.execute(
                "DELETE FROM ooc_activity WHERE discord_id = ?",
                (discord_id,)
            )

            connection.execute(
                "DELETE FROM members WHERE discord_id = ?",
                (discord_id,)
            )

    finally:
        connection.close()

# --------------------------------------------------
# DISCORD EVENTS
# --------------------------------------------------

# --------------------------------------------------
# CLASSIFY MESSAGES
# --------------------------------------------------

@client.event
async def on_message(message):
    # Ignore direct messages and other servers.
    if message.guild is None:
        return

    if message.guild.id != TEST_GUILD_ID:
        return

    if (
        message.author.bot
        or message.webhook_id is not None
        or message.is_system()
    ):
        return

    parent = (
        message.channel.parent
        if isinstance(message.channel, discord.Thread)
        else message.channel
    )

    if parent is None:
        print(
            f"Cannot classify message {message.id}: "
            f"thread parent unavailable."
        )
        return

    # Character sheet activity
    if parent.id == CS_CHANNEL_ID:

        # Direct posts in a regular text CS channel.
        if (
                isinstance(message.channel, discord.TextChannel)
                and message.channel.id == CS_CHANNEL_ID
        ):
            mark_sheet_found(
                message.author.id,
                message.created_at
            )

            print(
                f"CS FOUND | {message.author.display_name}"
            )

        return
    kind = get_activity_kind(message.channel)

    if kind == "IC":
        if qualifies_ic_message(message.content):
            save_ic_activity(message)

            print(
                f"IC LOGGED | "
                f"{message.author.name} | "
                f"Channel/thread: {message.channel.name}"
            )

        else:
            print(
                f"IC TOO SHORT | "
                f"{message.author.name} | "
                f"Channel/thread: {message.channel.name}"
            )


    elif kind == "OOC":
        # OOC activity is collected by the hourly history scan.
        return


# --------------------------------------------------
# HANDLE NEW MEMBERS
# --------------------------------------------------

@client.event
async def on_member_join(member: discord.Member):
    # Only track the configured server.
    if member.guild.id != TEST_GUILD_ID:
        return

    # Ignore bot accounts.
    if member.bot:
        return

    print(
        f"JOIN RECEIVED | "
        f"{member.display_name} | "
        f"Username: {member.name} | "
        f"ID: {member.id}",
        flush=True
    )

    try:
        save_member(member)

    except sqlite3.Error as error:
        print(
            f"JOIN SAVE FAILED | "
            f"ID: {member.id} | "
            f"Error: {error}",
            flush=True
        )
        return

    print(
        f"MEMBER SAVED | "
        f"{member.display_name} | "
        f"Joined server: {member.joined_at}",
        flush=True
    )

# --------------------------------------------------
# REMOVE DEPARTED MEMBERS
# --------------------------------------------------

@client.event
async def on_raw_member_remove(
    payload: discord.RawMemberRemoveEvent
):
    if payload.guild_id != TEST_GUILD_ID:
        return

    if payload.user.bot:
        return

    try:
        delete_member_records(payload.user.id)

    except sqlite3.Error as error:
        print(
            f"MEMBER CLEANUP FAILED | "
            f"ID: {payload.user.id} | {error}",
            flush=True
        )
        return

    print(
        f"MEMBER REMOVED FROM DATABASE | "
        f"{payload.user.name} | "
        f"ID: {payload.user.id}",
        flush=True
    )

# --------------------------------------------------
# SPLIT LARGE MESSAGES FOR 2000 CHAR LIMIT
# --------------------------------------------------
def split_report(report: str, limit: int = 1900) -> list[str]:
    if not 2 <= limit <= 1900:
        raise ValueError(
            "The report chunk limit must be between 2 and 1900."
        )

    chunks = []
    current = ""
    current_size = 0

    for line in report.splitlines(keepends=True):
        line_size = len(line.encode("utf-16-le")) // 2

        # Start a new part if adding this line would exceed the limit.
        if current and current_size + line_size > limit:
            if current.strip():
                chunks.append(current)

            current = ""
            current_size = 0

        # This also handles an unusually long individual line.
        for character in line:
            character_size = len(character.encode("utf-16-le")) // 2

            if current_size + character_size > limit:
                if current.strip():
                    chunks.append(current)

                current = ""
                current_size = 0

            current += character
            current_size += character_size

    # Keep the final part.
    if current.strip():
        chunks.append(current)

    return chunks


# --------------------------------------------------
# SPLIT LARGE MESSAGES FOR 2000 CHAR LIMIT
# --------------------------------------------------
async def send_activity_report():
    if not all(ACTIVITY_SCAN_OK.values()):
        raise RuntimeError(
            "The IC/OOC baseline is incomplete or still scanning. "
            "Check the startup scan messages before requesting a report."
        )

    channel = client.get_channel(ADMIN_CHANNEL_ID)

    if not isinstance(channel, discord.TextChannel):
        raise RuntimeError(
            "ADMIN_CHANNEL_ID must point to an available text channel."
        )

    if channel.guild.id != TEST_GUILD_ID:
        raise RuntimeError(
            "The admin channel is not in TEST_GUILD_ID."
        )

    report = format_activity_report()
    parts = split_report(report)

    if not parts:
        raise RuntimeError("The activity report is empty.")

    total_parts = len(parts)
    sent = 0

    try:
        for part_number, part in enumerate(parts, start=1):
            await channel.send(
                f"part {part_number}/{total_parts}\n\n"
                f"{part}",
                allowed_mentions=discord.AllowedMentions.none()
            )

            sent += 1

    except discord.HTTPException as error:
        raise RuntimeError(
            f"Report incomplete: {sent}/{total_parts} parts sent. "
            f"Check the admin channel before retrying. {error}"
        ) from error

    print(f"Activity report sent in {sent} message(s).")

# --------------------------------------------------
# SLASH COMMANDS: ACTIVITY REPORT
# --------------------------------------------------

@tree.command(
    name="activity_report",
    description="Generate the current REAPER report",
    guild=discord.Object(id=TEST_GUILD_ID)
)
async def activity_report(interaction: discord.Interaction):
    # Check authorization before building or posting anything.
    if not is_approved_admin(interaction):
        await interaction.response.send_message(
            "You are not authorized to use REAPER commands here.",
            ephemeral=True
        )
        return

    # Acknowledge the request before generating the report.
    await interaction.response.defer(
        ephemeral=True,
        thinking=True
    )

    try:
        await send_activity_report()

    except (discord.HTTPException, sqlite3.Error, RuntimeError) as error:
        print(
            f"Activity report failed: "
            f"{type(error).__name__}: {error}"
        )

        await interaction.edit_original_response(
            content=(
                "REAPER could not send the report. "
                "Check the terminal for the error."
            )
        )
        return

    await interaction.edit_original_response(
        content=(
            f"REAPER activity report posted "
        )
    )

# --------------------------------------------------
# SLASH COMMAND: AUDIT REPORT
# --------------------------------------------------
@tree.command(
    name="audit",
    description="Generate the member activity audit",
    guild=discord.Object(id=TEST_GUILD_ID)
)
async def audit(interaction: discord.Interaction):
    # Check authorization before building or posting anything.
    if not is_approved_admin(interaction):
        await interaction.response.send_message(
            "You are not authorized to use REAPER commands here.",
            ephemeral=True
        )
        return

    # Acknowledge the request before generating the report.
    await interaction.response.defer(
        ephemeral=True,
        thinking=True
    )
    try:
        audit_member_activity()

        await interaction.channel.send(
            "Audit report:",
            file=discord.File("reaper_audit.txt")
        )

        await interaction.edit_original_response(
            content="Audit report posted in this channel."
        )

    except Exception as error:
        await interaction.edit_original_response(
            content=f"Audit failed: {error}"
        )
# --------------------------------------------------
# AUDIT LOG
# --------------------------------------------------

def audit_member_activity():
    connection = sqlite3.connect("reaper.db")

    try:
        cursor = connection.cursor()

        cursor.execute("""
            SELECT
                discord_id,
                username,
                display_name,
                joined_at,
                sheet_found,
                sheet_submitted_at,
                in_server
            FROM members
            WHERE in_server = 1
            ORDER BY display_name
        """)

        members = cursor.fetchall()

    finally:
        connection.close()

    # "w" creates the file or overwrites its previous contents.
    with open("reaper_audit.txt", "w", encoding="utf-8") as audit_file:
        with redirect_stdout(audit_file):
            print("\n" + "=" * 75)
            print("REAPER MEMBER ACTIVITY AUDIT")
            print("=" * 75)

            for (
                discord_id,
                username,
                display_name,
                joined_at,
                sheet_found,
                sheet_submitted_at,
                in_server
            ) in members:

                # Check permanent exclusions
                excluded = str(discord_id) in {
                    str(member_id) for member_id in EXCLUDED_MEMBER_IDS
                }

                # Get IC and OOC information
                ic_age = get_ic_age_days(discord_id)
                ooc_count = count_recent_ooc_posts(discord_id)

                # Get latest IC date
                connection = sqlite3.connect("reaper.db")

                try:
                    row = connection.execute("""
                        SELECT created_at
                        FROM ic_activity
                        WHERE discord_id = ?
                    """, (discord_id,)).fetchone()
                finally:
                    connection.close()

                latest_ic_date = row[0] if row else "No IC record"

                # Determine classification
                classification, reason = classify_member(discord_id)

                # Explain why someone is not listed
                if excluded:
                    status = "EXCLUDED"
                    explanation = "Permanently exempt from reports"

                elif not in_server:
                    status = "SKIPPED"
                    explanation = "Not marked as in server"

                elif joined_at:
                    joined_date = datetime.fromisoformat(joined_at)
                    days_in_server = (
                        datetime.now(timezone.utc) - joined_date
                    ).total_seconds() / 86400

                    if days_in_server < 7:
                        status = "SKIPPED"
                        explanation = (
                            f"New-member grace period "
                            f"({days_in_server:.1f} days)"
                        )

                    elif not sheet_found:
                        status = "PURGE"
                        explanation = "No character sheet found"

                    elif ic_age is not None and ic_age < 13:
                        status = "SKIPPED"
                        explanation = f"IC activity is recent ({ic_age:.1f} days)"

                    else:
                        status = classification or "SKIPPED"
                        explanation = reason or "No classification returned"

                else:
                    status = "ERROR"
                    explanation = "Missing joined_at date"

                print(f"\nMember: {display_name} ({username})")
                print(f"Discord ID: {discord_id}")
                print(f"Joined: {joined_at}")
                print(f"Sheet found: {sheet_found}")
                print(f"Sheet submitted: {sheet_submitted_at}")
                print(f"Latest IC post: {latest_ic_date}")
                print(
                    f"IC age: {ic_age:.2f} days"
                    if ic_age is not None
                    else "IC age: None"
                )
                print(f"OOC posts (14 days): {ooc_count}")
                print(f"RESULT: {status}")
                print(f"REASON: {explanation}")
                print("-" * 75)

            print("\nEND OF AUDIT")
            print("=" * 75)

# --------------------------------------------------
# ON READY EVENT
# --------------------------------------------------
@client.event
async def on_ready():
    print(f"Connected as {client.user}.")

    setup_database()
    mark_all_members_inactive()

    if client.guilds:

        for guild in client.guilds:
            if guild.id != TEST_GUILD_ID:
                continue

            print(f"Server: {guild.name} (ID: {guild.id})")
            print(f"Members found: {guild.member_count}")

            for member in guild.members:
                if member.bot:
                    continue

                print(
                    f"{member.name} | "
                    f"ID: {member.id} | "
                )

                save_member(member)
        cleanup_departed_members(guild)
        #show_inactive_members()
        #print(f"IC categories: {IC_CATEGORY_IDS}")
        #print(f"OOC categories: {OOC_CATEGORY_IDS}")
        #print(f"Character Sheet channel: {CS_CHANNEL_ID}")
        #print(f"Admin channel: {ADMIN_CHANNEL_ID}")


    else:
        print("No servers found.")

     # This is a temp manual scan comment out once finished
    for guild in client.guilds:
            await initial_scan_ic(guild)
            await initial_scan_character_sheets(guild)
            # This is the temp audit log
            audit_member_activity()

            #show_member_classifications()
            #show_activity_lists()
            #await send_activity_report()

    await tree.sync(
        guild=discord.Object(id=TEST_GUILD_ID)
            )
    if not hourly_ooc_scan.is_running():
        hourly_ooc_scan.start()

    print("REAPER is ready. Press Ctrl+C to stop.")

# --------------------------------------------------
# SCAN OOC EVERY HOUR
# --------------------------------------------------

@tasks.loop(hours=1)
async def hourly_ooc_scan():
    await client.wait_until_ready()

    guild = client.get_guild(TEST_GUILD_ID)

    if guild is None:
        ACTIVITY_SCAN_OK["OOC"] = False
        print(
            "OOC scan skipped: configured server unavailable.",
            flush=True
        )
        return

    completed = await initial_scan_ooc(guild)

    if not completed:
        print(
            "OOC scan did not complete successfully. "
            "Check the error above.",
            flush=True
        )
        return

    if all(ACTIVITY_SCAN_OK.values()):
        print(
            "REAPER is ready. IC/OOC baseline checks passed. "
            "The hourly OOC schedule continues. "
            "Press Ctrl+C to stop.",
            flush=True
        )

    else:
        print(
            "OOC scan finished, but the IC baseline is incomplete. "
            "Check the IC scan messages above.",
            flush=True
        )
# --------------------------------------------------
# STARTS THE BOT MUST BE LAST
# --------------------------------------------------

try:
    client.run(token)

except discord.LoginFailure:
    raise SystemExit(
        "Discord rejected the bot token. "
        "Check your local .env file."
    ) from None
