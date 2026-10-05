import os
import asyncio
import threading
import discord
from discord.ext import commands, tasks
from discord.ext import voice_recv
from discord import app_commands
from dotenv import load_dotenv
import datetime
import sqlite3
import time
import re
import unicodedata
from collections import defaultdict, deque
import numpy as np

load_dotenv()

Base_dir = os.path.dirname(os.path.abspath(__file__))

# ---- DATABASE SETUP ----

def create_polls_table():
    conn = sqlite3.connect(os.path.join(Base_dir, "polls.db"))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS poll_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER,
            message_id INTEGER
        )
    """)
    conn.commit()
    conn.close()

def create_logs_table():
    conn = sqlite3.connect(os.path.join(Base_dir, "mod_logs.db"))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS mod_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT,
            guild_id INTEGER,
            infraction_type TEXT,
            message_content TEXT,
            timestamp DATETIME
        )
    """)
    conn.commit()
    conn.close()

def create_user_table():
    conn = sqlite3.connect(os.path.join(Base_dir, "users_warning.db"))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users_per_guild (
            user_id INTEGER,
            warning_count INTEGER,
            guild_id INTEGER,
            PRIMARY KEY(user_id, guild_id)
        )
    """)
    conn.commit()
    conn.close()

def naughty_words_table():
    conn = sqlite3.connect(os.path.join(Base_dir, "naughty_words.db"))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS naughty_words (
            word TEXT,
            guild_id INTEGER,
            PRIMARY KEY(word, guild_id)
        )
    """)
    conn.commit()
    conn.close()

def create_guild_settings_table():
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS guild_settings (
            guild_id INTEGER PRIMARY KEY,
            ban_feature INTEGER DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS voice_monitor_sessions (
            guild_id INTEGER PRIMARY KEY,
            voice_channel_id INTEGER NOT NULL,
            notice_channel_id INTEGER NOT NULL,
            notice_message_id INTEGER NOT NULL
        )
    """)
    conn.commit()
    conn.close()

create_logs_table()
naughty_words_table()
create_user_table()
create_guild_settings_table()
create_polls_table()

def migrate_db():
    """Add new settings and reason-specific warning storage without losing data."""
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    for column_def in [
        "spam_protection INTEGER DEFAULT 0",
        "raid_protection INTEGER DEFAULT 0",
        "warning_expiry_days INTEGER DEFAULT 30",
        "mod_log_channel_id INTEGER",
    ]:
        try:
            cursor.execute(f"ALTER TABLE guild_settings ADD COLUMN {column_def}")
        except sqlite3.OperationalError:
            pass  # Column already exists
    conn.commit()
    conn.close()

migrate_db()

# ---- DB HELPERS ----

def create_warning_counts_table():
    conn = sqlite3.connect(os.path.join(Base_dir, "users_warning.db"))
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS warning_counts (
            user_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            offense_type TEXT NOT NULL,
            warning_count INTEGER NOT NULL DEFAULT 0,
            last_warning_at TEXT NOT NULL,
            PRIMARY KEY (user_id, guild_id, offense_type)
        )
    """)
    # Preserve historical shared warnings as banned-word warnings. Since the
    # old schema had no timestamp or reason, start their expiry window now.
    cursor.execute("""
        INSERT OR IGNORE INTO warning_counts
            (user_id, guild_id, offense_type, warning_count, last_warning_at)
        SELECT user_id, guild_id, 'banned_word', warning_count, ?
        FROM users_per_guild
    """, (datetime.datetime.now().isoformat(),))
    conn.commit()
    conn.close()

create_warning_counts_table()

def log_infraction(user_id, username, guild_id, infraction_type, content):
    conn = sqlite3.connect(os.path.join(Base_dir, "mod_logs.db"))
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO mod_logs (user_id, username, guild_id, infraction_type, message_content, timestamp)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (user_id, username, guild_id, infraction_type, content, datetime.datetime.now()))
    conn.commit()
    conn.close()

def increase_and_get_warning_count(user_id, guild_id, offense_type, expiry_days):
    conn = sqlite3.connect(os.path.join(Base_dir, "users_warning.db"))
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT warning_count, last_warning_at FROM warning_counts
        WHERE user_id = ? AND guild_id = ? AND offense_type = ?
        """,
        (user_id, guild_id, offense_type)
    )
    result = cursor.fetchone()
    now = datetime.datetime.now()
    count = result[0] if result else 0
    if result and expiry_days > 0:
        last_warning_at = datetime.datetime.fromisoformat(result[1])
        if now - last_warning_at >= datetime.timedelta(days=expiry_days):
            count = 0

    count += 1
    cursor.execute("""
        INSERT INTO warning_counts
            (user_id, guild_id, offense_type, warning_count, last_warning_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id, guild_id, offense_type) DO UPDATE SET
            warning_count = excluded.warning_count,
            last_warning_at = excluded.last_warning_at
    """, (user_id, guild_id, offense_type, count, now.isoformat()))
    conn.commit()
    conn.close()
    return count

def get_warning_count(user_id, guild_id, offense_type, expiry_days):
    conn = sqlite3.connect(os.path.join(Base_dir, "users_warning.db"))
    cursor = conn.cursor()
    cursor.execute("""
        SELECT warning_count, last_warning_at FROM warning_counts
        WHERE user_id = ? AND guild_id = ? AND offense_type = ?
    """, (user_id, guild_id, offense_type))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return 0
    if expiry_days > 0:
        last_warning_at = datetime.datetime.fromisoformat(row[1])
        if datetime.datetime.now() - last_warning_at >= datetime.timedelta(days=expiry_days):
            return 0
    return row[0]

def get_warning_expiry_days(guild_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("SELECT warning_expiry_days FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = cursor.fetchone()
    conn.close()
    return int(row[0]) if row and row[0] is not None else 30

def set_warning_expiry_days(guild_id, days):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO guild_settings (guild_id, warning_expiry_days)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET warning_expiry_days = excluded.warning_expiry_days
    """, (guild_id, days))
    conn.commit()
    conn.close()

