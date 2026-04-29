"""Monkey-patches for the upstream :mod:`FunPayAPI` library.

The library's HTML parsers crash with ``AttributeError: 'NoneType'
object has no attribute 'text'`` whenever FunPay returns a chat
message HTML chunk that doesn't match the expected structure (e.g.
``div.message-text`` or ``div.alert.alert-with-icon.alert-info``
missing). When this happens inside the Runner's
``generate_new_message_events``, the runner retries 3 times and then
gives up on the *entire* batch of chats — so we lose ``NEW_MESSAGE``
events from healthy chats too.

We patch the private ``__parse_messages`` method to skip messages it
can't parse instead of bubbling the exception. Anything we can parse
still flows through normally.

Call :func:`apply_patches` once at import time before the first
``Account`` is instantiated.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_PATCHED = False


def apply_patches() -> None:
    global _PATCHED
    if _PATCHED:
        return
    _PATCHED = True
    _patch_parse_messages()


def _patch_parse_messages() -> None:
    """Replace ``Account.__parse_messages`` with a tolerant version.

    The upstream method calls ``parser.find(...).text`` without checking
    for ``None``. For unfamiliar message types this raises
    ``AttributeError`` and the surrounding chat-history fetch fails
    entirely. Our replacement skips problematic messages individually
    and logs them at DEBUG so we still see the rest of the chat.
    """
    try:
        from bs4 import BeautifulSoup
        from FunPayAPI import Account, types
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not patch FunPayAPI parse_messages: %s", exc)
        return

    # ``__parse_messages`` is name-mangled to ``_Account__parse_messages``.
    if not hasattr(Account, "_Account__parse_messages"):
        logger.warning(
            "Could not patch FunPayAPI: _Account__parse_messages not found "
            "(library version mismatch?)"
        )
        return

    bot_char_attr = "_Account__bot_character"

    def safe_parse_messages(
        self: Any,
        json_messages: list[dict],
        chat_id: int | str,
        interlocutor_id: int | None = None,
        interlocutor_username: str | None = None,
        from_id: int = 0,
    ) -> list[Any]:
        bot_character = getattr(self, bot_char_attr, "")
        messages: list[Any] = []
        ids = {self.id: self.username, 0: "FunPay"}
        badges: dict[int, Any] = {}
        if interlocutor_id is not None:
            ids[interlocutor_id] = interlocutor_username

        for i in json_messages:
            try:
                if i["id"] < from_id:
                    continue
                author_id = i["author"]
                parser = BeautifulSoup(i["html"], "html.parser")

                if (
                    None in [ids.get(author_id), badges.get(author_id)]
                    and (author_div := parser.find("div", {"class": "media-user-name"}))
                ):
                    if badges.get(author_id) is None:
                        badge = author_div.find("span")
                        badges[author_id] = badge.text if badge else 0
                    if ids.get(author_id) is None:
                        link = author_div.find("a")
                        if link is not None:
                            author = link.text.strip()
                            ids[author_id] = author
                            if (
                                self.chat_id_private(chat_id)
                                and author_id == interlocutor_id
                                and not interlocutor_username
                            ):
                                interlocutor_username = author
                                ids[interlocutor_id] = interlocutor_username

                image_link = None
                message_text: str | None = None
                if image_anchor := parser.find("a", {"class": "chat-img-link"}):
                    image_link = image_anchor.get("href")
                else:
                    if author_id == 0:
                        node = parser.find(
                            "div", {"class": "alert alert-with-icon alert-info"}
                        )
                    else:
                        node = parser.find("div", {"class": "message-text"})
                    if node is None:
                        # Unknown HTML shape — fall back to the raw text content
                        # of the whole bubble so we at least surface *something*.
                        message_text = parser.get_text(" ", strip=True)
                    else:
                        message_text = node.text
                        if author_id == 0:
                            message_text = message_text.strip()

                by_bot = False
                if (
                    not image_link
                    and message_text
                    and bot_character
                    and message_text.startswith(bot_character)
                ):
                    message_text = message_text.replace(bot_character, "", 1)
                    by_bot = True

                message_obj = types.Message(
                    i["id"],
                    message_text,
                    chat_id,
                    interlocutor_username,
                    None,
                    author_id,
                    i["html"],
                    image_link,
                    determine_msg_type=False,
                )
                message_obj.by_bot = by_bot
                if author_id == 0:
                    message_obj.type = message_obj.get_message_type()
                else:
                    message_obj.type = types.MessageTypes.NON_SYSTEM
                message_obj.author = ids.get(author_id)
                message_obj.badge = badges.get(author_id) or None
                if message_obj.badge == 0:
                    message_obj.badge = None
                messages.append(message_obj)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Skipping un-parseable FunPay message in chat %s: %s",
                    chat_id, exc,
                    exc_info=True,
                )
                continue
        return messages

    setattr(Account, "_Account__parse_messages", safe_parse_messages)  # noqa: B010
    logger.debug("Patched FunPayAPI.Account.__parse_messages with tolerant version")
