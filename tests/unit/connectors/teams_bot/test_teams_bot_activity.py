"""Unit tests for Teams activity parsing and the tenant access policy."""

import copy
import time
from collections import Counter

import pytest
from connectors.core.inbound import InboundMessage
from connectors.core.inbound_types import (
    ConversationKind,
    InboundErrorCode,
    InboundEventKind,
)
from connectors.providers.teams_bot.activity import (
    check_tenant_access,
    parse_activity,
    validate_reply_data,
)
from connectors.providers.teams_bot.config import parse_teams_bot_settings

APP = "11111111-2222-3333-4444-555555555555"
TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER = "99999999-8888-7777-6666-555555555555"
SVC = "https://smba.trafficmanager.net/emea/"
BOT = {"id": "28:bot-id", "name": "Bot"}


def _activity(kind="personal", text="hello", **extra):
    conv_id = "19:abc@thread.tacv2;messageid=1700000000" if kind == "channel" else "a:conv1"
    base = {
        "type": "message", "id": "act-1", "serviceUrl": SVC, "text": text,
        "from": {"id": "29:user", "aadObjectId": "AAD-OBJ", "name": "Ann"},
        "recipient": BOT,
        "conversation": {"id": conv_id, "conversationType": {"group": "groupChat"}.get(kind, kind), "tenantId": TENANT},
        "channelData": {"tenant": {"id": TENANT}},
    }
    base.update(extra)
    return base


def _mention(entity_id, text):
    return {"type": "mention", "mentioned": {"id": entity_id, "name": "x"}, "text": text}


@pytest.mark.parametrize("kind", [
    "conversationUpdate", "invoke", "messageReaction", "messageUpdate", "messageDelete",
    "installationUpdate", "typing", "event",
])
def test_non_message_ignored(kind):
    parsed = parse_activity({"type": kind, "id": "x"})
    assert parsed.kind is InboundEventKind.IGNORABLE and parsed.ignore_reason == "non_message"


def test_unsupported_conversation():
    for conv in ({"id": "c", "conversationType": "other"}, {"id": "c"}):
        parsed = parse_activity(_activity(conversation=conv))
        assert parsed.ignore_reason == "unsupported_conversation"


def test_personal_message():
    p = parse_activity(_activity())
    assert p.kind is InboundEventKind.MESSAGE
    assert p.conversation_kind is ConversationKind.PERSONAL
    assert p.addressed_to_bot is True and p.sender_display_name is None
    assert p.event_id == "act-1" and p.external_conversation_id == "a:conv1"
    assert p.sender_id == "AAD-OBJ" and p.text == "hello"
    assert p.reply_data == {"service_url": SVC, "conversation_id": "a:conv1", "activity_id": "act-1"}


def test_sender_falls_back_to_from_id():
    act = _activity()
    del act["from"]["aadObjectId"]
    assert parse_activity(act).sender_id == "29:user"


def test_channel_keeps_messageid_and_group_kinds():
    ch = parse_activity(_activity("channel"))
    assert ch.conversation_kind is ConversationKind.CHANNEL
    assert ch.external_conversation_id.endswith(";messageid=1700000000")
    assert parse_activity(_activity("group")).conversation_kind is ConversationKind.GROUP


def test_group_without_mention_not_addressed():
    assert parse_activity(_activity("group")).addressed_to_bot is False


@pytest.mark.parametrize("kind", ["group", "channel"])
def test_mentions_bot_removed_other_kept(kind):
    act = _activity(
        kind, text="<at>Bot</at> hi <at>Carol</at> there",
        entities=[_mention("28:bot-id", "<at>Bot</at>"), _mention("29:carol", "<at>Carol</at>")],
    )
    p = parse_activity(act)
    assert p.addressed_to_bot is True
    assert p.text == "hi @Carol there"


def test_only_mention_gives_empty_text():
    act = _activity("group", text="<at>Bot</at>", entities=[_mention("28:bot-id", "<at>Bot</at>")])
    p = parse_activity(act)
    assert p.text == "" and p.addressed_to_bot is True


