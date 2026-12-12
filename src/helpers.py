"""Shared helper functions for configuration, chat settings and bot messages."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import yaml
from pyrogram import Client
from pyrogram.types import Chat, Message

from src.logging import get_logger

logger = get_logger(__name__)

# Serializes writes to chats.json so concurrent commands (or threads spawned via
# asyncio.to_thread) can never interleave and corrupt the file.
_CHATS_FILE_LOCK = threading.Lock()
_BOT_CONFIG_FILE_LOCK = threading.Lock()

type YamlConfig = dict[str, Any]
type ChatConfigValue = str | int | bool | None
type ChatConfig = dict[str, ChatConfigValue]
type ChatSettings = dict[str, ChatConfig]

SCHEDULED_RESPONSE_DELETE_DELAY_SECONDS = 30
SCHEDULED_RESPONSE_DELETE_NOTICE = f"(AutoDelete in {SCHEDULED_RESPONSE_DELETE_DELAY_SECONDS}s)\n\n"

# Configuration file paths (absolute paths relative to project root)
PROJECT_ROOT = Path(__file__).parent.parent
BOT_CONFIG_FILE = PROJECT_ROOT / "config.yaml"
CHATS_FILE = PROJECT_ROOT / "chats.json"
LEGACY_CHAT_SETTINGS_FILE = PROJECT_ROOT / "chat_settings.json"

# Default configuration values for each chat
# These can be overridden per chat in the chats.json file
CONFIG_DEFAULTS: ChatConfig = {
    "transcription": 1,  # Global transcription switch for the chat
    "transcription_in": 1,  # Transcribe incoming voice messages
    "transcription_out": 1,  # Transcribe outgoing voice messages
    "rephrasing": 1,  # Rephrase transcriptions for better readability
    "markdown_output": 0,  # Send original + rephrased text in one Markdown file
    "rephrase_debounce": 0,  # Collect a sender's consecutive voices and rephrase them together
    "rephrase_debounce_out": 0,  # Also collect your own voices (0 = incoming voices only)
    "delete_outgoing_voice": 0,  # Delete outgoing voice messages after transcription
    "delete_incoming_voice": 0,  # Delete incoming voice messages after transcription
    "rephrase_prompt_in": "",  # Custom rephrasing prompt for incoming messages (empty = use default)
    "rephrase_prompt_out": "",  # Custom rephrasing prompt for outgoing messages (empty = use default)
    "rephrase_template_in": "",  # Key of a prompts.templates entry for incoming messages (empty = none)
    "rephrase_template_out": "",  # Key of a prompts.templates entry for outgoing messages (empty = none)
}


def _as_bool(value: object, default: bool) -> bool:
    """Coerce a YAML/env-style value into a boolean.

    Args:
        value: Raw value to interpret (bool, number, or string).
        default: Fallback for None, empty, or unrecognised values.

    Returns:
        The parsed boolean value.
    """
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return default
    if isinstance(value, int | float):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return default


def debounce_scope(chat_config: ChatConfig) -> str:
    """Return which voices are collected before rephrasing: ``off``, ``in`` or ``both``.

    Your own voices are only collected on request: Telegram never reports your
    own recording status, so they can only wait for the next message or ``/go``.
    """
    if not chat_config.get("rephrase_debounce", 0):
        return "off"
    return "both" if chat_config.get("rephrase_debounce_out", 0) else "in"


def new_chat_transcription_default(chat_id: str) -> int:
    """Return the default master switch for an unstored private chat or group."""
    is_group = int(chat_id) < 0
    key = "transcription_enabled_new_groups" if is_group else "transcription_enabled_new_chats"
    default = not is_group
    return int(_as_bool(get_bot_config_value([key], default=default), default=default))


def set_new_chat_transcription_default(key: str, enabled: bool) -> bool:
    """Change one top-level default in config.yaml without reformatting the file."""
    if key not in {"transcription_enabled_new_chats", "transcription_enabled_new_groups"}:
        return False
    try:
        with _BOT_CONFIG_FILE_LOCK:
            with open(BOT_CONFIG_FILE, encoding="utf-8", newline="") as source:
                original = source.read()
            newline = "\r\n" if "\r\n" in original else "\n"
            pattern = re.compile(rf"^({re.escape(key)}:[ \t]*)([^#\r\n]*?)([ \t]*(?:#[^\r\n]*)?)(?=\r?$)", re.MULTILINE)
            matches = list(pattern.finditer(original))
            if len(matches) > 1:
                raise ValueError(f"Duplicate {key} in config.yaml")
            value = "true" if enabled else "false"
            if matches:
                match = matches[0]
                updated = original[: match.start()] + match.group(1) + value + match.group(3) + original[match.end() :]
            else:
                updated = (
                    original
                    + ("" if not original or original.endswith(("\n", "\r")) else newline)
                    + f"{key}: {value}{newline}"
                )
            if updated == original:
                return True
            fd, tmp_name = tempfile.mkstemp(dir=str(BOT_CONFIG_FILE.parent), prefix=".config.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as target:
                    os.chmod(tmp_name, stat.S_IMODE(BOT_CONFIG_FILE.stat().st_mode))
                    target.write(updated)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(tmp_name, BOT_CONFIG_FILE)
            except BaseException:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
                raise
        return True
    except Exception:
        logger.exception("Could not update %s in config.yaml", key)
        return False


def migrate_legacy_chat_settings_file() -> None:
    """Move legacy chat settings storage to the current ``chats.json`` filename.

    Older versions used ``chat_settings.json``. If the new file already exists,
    no migration is attempted so existing settings are never overwritten.
    """
    if CHATS_FILE.exists() or not LEGACY_CHAT_SETTINGS_FILE.exists():
        return

    LEGACY_CHAT_SETTINGS_FILE.replace(CHATS_FILE)
    logger.info(
        "Moved legacy chat storage file from %s to %s",
        LEGACY_CHAT_SETTINGS_FILE,
        CHATS_FILE,
    )


def get_chat_info(chat: Chat) -> str:
    """Get a formatted string with chat ID and name for logging.

    Args:
        chat: The Pyrogram chat object to describe.

    Returns:
        A stable human-readable label containing chat ID and chat name.
    """
    chat_id = str(chat.id)
    chat_name = getattr(chat, "first_name", None) or getattr(chat, "title", None) or "Unknown"
    return f"Chat {chat_id} ({chat_name})"


def load_bot_config() -> YamlConfig:
    """Load bot configuration from YAML file.

    Returns:
        The parsed YAML mapping, or an empty dict if the file is missing or
        cannot be parsed.
    """
    if BOT_CONFIG_FILE.exists():
        try:
            with open(BOT_CONFIG_FILE, encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            logger.error(f"Error loading bot config: {e}")
            return {}
    return {}


def get_config_value(
    config: YamlConfig,
    keys: str | list[str],
    default: Any = None,
) -> Any:
    """Read a nested value from a parsed YAML configuration mapping.

    Args:
        config: The parsed configuration mapping to traverse.
        keys: A single key or ordered list of keys representing the path.
        default: Value returned when the key path is missing.

    Returns:
        The value at the specified key path, or ``default`` if any segment is
        missing.
    """
    if isinstance(keys, str):
        keys = [keys]

    current: Any = config
    for key in keys:
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return default

    return current


def get_bot_config_value(keys: str | list[str], default: Any = None) -> Any:
    """Get a value from ``config.yaml`` using a key path.

    Args:
        keys: A single key or ordered list of keys representing the path.
        default: Value returned when the key path is missing.

    Returns:
        The value at the specified key path, or ``default`` if any segment is
        missing.
    """
    return get_config_value(load_bot_config(), keys, default)


def save_bot_config(config: YamlConfig) -> bool:
    """Save bot configuration to YAML file.

    Args:
        config: The configuration dictionary to save.

    Returns:
        True if the file was written successfully, otherwise False.
    """
    try:
        with open(BOT_CONFIG_FILE, "w", encoding="utf-8") as f:
            yaml.dump(config, f, default_flow_style=False, allow_unicode=True, indent=2)
        logger.info("Bot configuration saved successfully")
        return True
    except Exception as e:
        logger.error(f"Error saving bot config: {e}")
        return False


def load_chat_settings() -> ChatSettings:
    """Load chat settings from ``chats.json``.

    Returns:
        The chat settings mapping, or an empty dict if the file is missing or
        invalid.
    """
    logger.info("Loading chat settings")
    migrate_legacy_chat_settings_file()
    if not CHATS_FILE.exists():
        logger.info("Chat settings file not found, creating new one")
        save_chat_settings({})
    try:
        with open(CHATS_FILE, encoding="utf-8") as f:
            config = json.load(f)
            logger.info(f"Loaded chat settings with {len(config)} chat entries")
            return cast(ChatSettings, config)
    except (json.JSONDecodeError, FileNotFoundError) as e:
        logger.error(f"Error loading chat settings: {e}")
        # If there's an error reading the config, return empty dict
        return {}


def save_chat_settings(config: ChatSettings) -> bool:
    """Save chat settings to ``chats.json``.

    Args:
        config: The chat settings dictionary to write.

    Returns:
        True if the file was written successfully, otherwise False.
    """
    try:
        logger.info(f"Saving chat settings with {len(config)} chat entries")
        # Serialize the whole read-backup-write so two callers cannot interleave.
        with _CHATS_FILE_LOCK:
            migrate_legacy_chat_settings_file()
            # Create backup of existing config
            if CHATS_FILE.exists():
                backup_path = CHATS_FILE.with_suffix(".json.backup")
                with open(CHATS_FILE, encoding="utf-8") as src, open(backup_path, "w", encoding="utf-8") as dst:
                    dst.write(src.read())
                logger.info("Backup of chat settings file created")

            # Write to a temp file in the same directory, then atomically replace
            # the target so a crash mid-write can never leave a half-written file.
            fd, tmp_name = tempfile.mkstemp(dir=str(CHATS_FILE.parent), prefix=".chats.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(config, f, indent=4, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, CHATS_FILE)
            except BaseException:
                # Never leave a stray temp file behind on failure.
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
                raise
        logger.info("Chat settings saved successfully")
        return True
    except Exception as e:
        logger.error(f"Error saving chat settings: {e}", exc_info=True)
        return False


def ensure_chat_config(chat_id: str, chatname: str = "") -> ChatSettings:
    """Ensure a configuration block exists for ``chat_id``.

    This function checks if a configuration exists for the given chat_id. If not,
    it creates a new configuration with default values. It also updates the chat
    name if provided.

    Args:
        chat_id: The chat ID to ensure configuration for.
        chatname: Optional chat display name stored when the chat is first seen.

    Returns:
        The full chat settings mapping, including the ensured chat entry.
    """
    logger.info(f"Ensuring chat config for chat {chat_id}")
    config = load_chat_settings()
    changed = False

    is_new_chat = chat_id not in config
    if is_new_chat:
        logger.info(f"Creating new config for chat {chat_id}")
        config[chat_id] = {}
        changed = True

    for key, val in CONFIG_DEFAULTS.items():
        if key not in config[chat_id]:
            # Brand-new chats honour the configurable transcription default.
            config[chat_id][key] = (
                new_chat_transcription_default(chat_id) if (key == "transcription" and is_new_chat) else val
            )
            changed = True

    if chatname and "chatname" not in config[chat_id]:
        config[chat_id]["chatname"] = chatname
        changed = True

    if not changed:
        logger.info(f"Chat config already up to date for chat {chat_id}")
        return config

    if save_chat_settings(config):
        logger.info(f"Chat config ensured for chat {chat_id}")
        return config

    logger.warning(f"Failed to save config for chat {chat_id}")
    return config


def get_chat_config(chat_id: str, settings: ChatSettings | None = None) -> ChatConfig:
    """Get the configuration for a specific chat with defaults applied.

    This function retrieves the configuration for a specific chat, applying
    default values for any missing keys.

    Args:
        chat_id: The chat ID to get configuration for.
        settings: Already-loaded chat settings; read from disk when omitted.

    Returns:
        The chat-specific settings dictionary with runtime defaults filled in
        (a copy — changes are not written back).
    """
    logger.info(f"Getting chat config for chat {chat_id}")
    config = load_chat_settings() if settings is None else settings
    is_new_chat = chat_id not in config
    chat_config = dict(config.get(chat_id, {}))

    # Apply defaults for any missing keys
    for key, val in CONFIG_DEFAULTS.items():
        if key not in chat_config:
            # Brand-new chats honour the configurable transcription default.
            chat_config[key] = (
                new_chat_transcription_default(chat_id) if (key == "transcription" and is_new_chat) else val
            )

    logger.info(f"Returning chat config with {len(chat_config)} settings for chat {chat_id}")
    return chat_config


def list_chat_configs() -> ChatSettings:
    """Return every stored chat entry with runtime defaults applied.

    Returns:
        A mapping of chat ID to its settings. Entries are copies; edit them
        through :func:`update_chat_config` so they are persisted.
    """
    stored = load_chat_settings()
    return {chat_id: get_chat_config(chat_id, stored) for chat_id in stored}


def update_chat_config(chat_id: str, changes: ChatConfig, chatname: str = "") -> ChatConfig | None:
    """Persist a set of setting changes for one chat, creating the entry if needed.

    Args:
        chat_id: The chat ID (JSON key) to update.
        changes: Setting keys and their new values.
        chatname: Optional display name stored when the chat is first seen.

    Returns:
        The chat's updated settings, or None when saving failed.
    """
    config = ensure_chat_config(chat_id, chatname)
    config[chat_id].update(changes)
    if not save_chat_settings(config):
        return None
    return config[chat_id]


def delete_chat_config(chat_id: str) -> bool:
    """Remove a chat entry from ``chats.json``.

    Args:
        chat_id: The chat ID (JSON key) to remove.

    Returns:
        True when the entry existed and the file was written, otherwise False.
    """
    config = load_chat_settings()
    if chat_id not in config:
        return False
    del config[chat_id]
    return save_chat_settings(config)


def _is_scheduled_message(message: Message) -> bool:
    """Return True for messages still sitting in Telegram's scheduled queue.

    Args:
        message: The Pyrogram message to inspect.

    Returns:
        True if the message is a scheduled (not yet sent) message.
    """
    return bool(getattr(message, "scheduled", False))


def _format_scheduled_response_text(text: str) -> str:
    """Prefix a covert scheduled reply with the auto-delete notice.

    Args:
        text: The reply text to send.

    Returns:
        The text with the auto-delete notice prepended (idempotent).
    """
    if text.startswith(SCHEDULED_RESPONSE_DELETE_NOTICE):
        return text

    return SCHEDULED_RESPONSE_DELETE_NOTICE + text


async def send_and_delete_message(client: Client, message: Message, text: str, delay: float) -> None:
    """Sends a reply, waits for a delay, and then deletes both messages.

    Has two modes:
    - Normal: reply in chat, wait, delete reply + original (visible to chat partner).
    - Covert (when ``message.scheduled`` is True): send the answer as a scheduled
      message in the same chat so it shows up only in the user's scheduled-messages
      view. Remove the original command immediately, before sending the answer,
      so a near-due command cannot fire during the display delay.

    Args:
        client: The Pyrogram client used to send the covert scheduled reply.
        message: The original message to reply to.
        text: The text to send in the reply.
        delay: The delay in seconds before deleting the messages. Scheduled-message
            replies intentionally use SCHEDULED_RESPONSE_DELETE_DELAY_SECONDS instead.
    """
    try:
        if _is_scheduled_message(message):
            delete_delay = SCHEDULED_RESPONSE_DELETE_DELAY_SECONDS
            response_text = _format_scheduled_response_text(text)
            # Moving only the answer's date cannot stop the original firing.
            if await message.delete() is False:
                raise RuntimeError("Scheduled command could not be deleted")
            # Keep the requested date only when there is time to clean up.
            schedule_date = message.date
            now = (
                datetime.now(schedule_date.tzinfo)
                if schedule_date and schedule_date.tzinfo and schedule_date.utcoffset() is not None
                else datetime.now()
            )
            safe_fallback = now + timedelta(days=30)
            schedule_date = schedule_date or safe_fallback
            if schedule_date <= now + timedelta(seconds=delete_delay + 10):
                # Too close to fire safely before our delete - push it out.
                schedule_date = safe_fallback
            logger.info("Sending covert scheduled reply (delay=%s) in chat %s", delete_delay, message.chat.id)
            status_message = await client.send_message(
                chat_id=message.chat.id,
                text=response_text,
                schedule_date=schedule_date,
            )
            try:
                await asyncio.sleep(delete_delay)
            finally:
                await status_message.delete()
            logger.info("Covert scheduled reply sent and cleaned up")
        else:
            logger.info(f"Sending message with delay {delay}")
            status_message = await message.reply_text(text)
            await asyncio.sleep(delay)
            await status_message.delete()
            await message.delete()
            logger.info("Message sent and deleted successfully")
    except Exception as e:
        logger.error(f"Error in send_and_delete_message: {e}", exc_info=True)
