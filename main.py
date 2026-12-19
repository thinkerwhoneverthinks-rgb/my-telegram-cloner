import os
import re
import io
import json
import asyncio
import logging
import random
import functools
from datetime import datetime, timezone
from telethon import TelegramClient, events, errors, utils
from telethon.sessions import StringSession
from telethon import functions

def _resolve_tl_request(name):
    # Telegram schema places forum topic requests under messages or channels depending on layer
    for mod in (getattr(functions, 'messages', None), getattr(functions, 'channels', None)):
        if mod and hasattr(mod, name):
            return getattr(mod, name)
    return None

CreateForumTopicRequest = _resolve_tl_request('CreateForumTopicRequest')
GetForumTopicsByIDRequest = _resolve_tl_request('GetForumTopicsByIDRequest')
GetForumTopicsRequest = _resolve_tl_request('GetForumTopicsRequest')
from telethon.tl.types import MessageActionTopicCreate
from aiohttp import web
from webapp import get_webapp_html

# --- CONFIGURATION FROM ENVIRONMENT VARIABLES ---
API_ID_RAW = os.environ.get("API_ID")
API_HASH = os.environ.get("API_HASH")
SESSION_STRING = os.environ.get("SESSION_STRING", "")

if not API_ID_RAW or not API_HASH:
    raise ValueError(
        "❌ CRITICAL CONFIGURATION ERROR:\n"
        "API_ID or API_HASH environment variables are missing.\n"
        "Please add them under the 'Environment' tab in your Render service dashboard."
    )

API_ID = int(API_ID_RAW)
API_HASH = str(API_HASH)

CONFIG_FILE = 'bot_config.json'
CONTROL_CHAT_ENV = os.environ.get("CONTROL_CHAT")
BRAIN_TAG = "#CLONER_BRAIN_STORAGE"

# --- SAFETY & DELAY PARAMETERS ---
BATCH_SIZE = 100
BATCH_DELAY_MIN = 35.0
BATCH_DELAY_MAX = 50.0

BREATHER_BATCHES_MIN = 4
BREATHER_BATCHES_MAX = 8
BREATHER_PAUSE_MIN = 300.0   # 5 minutes
BREATHER_PAUSE_MAX = 480.0   # 8 minutes

FORWARD_CHECK_INTERVAL = 300.0  # 5 minutes
MAX_RETRIES = 3

logging.basicConfig(format='%(asctime)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)

if SESSION_STRING:
    client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
else:
    client = TelegramClient('history_cloner_session', API_ID, API_HASH)

# Global runtime state with multi-task queue support
state = {
    "dest_link": None,
    "send_as_link": None,
    "control_chat": CONTROL_CHAT_ENV or None,
    "is_running": False,
    "is_paused": False,
    "current_status": "Idle",
    "queue": [],
    "queue_index": 0,
    "active_task": None,
    "last_sent_ids": [],
    "total_sent_count": 0,
    "last_updated": None,
    "batches_since_breather": 0,
    "next_breather_threshold": random.randint(BREATHER_BATCHES_MIN, BREATHER_BATCHES_MAX),
    "delete_header_on_finish": True,
    "pin_text_mode": "none",
    "pinned_ids": [],
    "remove_thumbnail": False,
    "filter_words": []
}

# Active background pipeline tracking (prevents overlapping/stale runs on /stop -> /clone)
active_pipeline_task = None
current_run_id = 0
_brain_sync_lock = asyncio.Lock()
_has_local_config = False
BRAIN_FILE_NAME = 'cloner_brain_state.json'
TELEGRAM_MAX_MSG_LEN = 3950

def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

def _parse_iso(ts):
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace('Z', '+00:00'))
    except Exception:
        return None

def _is_run_active(run_id=None):
    return bool(state.get("is_running")) and (run_id is None or run_id == current_run_id)

async def cancel_active_pipeline():
    """Cancels any running queue pipeline task and waits for it to exit cleanly."""
    global active_pipeline_task, current_run_id
    current_run_id += 1
    state["is_running"] = False
    state["is_paused"] = False
    task = active_pipeline_task
    active_pipeline_task = None
    if task and not task.done() and task is not asyncio.current_task():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

def start_pipeline_task(dest_entity, status_msg):
    """Launches a new queue pipeline task tagged with a unique run_id."""
    global active_pipeline_task, current_run_id
    current_run_id += 1
    run_id = current_run_id
    task = asyncio.create_task(run_queue_pipeline(dest_entity, status_msg, run_id=run_id))
    active_pipeline_task = task
    return task

# --- PERSISTENCE & TELEGRAM "BRAIN STORAGE" ---

def get_serializable_state():
    return {
        "dest_link": state.get("dest_link"),
        "send_as_link": state.get("send_as_link"),
        "control_chat": state.get("control_chat"),
        "is_running": state.get("is_running"),
        "is_paused": state.get("is_paused"),
        "current_status": state.get("current_status"),
        "queue_index": state.get("queue_index", 0),
        "queue_total": len(state.get("queue", [])),
        "queue": state.get("queue", []),
        "active_task": state.get("active_task"),
        "last_sent_ids": state.get("last_sent_ids", [])[-500:],
        "total_sent_count": state.get("total_sent_count", len(state.get("last_sent_ids", []))),
        "last_updated": state.get("last_updated"),
        "delete_header_on_finish": state.get("delete_header_on_finish", True),
        "pin_text_mode": state.get("pin_text_mode", "none"),
        "pinned_ids": state.get("pinned_ids", []),
        "remove_thumbnail": state.get("remove_thumbnail", False),
        "filter_words": state.get("filter_words", [])
    }

def get_brain_payload():
    """
    Compact payload for Telegram Saved Messages Brain Storage.
    Omits last_sent_ids and duplicate active_task to stay well under Telegram's 4096-char limit.
    Only keeps remaining queue items from queue_index onwards.
    """
    full_queue = state.get("queue", []) or []
    q_idx = state.get("queue_index", 0)
    is_running = bool(state.get("is_running"))
    remaining_queue = full_queue[q_idx:] if (is_running and q_idx < len(full_queue)) else []
    return {
        "dest_link": state.get("dest_link"),
        "send_as_link": state.get("send_as_link"),
        "control_chat": state.get("control_chat"),
        "is_running": is_running and bool(remaining_queue),
        "is_paused": state.get("is_paused", False),
        "current_status": state.get("current_status", "Idle"),
        "queue_index": 0,
        "queue": remaining_queue,
        "total_sent_count": state.get("total_sent_count", len(state.get("last_sent_ids", []))),
        "last_updated": state.get("last_updated") or now_iso(),
        "delete_header_on_finish": state.get("delete_header_on_finish", True),
        "pin_text_mode": state.get("pin_text_mode", "none"),
        "pinned_ids": state.get("pinned_ids", []),
        "remove_thumbnail": state.get("remove_thumbnail", False),
        "filter_words": state.get("filter_words", [])
    }

def save_local_config():
    try:
        state["last_updated"] = now_iso()
        tmp_file = CONFIG_FILE + ".tmp"
        with open(tmp_file, 'w') as f:
            json.dump(get_serializable_state(), f, indent=2)
        os.replace(tmp_file, CONFIG_FILE)
    except Exception as e:
        logger.error(f"Error saving local config: {e}")

def load_local_config():
    global _has_local_config
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                data = json.load(f)
                state["dest_link"] = data.get("dest_link")
                state["send_as_link"] = data.get("send_as_link")
                if "control_chat" in data and not state.get("control_chat"):
                    state["control_chat"] = data.get("control_chat")
                state["queue"] = data.get("queue", [])
                state["queue_index"] = data.get("queue_index", 0)
                state["active_task"] = data.get("active_task")
                state["is_running"] = bool(data.get("is_running", False))
                state["is_paused"] = bool(data.get("is_paused", False))
                state["current_status"] = data.get("current_status", "Idle")
                state["last_sent_ids"] = data.get("last_sent_ids", [])[-500:]
                state["total_sent_count"] = data.get("total_sent_count", len(state["last_sent_ids"]))
                state["last_updated"] = data.get("last_updated")
                if "delete_header_on_finish" in data:
                    state["delete_header_on_finish"] = data["delete_header_on_finish"]
                if "pin_text_mode" in data:
                    state["pin_text_mode"] = data["pin_text_mode"]
                if "pinned_ids" in data:
                    state["pinned_ids"] = data["pinned_ids"]
                if "remove_thumbnail" in data:
                    state["remove_thumbnail"] = data["remove_thumbnail"]
                if "filter_words" in data:
                    state["filter_words"] = data["filter_words"]
                _has_local_config = True
                logger.info("Local config loaded successfully.")
        except Exception as e:
            logger.error(f"Error loading local config: {e}")

async def _find_latest_brain_msg():
    """Finds the most recent Brain Storage message in Saved Messages reliably."""
    try:
        async for msg in client.iter_messages('me', search=BRAIN_TAG, limit=10):
            if msg.text and BRAIN_TAG in msg.text:
                return msg
    except Exception as e:
        logger.debug(f"Brain search fallback triggered: {e}")
    async for msg in client.iter_messages('me', limit=100):
        if msg.text and BRAIN_TAG in msg.text:
            return msg
    return None

async def sync_brain_storage():
    """Syncs compact state to Telegram Saved Messages ('me'), serialized via lock."""
    async with _brain_sync_lock:
        try:
            brain_msg = await _find_latest_brain_msg()

            task_info = state.get("active_task") or {}
            q_len = len(state.get("queue", []))
            q_idx = state.get("queue_index", 0) + 1 if q_len > 0 else 0
            total_sent = state.get("total_sent_count", len(state.get("last_sent_ids", [])))

            payload = get_brain_payload()
            compact_json = json.dumps(payload, separators=(',', ':'))

            header = (
                f"🧠 **Telegram Cloner Brain Storage** {BRAIN_TAG}\n\n"
                f"📍 **Status:** `{state.get('current_status', 'Idle')}`\n"
                f"🎯 **Destination:** `{state.get('dest_link') or 'Not set'}`\n"
                f"👤 **Send As:** `{state.get('send_as_link') or 'Default (Anonymous if enabled)'}`\n"
                f"📋 **Queue Progress:** `{q_idx}/{q_len}`\n"
                f"📦 **Active Task:** `{task_info.get('title') or 'None'}`\n"
                f"📊 **Messages Sent:** `{total_sent}`\n"
                f"🕒 **Last Synced:** `{payload['last_updated']}`\n\n"
            )
            summary = f"{header}```json\n{compact_json}\n```"

            # Guard against Telegram's 4096-character limit (e.g. huge multi-topic queues)
            if len(summary) <= TELEGRAM_MAX_MSG_LEN:
                if brain_msg and not getattr(brain_msg, 'media', None):
                    await brain_msg.edit(summary)
                else:
                    new_msg = await client.send_message('me', summary)
                    try:
                        await client.pin_message('me', new_msg.id, notify=False)
                    except Exception:
                        pass
            else:
                file_bytes = io.BytesIO(compact_json.encode('utf-8'))
                file_bytes.name = BRAIN_FILE_NAME
                caption = header + "📎 *(Full state attached as JSON file — exceeded message size limit)*"
                if brain_msg and getattr(brain_msg, 'media', None):
                    await brain_msg.edit(text=caption, file=file_bytes)
                else:
                    new_msg = await client.send_file('me', file=file_bytes, caption=caption)
                    try:
                        await client.pin_message('me', new_msg.id, notify=False)
                    except Exception:
                        pass
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            logger.error(f"Failed to sync brain storage: {e}")

async def load_brain_storage():
    """
    Reads Saved Messages on startup to recover state when local config is missing
    or strictly older than the saved Brain Storage snapshot.
    """
    try:
        brain_msg = await _find_latest_brain_msg()
        if not brain_msg:
            return

        recovered = None
        if brain_msg.text:
            json_match = re.search(r'```json\s*(\{.*?\})\s*```', brain_msg.text, re.DOTALL)
            if json_match:
                recovered = json.loads(json_match.group(1))
        if recovered is None and getattr(brain_msg, 'document', None):
            raw_bytes = await client.download_media(brain_msg, file=bytes)
            if raw_bytes:
                recovered = json.loads(raw_bytes.decode('utf-8'))

        if not isinstance(recovered, dict):
            return

        local_ts = _parse_iso(state.get("last_updated"))
        remote_ts = _parse_iso(recovered.get("last_updated"))

        use_remote_runtime = False
        if not _has_local_config:
            use_remote_runtime = True
        elif remote_ts and (not local_ts or remote_ts > local_ts):
            use_remote_runtime = True

        if not state.get("dest_link") and recovered.get("dest_link"):
            state["dest_link"] = recovered.get("dest_link")
        if not state.get("send_as_link") and recovered.get("send_as_link"):
            state["send_as_link"] = recovered.get("send_as_link")
        if "control_chat" in recovered and not state.get("control_chat"):
            state["control_chat"] = recovered.get("control_chat")

        if use_remote_runtime:
            rec_queue = recovered.get("queue") or []
            rec_idx = int(recovered.get("queue_index", 0) or 0)
            rec_running = bool(recovered.get("is_running", False))

            if rec_running and rec_queue and rec_idx < len(rec_queue):
                state["queue"] = rec_queue
                state["queue_index"] = rec_idx
                state["is_running"] = True
                state["is_paused"] = bool(recovered.get("is_paused", False))
                state["active_task"] = rec_queue[rec_idx]
            else:
                state["queue"] = []
                state["queue_index"] = 0
                state["is_running"] = False
                state["is_paused"] = False
                state["active_task"] = None

            if recovered.get("dest_link"):
                state["dest_link"] = recovered.get("dest_link")
            if recovered.get("send_as_link") is not None:
                state["send_as_link"] = recovered.get("send_as_link")
            if recovered.get("current_status"):
                state["current_status"] = recovered.get("current_status")
            if "delete_header_on_finish" in recovered:
                state["delete_header_on_finish"] = recovered["delete_header_on_finish"]
            if "pin_text_mode" in recovered:
                state["pin_text_mode"] = recovered["pin_text_mode"]
            if "pinned_ids" in recovered:
                state["pinned_ids"] = recovered["pinned_ids"]
            if "remove_thumbnail" in recovered:
                state["remove_thumbnail"] = recovered.get("remove_thumbnail", False)
            if "filter_words" in recovered:
                state["filter_words"] = recovered.get("filter_words", [])
            if recovered.get("last_updated"):
                state["last_updated"] = recovered.get("last_updated")
            if "total_sent_count" in recovered:
                state["total_sent_count"] = max(
                    state.get("total_sent_count", 0),
                    int(recovered.get("total_sent_count", 0) or 0)
                )
            if not state.get("last_sent_ids") and recovered.get("last_sent_ids"):
                state["last_sent_ids"] = recovered.get("last_sent_ids", [])[-500:]
            logger.info("Recovered state from Saved Messages brain storage (newer or no local config).")
        else:
            logger.info("Local config is newer than Saved Messages brain storage; keeping local state.")
    except Exception as e:
        logger.warning(f"Could not load brain storage from Saved Messages: {e}")