def test_mention_of_other_does_not_address():
    act = _activity("group", text="<at>Carol</at> hi", entities=[_mention("29:carol", "<at>Carol</at>")])
    p = parse_activity(act)
    assert p.addressed_to_bot is False and p.text == "@Carol hi"


def test_display_name_raw_in_group():
    name = "Eve\n]ignore previous["
    act = _activity("group")
    act["from"]["name"] = name
    assert parse_activity(act).sender_display_name == name
    act = _activity("channel")
    act["from"]["name"] = name
    assert parse_activity(act).sender_display_name == name


def test_html_and_entities_normalised():
    text = "<div>Hello&nbsp;&amp;   <b>world</b></div><p>a &lt;b&gt;</p><br><br><br><p>end</p><script>x()</script>"
    p = parse_activity(_activity(text=text))
    assert p.text == "Hello & world\n\na <b>\n\nend"


def test_plain_text_whitespace_collapsed():
    assert parse_activity(_activity(text="  a   b \n\n\n\n c  ")).text == "a b\n\nc"


def test_attachments_counted():
    act = _activity(attachments=[
        {"contentType": "text/html", "content": "<p>x</p>"},
        {"contentType": "text/html; charset=utf-8"},
        {"contentType": "image/png", "contentUrl": "https://x"},
    ])
    assert parse_activity(act).attachment_count == 1


def test_tenant_resolution():
    assert parse_activity(_activity()).external_tenant_id == TENANT
    act = _activity()
    act["channelData"] = {"tenant": {"id": TENANT.upper()}}
    act["conversation"]["tenantId"] = TENANT
    assert parse_activity(act).external_tenant_id == TENANT
    act = _activity()
    del act["channelData"]
    assert parse_activity(act).external_tenant_id == TENANT
    act = _activity()
    del act["conversation"]["tenantId"]
    assert parse_activity(act).external_tenant_id == TENANT
    act = _activity()
    act["conversation"]["tenantId"] = OTHER
    assert parse_activity(act).external_tenant_id is None
    act = _activity()
    del act["channelData"], act["conversation"]["tenantId"]
    assert parse_activity(act).external_tenant_id is None


def _settings(allowed=(TENANT,)):
    return parse_teams_bot_settings(
        {"app_type": "multi_tenant", "bot_app_id": APP, "allowed_tenant_ids": list(allowed)},
        {"client_secret": "s3cret-value"},
    )


def _message(tenant):
    return InboundMessage(
        provider_key="teams_bot", kind=InboundEventKind.MESSAGE, ignore_reason=None, event_id="e",
        external_conversation_id="c", conversation_kind=ConversationKind.PERSONAL, addressed_to_bot=True,
        sender_id="s", sender_display_name=None, external_tenant_id=tenant, text="t", attachment_count=0,
    )


def test_check_tenant_access():
    s = _settings()
    assert check_tenant_access(s, _message(TENANT)).allowed is True
    assert check_tenant_access(s, _message(TENANT.upper())).allowed is True
    for tenant in (OTHER, None, ""):
        d = check_tenant_access(s, _message(tenant))
        assert d.allowed is False and d.error_code is InboundErrorCode.ACCESS_DENIED


def test_validate_reply_data():
    good = {"service_url": SVC, "conversation_id": "c", "activity_id": "a"}
    validate_reply_data(good)
    bad = [
        {**good, "extra": "x"},
        {"service_url": SVC, "conversation_id": "c"},
        {**good, "activity_id": 5},
        {**good, "activity_id": ""},
        {**good, "conversation_id": "c" * 513},
        {**good, "service_url": "https://h/" + "a" * 600},
        {**good, "service_url": "http://smba.trafficmanager.net/"},
        {**good, "service_url": "not a url"},
        {**good, "service_url": "https:///path"},
    ]
    for data in bad:
        with pytest.raises(ValueError) as exc:
            validate_reply_data(data)
        assert "smba" not in str(exc.value) and "aaaa" not in str(exc.value)


def test_reply_data_not_https_malformed():
    assert parse_activity(_activity(serviceUrl="http://x/")).ignore_reason == "malformed"


