"""Pure parsing of Bot Framework activities and the tenant access policy of the Teams bot channel.

Everything here handles attacker-controlled (authenticated but untrusted) input: unexpected types become
``IGNORABLE("malformed")``, never an exception, and nothing about the activity is logged or echoed.
"""

import html
import re
from collections import Counter
from collections.abc import Mapping
from html.parser import HTMLParser
from urllib.parse import urlsplit

from utils.logger import get_logger

from connectors.core.inbound import InboundMessage
from connectors.core.inbound_types import (
    AccessDecision,
    ConversationKind,
    InboundErrorCode,
    InboundEventKind,
    ParsedInbound,
)
from connectors.core.messages import JsonValue
from connectors.providers.teams_bot.config import TeamsBotChannelSettings
from connectors.providers.teams_bot.constants import MAX_SERVICE_URL_LENGTH

logger = get_logger(__name__)

MAX_ID_LENGTH = 512
MAX_NAME_LENGTH = 1024
MAX_ENTITIES = 50
MAX_ATTACHMENTS = 1000
# Longest ``text`` parsed (longer -> malformed). Tag-dense HTML costs ~1.3 ms per 1000 chars in HTMLParser, so the cap
# bounds the time the event loop is blocked (~50 ms); the service applies the real, lower message cap afterwards.
MAX_TEXT_CHARS = 40_000
MAX_MENTION_TEXT = 1024
_PRINTABLE_ASCII = re.compile(r"[\x21-\x7e]+")

_KINDS = {
    "personal": ConversationKind.PERSONAL,
    "groupchat": ConversationKind.GROUP,
    "channel": ConversationKind.CHANNEL,
}
_REPLY_KEYS = frozenset({"service_url", "conversation_id", "activity_id"})
_BLOCK_TAGS = frozenset({
    "p", "div", "br", "li", "ul", "ol", "tr", "table", "blockquote", "pre",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "section", "article",
})
_SKIP_TAGS = frozenset({"script", "style"})
_CELL_TAGS = frozenset({"td", "th"})
_LINE_START_TAGS = frozenset({"dt", "dd"})  # a newline before, none after


class _Malformed(Exception):
    pass


def _ignored(reason: str) -> ParsedInbound:
    return ParsedInbound(
        kind=InboundEventKind.IGNORABLE, ignore_reason=reason, event_id=None, external_conversation_id=None,
        conversation_kind=None, addressed_to_bot=False, sender_id=None, sender_display_name=None,
        external_tenant_id=None, text=None, attachment_count=0, reply_data=None,
    )