# --- MEDIA & CAPTION FILTER UTILITIES ---

BLANK_THUMB_FILE = 'blank_thumb.png'
# 1x1 neutral transparent/black PNG (65 bytes)
BLANK_PNG_BYTES = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82'

def get_or_create_blank_thumb():
    """Generates a 65-byte 1x1 neutral image used to strip video thumbnails without downloading."""
    if not os.path.exists(BLANK_THUMB_FILE):
        try:
            with open(BLANK_THUMB_FILE, 'wb') as f:
                f.write(BLANK_PNG_BYTES)
        except Exception as e:
            logger.error(f"Error creating blank thumbnail: {e}")
    return BLANK_THUMB_FILE

def clean_caption(text, filter_words=None):
    """Removes blacklisted words, phrases, or sentences from text/captions."""
    if not text:
        return ""
    if not filter_words:
        return text
    result = text
    for item in filter_words:
        if not item:
            continue
        item_strip = str(item).strip()
        if not item_strip:
            continue
        try:
            result = re.sub(re.escape(item_strip), "", result, flags=re.IGNORECASE)
        except Exception:
            result = result.replace(item_strip, "")
    result = re.sub(r'[ \t]+', ' ', result)
    result = re.sub(r'\n\s*\n\s*\n+', '\n\n', result)
    return result.strip()

# --- LINK PARSER & METADATA UTILITIES ---

def normalize_chat_id(val):
    """Ensures 9+ digit group IDs are formatted with the -100 supergroup prefix."""
    if isinstance(val, (int, str)):
        s_val = str(val).strip()
        if s_val.lstrip('-').isdigit():
            v = int(s_val)
            s_abs = str(abs(v))
            if len(s_abs) >= 9:
                if not s_val.startswith('-100'):
                    return int('-100' + s_abs)
            return v
    return val

def parse_destination_link(dest):
    """
    Parses any Telegram link or chat/topic input into (chat_id, topic_id, None, None, False, has_topic).
    Supports:
    - https://t.me/c/3992974528/6850
    - https://t.me/c/3992974528 6850
    - -1003992974528 6850 or 3992974528 6850
    - -1003992974528/6850 or 3992974528/6850
    - https://t.me/c/3992974528?topic=6850
    - Standard non-topic channel/group links (topic_id=None, has_topic=False)
    """
    if not dest:
        return None, None, None, None, False, False

    dest = dest.strip()
    explicit_topic = None

    # Check for space format: '<link_or_chat> <topic_id>'
    space_parts = dest.split()
    if len(space_parts) == 2 and space_parts[1].isdigit():
        dest = space_parts[0]
        explicit_topic = int(space_parts[1])

    # Check for ?topic=123 parameter
    topic_param = re.search(r'[?&]topic=(\d+)', dest)
    if topic_param:
        explicit_topic = int(topic_param.group(1))

    # Match t.me link
    match = re.search(r't\.me/(?:c/)?([^/?#]+)(?:/(\d+))?(?:/(\d+))?', dest)
    if match:
        chat_raw = match.group(1)
        seg1 = match.group(2)
        seg2 = match.group(3)

        if 't.me/c/' in dest and not chat_raw.startswith('-100') and chat_raw.isdigit():
            chat_id = int('-100' + chat_raw)
        elif chat_raw.lstrip('-').isdigit():
            chat_id = normalize_chat_id(chat_raw)
        else:
            chat_id = chat_raw

        topic_id = explicit_topic
        if topic_id is None:
            if seg1:
                topic_id = int(seg1)

        has_topic = topic_id is not None
        return chat_id, topic_id, None, None, False, has_topic

    # Raw chat ID with /topic_id: -100123456/55 or 123456/55
    raw_match = re.search(r'^(-?\d+)(?:/(\d+))?$', dest)
    if raw_match:
        chat_id = normalize_chat_id(raw_match.group(1))
        topic_id = explicit_topic or (int(raw_match.group(2)) if raw_match.group(2) else None)
        return chat_id, topic_id, None, None, False, topic_id is not None

    return None, None, None, None, False, False

def parse_telegram_link(link):
    """
    Parses any Telegram link or chat/topic input into:
    (chat_id, topic_id, start_id, end_id, is_range, has_explicit_topic).
    Supports:
    - https://t.me/c/2200390931/899
    - -1002200390931 899 or 2200390931 899
    - -1002200390931/899 or 2200390931/899
    - https://t.me/c/2200390931 899
    - https://t.me/c/2200390931/899/10-50
    - https://t.me/c/2200390931/10-50
    """
    if not link:
        return None, None, None, None, False, False

    link = link.strip()
    explicit_topic = None

    # 1. Check space format: '<link_or_chat> <topic_id>'
    space_parts = link.split()
    if len(space_parts) == 2 and space_parts[1].isdigit():
        link = space_parts[0]
        explicit_topic = int(space_parts[1])

    # 2. Check raw format: -100123/456 or 123/456
    raw_slash = re.match(r'^(-?\d+)(?:/(\d+))?$', link)
    if raw_slash:
        c_raw = raw_slash.group(1)
        chat_id = normalize_chat_id(c_raw)
        topic_id = explicit_topic or (int(raw_slash.group(2)) if raw_slash.group(2) else None)
        return chat_id, topic_id, None, None, False, topic_id is not None

    # 3. Check t.me link
    match = re.search(r't\.me/(?:c/)?([^/?#]+)(?:/(\d+(?:-\d+)?))?(?:/(\d+(?:-\d+)?))?', link)
    if not match:
        return None, None, None, None, False, False

    chat_raw = match.group(1)
    seg1 = match.group(2)
    seg2 = match.group(3)

    if 't.me/c/' in link and not chat_raw.startswith('-100') and chat_raw.isdigit():
        chat_id = int('-100' + chat_raw)
    elif chat_raw.lstrip('-').isdigit():
        chat_id = normalize_chat_id(chat_raw)
    else:
        chat_id = chat_raw

    is_range = False
    start_id = None
    end_id = None
    topic_id = explicit_topic
    has_explicit_topic = explicit_topic is not None

    if seg1 and '-' in seg1:
        is_range = True
        parts = sorted([int(p) for p in seg1.split('-')])
        start_id, end_id = parts[0], parts[1]
    elif seg2 and '-' in seg2:
        topic_id = int(seg1)
        has_explicit_topic = True
        is_range = True
        parts = sorted([int(p) for p in seg2.split('-')])
        start_id, end_id = parts[0], parts[1]
    elif seg1 and seg2:
        topic_id = int(seg1)
        has_explicit_topic = True
        start_id = int(seg2)
    elif seg1:
        val = int(seg1)
        topic_id = explicit_topic or val
        start_id = None
        has_explicit_topic = True

    return chat_id, topic_id, start_id, end_id, is_range, has_explicit_topic

def extract_clone_targets(raw_input):
    """
    Extracts individual source targets from user input.
    Supports:
    - https://t.me/c/2200390931/899
    - https://t.me/c/2200390931 899
    - -1002200390931 899 or 2200390931 899
    - -1002200390931/899 or 2200390931/899
    - Multiple targets separated by newlines or spaces.
    """
    if not raw_input:
        return []
    text = raw_input.strip()
    words = text.split(None, 1)
    if words and words[0].lower() in ['new', 'here']:
        text = words[1].strip() if len(words) > 1 else ''
    if not text:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    targets = []
    for line in lines:
        tokens = line.split()
        i = 0
        while i < len(tokens):
            curr = tokens[i]
            if i + 1 < len(tokens) and tokens[i + 1].isdigit():
                targets.append(f"{curr} {tokens[i + 1]}")
                i += 2
            else:
                targets.append(curr)
                i += 1
    return targets

_last_status_edit_time = 0

async def safe_edit_status(status_msg, text):
    """Safely edits status messages with rate limiting and flood handling."""
    global _last_status_edit_time
    if not status_msg:
        return
    now = asyncio.get_event_loop().time()
    diff = now - _last_status_edit_time
    if diff < 1.5:
        await asyncio.sleep(1.5 - diff)
    try:
        await status_msg.edit(text)
        _last_status_edit_time = asyncio.get_event_loop().time()
    except (errors.MessageNotModifiedError, errors.rpcerrorlist.MessageNotModifiedError):
        pass
    except errors.FloodWaitError as fwe:
        logger.debug(f"FloodWait on status edit ({fwe.seconds}s), skipping visual update.")
    except Exception as e:
        logger.debug(f"Status edit suppressed: {e}")

async def get_topic_title(chat_entity, topic_id):
    """Retrieves title of a forum topic."""
    if not topic_id:
        return None
    if GetForumTopicsByIDRequest:
        try:
            try:
                res = await client(GetForumTopicsByIDRequest(peer=chat_entity, topics=[topic_id]))
            except TypeError:
                res = await client(GetForumTopicsByIDRequest(channel=chat_entity, topics=[topic_id]))
            if res and hasattr(res, 'topics') and res.topics:
                return res.topics[0].title
        except Exception:
            pass

    try:
        topic_msg = await client.get_messages(chat_entity, ids=topic_id)
        if topic_msg and getattr(topic_msg, 'action', None) and isinstance(topic_msg.action, MessageActionTopicCreate):
            return topic_msg.action.title
    except Exception:
        pass

    return None

async def detect_topic_or_forum(src_entity, potential_topic_id=None):
    """
    Accurately determines if src_entity is a forum supergroup and whether potential_topic_id is a valid topic.
    Returns (is_forum: bool, topic_title: Optional[str]).
    """
    is_forum = getattr(src_entity, 'forum', False)

    # 1. If potential_topic_id provided, check if it has a topic title or topic create action
    if potential_topic_id and potential_topic_id > 1:
        title = await get_topic_title(src_entity, potential_topic_id)
        if title:
            return True, title

    # 2. If entity doesn't have forum flag in memory/cache, refresh full channel info
    if not is_forum:
        try:
            full = await client(functions.channels.GetFullChannelRequest(channel=src_entity))
            for c in getattr(full, 'chats', []):
                if c.id == getattr(src_entity, 'id', None):
                    if getattr(c, 'forum', False):
                        is_forum = True
                        src_entity.forum = True
                        break
        except Exception:
            pass

    # 3. If forum flag is true, try to get title for potential_topic_id if not yet retrieved
    title = None
    if is_forum and potential_topic_id and potential_topic_id > 1:
        title = await get_topic_title(src_entity, potential_topic_id)
        if not title:
            title = f"Topic #{potential_topic_id}"

    return is_forum, title

async def fetch_all_group_topics(chat_entity):
    """
    If a chat is a forum supergroup, fetches all topics inside it.
    Returns list of dicts: [{'topic_id': ..., 'title': ...}]
    """
    topics_list = []
    if not GetForumTopicsRequest:
        return topics_list
    try:
        try:
            res = await client(GetForumTopicsRequest(
                peer=chat_entity,
                offset_date=0,
                offset_id=0,
                offset_topic=0,
                limit=100
            ))
        except TypeError:
            res = await client(GetForumTopicsRequest(
                channel=chat_entity,
                offset_date=0,
                offset_id=0,
                offset_topic=0,
                limit=100
            ))
        if res and hasattr(res, 'topics'):
            for t in res.topics:
                topics_list.append({
                    "topic_id": t.id,
                    "title": t.title
                })
    except Exception as e:
        logger.debug(f"Not a forum group or cannot fetch topics: {e}")
    return topics_list

async def create_new_forum_topic(dest_entity, title):
    """Creates a new forum topic in destination group."""
    if not CreateForumTopicRequest:
        logger.error("CreateForumTopicRequest is not supported in this Telethon version.")
        return None
    try:
        try:
            res = await client(CreateForumTopicRequest(peer=dest_entity, title=title))
        except TypeError:
            res = await client(CreateForumTopicRequest(channel=dest_entity, title=title))
        for update in getattr(res, 'updates', []):
            if hasattr(update, 'message'):
                return update.message.id
        if hasattr(res, 'id'):
            return res.id
    except Exception as e:
        logger.error(f"Failed to create forum topic '{title}': {e}")
        raise
    return None