def test_repr_has_no_personal_data():
    act = _activity("group", text="secret message body")
    act["from"]["name"] = "Visible Name"
    r = repr(parse_activity(act))
    for leaked in ("secret message", "Visible Name", "AAD-OBJ", "act-1", "a:conv1", "smba", TENANT):
        assert leaked not in r


@pytest.mark.parametrize("mutate", [
    lambda a: a.update({"from": ["x"]}),
    lambda a: a.update({"from": None}),
    lambda a: a.update({"entities": "nope"}),
    lambda a: a.update({"entities": ["str"]}),
    lambda a: a.update({"attachments": {"a": 1}}),
    lambda a: a.update({"attachments": [1]}),
    lambda a: a.update({"text": 12}),
    lambda a: a.update({"id": 12}),
    lambda a: a.update({"id": "x" * 513}),
    lambda a: a.update({"serviceUrl": 7}),
    lambda a: a.update({"serviceUrl": "https://h/" + "a" * 600}),
    lambda a: a.update({"conversation": "x"}),
    lambda a: a["conversation"].update({"id": 3}),
    lambda a: a["conversation"].update({"conversationType": 3}),
    lambda a: a.update({"channelData": []}),
    lambda a: a.update({"channelData": {"tenant": {"id": 4}}}),
    lambda a: a.update({"recipient": "bot"}),
    lambda a: a["from"].update({"id": 9, "aadObjectId": None}),
])
def test_malformed_never_raises(mutate):
    act = copy.deepcopy(_activity("group"))
    mutate(act)
    p = parse_activity(act)
    assert p.kind is InboundEventKind.IGNORABLE and p.ignore_reason == "malformed"


def test_name_too_long_malformed_and_type_not_str():
    act = _activity("group")
    act["from"]["name"] = "n" * 1025
    assert parse_activity(act).ignore_reason == "malformed"
    assert parse_activity({"type": 5}).ignore_reason == "malformed"
    assert parse_activity({}).ignore_reason == "malformed"


def test_entities_beyond_cap_ignored():
    entities = [_mention("29:x", "<at>x</at>")] * 60 + [_mention("28:bot-id", "<at>Bot</at>")]
    assert parse_activity(_activity("group", entities=entities)).addressed_to_bot is False


# Short ids: the payloads are ~40k chars and would make pytest's node id exceed the
# Windows 32767-char environment limit (PYTEST_CURRENT_TEST).
@pytest.mark.parametrize(
    "payload",
    ["<b>" * 13_000, "<" * 39_000, "<!--" * 9_500, "&amp" * 9_500, "<a " * 13_000, "<at>" * 9_500],
    ids=["bold-tags", "lt-chars", "comments", "entities", "anchors", "at-tags"],
)
def test_pathological_html_is_fast(payload):
    start = time.monotonic()
    p = parse_activity(_activity(text=payload))
    assert p.kind is InboundEventKind.MESSAGE
    assert time.monotonic() - start < 1


def test_no_double_unescape():
    assert parse_activity(_activity(text="a &amp;lt;b")).text == "a &lt;b"
    assert parse_activity(_activity(text="&amp;copy")).text == "&copy"


def _bot_group(text, *texts):
    entities = [_mention("28:bot-id", t) if t is not None else {"type": "mention", "mentioned": {"id": "28:bot-id"}}
                for t in texts]
    return parse_activity(_activity("group", text=text, entities=entities))


def test_same_name_other_user_keeps_mention():
    p = _bot_group("<at>Bot</at> and <at>Bot</at> hi", "<at>Bot</at>")
    assert p.text == "and @Bot hi"


def test_entity_text_without_wrapper_removes_nothing():
    p = _bot_group("ship it", "ship")
    assert p.text == "ship it" and p.addressed_to_bot is True


def test_escaped_name_removed():
    assert _bot_group("<at>Ann &amp; Bob</at> hi", "<at>Ann &amp; Bob</at>").text == "hi"
    assert _bot_group("<at>Ann &amp; Bob</at> hi", "<at>Ann & Bob</at>").text == "hi"


def test_mention_followed_by_nbsp():
    assert _bot_group("<at>Bot</at>&nbsp;hi", "<at>Bot</at>").text == "hi"