def get_mod_log_channel_id(guild_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("SELECT mod_log_channel_id FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else None

def set_mod_log_channel_id(guild_id, channel_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO guild_settings (guild_id, mod_log_channel_id)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET mod_log_channel_id = excluded.mod_log_channel_id
    """, (guild_id, channel_id))
    conn.commit()
    conn.close()

def save_voice_monitor_notice(guild_id, voice_channel_id, notice_channel_id, notice_message_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO voice_monitor_sessions
            (guild_id, voice_channel_id, notice_channel_id, notice_message_id)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
            voice_channel_id = excluded.voice_channel_id,
            notice_channel_id = excluded.notice_channel_id,
            notice_message_id = excluded.notice_message_id
    """, (guild_id, voice_channel_id, notice_channel_id, notice_message_id))
    conn.commit()
    conn.close()

def get_voice_monitor_notices():
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        SELECT guild_id, voice_channel_id, notice_channel_id, notice_message_id
        FROM voice_monitor_sessions
    """)
    rows = cursor.fetchall()
    conn.close()
    return rows

def clear_voice_monitor_notice(guild_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("DELETE FROM voice_monitor_sessions WHERE guild_id = ?", (guild_id,))
    conn.commit()
    conn.close()

def get_naughty_words(guild_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "naughty_words.db"))
    cursor = conn.cursor()
    cursor.execute("SELECT word FROM naughty_words WHERE guild_id = ?", (guild_id,))
    result = cursor.fetchall()
    conn.close()
    return [word[0] for word in result]

def get_ban_feature_enabled(guild_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("SELECT ban_feature FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = cursor.fetchone()
    conn.close()
    return bool(row and row[0])

def set_ban_feature_enabled(guild_id, enabled: bool):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO guild_settings (guild_id, ban_feature)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET ban_feature = excluded.ban_feature
    """, (guild_id, int(enabled)))
    conn.commit()
    conn.close()

def get_spam_protection_enabled(guild_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("SELECT spam_protection FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = cursor.fetchone()
    conn.close()
    return bool(row and row[0])

def set_spam_protection_enabled(guild_id, enabled: bool):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO guild_settings (guild_id, spam_protection)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET spam_protection = excluded.spam_protection
    """, (guild_id, int(enabled)))
    conn.commit()
    conn.close()

def get_raid_protection_enabled(guild_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("SELECT raid_protection FROM guild_settings WHERE guild_id = ?", (guild_id,))
    row = cursor.fetchone()
    conn.close()
    return bool(row and row[0])

def set_raid_protection_enabled(guild_id, enabled: bool):
    conn = sqlite3.connect(os.path.join(Base_dir, "guild_settings.db"))
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO guild_settings (guild_id, raid_protection)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET raid_protection = excluded.raid_protection
    """, (guild_id, int(enabled)))
    conn.commit()
    conn.close()

def save_poll_message(channel_id, message_id):
    conn = sqlite3.connect(os.path.join(Base_dir, "polls.db"))
    cursor = conn.cursor()
    cursor.execute("INSERT INTO poll_messages (channel_id, message_id) VALUES (?, ?)", (channel_id, message_id))
    conn.commit()
    conn.close()

def get_poll_messages():
    conn = sqlite3.connect(os.path.join(Base_dir, "polls.db"))
    cursor = conn.cursor()
    cursor.execute("SELECT channel_id, message_id FROM poll_messages")
    rows = cursor.fetchall()
    conn.close()
    return rows

def clear_poll_messages():
    conn = sqlite3.connect(os.path.join(Base_dir, "polls.db"))
    cursor = conn.cursor()
    cursor.execute("DELETE FROM poll_messages")
    conn.commit()
    conn.close()

# ---- TEXT NORMALIZATION ----

LEET_MAP = str.maketrans({
    '@': 'a', '4': 'a',
    '!': 'i', '1': 'i', 'l': 'i', '|': 'i',
    '0': 'o', '3': 'e',
    '$': 's', '5': 's',
    '7': 't', '+': 't',
    '(': 'c', '*': '',
})

HOMOGLYPH_MAP = str.maketrans({
    # Common Cyrillic characters that resemble Latin letters.
    "\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p",
    "\u0441": "c", "\u0445": "x", "\u0443": "y", "\u0456": "i",
    "\u0458": "j", "\u043a": "k", "\u043c": "m", "\u0442": "t",
    "\u0432": "b", "\u043d": "h", "\u0455": "s",
    # Frequently used Greek lookalikes.
    "\u03b1": "a", "\u03b5": "e", "\u03b9": "i", "\u03ba": "k",
    "\u03bd": "v", "\u03bf": "o", "\u03c1": "p", "\u03c4": "t",
    "\u03c5": "y", "\u03c7": "x",
})

def _unicode_normalize(text):
    """Normalize compatibility forms and remove accents/invisible controls."""
    text = unicodedata.normalize("NFKD", text).casefold()
    return "".join(
        char for char in text
        if not unicodedata.category(char).startswith(("M", "C"))
    )

def normalize_text(text):
    return _unicode_normalize(text).translate(HOMOGLYPH_MAP).translate(LEET_MAP)

def _matching_variants(text):
    """Build conservative variants for punctuation, spacing, and stretched text."""
    unicode_text = _unicode_normalize(text)
    leet_text = unicode_text.translate(HOMOGLYPH_MAP).translate(LEET_MAP)
    variants = {unicode_text, leet_text}
    for value in (unicode_text, leet_text):
        compact = "".join(char for char in value if char.isalnum())
        if compact:
            variants.add(compact)
            # Catch elongated text without changing the original candidate.
            variants.add(re.sub(r"(.)\1{2,}", r"\1\1", compact))
            variants.add(re.sub(r"(.)\1+", r"\1", compact))
    return {variant for variant in variants if variant}

def contains_banned_word(content, banned_words):
    content_variants = _matching_variants(content)
    for word in banned_words:
        word_variants = _matching_variants(word)
        if any(
            candidate in content_variant
            for candidate in word_variants
            for content_variant in content_variants
        ):
            return True
    return False

# ---- SPAM / RAID CONSTANTS & TRACKERS ----

SPAM_MESSAGE_LIMIT = 5    # max messages allowed within the time window
SPAM_TIME_WINDOW   = 5    # seconds
MENTION_LIMIT      = 5    # max user/role mentions in a single message
REPEAT_MESSAGE_LIMIT = 3  # identical messages within the repeat window
REPEAT_TIME_WINDOW = 10   # seconds
LINK_MESSAGE_LIMIT = 3   # link-containing messages within the link window
LINK_TIME_WINDOW = 10    # seconds
LINKS_PER_MESSAGE_LIMIT = 3
SPAM_ACTION_COOLDOWN = 15  # avoid stacking warnings for one uninterrupted burst
RAID_JOIN_LIMIT    = 10   # joins that trigger a raid alert
RAID_TIME_WINDOW   = 30   # seconds
NEW_ACCOUNT_DAYS   = 7

# (user_id, guild_id) -> deque of timestamps
message_tracker: dict = defaultdict(deque)
# (user_id, guild_id) -> deque of (timestamp, normalized message)
repeat_tracker: dict = defaultdict(deque)
# (user_id, guild_id) -> deque of timestamps for link-containing messages
link_tracker: dict = defaultdict(deque)
spam_action_tracker: dict = {}
# guild_id -> deque of (join timestamp, account age in days)
join_tracker: dict = defaultdict(deque)
URL_PATTERN = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)

def is_mention_spam(message: discord.Message) -> bool:
    """Return True if the message contains too many mentions."""
    return len(message.mentions) + len(message.role_mentions) > MENTION_LIMIT

def get_spam_reason(message: discord.Message):
    """Return a reason string when a message crosses any spam threshold."""
    if message.guild is None:
        return None
    key = (message.author.id, message.guild.id)
    now = time.monotonic()

    # One ongoing burst should cause one action, not a warning for every message.
    last_action = spam_action_tracker.get(key)
    if last_action is not None and now - last_action < SPAM_ACTION_COOLDOWN:
        return None

    if is_mention_spam(message):
        spam_action_tracker[key] = now
        return "mass mentions"

    timestamps = message_tracker[key]
    timestamps.append(now)
    while timestamps and timestamps[0] < now - SPAM_TIME_WINDOW:
        timestamps.popleft()
    if len(timestamps) > SPAM_MESSAGE_LIMIT:
        spam_action_tracker[key] = now
        return "message rate limit"

    normalized = " ".join(message.content.casefold().split())
    if normalized:
        repeats = repeat_tracker[key]
        repeats.append((now, normalized))
        while repeats and repeats[0][0] < now - REPEAT_TIME_WINDOW:
            repeats.popleft()
        if sum(text == normalized for _, text in repeats) >= REPEAT_MESSAGE_LIMIT:
            spam_action_tracker[key] = now
            return "repeated identical messages"

    links_in_message = len(URL_PATTERN.findall(message.content))
    if links_in_message >= LINKS_PER_MESSAGE_LIMIT:
        spam_action_tracker[key] = now
        return "multiple links in one message"
    if links_in_message:
        links = link_tracker[key]
        links.append(now)
        while links and links[0] < now - LINK_TIME_WINDOW:
            links.popleft()
        if len(links) >= LINK_MESSAGE_LIMIT:
            spam_action_tracker[key] = now
            return "link flood"

    return None

# ---- BOT SETUP ----

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

voice_sessions = {}
stale_voice_notices_reconciled = False
WHISPER_MODEL_NAME = "base"
WHISPER_MODEL_LOCK = threading.Lock()
WHISPER_MODEL = None
VOICE_SAMPLE_RATE = 48000
VOICE_CHANNELS = 2
VOICE_SAMPLE_WIDTH = 2
VOICE_SEGMENT_SECONDS = 4
VOICE_MIN_SEGMENT_SECONDS = 0.75
VOICE_SEGMENT_BYTES = (
    VOICE_SAMPLE_RATE * VOICE_CHANNELS * VOICE_SAMPLE_WIDTH * VOICE_SEGMENT_SECONDS
)
VOICE_MIN_SEGMENT_BYTES = int(
    VOICE_SAMPLE_RATE * VOICE_CHANNELS * VOICE_SAMPLE_WIDTH * VOICE_MIN_SEGMENT_SECONDS
)

def _get_whisper_model_locked():
    """Load the local multilingual Whisper model once, while holding its lock."""
    global WHISPER_MODEL
    if WHISPER_MODEL is None:
        from faster_whisper import WhisperModel

        print(f"[Voice moderation] Loading local Whisper model: {WHISPER_MODEL_NAME}")
        WHISPER_MODEL = WhisperModel(
            WHISPER_MODEL_NAME,
            device="cpu",
            compute_type="int8",
        )
        print("[Voice moderation] Local Whisper model is ready.")
    return WHISPER_MODEL

def load_whisper_model():
    with WHISPER_MODEL_LOCK:
        return _get_whisper_model_locked()

def transcribe_voice_audio(pcm_data):
    """Convert Discord's 48 kHz stereo PCM to mono 16 kHz and transcribe locally."""
    usable_bytes = len(pcm_data) - (len(pcm_data) % (VOICE_CHANNELS * VOICE_SAMPLE_WIDTH))
    if usable_bytes < VOICE_MIN_SEGMENT_BYTES:
        return ""

    samples = np.frombuffer(pcm_data[:usable_bytes], dtype="<i2")
    stereo = samples.reshape(-1, VOICE_CHANNELS).astype(np.float32)
    mono = stereo.mean(axis=1)
    mono = mono[:len(mono) - (len(mono) % 3)]
    audio = mono.reshape(-1, 3).mean(axis=1) / 32768.0

    with WHISPER_MODEL_LOCK:
        model = _get_whisper_model_locked()
        segments, _ = model.transcribe(
            audio,
            beam_size=1,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()

class VoiceModerationSink(voice_recv.AudioSink):
    """Keep short audio segments in memory and submit them to local Whisper."""

    def __init__(self, guild_id, voice_channel_id, notice_channel_id, loop):
        super().__init__()
        self.guild_id = guild_id
        self.voice_channel_id = voice_channel_id
        self.notice_channel_id = notice_channel_id
        self.loop = loop
        self.buffers = defaultdict(bytearray)
        self.members = {}
        self.processing = set()
        self.flush_requested = set()
        self.lock = threading.Lock()
        self.closed = False
        self.active_tasks = set()

    def wants_opus(self):
        return False

    def write(self, user, data):
        if user is None or user.bot:
            return
        user_guild = getattr(user, "guild", None)
        if user_guild is None or user_guild.id != self.guild_id:
            return
        guild_permissions = getattr(user, "guild_permissions", None)
        if guild_permissions and guild_permissions.moderate_members:
            return
        pcm_data = getattr(data, "pcm", None)
        if not pcm_data:
            return

        with self.lock:
            if self.closed:
                return
            user_id = user.id
            self.members[user_id] = user
            self.buffers[user_id].extend(pcm_data)
            ready = len(self.buffers[user_id]) >= VOICE_SEGMENT_BYTES
        if ready:
            self._queue_ready_segment(user)

    @voice_recv.AudioSink.listener()
    def on_voice_member_speaking_stop(self, member):
        self._queue_ready_segment(member, flush=True)

    @voice_recv.AudioSink.listener()
    def on_voice_member_disconnect(self, member, ssrc=None):
        self._queue_ready_segment(member, flush=True)

    def _queue_ready_segment(self, member, flush=False):
        user_id = member.id
        with self.lock:
            if self.closed and not flush:
                return
            self.members[user_id] = member
            if flush:
                self.flush_requested.add(user_id)
            buffer = self.buffers[user_id]
            if user_id in self.processing:
                return

            if len(buffer) >= VOICE_SEGMENT_BYTES:
                chunk = bytes(buffer[:VOICE_SEGMENT_BYTES])
                del buffer[:VOICE_SEGMENT_BYTES]
            elif user_id in self.flush_requested and len(buffer) >= VOICE_MIN_SEGMENT_BYTES:
                usable_bytes = len(buffer) - (len(buffer) % (VOICE_CHANNELS * VOICE_SAMPLE_WIDTH))
                chunk = bytes(buffer[:usable_bytes])
                del buffer[:usable_bytes]
                self.flush_requested.discard(user_id)
            else:
                if user_id in self.flush_requested:
                    buffer.clear()
                    self.flush_requested.discard(user_id)
                if not buffer:
                    self.buffers.pop(user_id, None)
                    self.members.pop(user_id, None)
                return
            self.processing.add(user_id)

        try:
            self.loop.call_soon_threadsafe(self._launch, member, chunk)
        except RuntimeError as error:
            with self.lock:
                self.processing.discard(user_id)
            print(f"[Voice moderation] Could not schedule audio processing: {error}")

    def _launch(self, member, pcm_data):
        task = self.loop.create_task(self._process_segment(member, pcm_data))
        self.active_tasks.add(task)
        task.add_done_callback(self.active_tasks.discard)

    async def _process_segment(self, member, pcm_data):
        try:
            transcript = await asyncio.to_thread(transcribe_voice_audio, pcm_data)
            if transcript:
                await handle_voice_transcript(
                    self.guild_id,
                    self.voice_channel_id,
                    self.notice_channel_id,
                    member.id,
                    transcript,
                )
        except Exception as error:
            print(f"[Voice moderation] Audio processing failed for member {member.id}: {error}")
        finally:
            self._continue_member(member)

    def _continue_member(self, member):
        user_id = member.id
        with self.lock:
            buffer = self.buffers.get(user_id)
            if buffer is None:
                self.processing.discard(user_id)
                self.members.pop(user_id, None)
                return

            if len(buffer) >= VOICE_SEGMENT_BYTES:
                chunk = bytes(buffer[:VOICE_SEGMENT_BYTES])
                del buffer[:VOICE_SEGMENT_BYTES]
            elif user_id in self.flush_requested and len(buffer) >= VOICE_MIN_SEGMENT_BYTES:
                usable_bytes = len(buffer) - (len(buffer) % (VOICE_CHANNELS * VOICE_SAMPLE_WIDTH))
                chunk = bytes(buffer[:usable_bytes])
                del buffer[:usable_bytes]
                self.flush_requested.discard(user_id)
            else:
                if user_id in self.flush_requested:
                    buffer.clear()
                    self.flush_requested.discard(user_id)
                self.processing.discard(user_id)
                if not buffer:
                    self.buffers.pop(user_id, None)
                    self.members.pop(user_id, None)
                return

        self._launch(member, chunk)

    def flush_all(self):
        with self.lock:
            members = list(self.members.values())
        for member in members:
            self._queue_ready_segment(member, flush=True)

    def cleanup(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            members = list(self.members.values())
        for member in members:
            self._queue_ready_segment(member, flush=True)

    async def wait_for_idle(self, timeout=20):
        deadline = self.loop.time() + timeout
        while self.loop.time() < deadline:
            with self.lock:
                if not self.processing:
                    return True
            await asyncio.sleep(0.1)
        return False

async def edit_voice_notice(notice_channel_id, notice_message_id, content):
    channel = bot.get_channel(notice_channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(notice_channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
            print(f"[Voice moderation] Could not fetch status channel {notice_channel_id}: {error}")
            return False
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        return False
    try:
        message = await channel.fetch_message(notice_message_id)
        await message.edit(content=content)
        return True
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
        print(f"[Voice moderation] Could not update status message {notice_message_id}: {error}")
        return False

async def reconcile_stale_voice_notices():
    """Mark notices left active by a prior bot process as stopped."""
    for guild_id, voice_channel_id, notice_channel_id, notice_message_id in get_voice_monitor_notices():
        await edit_voice_notice(
            notice_channel_id,
            notice_message_id,
            "⏹️ Voice moderation stopped because the bot restarted. No voice audio is currently being monitored.",
        )
        clear_voice_monitor_notice(guild_id)

async def handle_voice_transcript(
    guild_id,
    voice_channel_id,
    notice_channel_id,
    member_id,
    transcript,
):
    session = voice_sessions.get(guild_id)
    if (
        not session
        or session.get("stopping")
        or session["voice_channel_id"] != voice_channel_id
    ):
        return

    guild = bot.get_guild(guild_id)
    member = guild.get_member(member_id) if guild else None
    if member is None or member.bot or member.guild_permissions.moderate_members:
        return

    banned_words = get_naughty_words(guild_id)
    if not banned_words or not contains_banned_word(transcript, banned_words):
        return

    warning_count = increase_and_get_warning_count(
        member.id,
        guild_id,
        "voice_banned_word",
        get_warning_expiry_days(guild_id),
    )
    action = f"Warning #{warning_count}"
    disconnected = False

    if warning_count >= 5:
        if member.voice and member.voice.channel and member.voice.channel.id == voice_channel_id:
            try:
                await member.move_to(None, reason="Fifth voice banned-word warning")
                action = "Disconnect from voice (5th warning)"
                disconnected = True
            except discord.Forbidden:
                action = "Voice disconnect failed (permission issue)"
            except discord.HTTPException as error:
                action = "Voice disconnect failed"
                print(f"[Voice moderation] Could not disconnect member {member.id}: {error}")
        else:
            action = f"Warning #{warning_count} (member already left voice)"

    if disconnected:
        dm_text = (
            f"You were disconnected from the voice channel in **{guild.name}** after your "
            "5th voice banned-word warning. You were not kicked from the server."
        )
        public_text = (
            f"⛔ Voice moderation disconnected **{discord.utils.escape_markdown(member.display_name)}** "
            "from voice after their 5th voice warning. They were not kicked from the server."
        )
    elif warning_count >= 5 and action.startswith("Voice disconnect failed"):
        dm_text = (
            f"This was voice warning **{warning_count}/5** in **{guild.name}**, but I could not disconnect "
            "you from voice. A moderator has been notified."
        )
        public_text = (
            f"⚠️ The 5th voice warning was recorded for "
            f"**{discord.utils.escape_markdown(member.display_name)}**, but I could not disconnect them. "
            "Please grant the bot **Move Members** permission."
        )
    elif warning_count >= 5:
        dm_text = (
            f"This is voice warning **{warning_count}/5** in **{guild.name}**. You had already left the "
            "monitored voice channel, so no disconnect was needed. The next detected voice violation after "
            "you rejoin will disconnect you from voice."
        )
        public_text = (
            f"⚠️ Voice moderation recorded warning **{warning_count}/5** for "
            f"**{discord.utils.escape_markdown(member.display_name)}** after they had already left voice."
        )
    else:
        remaining = max(0, 5 - warning_count)
        dm_text = (
            f"Please do not use words on this server's banned-word list in voice. "
            f"This is voice warning **{warning_count}/5**. "
            + ("Your next voice warning will disconnect you from voice." if remaining == 1 else
               f"{remaining} more voice warning(s) will disconnect you from voice.")
        )
        public_text = (
            f"⚠️ Voice moderation warned **{discord.utils.escape_markdown(member.display_name)}** "
            f"({warning_count}/5 voice warnings)."
        )
        if warning_count >= 5 and action == "Warning #5 (member already left voice)":
            public_text += " The member had already left the monitored voice channel."

    try:
        await member.send(dm_text)
    except (discord.Forbidden, discord.HTTPException):
        pass

    notice_channel = bot.get_channel(notice_channel_id)
    if notice_channel is None:
        try:
            notice_channel = await bot.fetch_channel(notice_channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
            print(f"[Voice moderation] Could not fetch warning channel {notice_channel_id}: {error}")
            notice_channel = None
    if isinstance(notice_channel, (discord.TextChannel, discord.Thread)):
        try:
            await notice_channel.send(
                public_text,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException) as error:
            print(f"[Voice moderation] Could not send warning in guild {guild_id}: {error}")

    # Store the action and warning count, but never persist the recognized transcript.
    log_infraction(
        member.id,
        str(member),
        guild_id,
        f"Voice banned-word filter: {action}",
        "[voice transcript omitted for privacy]",
    )
    await send_mod_action_log(
        guild,
        member,
        "Voice banned-word filter",
        action,
        warning_count,
        None,
        "A configured banned word was detected in locally transcribed voice audio.",
    )

async def stop_voice_moderation(guild_id, stopped_message):
    session = voice_sessions.get(guild_id)
    if not session or session.get("stopping"):
        return False

    session["stopping"] = True
    voice_client = session["voice_client"]
    sink = session["sink"]
    sink.flush_all()
    try:
        if voice_client.is_listening():
            voice_client.stop_listening()
    except (discord.ClientException, AttributeError) as error:
        print(f"[Voice moderation] Could not stop the audio listener in guild {guild_id}: {error}")

    idle = await sink.wait_for_idle()
    if not idle:
        print(f"[Voice moderation] Audio processing did not finish before stopping guild {guild_id}.")

    voice_sessions.pop(guild_id, None)
    clear_voice_monitor_notice(guild_id)
    try:
        if voice_client.is_connected():
            await voice_client.disconnect(force=True)
    except (discord.ClientException, discord.HTTPException) as error:
        print(f"[Voice moderation] Could not disconnect from voice in guild {guild_id}: {error}")

    await edit_voice_notice(
        session["notice_channel_id"],
        session["notice_message_id"],
        f"⏹️ **Voice moderation stopped.** {stopped_message}",
    )
    return True

# ---- HELPERS ----

def get_target_channel(guild):
    """Return the first channel the bot can send messages to."""
    if guild.system_channel and guild.system_channel.permissions_for(guild.me).send_messages:
        return guild.system_channel
    return next(
        (ch for ch in guild.text_channels if ch.permissions_for(guild.me).send_messages),
        None
    )

async def broadcast_to_guilds(embed=None, poll=None):
    """Send an embed or poll to the first available channel in every guild."""
    sent = 0
    for guild in bot.guilds:
        channel = get_target_channel(guild)
        if not channel:
            continue
        try:
            if poll:
                msg = await channel.send(poll=poll)
                save_poll_message(channel.id, msg.id)
            else:
                await channel.send(embed=embed)
            sent += 1
        except discord.Forbidden:
            pass
    return sent

# ---- BACKGROUND TASKS ----

@tasks.loop(hours=24)
async def cleanup_old_logs():
    cutoff = datetime.datetime.now() - datetime.timedelta(days=30)
    conn = sqlite3.connect(os.path.join(Base_dir, "mod_logs.db"))
    cursor = conn.cursor()
    cursor.execute("DELETE FROM mod_logs WHERE timestamp < ?", (cutoff,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    if deleted:
        print(f"[Log Cleanup] Deleted {deleted} log(s) older than 30 days.")

# ---- EVENTS ----

@bot.event
async def on_ready():
    global stale_voice_notices_reconciled
    if not stale_voice_notices_reconciled:
        stale_voice_notices_reconciled = True
        await reconcile_stale_voice_notices()
    await bot.tree.sync()
    if not cleanup_old_logs.is_running():
        cleanup_old_logs.start()
    assert bot.user
    print(f"Logged in as {bot.user.name}, bot is online")

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("You do not have permission to use this command.")
    elif isinstance(error, commands.MemberNotFound):
        await ctx.send("Member not found.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"Missing argument: `{error.param.name}`. Use `/commands` to see how to use it.")
    elif not isinstance(error, commands.CommandNotFound):
        raise error

@bot.event
async def on_guild_join(guild):
    embed = discord.Embed(
        title="👋 Hey there! I'm Mod Bot.",
        description="Built by Allancash123 to help keep your server clean and safe.",
        color=discord.Color.blue()
    )
    embed.add_field(
        name="What I do",
        value="I filter banned words, detect spam, alert you to raids, and can locally monitor voice when a moderator starts it.",
        inline=False
    )
    embed.add_field(
        name="⚠️ Warning System",
        value=(
            "• **1st warning** — User is warned\n"
            "• **2nd warning** — 1 hour timeout\n"
            "• **3rd warning** — 2 hour timeout\n"
            "• **4th warning** — Ban *(optional, off by default — enable with `/banfeature`)*"
        ),
        inline=False
    )
    embed.add_field(
        name="🛡️ Spam Protection *(off by default)*",
        value=(
            "Automatically actions users who send too many messages too quickly or mass-mention members.\n"
            "Enable with `/spamprotection`."
        ),
        inline=False
    )
    embed.add_field(
        name="🎙️ Voice moderation *(moderator-controlled)*",
        value=(
            "Use `/voicestart` while in a voice channel to monitor it for banned words, or `/voicestop` to stop. "
            "Audio is transcribed locally by the bot and is not sent to an external transcription service, recorded, "
            "or stored. Voice warnings are separate; the 5th warning disconnects the member from voice only."
        ),
        inline=False
    )
    embed.add_field(
        name="🚨 Raid Protection *(off by default)*",
        value=(
            "Alerts moderators and the server owner about join bursts, including how many new accounts are under 7 days old.\n"
            "Enable with `/raidprotection`."
        ),
        inline=False
    )
    embed.add_field(
        name="🧾 Moderator tools",
        value=(
            "Set a private action-log channel with `/setmodlog` and warning expiry with `/warningexpiry` "
            "(default: 30 days). Spam and banned-word warnings are tracked separately."
        ),
        inline=False
    )
    embed.add_field(name="Get started", value="Use `/commands` to see everything I can do, or `/about` to learn more.", inline=False)
    embed.add_field(name="💬 Support Server", value="Need help or have questions? [Join our support server](https://discord.gg/fEWnEHPXH)", inline=False)
    channel = get_target_channel(guild)
    if channel:
        await channel.send(embed=embed)

@bot.event
async def on_message(message):
    if bot.user and message.author.id == bot.user.id:
        return
    if message.guild is None or not isinstance(message.author, discord.Member):
        await bot.process_commands(message)
        return

    if not message.author.guild_permissions.moderate_members:
        banned_words = get_naughty_words(message.guild.id)
        if banned_words and contains_banned_word(message.content, banned_words):
            await handle_infraction(message, offense_type="banned_word")
        elif get_spam_protection_enabled(message.guild.id):
            spam_reason = get_spam_reason(message)
            if spam_reason:
                await handle_infraction(message, offense_type="spam", detail=spam_reason)

    await bot.process_commands(message)

@bot.event
async def on_voice_state_update(member, before, after):
    if bot.user is None or member.id != bot.user.id:
        return
    session = voice_sessions.get(member.guild.id)
    if not session or session.get("stopping"):
        return
    if after.channel is None or after.channel.id != session["voice_channel_id"]:
        await stop_voice_moderation(
            member.guild.id,
            "Voice moderation stopped because the bot left the monitored voice channel.",
        )

async def send_mod_action_log(guild, member, offense_label, action, warning_count, content, detail=None):
    channel_id = get_mod_log_channel_id(guild.id)
    if not channel_id:
        return

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
            print(f"[Mod Log] Could not fetch configured channel {channel_id}: {error}")
            return
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
        print(f"[Mod Log] Configured mod-log channel {channel_id} is unavailable in guild {guild.id}.")
        return

    embed = discord.Embed(
        title=f"Moderation action: {action}",
        color=discord.Color.orange(),
        timestamp=datetime.datetime.now(datetime.timezone.utc)
    )
    embed.add_field(name="Member", value=f"{member} (`{member.id}`)", inline=False)
    embed.add_field(name="Reason", value=offense_label, inline=True)
    embed.add_field(name="Warnings", value=str(warning_count), inline=True)
    if detail:
        embed.add_field(name="Detection", value=detail[:256], inline=False)
    if content:
        embed.add_field(name="Message", value=content[:1000], inline=False)
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException) as error:
        print(f"[Mod Log] Could not post to channel {channel_id}: {error}")

async def handle_infraction(message, offense_type="banned_word", detail=None):
    member = message.author
    guild = message.guild
    if guild is None:
        return

    expiry_days = get_warning_expiry_days(guild.id)
    num_warnings = increase_and_get_warning_count(
        member.id, guild.id, offense_type, expiry_days
    )
    clean_content = (message.content[:100] + '..') if len(message.content) > 100 else message.content
    ban_enabled = get_ban_feature_enabled(guild.id)

    if offense_type == "spam":
        offense_label = "Spam"
        dm_warn    = "Please do not spam. You have been warned. One more time and you'll be timed out for an hour."
        dm_1hr     = "You have been timed out for an hour for spamming. One more time and you'll be timed out for 2 hours."
        pub_warn   = f"{member.mention} Please do not spam."
        pub_1hr    = f"{member.mention} has been timed out for an hour for spamming."
        pub_2hr    = f"{member.mention} has been timed out for 2 hours for spamming."
        pub_ban    = f"🔨 {member.mention} has been banned for repeated spamming."
        dm_ban     = f"You have been **banned** from **{guild.name}** for repeated spamming."
        ban_reason = "4th warning — repeated spamming."
        timeout_reason_3 = "3rd warning — repeated spamming"
        timeout_reason_2 = "2nd warning — spamming"
    else:
        offense_label = "Banned-word filter"
        dm_warn    = "Please do not say naughty words. You have been warned. One more time and you'll be timed out for an hour."
        dm_1hr     = "You have been timed out for an hour for saying too many naughty words. One more time and you'll be timed out for 2 hours."
        pub_warn   = f"{member.mention} Please do not say naughty words."
        pub_1hr    = f"{member.mention} has been timed out for an hour for saying too many naughty words."
        pub_2hr    = f"{member.mention} has been timed out for 2 hours for saying too many naughty words."
        pub_ban    = f"🔨 {member.mention} has been banned for repeatedly using banned words."
        dm_ban     = f"You have been **banned** from **{guild.name}** for repeatedly using banned words."
        ban_reason = "4th warning — repeated use of banned words."
        timeout_reason_3 = "3rd warning — exceeded naughty word limit"
        timeout_reason_2 = "Second naughty word warning"

    if num_warnings >= 4 and ban_enabled:
        action = "Ban (4th warning)"
        try:
            await message.delete()
            try:
                await member.send(dm_ban)
            except discord.Forbidden:
                pass
            await guild.ban(member, reason=ban_reason)
            await message.channel.send(pub_ban)
        except discord.Forbidden:
            action = "Ban failed (permission issue)"
            await message.channel.send(
                f"⚠️ I was unable to ban {member.mention}. "
                f"Please make sure my role is placed **above** all other roles in **Server Settings > Roles**."
            )

    elif num_warnings >= 3:
        action = "Timeout (2hr)"
        try:
            await member.timeout(datetime.timedelta(minutes=120), reason=timeout_reason_3)
            ban_notice = " This is your final warning — one more and you will be **banned**." if ban_enabled else ""
            await message.channel.send(f"{pub_2hr}{ban_notice}")
            await message.delete()
        except discord.Forbidden:
            action = "Timeout failed (permission issue)"
            await message.channel.send(
                f"⚠️ I was unable to timeout {member.mention}. "
                f"Please make sure my role is placed **above** all other roles in **Server Settings > Roles**. "
                f"An admin needs to fix this for me to enforce timeouts properly."
            )

    elif num_warnings == 2:
        action = "Timeout (1hr)"
        try:
            await member.timeout(datetime.timedelta(minutes=60), reason=timeout_reason_2)
            try:
                await member.send(dm_1hr)
            except discord.Forbidden:
                pass
            await message.channel.send(pub_1hr)
            await message.delete()
        except discord.Forbidden:
            action = "Timeout failed (permission issue)"
            await message.channel.send(
                f"⚠️ I was unable to timeout {member.mention}. "
                f"Please make sure my role is placed **above** all other roles in **Server Settings > Roles**. "
                f"An admin needs to fix this for me to enforce timeouts properly."
            )

    else:  # 1st warning
        action = "Warning #1"
        try:
            await member.send(dm_warn)
        except discord.Forbidden:
            pass
        await message.channel.send(pub_warn)
        await message.delete()

    infraction_type = f"{offense_label}: {action}"
    log_infraction(member.id, str(member), guild.id, infraction_type, clean_content)
    await send_mod_action_log(
        guild, member, offense_label, action, num_warnings, clean_content, detail
    )

@bot.event
async def on_member_join(member):
    guild = member.guild
    if not get_raid_protection_enabled(guild.id):
        return

    now = time.monotonic()
    joins = join_tracker[guild.id]
    account_age = datetime.datetime.now(datetime.timezone.utc) - member.created_at
    joins.append((now, account_age.total_seconds() / 86400))
    cutoff = now - RAID_TIME_WINDOW
    while joins and joins[0][0] < cutoff:
        joins.popleft()

    if len(joins) >= RAID_JOIN_LIMIT:
        recent_join_count = len(joins)
        new_account_count = sum(age_days < NEW_ACCOUNT_DAYS for _, age_days in joins)
        joins.clear()  # Avoid repeating alerts for the same join wave
        embed = discord.Embed(
            title="⚠️ Potential Raid Detected!",
            description=(
                f"**{recent_join_count} members joined within {RAID_TIME_WINDOW} seconds.**\n"
                f"**{new_account_count}** of those accounts are less than {NEW_ACCOUNT_DAYS} days old.\n"
                "Review recent joins and take action if necessary; no members were automatically punished."
            ),
            color=discord.Color.red()
        )
        log_channel_id = get_mod_log_channel_id(guild.id)
        if log_channel_id:
            channel = bot.get_channel(log_channel_id)
            if channel is None:
                try:
                    channel = await bot.fetch_channel(log_channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
                    print(f"[Raid Alert] Could not fetch configured mod-log channel: {error}")
                    channel = None
            if isinstance(channel, discord.TextChannel) and channel.guild.id == guild.id:
                try:
                    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                except (discord.Forbidden, discord.HTTPException) as error:
                    print(f"[Raid Alert] Could not send to configured mod-log channel: {error}")
        else:
            channel = get_target_channel(guild)
            if channel:
                try:
                    await channel.send(embed=embed)
                except (discord.Forbidden, discord.HTTPException) as error:
                    print(f"[Raid Alert] Could not send alert in {guild.name}: {error}")
        if guild.owner:
            try:
                await guild.owner.send(
                    f"⚠️ **Raid alert for {guild.name}!**\n"
                    f"{recent_join_count} members joined within {RAID_TIME_WINDOW} seconds; "
                    f"{new_account_count} accounts are less than {NEW_ACCOUNT_DAYS} days old. "
                    "Please review your server."
                )
            except discord.Forbidden:
                pass

# ---- OWNER COMMANDS ----

@bot.command()
@commands.is_owner()
async def announce(ctx):
    embed = discord.Embed(
        title="Mod Bot Update — Improved Moderation",
        description="New moderation protections and clearer server controls are available:",
        color=discord.Color.blue()
    )
    embed.add_field(
        name="🔎 Improved banned-word detection",
        value=(
            "The filter now catches common attempts to disguise banned words with leetspeak, punctuation, "
            "invisible characters, accented or full-width letters, Greek/Cyrillic lookalikes, and stretched letters.\n"
            "Your server's existing banned-word list is unchanged."
        ),
        inline=False
    )
    embed.add_field(
        name="🛡️ Spam protection",
        value=(
            "Can detect rapid messages, repeated identical messages, mass mentions, and link floods. "
            "Detected spam uses its own warning count, separate from banned-word warnings.\n"
            "**Off by default** — enable with `/spamprotection`."
        ),
        inline=False
    )
    embed.add_field(
        name="🎙️ Voice moderation",
        value=(
            "Moderators can start local banned-word monitoring with `/voicestart` and stop it with `/voicestop`. "
            "A public notice appears while it is active. Voice warnings are separate, and the 5th warning "
            "disconnects the member from voice only."
        ),
        inline=False
    )
    embed.add_field(
        name="🚨 Raid alerts",
        value=(
            "Alerts moderators and the server owner when 10 or more people join within 30 seconds, "
            "and reports how many joining accounts are under 7 days old. The bot does not automatically punish joiners.\n"
            "**Off by default** — enable with `/raidprotection`."
        ),
        inline=False
    )
    embed.add_field(
        name="🧾 Private moderation log — what it means",
        value=(
            "Choose a channel with `/setmodlog #channel`. Mod Bot will post an audit note there when it takes "
            "a moderation action or detects a raid. Notes show who was involved, why the bot acted, the action, "
            "the warning count, and a short message excerpt when available.\n"
            "Only people who can view that channel can read these notes, so choose a staff-only channel and give "
            "the bot permission to send messages and embeds. This is an extra staff record; normal warnings and "
            "action notices may still appear in the original conversation. Use `/setmodlog` without a channel to clear it."
        ),
        inline=False
    )
    embed.add_field(
        name="⚠️ Warning escalation and expiry",
        value=(
            "• 1st warning — User is warned\n"
            "• 2nd warning — 1 hour timeout\n"
            "• 3rd warning — 2 hour timeout\n"
            "• 4th warning — **Ban** *(optional, enable with `/banfeature`)*\n"
            "Spam and banned-word warnings are counted separately. Warnings expire after 30 days by default; "
            "change this with `/warningexpiry <days>` or use `0` to keep them from expiring."
        ),
        inline=False
    )
    embed.add_field(
        name="🔗 Links",
        value=(
            "⬆️ [Vote for the bot](https://top.gg/bot/1482092741352624228?s=0f59ebc3a1c91)\n"
            "📩 [Invite the bot](https://discord.com/oauth2/authorize?client_id=1482092741352624228&permissions=4504974285417526&integration_type=0&scope=bot)\n"
            "💬 [Join our support server](https://discord.gg/fEWnEHPXH)"
        ),
        inline=False
    )
    embed.add_field(name="❤️ Support Mod Bot", value="[Click here to support Mod Bot's development](https://paystack.shop/pay/v0bzt1fsan)", inline=False)
    sent = await broadcast_to_guilds(embed=embed)
    await ctx.send(f"Update message sent to {sent} server(s).")

@bot.command()
@commands.is_owner()
async def supportserver(ctx):
    embed = discord.Embed(
        title="💬 Join the Mod Bot Support Server!",
        description="We now have an official support server! Join for help, updates, and to share feedback directly with the team.",
        color=discord.Color.green()
    )
    embed.add_field(name="Join here", value="[Click to join the support server](https://discord.gg/fEWnEHPXH)", inline=False)
    embed.add_field(name="❤️ Support Mod Bot", value="[Click here to support Mod Bot's development](https://paystack.shop/pay/v0bzt1fsan)", inline=False)
    sent = await broadcast_to_guilds(embed=embed)
    await ctx.send(f"Support server announcement sent to {sent} server(s).")

@bot.command()
@commands.is_owner()
async def supportpay(ctx):
    embed = discord.Embed(
        title="❤️ Support Mod Bot",
        description="Enjoying Mod Bot? Consider supporting its development — it helps keep the bot running and improving!",
        color=discord.Color.green()
    )
    embed.add_field(
        name="💳 Make a contribution",
        value="[Click here to support Mod Bot](https://paystack.shop/pay/v0bzt1fsan)",
        inline=False
    )
    embed.set_footer(text="Every contribution is greatly appreciated. Thank you! 🙏")
    sent = await broadcast_to_guilds(embed=embed)
    await ctx.send(f"Support payment announcement sent to {sent} server(s).")

@bot.command()
@commands.is_owner()
async def survey(ctx):
    embed = discord.Embed(
        title="We Want Your Feedback!",
        description="Got a suggestion or running into an issue with Mod Bot? We'd love to hear from you — it helps make the bot better for everyone.",
        color=discord.Color.green()
    )
    embed.add_field(
        name="📋 Fill out the form",
        value="[Click here to share your feedback](https://docs.google.com/forms/d/e/1FAIpQLSe-R37QQdaBwu3tefEsRuxYNuc00soZ6BWcp-rNo8eXYn4dNw/viewform?usp=dialog)",
        inline=False
    )
    embed.set_footer(text="It only takes a minute — thank you for helping improve Mod Bot!")
    sent = await broadcast_to_guilds(embed=embed)
    await ctx.send(f"Feedback announcement sent to {sent} server(s).")

@bot.command()
@commands.is_owner()
async def pollannounce(ctx):
    poll = discord.Poll(
        question="Should Mod Bot add a 4th warning that bans the user from the server?",
        duration=datetime.timedelta(days=7)
    )
    poll.add_answer(text="Yes, add it!", emoji="✅")
    poll.add_answer(text="No, keep it at 3 warnings", emoji="❌")
    poll.add_answer(text="Yes, but make it optional per server", emoji="⚙️")
    sent = await broadcast_to_guilds(poll=poll)
    await ctx.send(f"Poll sent to {sent} server(s).")

@bot.command()
@commands.is_owner()
async def pollresults(ctx):
    await ctx.send("Scanning all servers for poll messages...")
    clear_poll_messages()

    for guild in bot.guilds:
        for channel in guild.text_channels:
            if not channel.permissions_for(guild.me).read_message_history:
                continue
            try:
                async for msg in channel.history(limit=50):
                    if bot.user and msg.author.id == bot.user.id and msg.poll:
                        save_poll_message(channel.id, msg.id)
                        break
            except discord.Forbidden:
                continue

    records = get_poll_messages()
    if not records:
        await ctx.send("No poll messages found.")
        return

    totals, checked, failed = {}, 0, 0
    for channel_id, message_id in records:
        channel = bot.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            failed += 1
            continue
        try:
            msg = await channel.fetch_message(message_id)
            if msg.poll:
                for answer in msg.poll.answers:
                    totals[answer.text] = totals.get(answer.text, 0) + answer.vote_count
                checked += 1
        except (discord.NotFound, discord.Forbidden):
            failed += 1

    if not totals:
        await ctx.send("Could not retrieve any poll results.")
        return

    total_votes = sum(totals.values())
    embed = discord.Embed(
        title="Poll Results — 4th Warning Ban Feature",
        description=f"Collected from {checked} server(s).",
        color=discord.Color.blue()
    )
    for label, count in totals.items():
        percent = round((count / total_votes) * 100) if total_votes > 0 else 0
        embed.add_field(name=label, value=f"{count} vote(s) — {percent}%", inline=False)
    if failed:
        embed.set_footer(text=f"{failed} server(s) could not be reached.")
    await ctx.send(embed=embed)

@bot.command()
@commands.is_owner()
async def servers(ctx):
    if not bot.guilds:
        await ctx.send("I am not in any servers.")
        return

    header = f"**Servers I'm in ({len(bot.guilds)}):**\n"

    chunks = []
    current_chunk = header

    for i, guild in enumerate(bot.guilds, 1):
        line = f"{i}. {guild.name} ({guild.member_count} members)\n"

        # Keep each message under Discord's 2000-character limit
        if len(current_chunk) + len(line) > 2000:
            chunks.append(current_chunk)
            current_chunk = line
        else:
            current_chunk += line

    if current_chunk:
        chunks.append(current_chunk)

    for chunk in chunks:
        await ctx.send(chunk)

# ---- SLASH COMMANDS ----

@bot.tree.command(name="addword", description="Add a banned word to this server's list (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_addword(interaction: discord.Interaction, word: str):
    if interaction.guild is None:
        return
    conn = sqlite3.connect(os.path.join(Base_dir, "naughty_words.db"))
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO naughty_words (word, guild_id) VALUES (?, ?)", (word.lower(), interaction.guild.id))
        conn.commit()
        await interaction.response.send_message(f"Added `{word}` to the banned words list.")
    except sqlite3.IntegrityError:
        await interaction.response.send_message(f"`{word}` is already in the banned words list.")
    finally:
        conn.close()

@bot.tree.command(name="removeword", description="Remove a banned word from this server's list (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_removeword(interaction: discord.Interaction, word: str):
    if interaction.guild is None:
        return
    conn = sqlite3.connect(os.path.join(Base_dir, "naughty_words.db"))
    cursor = conn.cursor()
    cursor.execute("DELETE FROM naughty_words WHERE word = ? AND guild_id = ?", (word.lower(), interaction.guild.id))
    conn.commit()
    removed = cursor.rowcount
    conn.close()
    if removed:
        await interaction.response.send_message(f"Removed `{word}` from the banned words list.")
    else:
        await interaction.response.send_message(f"`{word}` is not in the banned words list.")

@bot.tree.command(name="listwords", description="See all banned words for this server (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_listwords(interaction: discord.Interaction):
    if interaction.guild is None:
        return
    words = get_naughty_words(interaction.guild.id)
    if not words:
        await interaction.response.send_message("There are currently no banned words in this server.")
        return
    embed = discord.Embed(
        title="Banned Words List",
        description=", ".join(f"`{w}`" for w in words),
        color=discord.Color.red()
    )
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="banfeature", description="Toggle the 4th warning ban feature on or off (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_banfeature(interaction: discord.Interaction):
    if interaction.guild is None:
        return
    new_state = not get_ban_feature_enabled(interaction.guild.id)
    set_ban_feature_enabled(interaction.guild.id, new_state)
    status = "**enabled** ✅" if new_state else "**disabled** ❌"
    consequence = "Users will now be banned on their 4th warning." if new_state else "Users will only receive timeouts."
    await interaction.response.send_message(f"The 4th warning ban feature is now {status}.\n{consequence}")

@bot.tree.command(name="clearwarnings", description="Clear a user's warnings (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_clearwarnings(interaction: discord.Interaction, member: discord.Member):
    if interaction.guild is None:
        return
    conn = sqlite3.connect(os.path.join(Base_dir, "users_warning.db"))
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM warning_counts WHERE user_id = ? AND guild_id = ?",
        (member.id, interaction.guild.id)
    )
    # Retain cleanup of the legacy row after its values have been migrated.
    cursor.execute("DELETE FROM users_per_guild WHERE user_id = ? AND guild_id = ?", (member.id, interaction.guild.id))
    conn.commit()
    conn.close()
    await interaction.response.send_message(f"Warnings for {member.mention} have been cleared.")

@bot.tree.command(name="warnings", description="View a member's active warning counts by category")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_warnings(interaction: discord.Interaction, member: discord.Member):
    if interaction.guild is None:
        return
    expiry_days = get_warning_expiry_days(interaction.guild.id)
    spam_count = get_warning_count(member.id, interaction.guild.id, "spam", expiry_days)
    word_count = get_warning_count(member.id, interaction.guild.id, "banned_word", expiry_days)
    voice_count = get_warning_count(member.id, interaction.guild.id, "voice_banned_word", expiry_days)
    expiry_text = f"{expiry_days} days" if expiry_days else "never"
    embed = discord.Embed(
        title=f"Active warnings for {member.display_name}",
        color=discord.Color.orange()
    )
    embed.add_field(name="Spam", value=str(spam_count), inline=True)
    embed.add_field(name="Banned words", value=str(word_count), inline=True)
    embed.add_field(name="Voice banned words", value=str(voice_count), inline=True)
    embed.set_footer(text=f"Warnings expire after {expiry_text} without a new warning.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="logs", description="View recent infractions for a user (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_logs(interaction: discord.Interaction, member: discord.Member):
    if interaction.guild is None:
        return
    conn = sqlite3.connect(os.path.join(Base_dir, "mod_logs.db"))
    cursor = conn.cursor()
    cursor.execute("""
        SELECT infraction_type, message_content, timestamp
        FROM mod_logs WHERE user_id = ? AND guild_id = ?
        ORDER BY timestamp DESC LIMIT 10
    """, (member.id, interaction.guild.id))
    rows = cursor.fetchall()
    conn.close()
    if not rows:
        await interaction.response.send_message(f"No logs found for {member.display_name}.")
        return
    log_text = f"**Recent logs for {member.mention}:**\n"
    for infraction_type, content, time in rows:
        log_text += f"• `[{time[:19]}]` **{infraction_type}**: \"{content}\"\n"
    await interaction.response.send_message(log_text)

@bot.tree.command(name="setmodlog", description="Set or clear this server's private moderation-log channel")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_setmodlog(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None
):
    if interaction.guild is None:
        return
    set_mod_log_channel_id(interaction.guild.id, channel.id if channel else None)
    if channel:
        await interaction.response.send_message(
            f"Moderation actions and raid alerts will be sent to {channel.mention}.",
            ephemeral=True
        )
    else:
        await interaction.response.send_message(
            "Private moderation logging is disabled. Use `/setmodlog` with a channel to enable it.",
            ephemeral=True
        )

@bot.tree.command(name="warningexpiry", description="Set how long warnings remain active (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_warningexpiry(
    interaction: discord.Interaction,
    days: app_commands.Range[int, 0, 365]
):
    if interaction.guild is None:
        return
    set_warning_expiry_days(interaction.guild.id, days)
    if days == 0:
        response = "Warning expiry is disabled; warnings will not expire automatically."
    else:
        response = f"Warnings now expire after **{days} days** without another warning of that category."
    await interaction.response.send_message(response, ephemeral=True)

@bot.tree.command(name="spamprotection", description="Toggle spam protection on or off (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_spamprotection(interaction: discord.Interaction):
    if interaction.guild is None:
        return
    new_state = not get_spam_protection_enabled(interaction.guild.id)
    set_spam_protection_enabled(interaction.guild.id, new_state)
    status = "**enabled** ✅" if new_state else "**disabled** ❌"
    detail = (
        f"Messages exceeding **{SPAM_MESSAGE_LIMIT} messages in {SPAM_TIME_WINDOW}s** "
        f"or containing more than **{MENTION_LIMIT} mentions** will be actioned."
        if new_state else
        "Message and mention spam will no longer be automatically actioned."
    )
    await interaction.response.send_message(f"Spam protection is now {status}.\n{detail}")

@bot.tree.command(name="raidprotection", description="Toggle raid protection on or off (Moderators only)")
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_raidprotection(interaction: discord.Interaction):
    if interaction.guild is None:
        return
    new_state = not get_raid_protection_enabled(interaction.guild.id)
    set_raid_protection_enabled(interaction.guild.id, new_state)
    status = "**enabled** ✅" if new_state else "**disabled** ❌"
    detail = (
        f"An alert will be sent if **{RAID_JOIN_LIMIT}+ members join within {RAID_TIME_WINDOW}s**."
        if new_state else
        "Raid join alerts have been turned off."
    )
    await interaction.response.send_message(f"Raid protection is now {status}.\n{detail}")

@bot.tree.command(
    name="voicestart",
    description="Start local banned-word monitoring in your current voice channel (Moderators only)",
)
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_voicestart(interaction: discord.Interaction):
    guild = interaction.guild
    member = interaction.user
    if guild is None or not isinstance(member, discord.Member):
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    if member.voice is None or not isinstance(member.voice.channel, discord.VoiceChannel):
        await interaction.response.send_message(
            "Join a regular voice channel before starting voice moderation.",
            ephemeral=True,
        )
        return
    if not get_naughty_words(guild.id):
        await interaction.response.send_message(
            "Add at least one banned word with `/addword` before starting voice moderation.",
            ephemeral=True,
        )
        return
    if guild.id in voice_sessions:
        await interaction.response.send_message(
            "Voice moderation is already active in this server. Use `/voicestop` to stop it.",
            ephemeral=True,
        )
        return
    if guild.voice_client and guild.voice_client.is_connected():
        await interaction.response.send_message(
            "The bot is already connected to voice in this server. Disconnect it before starting voice moderation.",
            ephemeral=True,
        )
        return

    voice_channel = member.voice.channel
    bot_member = guild.me
    if bot_member is None:
        await interaction.response.send_message("I could not verify my server permissions.", ephemeral=True)
        return
    permissions = voice_channel.permissions_for(bot_member)
    missing = [
        name for name, allowed in (
            ("View Channel", permissions.view_channel),
            ("Connect", permissions.connect),
            ("Move Members", permissions.move_members),
        )
        if not allowed
    ]
    if missing:
        await interaction.response.send_message(
            "I need these permissions in the voice channel to moderate it: "
            + ", ".join(missing)
            + ".",
            ephemeral=True,
        )
        return

    notice_channel = interaction.channel
    if not isinstance(notice_channel, (discord.TextChannel, discord.Thread)):
        await interaction.response.send_message(
            "Run this command from a server text channel so I can post the monitoring notice.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    await interaction.edit_original_response(
        content=(
            "Loading the local Whisper model. The first start may take longer while the model downloads; "
            "no voice audio is captured until the public notice is posted."
        )
    )
    try:
        await asyncio.to_thread(load_whisper_model)
    except Exception as error:
        print(f"[Voice moderation] Could not load the local Whisper model: {error}")
        await interaction.edit_original_response(
            content="Voice moderation could not start because the local Whisper model failed to load."
        )
        return

    notice_message = None
    voice_client = None
    sink = None
    try:
        notice_message = await notice_channel.send(
            f"🎙️ **Voice moderation is starting** in {voice_channel.mention}. "
            "Audio will be transcribed locally by the bot, not sent to an external transcription service. "
            "Temporary audio is held in memory only; recordings and transcripts are not stored. "
            "Voice warnings are separate, and the 5th warning disconnects the member from voice only."
        )
        save_voice_monitor_notice(
            guild.id,
            voice_channel.id,
            notice_channel.id,
            notice_message.id,
        )
        voice_client = await voice_channel.connect(cls=voice_recv.VoiceRecvClient)
        sink = VoiceModerationSink(
            guild.id,
            voice_channel.id,
            notice_channel.id,
            asyncio.get_running_loop(),
        )
        voice_client.listen(sink)
        voice_sessions[guild.id] = {
            "voice_channel_id": voice_channel.id,
            "notice_channel_id": notice_channel.id,
            "notice_message_id": notice_message.id,
            "voice_client": voice_client,
            "sink": sink,
        }
        await notice_message.edit(
            content=(
                f"🔴 **Voice moderation is active** in {voice_channel.mention}. "
                "Audio is transcribed locally by the bot, not sent to an external transcription service. "
                "Temporary audio is held in memory only; recordings and transcripts are not stored. "
                "Voice warnings are separate, and the 5th warning disconnects the member from voice only. "
                "Use `/voicestop` to stop monitoring."
            )
        )
        await interaction.edit_original_response(
            content=f"Voice moderation is active in {voice_channel.mention}."
        )
    except Exception as error:
        print(f"[Voice moderation] Could not start monitoring in guild {guild.id}: {error}")
        voice_sessions.pop(guild.id, None)
        clear_voice_monitor_notice(guild.id)
        if sink is not None:
            sink.cleanup()
        if voice_client is not None:
            try:
                if voice_client.is_listening():
                    voice_client.stop_listening()
                if voice_client.is_connected():
                    await voice_client.disconnect(force=True)
            except (discord.ClientException, discord.HTTPException) as disconnect_error:
                print(f"[Voice moderation] Could not clean up a failed voice start: {disconnect_error}")
        if notice_message is not None:
            try:
                await notice_message.edit(
                    content="❌ Voice moderation did not start. No audio is being monitored."
                )
            except discord.HTTPException:
                pass
        await interaction.edit_original_response(
            content="Voice moderation could not start. Check that I can connect and move members in that channel."
        )

@bot.tree.command(
    name="voicestop",
    description="Stop voice moderation in this server (Moderators only)",
)
@app_commands.checks.has_permissions(moderate_members=True)
async def slash_voicestop(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    stopped = await stop_voice_moderation(
        interaction.guild.id,
        "A moderator stopped monitoring. No voice audio is currently being monitored.",
    )
    if stopped:
        await interaction.edit_original_response(content="Voice moderation has stopped.")
    else:
        await interaction.edit_original_response(content="Voice moderation is not active in this server.")

@bot.tree.command(name="support", description="Support Mod Bot's development")
async def slash_support(interaction: discord.Interaction):
    embed = discord.Embed(
        title="❤️ Support Mod Bot",
        description="Enjoying Mod Bot? Consider supporting its development — it helps keep the bot running and improving!",
        color=discord.Color.green()
    )
    embed.add_field(
        name="💳 Make a contribution",
        value="[Click here to support Mod Bot](https://paystack.shop/pay/v0bzt1fsan)",
        inline=False
    )
    embed.set_footer(text="Every contribution is greatly appreciated. Thank you! 🙏")
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="about", description="Learn about this bot")
async def slash_about(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**Moderation Bot**\n"
        "This bot filters banned words, detects spam and helps moderators identify possible raids.\n\n"
        "**How it works:**\n"
        "- If a user says a banned word, they get a warning.\n"
        "- 2nd warning = 1 hour timeout.\n"
        "- 3rd warning = 2 hour timeout.\n"
        "- 4th warning = Ban *(optional, off by default — Moderators can enable it with `/banfeature`)*\n\n"
        "Spam, text banned-word, and voice banned-word warnings have separate counts and expire after 30 days by default. "
        "Moderators can change expiry with `/warningexpiry` and configure a private action-log channel with `/setmodlog`.\n\n"
        "Voice moderation is started by a moderator with `/voicestart` and stopped with `/voicestop`. "
        "Speech is transcribed locally; the 5th voice warning disconnects the member from voice only.\n\n"
        "Use `/commands` to see the full list of commands."
    )

@bot.tree.command(name="commands", description="See the full list of bot commands")
async def slash_list_commands(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**Bot Command List**\n\n"
        "`/about` - Shows information about the bot\n"
        "`/commands` - Shows this command list\n"
        "`/addword <word>` - Add a banned word (Moderators only)\n"
        "`/removeword <word>` - Remove a banned word (Moderators only)\n"
        "`/listwords` - See all banned words (Moderators only)\n"
        "`/warnings <member>` - View active warning counts by category (Moderators only)\n"
        "`/clearwarnings <member>` - Clear a user's warnings (Moderators only)\n"
        "`/logs <member>` - View a user's infractions (Moderators only)\n"
        "`/banfeature` - Toggle the 4th warning ban on or off (Moderators only)\n"
        "`/spamprotection` - Toggle message, repeat, mention & link-spam protection (Moderators only)\n"
        "`/raidprotection` - Toggle raid join alerts (Moderators only)\n"
        "`/voicestart` - Start local voice banned-word monitoring in your current voice channel (Moderators only)\n"
        "`/voicestop` - Stop voice monitoring in this server (Moderators only)\n"
        "`/setmodlog <channel>` - Configure private moderation and raid logs (Moderators only; omit channel to clear)\n"
        "`/warningexpiry <days>` - Set warning expiry from 0 to 365 days; 0 disables expiry (Moderators only)\n"
        "`/support` - Support Mod Bot's development\n"
    )

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    response = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    if isinstance(error, app_commands.MissingPermissions):
        await response("You do not have permission to use this command.", ephemeral=True)
    else:
        await response("Something went wrong. Please try again.", ephemeral=True)

# ---- RUN ----

TOKEN = os.getenv("DISCORD_TOKEN_TEST")
assert TOKEN, "DISCORD_TOKEN_TEST environment variable is not set"
bot.run(TOKEN)