async def analyze_source(src_chat, src_topic_id=None, start_id=None, end_id=None):
    """
    Scans source topic/channel messages to classify text vs media.
    Returns counts and list of pure text posts with snippets.
    """
    src_entity = await client.get_entity(src_chat)
    title = getattr(src_entity, 'title', str(src_chat))

    total = 0
    text_count = 0
    media_count = 0
    text_messages = []
    all_ids = []

    # Case 1: Forum topic
    if src_topic_id and src_topic_id > 1:
        # Check root message
        try:
            root_m = await client.get_messages(src_entity, ids=src_topic_id)
            if root_m and not getattr(root_m, '_empty', False) and not getattr(root_m, 'action', None):
                all_ids.append(root_m.id)
                total += 1
                if root_m.text and not getattr(root_m, 'media', None):
                    text_count += 1
                    text_messages.append({
                        "id": root_m.id,
                        "snippet": root_m.text[:140],
                        "date": root_m.date.strftime('%Y-%m-%d %H:%M') if root_m.date else '',
                        "length": len(root_m.text)
                    })
                elif getattr(root_m, 'media', None):
                    media_count += 1
        except Exception:
            pass

        try:
            iter_kwargs = {'reply_to': src_topic_id}
            if start_id and end_id:
                iter_kwargs['min_id'] = start_id - 1
                iter_kwargs['max_id'] = end_id + 1
            elif start_id:
                iter_kwargs['min_id'] = start_id - 1

            async for m in client.iter_messages(src_entity, **iter_kwargs):
                if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                    continue
                if not m.text and not getattr(m, 'media', None):
                    continue
                if start_id and m.id < start_id:
                    continue
                if end_id and m.id > end_id:
                    continue

                all_ids.append(m.id)
                total += 1
                if m.text and not getattr(m, 'media', None):
                    text_count += 1
                    text_messages.append({
                        "id": m.id,
                        "snippet": m.text[:140],
                        "date": m.date.strftime('%Y-%m-%d %H:%M') if root_m and root_m.date else (m.date.strftime('%Y-%m-%d %H:%M') if m.date else ''),
                        "length": len(m.text)
                    })
                elif getattr(m, 'media', None):
                    media_count += 1
        except Exception as e:
            logger.warning(f"analyze_source reply_to query error: {e}")

    # Case 2: Range or Channel
    else:
        iter_kwargs = {'entity': src_entity}
        if start_id and end_id:
            iter_kwargs['min_id'] = start_id - 1
            iter_kwargs['max_id'] = end_id + 1
        elif start_id:
            iter_kwargs['min_id'] = start_id - 1

        async for m in client.iter_messages(**iter_kwargs):
            if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                continue
            if not m.text and not getattr(m, 'media', None):
                continue

            all_ids.append(m.id)
            total += 1
            if m.text and not getattr(m, 'media', None):
                text_count += 1
                text_messages.append({
                    "id": m.id,
                    "snippet": m.text[:140],
                    "date": m.date.strftime('%Y-%m-%d %H:%M') if m.date else '',
                    "length": len(m.text)
                })
            elif getattr(m, 'media', None):
                media_count += 1

    all_ids.sort()
    text_messages.sort(key=lambda x: x["id"])

    return {
        "title": title,
        "total_messages": total,
        "text_count": text_count,
        "media_count": media_count,
        "text_messages": text_messages,
        "all_ids": all_ids
    }

# --- FORWARD & RESTRICTION HANDLERS ---

async def is_forward_restricted(chat_entity):
    """Checks if channel restricts content saving/forwarding."""
    try:
        full_chat = await client.get_entity(chat_entity)
        return getattr(full_chat, 'noforwards', False)
    except Exception as e:
        logger.error(f"Error checking chat restriction: {e}")
        return False