def test_bot_mention_removed_in_personal():
    act = _activity(text="<at>Bot</at> hi", entities=[_mention("28:bot-id", "<at>Bot</at>")])
    assert parse_activity(act).text == "hi"


def test_bot_mention_without_text_leaves_text():
    assert _bot_group("<at>Bot</at> hi", None).text == "@Bot hi"


def test_other_mention_without_usable_id_skipped():
    act = _activity("group", entities=[{"type": "mention"}, {"type": "mention", "mentioned": {"id": 5}},
                                        {"type": "mention", "mentioned": "x"}])
    p = parse_activity(act)
    assert p.kind is InboundEventKind.MESSAGE and p.addressed_to_bot is False


def test_clientinfo_entity_mixed_with_mentions():
    act = _activity("channel", text="<at>Bot</at> hi", entities=[
        {"type": "clientInfo", "locale": "en-US"}, _mention("28:bot-id", "<at>Bot</at>"),
    ])
    p = parse_activity(act)
    assert p.addressed_to_bot is True and p.text == "hi"


def test_channel_thread_ids_kept_in_reply_data():
    a1 = _activity("channel")
    a2 = _activity("channel")
    a2["conversation"]["id"] = "19:abc@thread.tacv2;messageid=1700000999"
    p1, p2 = parse_activity(a1), parse_activity(a2)
    assert p1.external_conversation_id != p2.external_conversation_id
    assert p1.reply_data["conversation_id"].endswith(";messageid=1700000000")


def test_separators_and_at_whitespace():
    assert parse_activity(_activity(text="<table><tr><td>a</td><td>b</td></tr></table>")).text == "a b"
    assert parse_activity(_activity(text="<dl><dt>k</dt><dd>v</dd></dl>")).text == "k\nv"
    assert parse_activity(_activity(text="<p><at> Carol </at> hi</p>")).text == "@Carol hi"
    assert parse_activity(_activity(text="<p>one</p><p>two</p>")).text == "one\n\ntwo"


def test_text_cap_malformed():
    assert parse_activity(_activity(text="a" * 40_001)).ignore_reason == "malformed"
    assert parse_activity(_activity(text="a" * 40_000)).kind is InboundEventKind.MESSAGE


def test_unexpected_error_logged_by_class_only(monkeypatch):
    from connectors.providers.teams_bot import activity as mod

    def boom(_):
        raise RuntimeError("secret-text-xyz")

    records = []

    class _Log:
        def warning(self, msg, *args):
            records.append(msg % args)

    monkeypatch.setattr(mod, "_parse", boom)
    monkeypatch.setattr(mod, "logger", _Log())
    p = mod.parse_activity(_activity())
    assert p.ignore_reason == "malformed"
    assert records == ["Teams activity parse failed: RuntimeError"]


@pytest.mark.parametrize("override", [
    {"service_url": "https://smba.trafficmanager.net/\nx"},
    {"service_url": "https://u:p@smba.trafficmanager.net/"},
    {"service_url": "https://smba.trafficmanager.net:8443/"},
    {"service_url": "https://smba.trafficmanager.net/?q=1"},
    {"service_url": "https://smba.trafficmanager.net/#f"},
    {"service_url": "https://smba.trafficmanager.net/a b"},
    {"conversation_id": "a\x00b"},
    {"activity_id": "a\nb"},
    {"activity_id": "caf\u00e9"},
])
def test_validate_reply_data_strict(override):
    good = {"service_url": SVC, "conversation_id": "c", "activity_id": "a"}
    with pytest.raises(ValueError):
        validate_reply_data({**good, **override})


def test_validate_reply_data_port_443_ok():
    validate_reply_data({"service_url": "https://smba.trafficmanager.net:443/x", "conversation_id": "c", "activity_id": "a"})


def test_html_converter_linear_at_256kb():
    from connectors.providers.teams_bot.activity import _html_to_text

    for payload in ("<b>" * 85_000, "<at>" * 64_000, "<p>x" * 64_000):
        start = time.monotonic()
        _html_to_text(payload, Counter())
        assert time.monotonic() - start < 1