class _TextExtractor(HTMLParser):
    """HTML to plain text: block tags become newlines, ``<at>X</at>`` becomes ``@X``, script/style dropped.

    ``bot_names`` holds the normalised names of the bot mention entities; each one removes exactly one ``<at>``
    span with that name (so another user who shares the bot's display name keeps their mention).
    """

    def __init__(self, bot_names: Counter[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._bot_names = bot_names
        self._at: list[str] | None = None

    def _close_at(self) -> None:
        if self._at is None:
            return
        inner = " ".join("".join(self._at).split())
        self._at = None
        if self._bot_names[inner] > 0:
            self._bot_names[inner] -= 1
        else:
            self.parts.append("@" + inner)

    def finish(self) -> None:
        self.close()
        self._close_at()

    def _separator(self, tag: str) -> None:
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in _CELL_TAGS:
            self.parts.append(" ")

    def _start_separator(self, tag: str) -> None:
        if tag in _LINE_START_TAGS:
            self.parts.append("\n")
        else:
            self._separator(tag)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "at":
            self._close_at()
            self._at = []
        else:
            self._start_separator(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "at":
            self._start_separator(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag == "at":
            self._close_at()
        else:
            self._separator(tag)

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._at is not None:
            self._at.append(data)
        else:
            self.parts.append(data)


def _normalize_whitespace(raw: str) -> str:
    lines: list[str] = []
    blank = False
    for line in raw.replace("\r", "\n").split("\n"):
        collapsed = " ".join(line.split())
        if collapsed:
            lines.append(collapsed)
            blank = False
        elif not blank and lines:
            lines.append("")
            blank = True
    return "\n".join(lines).strip()


def _html_to_text(raw: str, bot_names: Counter[str]) -> str:
    # An unterminated tag at the end (a "<" after the last ">") makes HTMLParser rescan the tail on every "<",
    # which is quadratic. Such a tail is plain text anyway, so escape its "<" before parsing.
    tail_start = raw.rfind(">") + 1
    if "<" in raw[tail_start:]:
        raw = raw[:tail_start] + raw[tail_start:].replace("<", "&lt;")
    extractor = _TextExtractor(bot_names)
    extractor.feed(raw)
    extractor.finish()  # the parser already decoded character references: do not unescape again
    return _normalize_whitespace("".join(extractor.parts))


def _mapping(value: object, *, required: bool = False) -> Mapping[str, JsonValue]:
    if value is None and not required:
        return {}
    if not isinstance(value, Mapping):
        raise _Malformed
    return value


def _opt_str(container: Mapping[str, JsonValue], key: str, limit: int) -> str | None:
    value = container.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise _Malformed
    return value or None


def _req_str(container: Mapping[str, JsonValue], key: str, limit: int) -> str:
    value = _opt_str(container, key, limit)
    if value is None:
        raise _Malformed
    return value


def _tenant(activity: Mapping[str, JsonValue], conversation: Mapping[str, JsonValue]) -> str | None:
    channel_data = _mapping(activity.get("channelData"))
    from_channel = _opt_str(_mapping(channel_data.get("tenant")), "id", MAX_ID_LENGTH)
    from_conversation = _opt_str(conversation, "tenantId", MAX_ID_LENGTH)
    first = from_channel.lower() if from_channel else None
    second = from_conversation.lower() if from_conversation else None
    if first and second and first != second:
        return None
    return first or second


def _bot_mention_name(entity_text: object) -> str | None:
    """Normalised name inside a ``<at>Name</at>`` entity text, or ``None`` when it is not such a wrapper."""
    if not isinstance(entity_text, str) or len(entity_text) > MAX_MENTION_TEXT:
        return None
    if not (entity_text.startswith("<at") and entity_text.endswith("</at>")):
        return None
    close = entity_text.find(">")
    inner = entity_text[close + 1:-len("</at>")]
    return " ".join(html.unescape(inner).split())


def _entities(activity: Mapping[str, JsonValue], recipient_id: str | None) -> tuple[bool, Counter[str]]:
    """Return (addressed via mention, names of the mentions of the bot)."""
    entities = activity.get("entities")
    names: Counter[str] = Counter()
    if entities is None:
        return False, names
    if not isinstance(entities, list):
        raise _Malformed
    addressed = False
    for entity in entities[:MAX_ENTITIES]:
        item = _mapping(entity, required=True)
        if item.get("type") != "mention" or recipient_id is None:
            continue
        mentioned = item.get("mentioned")
        mentioned_id = mentioned.get("id") if isinstance(mentioned, Mapping) else None
        if not isinstance(mentioned_id, str) or mentioned_id != recipient_id:
            continue  # another user, or no usable id: not a mention of the bot
        addressed = True
        name = _bot_mention_name(item.get("text"))
        if name is not None:
            names[name] += 1
    return addressed, names


def _attachment_count(activity: Mapping[str, JsonValue]) -> int:
    attachments = activity.get("attachments")
    if attachments is None:
        return 0
    if not isinstance(attachments, list):
        raise _Malformed
    count = 0
    for attachment in attachments[:MAX_ATTACHMENTS]:
        content_type = _mapping(attachment, required=True).get("contentType")
        if content_type is not None and not isinstance(content_type, str):
            raise _Malformed
        if (content_type or "").split(";", 1)[0].strip().lower() != "text/html":
            count += 1
    return count


def _text(activity: Mapping[str, JsonValue], bot_names: Counter[str]) -> str:
    raw = activity.get("text")
    if raw is None:
        return ""
    if not isinstance(raw, str) or len(raw) > MAX_TEXT_CHARS:
        raise _Malformed
    return _html_to_text(raw, bot_names)


def _parse(activity: Mapping[str, JsonValue]) -> ParsedInbound:
    activity_type = activity.get("type")
    if not isinstance(activity_type, str):
        raise _Malformed
    if activity_type != "message":
        return _ignored("non_message")
    conversation = _mapping(activity.get("conversation"), required=True)
    conversation_type = conversation.get("conversationType")
    if conversation_type is None:
        return _ignored("unsupported_conversation")
    if not isinstance(conversation_type, str):
        raise _Malformed
    kind = _KINDS.get(conversation_type.lower())
    if kind is None:
        return _ignored("unsupported_conversation")

    activity_id = _req_str(activity, "id", MAX_ID_LENGTH)
    conversation_id = _req_str(conversation, "id", MAX_ID_LENGTH)
    service_url = _req_str(activity, "serviceUrl", MAX_SERVICE_URL_LENGTH)
    sender = _mapping(activity.get("from"), required=True)
    sender_id = _opt_str(sender, "aadObjectId", MAX_ID_LENGTH) or _req_str(sender, "id", MAX_ID_LENGTH)
    display_name = None if kind is ConversationKind.PERSONAL else _opt_str(sender, "name", MAX_NAME_LENGTH)
    recipient_id = _opt_str(_mapping(activity.get("recipient")), "id", MAX_ID_LENGTH)
    mentioned, bot_names = _entities(activity, recipient_id)
    reply_data = {"service_url": service_url, "conversation_id": conversation_id, "activity_id": activity_id}
    validate_reply_data(reply_data)
    return ParsedInbound(
        kind=InboundEventKind.MESSAGE,
        ignore_reason=None,
        event_id=activity_id,
        external_conversation_id=conversation_id,
        conversation_kind=kind,
        addressed_to_bot=kind is ConversationKind.PERSONAL or mentioned,
        sender_id=sender_id,
        sender_display_name=display_name,
        external_tenant_id=_tenant(activity, conversation),
        text=_text(activity, bot_names),
        attachment_count=_attachment_count(activity),
        reply_data=reply_data,
    )


def parse_activity(activity: Mapping[str, JsonValue]) -> ParsedInbound:
    """Convert a verified Bot Framework activity into a neutral ``ParsedInbound``.

    Args:
        activity: The parsed JSON activity returned by token validation.

    Returns:
        A ``MESSAGE`` event, or ``IGNORABLE`` with reason ``non_message``, ``unsupported_conversation`` or
        ``malformed``. Never raises for bad input.
    """
    try:
        if not isinstance(activity, Mapping):
            raise _Malformed
        return _parse(activity)
    except (_Malformed, ValueError):
        return _ignored("malformed")
    except Exception as exc:  # noqa: BLE001 - never let untrusted input raise; only the class name is logged
        logger.warning("Teams activity parse failed: %s", type(exc).__name__)
        return _ignored("malformed")


def validate_reply_data(data: Mapping[str, str]) -> None:
    """Check the shape of the reply data (host allowlisting is done when sending).

    Lengths are also enforced by ``_parse``; they are repeated here because the data is restored from storage.

    Raises:
        ValueError: With a fixed message, without echoing the data.
    """
    if not isinstance(data, Mapping) or set(data) != _REPLY_KEYS:
        raise ValueError("Invalid reply data keys")
    limits = {"service_url": MAX_SERVICE_URL_LENGTH, "conversation_id": MAX_ID_LENGTH, "activity_id": MAX_ID_LENGTH}
    for key, limit in limits.items():
        value = data[key]
        if not isinstance(value, str) or not value or len(value) > limit or not _PRINTABLE_ASCII.fullmatch(value):
            raise ValueError("Invalid reply data value")
        if key != "service_url" and not value.strip("."):
            # httpx removes dot segments from the request path, which would rewrite the URL.
            raise ValueError("Invalid reply data value")
    # Shape check only: ``service_url.check_service_url`` is authoritative for what is requested.
    try:
        parts = urlsplit(data["service_url"])
        raw = data["service_url"]
        valid = (
            raw.startswith("https://")
            and parts.scheme == "https"
            and bool(parts.hostname)
            and "@" not in parts.netloc
            and parts.port in (None, 443)
            and not parts.query
            and not parts.fragment
            and "?" not in raw
            and "#" not in raw
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Invalid reply data service URL")


def check_tenant_access(settings: TeamsBotChannelSettings, message: InboundMessage) -> AccessDecision:
    """Allow only messages whose tenant is listed in ``allowed_tenant_ids`` (fail closed)."""
    tenant = message.external_tenant_id
    if isinstance(tenant, str) and tenant and tenant.lower() in settings.public_config.allowed_tenant_ids:
        return AccessDecision(True)
    return AccessDecision(False, InboundErrorCode.ACCESS_DENIED)