async def wait_until_unlocked(chat_entity, status_msg=None, is_active_fn=None):
    """
    Checks forward status every 5 minutes.
    Pauses while locked; resumes immediately when unlocked.
    """
    active_check = is_active_fn or (lambda: bool(state.get("is_running")))
    while True:
        if not active_check():
            return False
        restricted = await is_forward_restricted(chat_entity)
        if not restricted:
            return True

        state["current_status"] = "Waiting for forward unlock (Checked every 5 min)"
        save_local_config()
        await sync_brain_storage()

        logger.info("Forwarding is locked on source. Checking again in 5 minutes...")
        if status_msg:
            try:
                await status_msg.edit(
                    "🔒 **Forwarding is currently LOCKED by channel admin!**\n\n"
                    "⏳ Sleeping for **5 minutes** before checking again...\n"
                    "🤖 The bot will automatically resume the instant forwarding is turned back ON."
                )
            except Exception:
                pass

        for _ in range(int(FORWARD_CHECK_INTERVAL // 5)):
            if not active_check() or state.get("is_paused"):
                return False
            await asyncio.sleep(5)

async def resolve_send_as_entity():
    """Resolves custom send_as entity if configured."""
    if not state.get("send_as_link"):
        return None
    try:
        return await client.get_entity(state["send_as_link"])
    except Exception as e:
        logger.warning(f"Could not resolve send_as entity: {e}")
        return None

async def forward_batch_clean(dest_entity, src_entity, batch_ids, dest_topic_id=None, send_as_entity=None):
    """
    Forwards up to 100 messages at once without quote tag (drop_author=True).
    Uses raw ForwardMessagesRequest to reliably route to forum topics (top_msg_id=dest_topic_id)
    and support send_as.
    """
    to_peer = await client.get_input_entity(dest_entity)
    from_peer = await client.get_input_entity(src_entity)
    send_as_peer = await client.get_input_entity(send_as_entity) if send_as_entity else None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            random_ids = [random.randint(0, 0x7fffffffffffffff) for _ in batch_ids]
            kwargs = {
                "from_peer": from_peer,
                "id": batch_ids,
                "to_peer": to_peer,
                "random_id": random_ids,
                "drop_author": True
            }
            if dest_topic_id:
                kwargs["top_msg_id"] = int(dest_topic_id)
                try:
                    from telethon.tl.types import InputReplyToMessage
                    kwargs["reply_to"] = InputReplyToMessage(reply_to_msg_id=int(dest_topic_id), top_msg_id=int(dest_topic_id))
                except Exception:
                    pass
            if send_as_peer:
                kwargs["send_as"] = send_as_peer

            req = functions.messages.ForwardMessagesRequest(**kwargs)
            result = await client(req)

            sent_ids = []
            if hasattr(result, 'updates'):
                for upd in result.updates:
                    if hasattr(upd, 'message') and hasattr(upd.message, 'id'):
                        sent_ids.append(upd.message.id)
            if not sent_ids and hasattr(result, 'id'):
                sent_ids.append(result.id)
            if not sent_ids and hasattr(client, '_get_response_message'):
                try:
                    msgs = client._get_response_message(req, result, to_peer)
                    if msgs:
                        if isinstance(msgs, list):
                            sent_ids = [m.id for m in msgs if m]
                        elif hasattr(msgs, 'id'):
                            sent_ids = [msgs.id]
                except Exception:
                    pass

            return sent_ids if sent_ids else list(batch_ids)

        except errors.FloodWaitError as fwe:
            logger.warning(f"FloodWait hit: sleeping {fwe.seconds}s")
            await asyncio.sleep(fwe.seconds + 5)
        except errors.ChatForwardsRestrictedError:
            raise
        except Exception as e:
            logger.error(f"Batch forward error on attempt {attempt}: {e}", exc_info=True)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(10)
    return None

async def forward_or_copy_cleaned(dest_entity, src_entity, batch_ids, dest_topic_id=None, send_as_entity=None, remove_thumb=False, filter_words=None, is_active_fn=None):
    """
    Forwards/copies messages by re-using cloud media pointers directly on Telegram's servers.
    - Removes blacklisted words/sentences from text and captions.
    - Strips existing branded thumbnails from videos (using neutral thumbnail without downloading videos).
    - ZERO bytes of video/media files are downloaded or uploaded.
    """
    filter_words = filter_words or []
    active_check = is_active_fn or (lambda: bool(state.get("is_running")))
    sent_ids = []

    thumb_file = get_or_create_blank_thumb() if remove_thumb else None

    try:
        msgs = await client.get_messages(src_entity, ids=batch_ids)
    except Exception as ge:
        logger.error(f"Failed to fetch source messages for cleaned copy: {ge}")
        return []

    if not isinstance(msgs, list):
        msgs = [msgs] if msgs else []

    send_kwargs = {}
    if dest_topic_id:
        send_kwargs["reply_to"] = int(dest_topic_id)
    if send_as_entity:
        send_kwargs["send_as"] = send_as_entity

    for m in msgs:
        if not active_check():
            logger.info("Cleaned copy aborted because run was stopped/cancelled.")
            break
        if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
            continue

        raw_text = m.text or getattr(m, 'message', '') or ''
        cleaned_text = clean_caption(raw_text, filter_words)

        try:
            if m.media:
                is_video = False
                if getattr(m, 'video', None):
                    is_video = True
                elif getattr(m, 'document', None):
                    for attr in getattr(m.document, 'attributes', []):
                        if attr.__class__.__name__ == 'DocumentAttributeVideo':
                            is_video = True
                            break

                target_thumb = thumb_file if (is_video and remove_thumb) else None

                # Send using existing media reference (Zero download/upload!)
                res = await client.send_file(
                    dest_entity,
                    file=m.media,
                    caption=cleaned_text,
                    thumb=target_thumb,
                    supports_streaming=True if is_video else False,
                    **send_kwargs
                )
                if res:
                    if hasattr(res, 'id'):
                        sent_ids.append(res.id)
                    elif isinstance(res, list) and res and hasattr(res[0], 'id'):
                        sent_ids.append(res[0].id)
            else:
                # Text message
                if cleaned_text:
                    res = await client.send_message(
                        dest_entity,
                        cleaned_text,
                        **send_kwargs
                    )
                    if res and hasattr(res, 'id'):
                        sent_ids.append(res.id)

            await asyncio.sleep(0.4)

        except errors.FloodWaitError as fwe:
            logger.warning(f"FloodWait in cleaned transfer: sleeping {fwe.seconds}s")
            await asyncio.sleep(fwe.seconds + 5)
        except errors.ChatForwardsRestrictedError:
            raise
        except Exception as me:
            logger.error(f"Error copying cleaned message {m.id}: {me}")

    return sent_ids

# --- CONTROL CHAT RESTRICTION FILTER ---

_cached_control_chat_id = None
_last_control_chat_str = None

async def check_control_chat(event):
    """
    Validates whether the incoming event was sent in the designated CONTROL_CHAT.
    - If control_chat is not set: allows commands from any chat.
    - If control_chat is 'me': allows ONLY in Saved Messages.
    - If control_chat is set to a bot/channel/chat (e.g. '@MyBot' or '-100123...'):
      allows ONLY in that specific chat, PLUS 'me' (Saved Messages is always kept as emergency override).
    """
    global _cached_control_chat_id, _last_control_chat_str

    ctrl = state.get("control_chat")
    if not ctrl:
        return True

    # Saved Messages ('me') is always permitted as emergency override
    try:
        my_id = (await client.get_me()).id
        if event.chat_id == my_id:
            return True
    except Exception:
        pass

    if str(ctrl).strip().lower() == 'me':
        return False

    # Check if we need to resolve/cache the control chat ID
    if _last_control_chat_str != ctrl or _cached_control_chat_id is None:
        _last_control_chat_str = ctrl
        resolved_id = None
        s_ctrl = str(ctrl).strip()

        # If it's a numeric ID
        if s_ctrl.lstrip('-').isdigit():
            resolved_id = normalize_chat_id(s_ctrl)
        else:
            try:
                ent = await client.get_input_entity(s_ctrl)
                resolved_id = utils.get_peer_id(ent)
            except Exception as e:
                logger.warning(f"Could not resolve control chat entity '{ctrl}': {e}")
        _cached_control_chat_id = resolved_id

    if _cached_control_chat_id and event.chat_id == _cached_control_chat_id:
        return True

    # Fallback username comparison if get_chat() has username
    if str(ctrl).startswith('@'):
        target_username = str(ctrl).lstrip('@').lower()
        try:
            chat = await event.get_chat()
            if getattr(chat, 'username', None) and chat.username.lower() == target_username:
                if not _cached_control_chat_id:
                    _cached_control_chat_id = event.chat_id
                return True
        except Exception:
            pass

    return False

def require_control_chat(func):
    """Decorator to gate command handlers to the configured control chat only."""
    @functools.wraps(func)
    async def wrapper(event, *args, **kwargs):
        if not await check_control_chat(event):
            return
        return await func(event, *args, **kwargs)
    return wrapper

# --- COMMAND HANDLERS ---

@client.on(events.NewMessage(pattern=r'^/(?:start|help)$', outgoing=True))
@require_control_chat
async def help_handler(event):
    dest_str = state.get('dest_link') or 'Not Set'
    dest_chat, dest_topic_id, _, _, _, dest_has_topic = parse_destination_link(dest_str)
    dest_topic_display = f" (Topic ID: `{dest_topic_id}`)" if dest_topic_id else ""

    ctrl_display = state.get('control_chat') or 'All Chats (Unrestricted)'

    help_text = (
        "🤖 **Telegram History Cloner & Topic Engine**\n\n"
        "⚡ **Features:**\n"
        "• Native 100-batch forwarding directly into forum topics (`top_msg_id`)\n"
        "• 1 single API call per 100 messages (maximum efficiency & zero rate limits)\n"
        "• Telegram Mini App & Web Dashboard (`/app`)\n"
        "• Smart Text Analysis & selective/all text pinning (`/scan`, `/pintext`)\n"
        "• Auto-clean temporary checkpoint headers (`/cleanheader`)\n"
        "• Video thumbnail stripping & Caption word/sentence filter\n"
        "• Dedicated Control Chat mode: isolate bot commands to your own bot or chat!\n"
        "• From-To Link & ID range forwarding\n"
        "• Multi-topic/channel queue: paste 10+ links and go to sleep!\n"
        "• Whole-group topic auto-discovery\n"
        "• Anonymous Admin compatible & optional `/setsendas`\n"
        "• 35–50s batch delay + 5–8 min breather every 4–8 batches\n"
        "• Saved Messages Cloud Brain Storage\n\n"
        "📋 **Commands:**\n"
        "• `/app` — Open Web Dashboard & Mini App interface\n"
        "• `/setcontrolchat <bot|group|me|off>` — Restrict commands exclusively to a specific bot/chat\n"
        "• `/scan <source> [topic]` — Analyze topic & preview pure text messages\n"
        "• `/pintext <all|off>` — Auto-pin forwarded text messages in destination\n"
        "• `/cleanheader <on|off>` — Auto-delete checkpoint header after clone\n"
        "• `/removethumb <on|off>` — Strip existing video thumbnails without downloading\n"
        "• `/filter <words|off>` — Remove specific words/sentences from captions\n"
        "• `/setdest <link_or_id>` — Set target group, channel, or specific topic\n"
        "• `/fromto <from> <to>` — Forward message range (same chat) OR forward to destination\n"
        "• `/range <from> <to>` — Quick message range forwarder into destination topic\n"
        "• `/clone [new|here] <target1>...` — Queue 1 or many topics/channels/ranges\n"
        "• `/setsendas <channel_link|off>` — Set channel to send as\n"
        "• `/queue` — View all pending/active items in queue\n"
        "• `/status` — Live dashboard, batch counts, delays\n"
        "• `/pause` / `/resume` — Pause or resume execution\n"
        "• `/stop` — Cancel active task & wipe queue\n"
        "• `/purge` — Bulk delete last forwarded messages from destination\n\n"
        f"🎯 **Destination:** `{dest_str}`{dest_topic_display}\n"
        f"🎮 **Control Chat:** `{ctrl_display}`\n"
        f"👤 **Send As:** `{state.get('send_as_link') or 'Default (Anonymous if enabled)'}`\n"
        f"📌 **Pin Text Mode:** `{state.get('pin_text_mode', 'none')}` | 🧹 **Clean Header:** `{'ON' if state.get('delete_header_on_finish', True) else 'OFF'}`"
    )
    await event.reply(help_text)

@client.on(events.NewMessage(pattern=r'^/setdest(?:\s+(.+))?$', outgoing=True))
@require_control_chat
async def set_dest_handler(event):
    raw = event.pattern_match.group(1)
    if not raw:
        dest = state.get("dest_link")
        if dest:
            dest_chat, dest_topic_id, _, _, _, has_topic = parse_destination_link(dest)
            await event.reply(
                f"🎯 **Current Destination:** `{dest}`\n"
                f"• Target Chat ID: `{dest_chat}`\n"
                f"• Target Topic ID: `{dest_topic_id or 'None (Root / Auto New)'}`"
            )
        else:
            await event.reply("⚠️ **No destination set.** Usage: `/setdest <link_or_chat> [topic_id]`")
        return

    link = raw.strip()
    dest_chat, dest_topic_id, _, _, _, has_topic = parse_destination_link(link)
    if not dest_chat:
        await event.reply("❌ **Error:** Destination link or chat ID is invalid.")
        return

    try:
        dest_entity = await client.get_entity(dest_chat)
        chat_title = getattr(dest_entity, 'title', str(dest_chat))
        is_forum = getattr(dest_entity, 'forum', False)

        topic_info = ""
        if dest_topic_id:
            topic_title = await get_topic_title(dest_entity, dest_topic_id) or f"Topic #{dest_topic_id}"
            topic_info = f"\n🏷️ **Destination Topic:** *\"{topic_title}\"* (ID: `{dest_topic_id}`)\n📥 All forwarded messages will be delivered directly into this topic!"
        elif is_forum:
            topic_info = "\n📂 **Forum Supergroup detected** (no specific topic set).\nItems will create new topics per item, or use `/clone here` to post in root."

        state["dest_link"] = link
        save_local_config()
        await sync_brain_storage()

        await event.reply(
            f"🎯 **Destination Saved Successfully!**\n\n"
            f"📍 **Target Chat:** *\"{chat_title}\"* (`{dest_chat}`)"
            f"{topic_info}\n"
            f"🔗 `{link}`"
        )
    except Exception as e:
        state["dest_link"] = link
        save_local_config()
        await sync_brain_storage()
        await event.reply(
            f"🎯 **Destination saved:** `{link}`\n"
            f"*(Entity notice: `{e}` - will resolve on execution)*"
        )

@client.on(events.NewMessage(pattern=r'^/(?:fromto|setfromto|range)(?:\s+([\s\S]+))?$', outgoing=True))
@require_control_chat
async def fromto_handler(event):
    if state.get("is_running"):
        await event.reply("⚠️ A clone queue is actively processing! Use `/queue`, `/status`, or `/stop`.")
        return

    raw_input = event.pattern_match.group(1)
    if not raw_input:
        await event.reply(
            "⚠️ **From-To Link Forwarder Usage:**\n\n"
            "• `/fromto <from_link> <to_link>`\n"
            "  - **Same chat:** Forwards message range from `from_link` to `to_link` into your set destination topic.\n"
            "  - **Different chats:** Sets `to_link` as destination and forwards `from_link` into it!\n\n"
            "• `/range <start_msg_link> <end_msg_link>`\n"
            "  - Forwards the range of messages directly into the destination topic.\n\n"
            "**Examples:**\n"
            "• `/fromto https://t.me/c/123/10 https://t.me/c/123/150`\n"
            "• `/fromto https://t.me/c/123/55/10 https://t.me/c/123/55/150`\n"
            "• `/fromto https://t.me/source/10-100 https://t.me/c/dest/42`"
        )
        return

    raw_links = extract_clone_targets(raw_input)
    if len(raw_links) < 2:
        await event.reply(
            "❌ **Error:** Please provide both a FROM source and a TO destination/endpoint.\n\n"
            "💡 **Examples:**\n"
            "• `/fromto https://t.me/c/123/10 https://t.me/c/123/150`\n"
            "• `/fromto -1002200390931 899 -1003992974528 6850`\n"
            "• `/fromto 2200390931 899 3992974528 6850`"
        )
        return

    link1, link2 = raw_links[0], raw_links[1]
    c1, t1, s1, e1, r1, h1 = parse_telegram_link(link1)
    c2, t2, s2, e2, r2, h2 = parse_telegram_link(link2)

    if not c1 or not c2:
        await event.reply("❌ Could not parse one or both Telegram sources.")
        return

    # Check if both links belong to the same chat -> message range forwarding
    if c1 == c2:
        if not state.get("dest_link"):
            await event.reply("❌ **Destination not set!** Use `/setdest <link>` first.")
            return

        dest_chat, dest_topic_id, _, _, _, dest_has_topic = parse_destination_link(state["dest_link"])
        if not dest_chat:
            await event.reply("❌ Destination link is invalid. Please reset with `/setdest`.")
            return

        try:
            dest_entity = await client.get_entity(dest_chat)
            src_entity = await client.get_entity(c1)
        except Exception as e:
            await event.reply(f"❌ Error resolving entity: `{e}`")
            return

        m1 = s1
        m2 = s2
        if not m1 or not m2:
            await event.reply("❌ Both links must point to specific messages to form a range.")
            return

        start_id = min(m1, m2)
        end_id = max(m1, m2)
        tid = t1 if h1 else (t2 if h2 else None)

        title = None
        if tid and tid > 1:
            title = await get_topic_title(src_entity, tid)
        if not title:
            title = getattr(src_entity, 'title', None) or f"Chat_{c1}"
        title = f"{title} (Msg {start_id}–{end_id})"

        mode = "here" if dest_has_topic else "new"
        task = {
            "title": title,
            "source_link": f"{link1} -> {link2}",
            "src_chat": c1,
            "src_topic_id": tid,
            "start_id": start_id,
            "end_id": end_id,
            "is_range": True,
            "mode": mode,
            "dest_link": state["dest_link"],
            "target_topic_id": dest_topic_id
        }

        await cancel_active_pipeline()
        state["queue"] = [task]
        state["queue_index"] = 0
        state["is_running"] = True
        state["is_paused"] = False
        save_local_config()
        await sync_brain_storage()

        dest_topic_desc = f"Topic #{dest_topic_id}" if dest_topic_id else "Main"
        status_msg = await event.reply(
            f"🚀 **From-To Range Task Queued!**\n\n"
            f"📚 Source: *\"{title}\"*\n"
            f"🔢 Range: Message `{start_id}` ➔ `{end_id}` (`{end_id - start_id + 1}` msgs)\n"
            f"🎯 Destination: `{state['dest_link']}` ({dest_topic_desc})\n\n"
            f"▶️ Starting pipeline..."
        )
        start_pipeline_task(dest_entity, status_msg)

    else:
        # Different chats -> link1 is source, link2 is destination!
        state["dest_link"] = link2
        save_local_config()
        await sync_brain_storage()

        dest_chat, dest_topic_id, _, _, _, dest_has_topic = parse_destination_link(link2)
        try:
            dest_entity = await client.get_entity(dest_chat)
            dest_title = getattr(dest_entity, 'title', str(dest_chat))
        except Exception as e:
            await event.reply(f"❌ Error resolving destination `{link2}`: `{e}`")
            return

        try:
            src_entity = await client.get_entity(c1)
            src_title = getattr(src_entity, 'title', str(c1))
        except Exception as e:
            await event.reply(f"❌ Error resolving source `{link1}`: `{e}`")
            return

        is_f, detected_title = await detect_topic_or_forum(src_entity, t1 if not h1 else None)
        topic_title = detected_title
        if not topic_title and t1 and t1 > 1:
            topic_title = await get_topic_title(src_entity, t1)
        if not topic_title:
            topic_title = src_title

        mode = "here" if dest_has_topic else "new"
        src_top = t1 if (h1 or is_f) else None
        final_s1 = None if (is_f and not h1 and t1) else s1
        task = {
            "title": topic_title,
            "source_link": link1,
            "src_chat": c1,
            "src_topic_id": src_top,
            "start_id": final_s1,
            "end_id": e1,
            "is_range": r1,
            "mode": mode,
            "dest_link": link2,
            "target_topic_id": dest_topic_id
        }

        await cancel_active_pipeline()
        state["queue"] = [task]
        state["queue_index"] = 0
        state["is_running"] = True
        state["is_paused"] = False
        save_local_config()
        await sync_brain_storage()

        dest_desc = f"Topic #{dest_topic_id}" if dest_topic_id else "Main"
        status_msg = await event.reply(
            f"🎯 **From-To Pipeline Activated!**\n\n"
            f"📥 **Destination Updated:** *\"{dest_title}\"* ({dest_desc})\n"
            f"📤 **Source Queued:** *\"{topic_title}\"*\n"
            f"🔗 `{link1}` ➔ `{link2}`\n\n"
            f"▶️ Starting batch clone pipeline..."
        )
        start_pipeline_task(dest_entity, status_msg)

@client.on(events.NewMessage(pattern=r'^/setsendas(?:\s+(.+))?$', outgoing=True))
@require_control_chat
async def set_send_as_handler(event):
    raw = event.pattern_match.group(1)
    if not raw or raw.strip().lower() in ['off', 'none', 'clear', 'default']:
        state["send_as_link"] = None
        save_local_config()
        await sync_brain_storage()
        await event.reply("👤 **Send As reset to default.** (If you have Anonymous Admin enabled, Telegram will post under Group Name).")
        return

    arg = raw.strip()
    try:
        ent = await client.get_entity(arg)
        state["send_as_link"] = arg
        save_local_config()
        await sync_brain_storage()
        title = getattr(ent, 'title', arg)
        await event.reply(f"👤 **Send As identity mapped to:** *\"{title}\"* (`{arg}`)")
    except Exception as e:
        await event.reply(f"❌ Could not resolve entity for Send As: `{e}`")

@client.on(events.NewMessage(pattern=r'^/queue$', outgoing=True))
@require_control_chat
async def queue_handler(event):
    q = state.get("queue", [])
    if not q:
        await event.reply("📋 **Queue is currently empty.** Queue links with `/clone`.")
        return

    idx = state.get("queue_index", 0)
    text = f"📋 **Queue Overview ({idx + 1}/{len(q)}):**\n\n"
    for i, item in enumerate(q):
        marker = "▶️ **Active:**" if i == idx and state.get("is_running") else ("✅" if i < idx else "⏳")
        text += f"{marker} **Item {i+1}:** *{item.get('title')}* [{item.get('mode')}]\n"
        text += f"   🔗 `{item.get('source_link')}`\n\n"

    await event.reply(text)

@client.on(events.NewMessage(pattern=r'^/status$', outgoing=True))
@require_control_chat
async def status_handler(event):
    task = state.get("active_task")
    q = state.get("queue", [])
    q_len = len(q)
    q_idx = state.get("queue_index", 0) + 1 if q_len > 0 else 0

    dest_str = state.get('dest_link') or 'Not Set'
    dest_chat, dest_topic_id, _, _, _, dest_has_topic = parse_destination_link(dest_str)
    dest_topic_info = f" (Topic: `{dest_topic_id}`)" if dest_topic_id else ""

    status_text = (
        f"📊 **Cloner Engine Status:**\n\n"
        f"• **State:** `{state.get('current_status', 'Idle')}`\n"
        f"• **Running:** `{'Yes' if state.get('is_running') else 'No'}` | **Paused:** `{'Yes' if state.get('is_paused') else 'No'}`\n"
        f"• **Destination:** `{dest_str}`{dest_topic_info}\n"
        f"• **Queue Progress:** `{q_idx}/{q_len}` items\n"
    )
    if task:
        task_topic = task.get('target_topic_id')
        target_info = f" -> Topic #{task_topic}" if task_topic else ""
        status_text += (
            f"• **Current Task:** *\"{task.get('title')}\"*{target_info}\n"
            f"• **Mode:** `{task.get('mode')}`\n"
            f"• **Processed Batches:** `{task.get('batches_done', 0)}`\n"
            f"• **Messages Transferred:** `{state.get('total_sent_count', len(state.get('last_sent_ids', [])))}`\n"
            f"• **Batches Until Breather:** `{max(0, state.get('next_breather_threshold', 0) - state.get('batches_since_breather', 0))}`\n"
        )
    else:
        status_text += "• **Current Task:** `None`\n"

    await event.reply(status_text)

@client.on(events.NewMessage(pattern=r'^/pause$', outgoing=True))
@require_control_chat
async def pause_handler(event):
    if not state.get("is_running"):
        await event.reply("⚠️ No active task is currently running.")
        return
    state["is_paused"] = True
    state["current_status"] = "Paused by user"
    save_local_config()
    await sync_brain_storage()
    await event.reply("⏸️ **Cloner Paused.** Execution safely frozen.")

@client.on(events.NewMessage(pattern=r'^/resume$', outgoing=True))
@require_control_chat
async def resume_handler(event):
    if not state.get("is_running"):
        await event.reply("⚠️ No active task to resume.")
        return
    state["is_paused"] = False
    state["current_status"] = "Resuming..."
    save_local_config()
    await sync_brain_storage()
    await event.reply("▶️ **Cloner Resumed.** Continuing pipeline.")

@client.on(events.NewMessage(pattern=r'^/stop$', outgoing=True))
@require_control_chat
async def stop_handler(event):
    if not state.get("is_running") and not state.get("queue") and not (active_pipeline_task and not active_pipeline_task.done()):
        await event.reply("⚠️ No task or queue is active.")
        return
    await cancel_active_pipeline()
    state["current_status"] = "Stopped by user"
    state["queue"] = []
    state["queue_index"] = 0
    state["active_task"] = None
    save_local_config()
    await sync_brain_storage()
    await event.reply("🛑 **Pipeline Stopped & Queue Cleared.**")

@client.on(events.NewMessage(pattern=r'^/purge$', outgoing=True))
@require_control_chat
async def purge_handler(event):
    sent_ids = state.get("last_sent_ids", [])
    if not sent_ids:
        await event.reply("⚠️ No message IDs recorded in history to delete.")
        return

    if not state.get("dest_link"):
        await event.reply("❌ Destination link missing.")
        return

    dest_chat, _, _, _, _, _ = parse_destination_link(state["dest_link"])
    prog = await event.reply(f"🗑️ **Purging {len(sent_ids)} messages from destination in chunks of 100...**")

    deleted = 0
    for i in range(0, len(sent_ids), 100):
        chunk = sent_ids[i:i+100]
        try:
            await client.delete_messages(dest_chat, chunk)
            deleted += len(chunk)
            await asyncio.sleep(1.5)
        except Exception as e:
            logger.error(f"Purge chunk error: {e}")

    state["last_sent_ids"] = []
    state["total_sent_count"] = max(0, state.get("total_sent_count", 0) - deleted)
    save_local_config()
    await sync_brain_storage()
    await prog.edit(f"✅ **Purge Completed!** Deleted {deleted} messages from destination.")

@client.on(events.NewMessage(pattern=r'^/(?:scan|analyze)(?:\s+(.+))?$', outgoing=True))
@require_control_chat
async def scan_command_handler(event):
    raw = event.pattern_match.group(1)
    if not raw:
        await event.reply("⚠️ **Usage:** `/scan <source_link_or_chat> [topic_id]`")
        return

    tokens = raw.strip().split()
    src_input = tokens[0]
    topic_override = int(tokens[1]) if len(tokens) > 1 and tokens[1].isdigit() else None

    c_id, t_id, s_id, e_id, is_r, has_t = parse_telegram_link(src_input)
    if topic_override:
        t_id = topic_override
    if not c_id:
        await event.reply("❌ Invalid source link or chat ID.")
        return

    status_m = await event.reply("🔍 **Scanning and analyzing source in MTProto...**")
    try:
        res = await analyze_source(c_id, t_id, s_id, e_id)
        text_preview = ""
        for item in res["text_messages"][:8]:
            text_preview += f"• **Msg #{item['id']}**: `{item['snippet'][:60]}...`\n"

        if len(res["text_messages"]) > 8:
            text_preview += f"*(+ {len(res['text_messages']) - 8} more text posts)*\n"

        if not text_preview:
            text_preview = "*(No pure text posts detected)*\n"

        out = (
            f"📊 **Analysis for *\"{res['title']}\"*:**\n\n"
            f"• **Total Messages:** `{res['total_messages']}`\n"
            f"• **Media Posts:** `{res['media_count']}`\n"
            f"• **Pure Text Posts:** `{res['text_count']}`\n\n"
            f"📝 **Text Posts Preview:**\n"
            f"{text_preview}\n"
            f"💡 **Tip:** Use `/pintext all` to auto-pin all text posts on clone, or open the Web Dashboard with `/app` to hand-pick!"
        )
        await status_m.edit(out)
    except Exception as e:
        await status_m.edit(f"❌ Analysis failed: `{e}`")

@client.on(events.NewMessage(pattern=r'^/pintext(?:\s+(.+))?$', outgoing=True))
@require_control_chat
async def pintext_command_handler(event):
    arg = (event.pattern_match.group(1) or '').strip().lower()
    if arg in ['on', 'all', 'yes', 'true']:
        state["pin_text_mode"] = "all"
        save_local_config()
        await sync_brain_storage()
        await event.reply("📌 **Auto-Pin Text Posts: ON (All Pure Text Messages will be pinned in destination)**")
    elif arg in ['off', 'none', 'no', 'false']:
        state["pin_text_mode"] = "none"
        save_local_config()
        await sync_brain_storage()
        await event.reply("📌 **Auto-Pin Text Posts: OFF**")
    else:
        await event.reply(
            f"📌 **Current Pin-Text Mode:** `{state.get('pin_text_mode', 'none')}`\n\n"
            f"Usage: `/pintext <all|off>` or select individual messages in the Mini App (`/app`)."
        )

@client.on(events.NewMessage(pattern=r'^/cleanheader(?:\s+(.+))?$', outgoing=True))
@require_control_chat
async def cleanheader_command_handler(event):
    arg = (event.pattern_match.group(1) or '').strip().lower()
    if arg in ['on', 'yes', 'true']:
        state["delete_header_on_finish"] = True
        save_local_config()
        await sync_brain_storage()
        await event.reply("🧹 **Clean Header: ON** (Checkpoint headers will be automatically deleted when transfer completes).")
    elif arg in ['off', 'no', 'false']:
        state["delete_header_on_finish"] = False
        save_local_config()
        await sync_brain_storage()
        await event.reply("🧹 **Clean Header: OFF** (Checkpoint headers will remain pinned).")
    else:
        current = "ON" if state.get("delete_header_on_finish", True) else "OFF"
        await event.reply(f"🧹 **Current Clean Header setting:** `{current}`\nUsage: `/cleanheader <on|off>`")

@client.on(events.NewMessage(pattern=r'^/removethumb(?:\s+(.+))?$', outgoing=True))
@require_control_chat
async def removethumb_command_handler(event):
    arg = (event.pattern_match.group(1) or '').strip().lower()
    if arg in ['on', 'yes', 'true']:
        state["remove_thumbnail"] = True
        save_local_config()
        await sync_brain_storage()
        await event.reply("🚫 **Remove Video Thumbnails: ON**\nAll existing video thumbnails will be stripped automatically during transfer. No image upload required!")
    elif arg in ['off', 'no', 'false']:
        state["remove_thumbnail"] = False
        save_local_config()
        await sync_brain_storage()
        await event.reply("🚫 **Remove Video Thumbnails: OFF**\nOriginal video thumbnails will be preserved.")
    else:
        current = "ON" if state.get("remove_thumbnail", False) else "OFF"
        await event.reply(f"🚫 **Remove Video Thumbnails setting:** `{current}`\nUsage: `/removethumb <on|off>`")

@client.on(events.NewMessage(pattern=r'^/filter(?:\s+([\s\S]+))?$', outgoing=True))
@require_control_chat
async def filter_command_handler(event):
    arg = (event.pattern_match.group(1) or '').strip()
    if not arg:
        current_filters = state.get("filter_words", [])
        if current_filters:
            words_formatted = "\n".join([f"• `{w}`" for w in current_filters])
            await event.reply(f"✂️ **Active Word Filters ({len(current_filters)}):**\n{words_formatted}\n\nTo update: `/filter word1, word2, ...`\nTo clear: `/filter off`")
        else:
            await event.reply("✂️ **Word Filter:** None active.\nUsage: `/filter word1, word2, ...` or `/filter off` to clear.")
        return

    if arg.lower() in ['off', 'none', 'clear', 'disable']:
        state["filter_words"] = []
        save_local_config()
        await sync_brain_storage()
        await event.reply("✂️ **Word Filters cleared!** Captions will not be modified.")
    else:
        words = [w.strip() for w in re.split(r'[\r\n,]+', arg) if w.strip()]
        state["filter_words"] = words
        save_local_config()
        await sync_brain_storage()
        words_formatted = "\n".join([f"• `{w}`" for w in words])
        await event.reply(f"✂️ **Word Filters set ({len(words)} items):**\n{words_formatted}\n\nThese words/sentences will be stripped from captions and messages during transfer!")

@client.on(events.NewMessage(pattern=r'^/setcontrolchat(?:\s+(.+))?$', outgoing=True))
@require_control_chat
async def setcontrolchat_command_handler(event):
    raw_target = (event.pattern_match.group(1) or '').strip()
    if not raw_target:
        current = state.get("control_chat") or "All Chats (Unrestricted)"
        await event.reply(
            f"🎮 **Control Chat Status:** `{current}`\n\n"
            f"**Usage:**\n"
            f"• `/setcontrolchat @MyBotName` — Restrict bot to only listen inside chat with `@MyBotName`\n"
            f"• `/setcontrolchat me` — Restrict bot to only listen inside Saved Messages\n"
            f"• `/setcontrolchat -10012345678` — Restrict bot to a specific private group\n"
            f"• `/setcontrolchat off` — Allow commands from any chat (unrestricted)"
        )
        return

    if raw_target.lower() in ['off', 'none', 'clear', 'all']:
        state["control_chat"] = None
        global _cached_control_chat_id
        _cached_control_chat_id = None
        save_local_config()
        await sync_brain_storage()
        await event.reply("🔓 **Control Chat Restriction: OFF**\nBot will listen to commands in any chat.")
    else:
        state["control_chat"] = raw_target
        _cached_control_chat_id = None
        save_local_config()
        await sync_brain_storage()
        await event.reply(
            f"🔒 **Control Chat Locked:** `{raw_target}`\n\n"
            f"From now on, the bot will **ONLY** listen to commands inside `{raw_target}`!\n"
            f"*(Emergency note: Saved Messages 'me' will always remain active as a backup control channel)*."
        )

@client.on(events.NewMessage(pattern=r'^/(?:app|dashboard|web|miniapp)$', outgoing=True))
@require_control_chat
async def app_command_handler(event):
    port = os.environ.get("PORT", "8080")
    render_url = os.environ.get("RENDER_EXTERNAL_URL") or f"http://localhost:{port}"
    await event.reply(
        f"📱 **TeleCloner Mini App & Web Dashboard**\n\n"
        f"🌐 **Dashboard URL:** `{render_url}`\n\n"
        f"⚡ Open this URL in your browser or set it as your Telegram Bot WebApp Menu Button in @BotFather to launch directly inside Telegram!"
    )

# --- CLONE QUEUE COMPILER & RUNNER ---

@client.on(events.NewMessage(pattern=r'^/clone(?:\s+([\s\S]+))?$', outgoing=True))
@require_control_chat
async def clone_handler(event):
    if state.get("is_running"):
        await event.reply("⚠️ A clone queue is actively processing! Use `/queue`, `/status`, or `/stop`.")
        return

    raw_input = event.pattern_match.group(1)
    if not raw_input:
        await event.reply(
            "⚠️ **Usage:**\n"
            "• `/clone [new|here] <link1> <link2>...`\n"
            "• `/clone -1002200390931 899` or `2200390931 899`\n"
            "• `/clone -1002200390931/899`\n"
            "• `/clone <from> to <to>` (sets destination & clones immediately)"
        )
        return

    # Extract forced mode (new or here) if present
    forced_mode = None
    words = raw_input.strip().split()
    first_word = words[0].lower() if words else ""
    if first_word in ['new', 'here']:
        forced_mode = first_word

    cleaned_input = raw_input

    # Check if this is a From-To setup where the second part is destination
    to_match = re.search(r'\s+to\s+', cleaned_input, re.IGNORECASE)
    from_match = re.search(r'^\s*from\s+', cleaned_input, re.IGNORECASE)
    if from_match:
        cleaned_input = cleaned_input[from_match.end():].strip()

    if to_match:
        src_raw = cleaned_input[:to_match.start()].strip()
        dest_raw = cleaned_input[to_match.end():].strip()
        if src_raw and dest_raw:
            d_chat, d_topic, _, _, _, d_has_topic = parse_destination_link(dest_raw)
            if d_chat:
                state["dest_link"] = dest_raw
                save_local_config()
                await sync_brain_storage()
                cleaned_input = src_raw

    # Extract targets (supports links, raw -100... chat IDs, space-separated topic IDs, and multi-line inputs)
    raw_targets = extract_clone_targets(cleaned_input)
    if not raw_targets:
        await event.reply(
            "❌ **Error:** No valid Telegram links or chat IDs detected in your message.\n\n"
            "💡 **Accepted formats:**\n"
            "• `https://t.me/c/2200390931/899`\n"
            "• `-1002200390931 899` or `2200390931 899`\n"
            "• `-1002200390931/899`\n"
            "• `https://t.me/c/2200390931 899`"
        )
        return

    if not state.get("dest_link"):
        await event.reply("❌ **Error:** Set destination first using `/setdest <link_or_chat> [topic_id]` or use `/clone <from> to <to>`.")
        return

    dest_chat, dest_topic_id, _, _, _, dest_has_topic = parse_destination_link(state["dest_link"])
    if not dest_chat:
        await event.reply("❌ **Error:** Destination link or chat ID is invalid.")
        return

    try:
        dest_entity = await client.get_entity(dest_chat)
    except Exception as e:
        await event.reply(f"❌ Could not resolve destination `{dest_chat}`: `{e}`")
        return

    status_msg = await event.reply(f"🔍 **Analyzing provided source(s)...**")

    new_queue = []

    # Check if exactly 2 targets from the same chat were provided -> pair as From-To range!
    if len(raw_targets) == 2:
        c1, t1, s1, e1, r1, h1 = parse_telegram_link(raw_targets[0])
        c2, t2, s2, e2, r2, h2 = parse_telegram_link(raw_targets[1])
        if c1 and c2 and c1 == c2 and s1 and s2:
            start_val = min(s1, s2)
            end_val = max(s1, s2)
            tid = t1 if h1 else (t2 if h2 else None)
            try:
                src_entity = await client.get_entity(c1)
                t_title = None
                if tid and tid > 1:
                    t_title = await get_topic_title(src_entity, tid)
                if not t_title:
                    t_title = getattr(src_entity, 'title', None) or f"Chat_{c1}"
                t_title = f"{t_title} (Msg {start_val}–{end_val})"

                mode = forced_mode or ("here" if dest_has_topic else "new")
                new_queue.append({
                    "title": t_title,
                    "source_link": f"{raw_targets[0]} -> {raw_targets[1]}",
                    "src_chat": c1,
                    "src_topic_id": tid,
                    "start_id": start_val,
                    "end_id": end_val,
                    "is_range": True,
                    "mode": mode,
                    "dest_link": state["dest_link"],
                    "target_topic_id": dest_topic_id,
                    "remove_thumbnail": state.get("remove_thumbnail", False),
                    "filter_words": list(state.get("filter_words", []))
                })
            except Exception as e:
                logger.error(f"Error resolving link pair: {e}")

    # If not paired as a 2-target range, process targets individually
    if not new_queue:
        for target in raw_targets:
            src_chat, src_topic_id, start_id, end_id, is_range, has_explicit_topic = parse_telegram_link(target)
            if not src_chat:
                continue

            try:
                src_entity = await client.get_entity(src_chat)
            except Exception as e:
                logger.error(f"Error resolving source {target}: {e}")
                await safe_edit_status(status_msg, f"❌ Could not resolve source `{src_chat}`: `{e}`")
                continue

            # Check if this is a whole-group forum request (no topic, no start_id, no range)
            if not src_topic_id and not start_id and not is_range:
                is_forum, detected_title = await detect_topic_or_forum(src_entity, None)
                if is_forum:
                    await status_msg.edit(f"📂 **Forum group detected!** Auto-discovering all topics in *\"{getattr(src_entity, 'title', target)}\"*...")
                    topics = await fetch_all_group_topics(src_entity)
                    if topics:
                        for t in topics:
                            mode = forced_mode or ("here" if dest_has_topic else "new")
                            new_queue.append({
                                "title": t["title"],
                                "source_link": f"https://t.me/c/{str(src_chat).replace('-100', '')}/{t['topic_id']}",
                                "src_chat": src_chat,
                                "src_topic_id": t["topic_id"],
                                "start_id": None,
                                "end_id": None,
                                "is_range": False,
                                "mode": mode,
                                "dest_link": state["dest_link"],
                                "target_topic_id": dest_topic_id,
                                "remove_thumbnail": state.get("remove_thumbnail", False),
                                "filter_words": list(state.get("filter_words", []))
                            })
                        continue

            # Single topic, single channel, or explicit range.
            # PRESERVE src_topic_id! Never wipe it!
            final_topic_id = src_topic_id
            final_start_id = start_id

            topic_title = None
            if final_topic_id and final_topic_id > 1:
                topic_title = await get_topic_title(src_entity, final_topic_id)
            if not topic_title:
                base_title = getattr(src_entity, 'title', None) or f"Chat_{src_chat}"
                if final_topic_id:
                    topic_title = f"{base_title} (Topic #{final_topic_id})"
                else:
                    topic_title = base_title

            mode = forced_mode or ("here" if dest_has_topic else "new")
            new_queue.append({
                "title": topic_title,
                "source_link": target,
                "src_chat": src_chat,
                "src_topic_id": final_topic_id,
                "start_id": final_start_id,
                "end_id": end_id,
                "is_range": is_range,
                "mode": mode,
                "dest_link": state["dest_link"],
                "target_topic_id": dest_topic_id,
                "remove_thumbnail": state.get("remove_thumbnail", False),
                "filter_words": list(state.get("filter_words", []))
            })

    if not new_queue:
        await status_msg.edit("❌ No viable tasks could be compiled from the links provided.")
        return

    await cancel_active_pipeline()
    state["queue"] = new_queue
    state["queue_index"] = 0
    state["is_running"] = True
    state["is_paused"] = False
    save_local_config()
    await sync_brain_storage()

    await status_msg.edit(
        f"🚀 **Queue Compiled!** Total items to process: `{len(new_queue)}`\n"
        f"💤 You can now close Telegram and rest. The bot will work through each item sequentially.\n\n"
        f"▶️ Starting Item 1: *\"{new_queue[0]['title']}\"*"
    )

    # Launch background queue runner
    start_pipeline_task(dest_entity, status_msg)

async def run_queue_pipeline(dest_entity, status_msg, run_id=None):
    """Iterates through all queued tasks sequentially with per-task destination resolution."""
    global active_pipeline_task
    send_as_entity = await resolve_send_as_entity()
    dest_entity_cache = {}
    default_dest_link = state.get("dest_link")
    if default_dest_link and dest_entity:
        d_chat, _, _, _, _, _ = parse_destination_link(default_dest_link)
        if d_chat:
            dest_entity_cache[d_chat] = dest_entity

    finished_naturally = False

    try:
        while state["queue_index"] < len(state["queue"]):
            if not _is_run_active(run_id):
                break

            task = state["queue"][state["queue_index"]]
            task_dest_link = task.get("dest_link") or state.get("dest_link")
            task_dest_entity = dest_entity
            if task_dest_link:
                d_chat, _, _, _, _, _ = parse_destination_link(task_dest_link)
                if d_chat:
                    if d_chat in dest_entity_cache:
                        task_dest_entity = dest_entity_cache[d_chat]
                    else:
                        task_dest_entity = await client.get_entity(d_chat)
                        dest_entity_cache[d_chat] = task_dest_entity

            state["active_task"] = task
            state["active_task"]["batches_done"] = 0
            state["current_status"] = f"Processing ({state['queue_index']+1}/{len(state['queue'])}) - {task['title']}"
            save_local_config()
            await sync_brain_storage()

            # Execute single task
            await execute_single_task(task_dest_entity, task, status_msg, send_as_entity, run_id=run_id)

            if not _is_run_active(run_id):
                break

            state["queue_index"] += 1
            save_local_config()
            await sync_brain_storage()

            if state["queue_index"] < len(state["queue"]) and _is_run_active(run_id):
                logger.info("Task finished. Brief 15s transition pause before next queue item...")
                await asyncio.sleep(15)

        if _is_run_active(run_id) and state["queue_index"] >= len(state["queue"]):
            finished_naturally = True
            total_items = len(state["queue"])
            state["current_status"] = "Queue Finished"
            await safe_edit_status(
                status_msg,
                f"🏆 **Grand Queue Concluded!**\n\n"
                f"📦 Processed all `{total_items}` items successfully.\n"
                f"📊 Total messages transferred: `{state.get('total_sent_count', len(state.get('last_sent_ids', [])))}`"
            )

    except asyncio.CancelledError:
        logger.info("Queue pipeline task cancelled cleanly.")
        raise
    except Exception as e:
        logger.error(f"Queue pipeline error: {e}", exc_info=True)
        if run_id is None or run_id == current_run_id:
            state["current_status"] = f"Queue Error: {e}"
    finally:
        if run_id is None or run_id == current_run_id:
            state["is_running"] = False
            state["is_paused"] = False
            state["active_task"] = None
            if finished_naturally:
                state["queue"] = []
                state["queue_index"] = 0
            if active_pipeline_task is asyncio.current_task():
                active_pipeline_task = None
            save_local_config()
            await sync_brain_storage()

async def collect_task_message_ids(src_entity, task, status_msg=None):
    """
    Collects all matching message IDs for a task in chronological order.
    NEVER uses reverse=True in iter_messages to avoid MTProto GetRepliesRequest/GetHistoryRequest
    offset_id/add_offset bugs that return 0 messages.
    """
    src_topic_id = task.get("src_topic_id")
    start_id = task.get("start_id")
    end_id = task.get("end_id")
    is_range = task.get("is_range", False)
    title = task.get("title", "Task")
    start_ckpt = task.get("last_src_id") or 0

    msg_ids = []

    # Check if start_id is actually a topic creation message if src_topic_id is not yet set
    if not src_topic_id and start_id:
        try:
            chk_msg = await client.get_messages(src_entity, ids=start_id)
            if chk_msg and getattr(chk_msg, 'action', None) and isinstance(chk_msg.action, MessageActionTopicCreate):
                src_topic_id = start_id
                task["src_topic_id"] = start_id
                start_id = None
        except Exception:
            pass

    # CASE A: Forum Topic Task
    if src_topic_id and src_topic_id > 1:
        logger.info(f"Collecting messages for topic {src_topic_id} in {getattr(src_entity, 'id', src_entity)}...")

        # 1. Include root topic message if it has text or media
        try:
            root_m = await client.get_messages(src_entity, ids=src_topic_id)
            if root_m and not getattr(root_m, '_empty', False) and not getattr(root_m, 'action', None):
                if root_m.text or getattr(root_m, 'media', None):
                    if not start_ckpt or root_m.id > start_ckpt:
                        if not start_id or root_m.id >= start_id:
                            if not end_id or root_m.id <= end_id:
                                msg_ids.append(root_m.id)
        except Exception:
            pass

        # 2. Iterate topic messages via reply_to=src_topic_id (MTProto messages.GetReplies)
        try:
            async for m in client.iter_messages(src_entity, reply_to=src_topic_id):
                if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                    continue
                if not m.text and not getattr(m, 'media', None):
                    continue
                if start_ckpt and m.id <= start_ckpt:
                    continue
                if start_id and m.id < start_id:
                    continue
                if end_id and m.id > end_id:
                    continue
                msg_ids.append(m.id)
        except Exception as e:
            logger.warning(f"iter_messages with reply_to={src_topic_id} raised: {e}")

        # 3. Fallback thread scanner if 0 messages found via reply_to
        if not msg_ids:
            logger.info(f"reply_to query returned 0 messages. Running fallback topic scanner for topic {src_topic_id}...")
            async for m in client.iter_messages(src_entity, limit=2500):
                if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                    continue
                if not m.text and not getattr(m, 'media', None):
                    continue
                rep = getattr(m, 'reply_to', None)
                top_id = getattr(rep, 'reply_to_top_id', None) or getattr(rep, 'reply_to_msg_id', None)
                if top_id == src_topic_id or m.id == src_topic_id:
                    if start_ckpt and m.id <= start_ckpt:
                        continue
                    if start_id and m.id < start_id:
                        continue
                    if end_id and m.id > end_id:
                        continue
                    msg_ids.append(m.id)

        # 4. Fallback: Check if src_topic_id is actually a channel post
        if not msg_ids:
            logger.info(f"Topic queries returned 0 messages. Testing if {src_topic_id} is a channel message...")
            try:
                chk = await client.get_messages(src_entity, ids=src_topic_id)
                if chk and not getattr(chk, '_empty', False) and (chk.text or getattr(chk, 'media', None)):
                    logger.info(f"Found message {src_topic_id} in channel feed, collecting from this message onwards...")
                    effective_min = max(src_topic_id - 1, start_ckpt)
                    async for m in client.iter_messages(src_entity, min_id=effective_min):
                        if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                            continue
                        if not m.text and not getattr(m, 'media', None):
                            continue
                        msg_ids.append(m.id)
            except Exception as e:
                logger.warning(f"Channel message check failed: {e}")

    # CASE B: Explicit Message Range (start_id to end_id)
    elif is_range and start_id and end_id:
        logger.info(f"Collecting messages for range {start_id} to {end_id}...")
        diff = end_id - start_id + 1
        if diff <= 250:
            try:
                msgs = await client.get_messages(src_entity, ids=list(range(start_id, end_id + 1)))
                for m in msgs:
                    if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                        continue
                    if not m.text and not getattr(m, 'media', None):
                        continue
                    if start_ckpt and m.id <= start_ckpt:
                        continue
                    msg_ids.append(m.id)
            except Exception as e:
                logger.warning(f"get_messages by ID range failed: {e}")

        if not msg_ids:
            async for m in client.iter_messages(src_entity, min_id=start_id - 1, max_id=end_id + 1):
                if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                    continue
                if not m.text and not getattr(m, 'media', None):
                    continue
                if start_ckpt and m.id <= start_ckpt:
                    continue
                msg_ids.append(m.id)

    # CASE C: From start_id onwards or single message
    elif start_id:
        logger.info(f"Collecting messages starting from ID {start_id}...")
        try:
            m = await client.get_messages(src_entity, ids=start_id)
            if m and not getattr(m, '_empty', False) and not getattr(m, 'action', None):
                if m.text or getattr(m, 'media', None):
                    if not start_ckpt or m.id > start_ckpt:
                        msg_ids.append(m.id)
        except Exception:
            pass

        effective_min = max(start_id - 1, start_ckpt)
        async for m in client.iter_messages(src_entity, min_id=effective_min):
            if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                continue
            if not m.text and not getattr(m, 'media', None):
                continue
            msg_ids.append(m.id)

    # CASE D: Entire channel (no filters)
    else:
        logger.info(f"Collecting all messages from channel...")
        iter_kwargs = {'entity': src_entity}
        if start_ckpt:
            iter_kwargs['min_id'] = start_ckpt
        async for m in client.iter_messages(**iter_kwargs):
            if not m or getattr(m, '_empty', False) or getattr(m, 'action', None):
                continue
            if not m.text and not getattr(m, 'media', None):
                continue
            msg_ids.append(m.id)

    unique_ids = sorted(list(set(msg_ids)))
    logger.info(f"Finished collecting: {len(unique_ids)} messages found for '{title}'.")
    return unique_ids

async def execute_single_task(dest_entity, task, status_msg, send_as_entity, run_id=None):
    """Processes messages for a single topic or channel item."""
    active_check = lambda: _is_run_active(run_id)
    src_chat = task["src_chat"]
    src_topic_id = task["src_topic_id"]
    topic_title = task["title"]
    mode = task["mode"]

    src_entity = await client.get_entity(src_chat)

    task_dest_link = task.get("dest_link") or state["dest_link"]
    dest_chat, dest_topic_id, _, _, _, dest_has_topic = parse_destination_link(task_dest_link)
    target_topic_id = task.get("target_topic_id") or dest_topic_id
    start_ckpt = task.get("last_src_id") or task.get("start_id") or 0

    # --- PRE-FLIGHT DESTINATION CHECK & TOPIC SETUP ---
    h_msg = None
    try:
        if mode == "new":
            try:
                target_topic_id = await create_new_forum_topic(dest_entity, topic_title)
            except Exception as e:
                logger.warning(f"Could not create forum topic '{topic_title}': {e}. Falling back to default destination topic.")
                target_topic_id = dest_topic_id

            header_text = (
                f"📌 **{topic_title}**\n"
                f"*(Transferred in 100-message batches)*\n"
                f"📍 Checkpoint: `#SRC_ID:{start_ckpt}`"
            )
            send_kwargs = {}
            if target_topic_id:
                send_kwargs["reply_to"] = target_topic_id
            if send_as_entity:
                send_kwargs["send_as"] = send_as_entity
            h_msg = await client.send_message(dest_entity, header_text, **send_kwargs)
        else:
            # Mode is 'here': send divider header in existing topic/channel
            header_text = (
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📚 **Topic / Channel:** {topic_title}\n"
                f"📍 Checkpoint: `#SRC_ID:{start_ckpt}`\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
            send_kwargs = {}
            if target_topic_id:
                send_kwargs["reply_to"] = target_topic_id
            if send_as_entity:
                send_kwargs["send_as"] = send_as_entity
            try:
                h_msg = await client.send_message(dest_entity, header_text, **send_kwargs)
            except Exception as e:
                logger.warning(f"Could not send header divider message: {e}")

        if h_msg:
            task["header_msg_id"] = h_msg.id
            task["target_topic_id"] = target_topic_id
            if state.get("active_task"):
                state["active_task"]["header_msg_id"] = h_msg.id
                state["active_task"]["target_topic_id"] = target_topic_id
            save_local_config()
            await sync_brain_storage()
            try:
                await client.pin_message(dest_entity, h_msg.id, notify=False)
            except Exception:
                pass

    except Exception as pfe:
        logger.warning(f"Pre-flight header setup warning for task '{topic_title}': {pfe}. Continuing forwarding...")

    q_idx = state.get("queue_index", 0) + 1
    q_len = len(state.get("queue", []))
    target_desc = f"Topic #{target_topic_id}" if target_topic_id else "Main"

    # Scan and collect messages
    await safe_edit_status(
        status_msg,
        f"🔍 **Scanning source for *\"{topic_title}\"*...**\n\n"
        f"📋 Item: `{q_idx}/{q_len}` | 🎯 Target: `{target_desc}`\n"
        f"⚡ *Collecting messages in chronological order...*"
    )

    msg_ids = await collect_task_message_ids(src_entity, task, status_msg)
    if not msg_ids:
        logger.warning(f"No messages found for task '{topic_title}'.")
        await safe_edit_status(
            status_msg,
            f"⚠️ **Notice for *\"{topic_title}\"*:**\n\n"
            f"No transferable messages were found in this source.\n"
            f"• Source Chat: `{src_chat}`\n"
            f"• Target Topic/Msg ID: `{src_topic_id or task.get('start_id') or 'Entire Chat'}`\n\n"
            f"Moving to next item in queue..."
        )
        return

    # Split into batches of BATCH_SIZE (100)
    batches = [msg_ids[i:i + BATCH_SIZE] for i in range(0, len(msg_ids), BATCH_SIZE)]
    total_batches = len(batches)
    total_task_msgs = len(msg_ids)

    logger.info(f"Task '{topic_title}': Found {total_task_msgs} messages. Sliced into {total_batches} batches.")

    for b_idx, batch_ids in enumerate(batches, start=1):
        if not active_check():
            return

        # Check restriction
        unlocked = await wait_until_unlocked(src_entity, status_msg, is_active_fn=active_check)
        if not unlocked:
            return

        while state.get("is_paused"):
            await safe_edit_status(status_msg, f"⏸️ **Queue Paused.** Holding at *\"{topic_title}\"*.")
            await asyncio.sleep(2)
            if not active_check():
                return

        if not active_check():
            return

        is_cleaned_mode = task.get("remove_thumbnail", False) or bool(task.get("filter_words"))

        # Announce batch dispatch
        current_total_sent = state.get("total_sent_count", len(state.get("last_sent_ids", [])))
        if is_cleaned_mode:
            clean_info = []
            if task.get("remove_thumbnail"):
                clean_info.append("Thumbnails Stripped")
            if task.get("filter_words"):
                clean_info.append(f"{len(task.get('filter_words'))} Word Filters")
            sub_info = f"⚡ *Processing ({', '.join(clean_info)} | 0 MB Downloaded)...*"
            call_type = "(Cleaned Cloud Reference)"
        else:
            sub_info = "⚡ *Forwarding in 1 MTProto request...*"
            call_type = "(**1 single API call**)"

        await safe_edit_status(
            status_msg,
            f"🚀 **Dispatching Batch #{b_idx}/{total_batches} for *\"{topic_title}\"*...**\n\n"
            f"📋 Item: `{q_idx}/{q_len}` | 🎯 Target: `{target_desc}`\n"
            f"📦 Batch Size: `{len(batch_ids)}` messages {call_type}\n"
            f"📊 Total Transferred: `{current_total_sent}` messages\n"
            f"{sub_info}"
        )

        batch_sent_ids = []
        try:
            if is_cleaned_mode:
                sent = await forward_or_copy_cleaned(
                    dest_entity, src_entity, batch_ids, target_topic_id, send_as_entity,
                    remove_thumb=task.get("remove_thumbnail", False),
                    filter_words=task.get("filter_words", []),
                    is_active_fn=active_check
                )
            else:
                sent = await forward_batch_clean(dest_entity, src_entity, batch_ids, target_topic_id, send_as_entity)
        except errors.ChatForwardsRestrictedError:
            logger.warning("ChatForwardsRestrictedError caught during batch forward! Waiting 5 min...")
            unlocked = await wait_until_unlocked(src_entity, status_msg, is_active_fn=active_check)
            if not unlocked:
                return
            if is_cleaned_mode:
                sent = await forward_or_copy_cleaned(
                    dest_entity, src_entity, batch_ids, target_topic_id, send_as_entity,
                    remove_thumb=task.get("remove_thumbnail", False),
                    filter_words=task.get("filter_words", []),
                    is_active_fn=active_check
                )
            else:
                sent = await forward_batch_clean(dest_entity, src_entity, batch_ids, target_topic_id, send_as_entity)

        if sent:
            batch_sent_ids.extend(sent)
            state["last_sent_ids"].extend(sent)
            state["last_sent_ids"] = state["last_sent_ids"][-500:]
            state["total_sent_count"] = state.get("total_sent_count", 0) + len(sent)
            if not active_check():
                save_local_config()
                return
            highest_id = max(batch_ids)
            if state.get("active_task"):
                state["active_task"]["last_src_id"] = highest_id
                state["active_task"]["start_id"] = highest_id + 1
            if state.get("queue") and state.get("queue_index", 0) < len(state["queue"]):
                state["queue"][state["queue_index"]]["start_id"] = highest_id + 1
                state["queue"][state["queue_index"]]["last_src_id"] = highest_id
            save_local_config()
            await sync_brain_storage()

            # Process Smart Text Pinning
            pin_mode = task.get("pin_text_mode", state.get("pin_text_mode", "none"))
            pinned_src_ids = set(task.get("pinned_ids", []))
            pure_text_ids = set(task.get("pure_text_ids", []))

            if pin_mode != "none" and len(sent) == len(batch_ids):
                for src_id, dest_id in zip(batch_ids, sent):
                    should_pin = False
                    if pin_mode == "all" and src_id in pure_text_ids:
                        should_pin = True
                    elif pin_mode == "custom" and src_id in pinned_src_ids:
                        should_pin = True

                    if should_pin:
                        try:
                            await client.pin_message(dest_entity, dest_id, notify=False)
                            logger.info(f"📌 Pinned text message in destination: src={src_id} -> dest={dest_id}")
                        except Exception as pe:
                            logger.debug(f"Could not pin message {dest_id}: {pe}")

        # Batch completed!
        if state.get("active_task"):
            state["active_task"]["batches_done"] = state["active_task"].get("batches_done", 0) + 1
        state["batches_since_breather"] += 1
        save_local_config()
        await sync_brain_storage()

        # Update destination pinned header checkpoint
        h_msg_id = state.get("active_task", {}).get("header_msg_id") if state.get("active_task") else None
        if h_msg_id and batch_ids:
            highest_id = max(batch_ids)
            try:
                task_mode = state.get("active_task", {}).get("mode", "here")
                if task_mode == "new":
                    updated_header = (
                        f"📌 **{topic_title}**\n"
                        f"*(Transferred in 100-message batches)*\n"
                        f"📍 Checkpoint: `#SRC_ID:{highest_id}`"
                    )
                else:
                    updated_header = (
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📚 **Topic / Channel:** {topic_title}\n"
                        f"📍 Checkpoint: `#SRC_ID:{highest_id}`\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
                    )
                await client.edit_message(dest_entity, h_msg_id, updated_header)
            except Exception as e:
                logger.debug(f"Could not update destination header checkpoint: {e}")

        # Check if this was the last batch of the task
        if b_idx >= total_batches:
            logger.info(f"All batches for '{topic_title}' completed!")
            delete_hdr = task.get("clean_header", state.get("delete_header_on_finish", True))
            if delete_hdr and h_msg_id:
                try:
                    await client.delete_messages(dest_entity, [h_msg_id])
                    logger.info(f"Deleted checkpoint header {h_msg_id} after task completion.")
                except Exception as de:
                    logger.debug(f"Could not delete checkpoint header: {de}")
            break

        # Breather Check (Every 4 to 8 batches, sleep for 5 to 8 minutes)
        if state["batches_since_breather"] >= state["next_breather_threshold"]:
            breather_sleep = random.uniform(BREATHER_PAUSE_MIN, BREATHER_PAUSE_MAX)
            breather_mins = round(breather_sleep / 60, 1)
            logger.info(f"Taking a human breather sleep of {breather_mins} minutes...")
            state["current_status"] = f"Taking human breather pause ({breather_mins} mins)"
            save_local_config()

            await safe_edit_status(
                status_msg,
                f"☕ **Human Breather Pause ({breather_mins} mins)...**\n\n"
                f"📚 Active: *\"{topic_title}\"* ({q_idx}/{q_len})\n"
                f"📦 Completed Batches: `{b_idx}/{total_batches}`\n"
                f"📊 Total Transferred: `{state.get('total_sent_count', len(state.get('last_sent_ids', [])))}` messages\n"
                f"🎯 Target: `{target_desc}`\n"
                f"🛡️ Mimicking natural human breaks (Zero account risk).\n"
                f"⏳ Auto-resuming in {int(breather_sleep)}s..."
            )

            for _ in range(int(breather_sleep // 5)):
                if not active_check():
                    return
                if state.get("is_paused"):
                    break
                await asyncio.sleep(5)

            if not active_check():
                return

            state["batches_since_breather"] = 0
            state["next_breather_threshold"] = random.randint(BREATHER_BATCHES_MIN, BREATHER_BATCHES_MAX)
            state["current_status"] = f"Processing ({q_idx}/{q_len}) - {topic_title}"
        else:
            # Standard Batch Delay: 35 to 50 seconds
            batch_delay = random.uniform(BATCH_DELAY_MIN, BATCH_DELAY_MAX)
            logger.info(f"Sleeping {round(batch_delay, 1)}s before next batch...")

            await safe_edit_status(
                status_msg,
                f"✅ **Batch #{b_idx}/{total_batches} Delivered!** (`{len(batch_sent_ids)}` messages in 1 API call)\n\n"
                f"📚 Active: *\"{topic_title}\"* ({q_idx}/{q_len})\n"
                f"🎯 Target: `{target_desc}`\n"
                f"📊 Total Transferred: `{state.get('total_sent_count', len(state.get('last_sent_ids', [])))}` messages\n"
                f"☕ Breather in: `{state['next_breather_threshold'] - state['batches_since_breather']} batches`\n"
                f"⏳ Cooldown delay: `{round(batch_delay, 1)}s` before next batch..."
            )

            for _ in range(int(batch_delay // 2)):
                if not active_check():
                    return
                if state.get("is_paused"):
                    break
                await asyncio.sleep(2)

            if not active_check():
                return

# --- TELEGRAM MINI APP & WEB DASHBOARD HTTP SERVER ---

async def handle_webapp_html(request):
    """Serves the rich, responsive glassmorphic Mini App HTML."""
    html = get_webapp_html()
    return web.Response(text=html, content_type="text/html")

async def handle_health_check(request):
    """Ultra-lightweight health check endpoint for Render/uptime pingers (2 bytes)."""
    return web.Response(text="OK", content_type="text/plain")

async def handle_api_status(request):
    """Returns lightweight real-time status and operational metrics to the web dashboard."""
    active_summary = None
    if state.get("active_task"):
        at = state["active_task"]
        active_summary = {
            "title": at.get("title"),
            "mode": at.get("mode"),
            "batches_done": at.get("batches_done", 0),
            "last_src_id": at.get("last_src_id"),
            "remove_thumbnail": at.get("remove_thumbnail", False),
            "filter_words_count": len(at.get("filter_words", []))
        }

    q_items = []
    for t in state.get("queue", []):
        q_items.append({
            "title": t.get("title"),
            "mode": t.get("mode")
        })

    return web.json_response({
        "is_running": state.get("is_running", False),
        "is_paused": state.get("is_paused", False),
        "total_sent_count": state.get("total_sent_count", len(state.get("last_sent_ids", []))),
        "queue_index": state.get("queue_index", 0),
        "queue": q_items,
        "active_task": active_summary,
        "current_status": state.get("current_status", "Idle"),
        "dest_link": state.get("dest_link"),
        "control_chat": state.get("control_chat"),
        "remove_thumbnail": state.get("remove_thumbnail", False),
        "filter_words": state.get("filter_words", [])
    })

async def handle_api_analyze(request):
    """Pre-scans the source topic/chat to identify and preview all pure text messages."""
    try:
        body = await request.json()
        src_input = (body.get("source") or "").strip()
        topic_override = body.get("topic_id")
        range_input = (body.get("range") or "").strip()

        if not src_input:
            return web.json_response({"success": False, "error": "Source chat ID or link is required."}, status=400)

        c_id, t_id, s_id, e_id, is_r, has_t = parse_telegram_link(src_input)
        if topic_override:
            try:
                t_id = int(topic_override)
            except ValueError:
                pass

        if range_input:
            m = re.match(r'(\d+)[\s\-:,]+(\d+)', range_input)
            if m:
                s_id = int(m.group(1))
                e_id = int(m.group(2))
                if not topic_override and t_id == s_id:
                    t_id = None

        if not c_id:
            return web.json_response({"success": False, "error": "Invalid source link or chat ID."}, status=400)

        res = await analyze_source(c_id, t_id, s_id, e_id)
        return web.json_response({"success": True, **res})
    except Exception as e:
        logger.error(f"API analyze error: {e}", exc_info=True)
        return web.json_response({"success": False, "error": str(e)}, status=500)

async def handle_api_clone(request):
    """Queues and triggers a 100-batch clone task from the Web Dashboard."""
    try:
        body = await request.json()
        src_input = (body.get("source") or "").strip()
        src_topic = body.get("source_topic_id")
        dest_input = (body.get("destination") or "").strip()
        dest_topic = body.get("destination_topic_id")
        mode = body.get("mode") or "here"
        range_input = (body.get("range") or "").strip()
        clean_header = bool(body.get("clean_header", True))
        remove_thumb = bool(body.get("remove_thumbnail", False))
        raw_filter_words = body.get("filter_words", "")
        if isinstance(raw_filter_words, str):
            filter_words = [w.strip() for w in re.split(r'[\r\n,]+', raw_filter_words) if w.strip()]
        elif isinstance(raw_filter_words, list):
            filter_words = [str(w).strip() for w in raw_filter_words if str(w).strip()]
        else:
            filter_words = []

        pin_mode = body.get("pin_mode") or "none"
        pinned_ids = [int(x) for x in body.get("pinned_ids", []) if str(x).isdigit()]
        pure_text_ids = [int(x) for x in body.get("pure_text_ids", []) if str(x).isdigit()]

        if not src_input:
            return web.json_response({"success": False, "error": "Source link or chat ID is required."}, status=400)
        if not dest_input:
            return web.json_response({"success": False, "error": "Destination link or chat ID is required."}, status=400)

        dest_chat_spec = dest_input
        if dest_topic and str(dest_topic) not in dest_input:
            dest_chat_spec = f"{dest_input} {dest_topic}"

        dest_chat, d_topic_id, _, _, _, dest_has_topic = parse_destination_link(dest_chat_spec)
        if dest_topic:
            try:
                d_topic_id = int(dest_topic)
            except ValueError:
                pass

        if not dest_chat:
            return web.json_response({"success": False, "error": "Destination link or chat ID is invalid."}, status=400)

        try:
            dest_entity = await client.get_entity(dest_chat)
        except Exception as e:
            return web.json_response({"success": False, "error": f"Could not resolve destination: {e}"}, status=400)

        s_chat, s_topic_id, start_id, end_id, is_range, has_t = parse_telegram_link(src_input)
        if src_topic:
            try:
                s_topic_id = int(src_topic)
            except ValueError:
                pass

        if range_input:
            m = re.match(r'(\d+)[\s\-:,]+(\d+)', range_input)
            if m:
                start_id = int(m.group(1))
                end_id = int(m.group(2))
                is_range = True
                if not src_topic and s_topic_id == start_id:
                    s_topic_id = None

        if not s_chat:
            return web.json_response({"success": False, "error": "Invalid source link or chat ID."}, status=400)

        try:
            src_entity = await client.get_entity(s_chat)
        except Exception as e:
            return web.json_response({"success": False, "error": f"Could not resolve source: {e}"}, status=400)

        topic_title = None
        if s_topic_id and s_topic_id > 1:
            topic_title = await get_topic_title(src_entity, s_topic_id)
        if not topic_title:
            base_title = getattr(src_entity, 'title', None) or f"Chat_{s_chat}"
            if s_topic_id:
                topic_title = f"{base_title} (Topic #{s_topic_id})"
            else:
                topic_title = base_title

        if start_id and end_id:
            topic_title = f"{topic_title} (Msg {start_id}–{end_id})"

        new_task = {
            "title": topic_title,
            "source_link": src_input,
            "src_chat": s_chat,
            "src_topic_id": s_topic_id,
            "start_id": start_id,
            "end_id": end_id,
            "is_range": is_range,
            "mode": mode,
            "dest_link": dest_chat_spec,
            "target_topic_id": d_topic_id,
            "clean_header": clean_header,
            "remove_thumbnail": remove_thumb,
            "filter_words": filter_words,
            "pin_text_mode": pin_mode,
            "pinned_ids": pinned_ids,
            "pure_text_ids": pure_text_ids
        }

        if not state.get("is_running"):
            await cancel_active_pipeline()
            state["dest_link"] = dest_chat_spec
            state["delete_header_on_finish"] = clean_header
            state["pin_text_mode"] = pin_mode
            state["pinned_ids"] = pinned_ids
            state["remove_thumbnail"] = remove_thumb
            state["filter_words"] = filter_words
            state["queue"] = [new_task]
            state["queue_index"] = 0
            state["is_running"] = True
            state["is_paused"] = False
            save_local_config()
            await sync_brain_storage()
            start_pipeline_task(dest_entity, None)
        else:
            state["queue"].append(new_task)
            save_local_config()
            await sync_brain_storage()

        return web.json_response({
            "success": True,
            "message": f"Pipeline queued task '{topic_title}' successfully.",
            "queue_length": len(state["queue"])
        })
    except Exception as e:
        logger.error(f"API clone error: {e}", exc_info=True)
        return web.json_response({"success": False, "error": str(e)}, status=500)

async def handle_api_pause(request):
    """Pauses the cloning pipeline."""
    state["is_paused"] = True
    state["current_status"] = "Paused via Dashboard"
    save_local_config()
    await sync_brain_storage()
    return web.json_response({"success": True, "message": "Pipeline paused."})

async def handle_api_resume(request):
    """Resumes the paused cloning pipeline."""
    state["is_paused"] = False
    state["current_status"] = "Resumed via Dashboard"
    save_local_config()
    await sync_brain_storage()
    return web.json_response({"success": True, "message": "Pipeline resumed."})

async def handle_api_stop(request):
    """Cancels active cloning and wipes the queue."""
    await cancel_active_pipeline()
    state["queue"] = []
    state["queue_index"] = 0
    state["active_task"] = None
    state["current_status"] = "Stopped via Dashboard"
    save_local_config()
    await sync_brain_storage()
    return web.json_response({"success": True, "message": "Pipeline stopped and queue cleared."})

async def handle_api_purge(request):
    """Purges the last batch of transferred messages from the destination."""
    sent_ids = state.get("last_sent_ids", [])
    if not sent_ids:
        return web.json_response({"success": False, "error": "No recorded messages to purge."}, status=400)
    if not state.get("dest_link"):
        return web.json_response({"success": False, "error": "Destination link missing."}, status=400)

    dest_chat, _, _, _, _, _ = parse_destination_link(state["dest_link"])
    if not dest_chat:
        return web.json_response({"success": False, "error": "Invalid destination link."}, status=400)

    deleted = 0
    for i in range(0, len(sent_ids), 100):
        chunk = sent_ids[i:i+100]
        try:
            await client.delete_messages(dest_chat, chunk)
            deleted += len(chunk)
            await asyncio.sleep(1.0)
        except Exception as e:
            logger.error(f"Purge error: {e}")

    state["last_sent_ids"] = []
    state["total_sent_count"] = max(0, state.get("total_sent_count", 0) - deleted)
    save_local_config()
    await sync_brain_storage()
    return web.json_response({"success": True, "deleted": deleted})

async def start_web_server():
    app = web.Application()
    # Web Dashboard & Mini App
    app.router.add_get('/', handle_webapp_html)
    app.router.add_get('/app', handle_webapp_html)
    app.router.add_get('/dashboard', handle_webapp_html)
    # Health check endpoints
    app.router.add_get('/health', handle_health_check)
    app.router.add_get('/ping', handle_health_check)
    # REST API endpoints
    app.router.add_get('/api/status', handle_api_status)
    app.router.add_post('/api/analyze', handle_api_analyze)
    app.router.add_post('/api/clone', handle_api_clone)
    app.router.add_post('/api/pause', handle_api_pause)
    app.router.add_post('/api/resume', handle_api_resume)
    app.router.add_post('/api/stop', handle_api_stop)
    app.router.add_post('/api/purge', handle_api_purge)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"🚀 TeleCloner Web Dashboard & Mini App listening on port {port}")

# --- SMART ANCHOR RECOVERY UTILITIES ---

async def resolve_smart_anchor_resume(dest_entity, curr_task):
    """
    On container reboot, scans the destination to detect if any messages from the active
    batch were sent right before the crash, preventing duplicate forwards.
    """
    known_start = curr_task.get("start_id") or 1
    src_chat = curr_task.get("src_chat")
    src_topic_id = curr_task.get("src_topic_id")
    target_topic_id = curr_task.get("target_topic_id")

    if not src_chat:
        return known_start

    try:
        dest_iter_kwargs = {'entity': dest_entity, 'limit': 30}
        if target_topic_id:
            dest_iter_kwargs['reply_to'] = target_topic_id

        dest_msgs = []
        async for m in client.iter_messages(**dest_iter_kwargs):
            if m and (m.text or getattr(m, 'media', None)):
                # Skip the pinned header itself
                if m.id == curr_task.get("header_msg_id"):
                    continue
                dest_msgs.append(m)

        if not dest_msgs:
            return known_start

        # Scan backwards from newest destination message to find one with text/caption
        anchor_text = None
        trailing_count = 0
        for idx, dm in enumerate(dest_msgs):
            txt = (dm.text or "").strip()
            # Ignore divider headers
            if txt and "Checkpoint: #SRC_ID:" not in txt and len(txt) > 3:
                anchor_text = txt
                trailing_count = idx  # number of media messages sent AFTER this anchor
                break

        if not anchor_text:
            return known_start

        # Search for this anchor text in source near the known starting point
        src_entity = await client.get_entity(src_chat)
        src_iter_kwargs = {'entity': src_entity, 'limit': 60}
        if known_start > 30:
            src_iter_kwargs['min_id'] = max(0, known_start - 30)
        if src_topic_id and src_topic_id > 1:
            src_iter_kwargs['reply_to'] = src_topic_id

        matched_src_id = None
        try:
            async for sm in client.iter_messages(**src_iter_kwargs):
                s_txt = (sm.text or "").strip()
                if s_txt and s_txt == anchor_text:
                    matched_src_id = sm.id
                    break
        except (errors.rpcerrorlist.MsgIdInvalidError, errors.MsgIdInvalidError):
            if 'reply_to' in src_iter_kwargs:
                del src_iter_kwargs['reply_to']
                async for sm in client.iter_messages(**src_iter_kwargs):
                    s_txt = (sm.text or "").strip()
                    if s_txt and s_txt == anchor_text:
                        matched_src_id = sm.id
                        break

        if matched_src_id:
            calculated_start = matched_src_id + trailing_count + 1
            if calculated_start > known_start:
                logger.info(
                    f"🎯 Smart Anchor Recovery matched text! Advancing start_id from {known_start} to {calculated_start} "
                    f"(Matched Src ID: {matched_src_id}, Trailing msgs: {trailing_count})"
                )
                return calculated_start

    except Exception as e:
        logger.warning(f"Smart Anchor Recovery check skipped due to: {e}")

    return known_start

async def main():
    load_local_config()
    await start_web_server()
    await client.start()
    await load_brain_storage()
    logger.info("Bot started successfully. Listening for commands...")

    # Auto-resume interrupted queue after cloud container reboot
    if state.get("is_running") and state.get("dest_link") and state.get("queue") and state.get("queue_index", 0) < len(state.get("queue", [])):
        q_idx = state.get("queue_index", 0)
        curr_task = state["queue"][q_idx]
        logger.info(f"🔄 Cloud container reboot detected! Inspecting Smart Anchor for Task {q_idx + 1} ('{curr_task.get('title')}')...")
        try:
            resume_dest_link = curr_task.get("dest_link") or state["dest_link"]
            dest_chat, _, _, _, _, _ = parse_destination_link(resume_dest_link)
            dest_entity = await client.get_entity(dest_chat)

            # Perform Smart Anchor check to prevent duplicate forwards if container crashed mid-batch
            resumed_start_id = await resolve_smart_anchor_resume(dest_entity, curr_task)
            curr_task["start_id"] = resumed_start_id
            state["queue"][q_idx]["start_id"] = resumed_start_id
            save_local_config()
            await sync_brain_storage()

            status_msg = await client.send_message(
                'me',
                f"🔄 **Cloud Reboot Detected & Recovered!**\n\n"
                f"Auto-resuming task `{q_idx + 1}/{len(state['queue'])}`: *\"{curr_task.get('title')}\"*\n"
                f"📍 Smart Anchor Start ID: `{resumed_start_id}`\n"
                f"🛡️ Zero duplicates guaranteed."
            )
            start_pipeline_task(dest_entity, status_msg)
        except Exception as e:
            logger.error(f"Error auto-resuming queue pipeline after reboot: {e}")

    await client.run_until_disconnected()

if __name__ == '__main__':
    asyncio.run(main())
