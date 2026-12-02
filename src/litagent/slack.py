"""Slack: posting digests, and reading the channel for amendments.

No Socket Mode, no slash commands, no interactive actions -- nothing listens
between runs. The daily job posts with `chat:write`, and reads what you typed
since the last run with a history scope (see `amend.py`).
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from litagent.config import settings

logger = logging.getLogger(__name__)


@dataclass
class SlackMessage:
    ts: str
    text: str


async def fetch_new_messages(
    oldest: str, *, client: AsyncWebClient | None = None
) -> list[SlackMessage]:
    """People's top-level messages in the channel after `oldest` (a Slack ts),
    oldest first. Skips the bot's own posts and any other bot or system
    message. Needs the `groups:history` scope (`channels:history` for a public
    channel); raises `SlackApiError` without it, and the caller decides what
    that means.
    """
    client = client or AsyncWebClient(token=settings.slack_bot_token)
    bot_user_id = (await client.auth_test()).get("user_id")
    response = await client.conversations_history(
        channel=settings.slack_channel_id, oldest=oldest, limit=100
    )
    messages = [
        SlackMessage(ts=m["ts"], text=html.unescape(m["text"]))
        for m in response.get("messages", [])
        if m.get("text")
        and not m.get("bot_id")
        and not m.get("subtype")
        and m.get("user") != bot_user_id
    ]
    return sorted(messages, key=lambda m: float(m.ts))


async def post_digest(
    text: str, *, client: AsyncWebClient | None = None, thread_ts: str | None = None
) -> bool:
    """Post `text` to the configured digest channel (as a thread reply if
    `thread_ts` is given). Returns whether it succeeded.

    Never raises (section 29: "Slack posting failure should be recorded and
    retried" -- the caller records the outcome on the `runs` row rather than
    the whole pipeline failing).
    """
    client = client or AsyncWebClient(token=settings.slack_bot_token)
    try:
        await client.chat_postMessage(
            channel=settings.slack_channel_id,
            text=text,
            thread_ts=thread_ts,
            unfurl_links=False,
            unfurl_media=False,
        )
        return True
    except SlackApiError:
        logger.exception("Failed to post digest to Slack")
        return False
