"""IncomingFileMaterializer and TurnReceiveBudget."""

from __future__ import annotations

import asyncio
import base64
import errno
import logging
import os
import time
import urllib.parse
from dataclasses import replace

import httpx
import pytest
from services.a2a_client import incoming_files
from services.a2a_client.incoming_files import (
    IncomingFileMaterializer,
    TurnReceiveBudget,
)
from services.a2a_client.types import (
    A2AConnectionSpec,
    AgentCardInfo,
    AuthScheme,
    ConnectionAuth,
    RemoteFilePart,
)
from utils import ssrf_guard
from utils.a2a_client_config import get_a2a_client_config
from utils.workspace_files import write_new_file

CFG = replace(
    get_a2a_client_config(),
    receive_max_files=3,
    receive_max_file_bytes=100,
    receive_max_total_bytes=200,
)
RPC = "https://agent.example.com/rpc"
AUTH = ConnectionAuth(scheme=AuthScheme.BEARER, token="sekret")


def _spec(auth=AUTH, card_url="https://card.example.com/.well-known/agent-card.json"):
    return A2AConnectionSpec(
        connection_id=1,
        app_id=1,
        name="r",
        tool_name="remote",
        card_info=AgentCardInfo(name="r"),
        rpc_url=RPC,
        rpc_binding="JSONRPC",
        card_final_url="https://cdn.shared.example.net/card.json",
        card_url=card_url,
        auth=auth,
        verified=True,
    )


class Downloader:
    def __init__(self, responses=None, delay=0.0):
        self.responses = responses or {}
        self.calls = []
        self.delay = delay

    async def __call__(self, url, **kw):
        self.calls.append((url, kw))
        self.max_seen = max(getattr(self, "max_seen", 0), kw["max_bytes"])
        if self.delay:
            await asyncio.sleep(self.delay)
        r = self.responses.get(
            url, ssrf_guard.FetchedFile(b"data", "text/csv", None, url)
        )
        if isinstance(r, Exception):
            raise r
        if len(r.content) > kw["max_bytes"]:
            raise ssrf_guard.FetchTooLargeError("big")
        return r


def mat(
    parts,
    tmp_path,
    dl=None,
    cfg=CFG,
    budget=None,
    spec=None,
    writer=None,
    deadline_s=10.0,
    tool="remote",
):
    dl = dl or Downloader()
    m = IncomingFileMaterializer(
        cfg, downloader=dl, **({"writer": writer} if writer else {})
    )
    budget = budget or TurnReceiveBudget(cfg)
    report = asyncio.run(
        m.materialize(
            parts,
            working_dir=str(tmp_path),
            spec=spec or _spec(),
            tool_name=tool,
            budget=budget,
            deadline=time.monotonic() + deadline_s,
        )
    )
    return report, dl


def b64url(data, mime="application/pdf"):
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def test_inline_pdf_and_url_csv(tmp_path):
    parts = [
        RemoteFilePart(name="a.pdf", media_type="application/pdf", raw=b"%PDF"),
        RemoteFilePart(name="b.csv", url="https://files.example.org/b.csv"),
    ]
    report, _ = mat(parts, tmp_path)
    assert report.saved == [("a.pdf", "application/pdf", 4), ("b.csv", "text/csv", 4)]
    assert (tmp_path / "output" / "a.pdf").read_bytes() == b"%PDF"
    assert (tmp_path / "output" / "b.csv").read_bytes() == b"data"
    assert report.skipped == []


def test_data_url(tmp_path):
    report, _ = mat([RemoteFilePart(name="a.pdf", url=b64url(b"hello"))], tmp_path)
    assert report.saved == [("a.pdf", "application/pdf", 5)]


def test_data_url_non_base64_and_oversized(tmp_path):
    big = b64url(b"x" * 101)
    parts = [
        RemoteFilePart(name="p.txt", url="data:text/plain,hello"),
        RemoteFilePart(name="big.pdf", url=big),
        RemoteFilePart(
            name="huge.pdf", url="data:application/pdf;base64," + "A" * 10_000_000
        ),
    ]
    report, _ = mat(parts, tmp_path)
    assert report.skipped == [
        ("p.txt", "unsupported_scheme"),
        ("big.pdf", "too_large"),
        ("huge.pdf", "too_large"),
    ]


def test_caps_count_size_total(tmp_path):
    parts = [
        RemoteFilePart(name="big.bin", raw=b"x" * 101),
        RemoteFilePart(name="a.bin", raw=b"x" * 100),
        RemoteFilePart(name="b.bin", raw=b"x" * 90),
        RemoteFilePart(name="c.bin", raw=b"x" * 10),
        RemoteFilePart(name="d.bin", raw=b"x"),
    ]
    report, _ = mat(parts, tmp_path)
    assert [s[0] for s in report.saved] == ["a.bin", "b.bin", "c.bin"]
    assert report.skipped == [("big.bin", "too_large"), ("d.bin", "too_many")]
    cfg = replace(CFG, receive_max_files=0)
    parts = [RemoteFilePart(name=f"{i}.bin", raw=b"x" * 100) for i in range(2)] + [
        RemoteFilePart(name="z.bin", raw=b"x")
    ]
    report, _ = mat(parts, tmp_path / "other", cfg=cfg)
    assert report.skipped == [("z.bin", "total_limit")]


def test_blocked_url_others_saved(tmp_path):
    dl = Downloader(
        {"https://evil.example.org/x.pdf": ssrf_guard.SsrfBlockedError("no")}
    )
    parts = [
        RemoteFilePart(name="x.pdf", url="https://evil.example.org/x.pdf"),
        RemoteFilePart(name="ok.txt", raw=b"ok"),
    ]
    report, _ = mat(parts, tmp_path, dl)
    assert report.skipped == [("x.pdf", "blocked_destination")]
    assert [s[0] for s in report.saved] == ["ok.txt"]


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "ftp://h/x.txt", "gs://b/x.txt", "javascript:1"]
)
def test_unsupported_schemes(tmp_path, url):
    report, dl = mat([RemoteFilePart(name="x.txt", url=url)], tmp_path)
    assert report.skipped == [("x.txt", "unsupported_scheme")]
    assert dl.calls == []


@pytest.mark.parametrize(
    ("mime", "name"),
    [
        ("image/svg+xml", "a.svg"),
        ("text/html", "a.txt"),
        (None, "a.exe"),
        ("application/pdf", "x.html"),
    ],
)
def test_dangerous_types_skipped_before_download(tmp_path, mime, name):
    report, dl = mat(
        [RemoteFilePart(name=name, media_type=mime, url="https://f.example.org/a")],
        tmp_path,
    )
    assert report.skipped == [(name, "unsupported_type")]
    assert dl.calls == []


def test_dangerous_type_detected_after_download(tmp_path):
    url = "https://f.example.org/a"
    dl = Downloader(
        {url: ssrf_guard.FetchedFile(b"<html>", "text/html", "page.html", url)}
    )
    report, _ = mat(
        [RemoteFilePart(name="a.pdf", media_type="application/pdf", url=url)],
        tmp_path,
        dl,
    )
    assert report.skipped == [("a.pdf", "unsupported_type")]
    assert (
        not (tmp_path / "output").exists()
        or list((tmp_path / "output").iterdir()) == []
    )
    # also when the declared type is benign and only the response says html
    dl = Downloader({url: ssrf_guard.FetchedFile(b"<html>", "text/html", None, url)})
    report, _ = mat([RemoteFilePart(name="a.pdf", url=url)], tmp_path, dl)
    assert report.skipped == [("a.pdf", "unsupported_type")]


def _headers_for(urls, spec, tmp_path):
    cfg = replace(CFG, receive_max_files=0)
    parts = [RemoteFilePart(name=f"{i}.csv", url=u) for i, u in enumerate(urls)]
    report, dl = mat(parts, tmp_path, cfg=cfg, spec=spec)
    return {u: kw["headers"] for u, kw in dl.calls}, report


def test_credentials_only_rpc_origin(tmp_path):
    same = "https://agent.example.com/files/1.csv"
    cases_no = [
        "https://card.example.com/f.csv",  # card origin without apply_to_card_fetch
        "https://cdn.shared.example.net/f.csv",  # card_final_url origin never trusted
        "https://agent.example.com:8443/f.csv",
        "https://x.example.org/y",
    ]
    headers, _ = _headers_for([same, *cases_no], _spec(), tmp_path)
    assert headers[same] == {"Authorization": "Bearer sekret"}
    assert all(headers[u] is None for u in cases_no)


def test_card_origin_only_with_apply_to_card_fetch(tmp_path):
    auth = replace(AUTH, apply_to_card_fetch=True)
    headers, _ = _headers_for(
        ["https://card.example.com/f.csv", "https://cdn.shared.example.net/f.csv"],
        _spec(auth),
        tmp_path,
    )
    assert headers["https://card.example.com/f.csv"] == {
        "Authorization": "Bearer sekret"
    }
    assert headers["https://cdn.shared.example.net/f.csv"] is None


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://agent.example.com:443/f", True),
        ("https://AGENT.Example.COM/f", True),
        ("https://agent.example.com/f", True),
        ("https://agent.example.com./f", False),  # trailing dot: fails closed
        ("https://agent.example.com@evil.example/", False),
        ("https://evil.example\\@agent.example.com/", False),
        ("https://user:pw@agent.example.com/f", False),
        ("https://agent.example.com\\.evil.example/", False),
        ("https://agent.example.com:444/f", False),
    ],
)
def test_credential_decision_matches_connect_host(url, allowed):
    spec = _spec()
    assert incoming_files._credentials_allowed(url, spec) is allowed
    if allowed:  # the host the connection goes to is the host of the trusted origin
        assert httpx.URL(url).host == "agent.example.com"
        assert urllib.parse.urlsplit(url).hostname == "agent.example.com"


def test_http_vs_https_same_host_no_credentials(tmp_path):
    cfg = replace(
        CFG, ssrf_policy=replace(CFG.ssrf_policy, plain_http_only_for_allowlisted=False)
    )
    parts = [RemoteFilePart(name="a.csv", url="http://agent.example.com/f.csv")]
    _, dl = mat(parts, tmp_path, cfg=cfg)
    assert dl.calls[0][1]["headers"] is None


def test_query_key_only_same_origin(tmp_path):
    auth = ConnectionAuth(
        scheme=AuthScheme.API_KEY,
        api_key_location="query",
        api_key_name="key",
        api_key_value="K",
    )
    parts = [
        RemoteFilePart(name="a.csv", url="https://agent.example.com/f?a=1"),
        RemoteFilePart(name="b.csv", url="https://x.example.org/f"),
    ]
    _, dl = mat(parts, tmp_path, spec=_spec(auth))
    assert dl.calls[0][0] == "https://agent.example.com/f?a=1&key=K"
    assert dl.calls[1][0] == "https://x.example.org/f"
    assert dl.calls[1][1]["headers"] is None


def test_duplicate_traversal_and_nameless(tmp_path):
    parts = [
        RemoteFilePart(name="report.pdf", raw=b"1"),
        RemoteFilePart(name="report.pdf", raw=b"2"),
        RemoteFilePart(name="../../etc/passwd", raw=b"3"),
        RemoteFilePart(name=None, media_type="application/pdf", raw=b"4"),
        RemoteFilePart(name=".hidden", media_type="application/pdf", raw=b"5"),
    ]
    report, _ = mat(parts, tmp_path, cfg=replace(CFG, receive_max_files=0))
    names = [s[0] for s in report.saved]
    assert names == [
        "report.pdf",
        "report-2.pdf",
        "passwd",
        "a2a_remote_1.pdf",
        "a2a_remote_2.pdf",
    ]
    assert sorted(os.listdir(tmp_path / "output")) == sorted(names)


def test_slow_download_time_budget_keeps_earlier(tmp_path):
    parts = [
        RemoteFilePart(name="a.txt", raw=b"a"),
        RemoteFilePart(name="b.csv", url="https://f.example.org/b"),
        RemoteFilePart(name="c.txt", raw=b"c"),
    ]

    class Slow(Downloader):
        async def __call__(self, url, **kw):
            raise ssrf_guard.FetchTimeoutError("t")

    report, _ = mat(parts, tmp_path, Slow())
    assert [s[0] for s in report.saved] == ["a.txt", "c.txt"]
    assert report.skipped == [("b.csv", "time_budget")]
    # expired deadline
    report, _ = mat([RemoteFilePart(name="z.txt", raw=b"z")], tmp_path, deadline_s=-1)
    assert report.skipped == [("z.txt", "time_budget")]


def test_download_error_and_no_workspace(tmp_path, caplog):
    url = "https://f.example.org/b?key=SECRET"
    dl = Downloader({url: ssrf_guard.FetchStatusError(f"bad status for {url}")})
    incoming_files.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG):
            report, _ = mat([RemoteFilePart(name="b.csv", url=url)], tmp_path, dl)
    finally:
        incoming_files.logger.removeHandler(caplog.handler)
    assert report.skipped == [("b.csv", "download_failed")]
    assert "SECRET" not in caplog.text and "b.csv" not in caplog.text
    m = IncomingFileMaterializer(CFG, downloader=Downloader())
    r = asyncio.run(
        m.materialize(
            [RemoteFilePart(name="a", raw=b"1")],
            working_dir=None,
            spec=_spec(),
            tool_name="t",
            budget=TurnReceiveBudget(CFG),
            deadline=time.monotonic() + 5,
        )
    )
    assert r.skipped == [("a", "no_workspace")]


def test_display_name_sanitized(tmp_path):
    name = "a\x00\x1b[31m" + "n" * 300 + ".exe"
    report, _ = mat([RemoteFilePart(name=name, raw=b"x")], tmp_path)
    ((shown, reason),) = report.skipped
    assert reason == "unsupported_type"
    assert len(shown) <= 100 and "\x00" not in shown and "\x1b" not in shown


def test_fs_error_logged_once_by_errno_name(tmp_path, caplog):
    def bad_writer(out, name, data, **kw):
        raise OSError(errno.ENOSPC, "no space for secret-name.txt")

    incoming_files.logger.addHandler(caplog.handler)
    budget = TurnReceiveBudget(CFG)
    try:
        with caplog.at_level(logging.DEBUG):
            report, _ = mat(
                [
                    RemoteFilePart(name="secret-name.txt", raw=b"1"),
                    RemoteFilePart(name="o.txt", raw=b"2"),
                ],
                tmp_path,
                writer=bad_writer,
                budget=budget,
            )
    finally:
        incoming_files.logger.removeHandler(caplog.handler)
    assert [r for _, r in report.skipped] == ["write_failed", "write_failed"]
    assert caplog.text.count("ENOSPC") == 1
    assert "secret-name" not in caplog.text
    # failed writes give their slot and bytes back
    assert budget.reserve_slot()


def test_link_fallback_logged_once(tmp_path, monkeypatch, caplog):
    def no_link(*a, **k):
        raise OSError(errno.EPERM, "nope")

    monkeypatch.setattr(os, "link", no_link)
    incoming_files.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG):
            report, _ = mat(
                [
                    RemoteFilePart(name="sec1.txt", raw=b"1"),
                    RemoteFilePart(name="sec2.txt", raw=b"2"),
                ],
                tmp_path,
                writer=write_new_file,
            )
    finally:
        incoming_files.logger.removeHandler(caplog.handler)
    assert len(report.saved) == 2
    assert caplog.text.count("EPERM") == 1 and "sec1" not in caplog.text


def test_shared_budget_concurrent_never_exceeds_caps(tmp_path):
    cfg = replace(
        CFG,
        receive_max_files=4,
        receive_max_file_bytes=100,
        receive_max_total_bytes=250,
    )
    budget = TurnReceiveBudget(cfg)
    dl = Downloader(delay=0.01)
    urls = [f"https://f.example.org/{i}" for i in range(6)]
    for u in urls:
        dl.responses[u] = ssrf_guard.FetchedFile(b"x" * 90, "text/csv", None, u)

    async def go():
        outs = []
        for k in range(2):
            d = tmp_path / f"w{k}"
            d.mkdir()
            m = IncomingFileMaterializer(cfg, downloader=dl)
            outs.append(
                m.materialize(
                    [
                        RemoteFilePart(name=f"{k}-{i}.csv", url=urls[i])
                        for i in range(3)
                    ],
                    working_dir=str(d),
                    spec=_spec(),
                    tool_name="t",
                    budget=budget,
                    deadline=time.monotonic() + 10,
                )
            )
        return await asyncio.gather(*outs)

    reports = asyncio.run(go())
    saved = [s for r in reports for s in r.saved]
    assert len(saved) <= 4 and sum(s[2] for s in saved) <= 250
    assert {r for rep in reports for _, r in rep.skipped} <= {
        "too_many",
        "total_limit",
        "too_large",
    }


def test_three_concurrent_small_downloads_succeed_with_default_caps(tmp_path):
    cfg = get_a2a_client_config()
    budget = TurnReceiveBudget(cfg)
    dl = Downloader(delay=0.01)

    async def go():
        ms = []
        for k in range(3):
            d = tmp_path / f"w{k}"
            d.mkdir()
            ms.append(
                IncomingFileMaterializer(cfg, downloader=dl).materialize(
                    [RemoteFilePart(name=f"{k}.csv", url=f"https://f.example.org/{k}")],
                    working_dir=str(d),
                    spec=_spec(),
                    tool_name="t",
                    budget=budget,
                    deadline=time.monotonic() + 10,
                )
            )
        return await asyncio.gather(*ms)

    reports = asyncio.run(go())
    assert [len(r.saved) for r in reports] == [1, 1, 1]
    assert budget.bytes_in_use == 12


def test_cancel_mid_download_returns_counters_to_zero(tmp_path):
    budget = TurnReceiveBudget(CFG)

    class Hang(Downloader):
        async def __call__(self, url, **kw):
            await asyncio.sleep(60)

    async def go():
        m = IncomingFileMaterializer(CFG, downloader=Hang())
        task = asyncio.ensure_future(
            m.materialize(
                [RemoteFilePart(name="a.csv", url="https://f.example.org/a")],
                working_dir=str(tmp_path),
                spec=_spec(),
                tool_name="t",
                budget=budget,
                deadline=time.monotonic() + 30,
            )
        )
        await asyncio.sleep(0.05)
        assert budget.files_in_use == 1 and budget.bytes_in_use > 0
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert (budget.files_in_use, budget.bytes_in_use) == (0, 0)


def test_cancel_during_write_keeps_written_file_accounted(tmp_path):
    import threading

    budget = TurnReceiveBudget(CFG)
    started, release = threading.Event(), threading.Event()

    def slow_writer(out, name, data, **kw):
        started.set()
        release.wait(5)
        return write_new_file(out, name, data)

    async def go():
        m = IncomingFileMaterializer(CFG, downloader=Downloader(), writer=slow_writer)
        task = asyncio.ensure_future(
            m.materialize(
                [RemoteFilePart(name="a.txt", raw=b"abc")],
                working_dir=str(tmp_path),
                spec=_spec(),
                tool_name="t",
                budget=budget,
                deadline=time.monotonic() + 30,
            )
        )
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        asyncio.get_running_loop().call_later(0.05, release.set)
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert (tmp_path / "output" / "a.txt").read_bytes() == b"abc"
    assert (budget.files_in_use, budget.bytes_in_use) == (1, 3)


def test_data_url_rejects_percent_and_checks_own_mime(tmp_path):
    parts = [
        RemoteFilePart(name="a.pdf", url="data:application/pdf;base64,aGVs%62G8="),
        RemoteFilePart(
            name="b.pdf",
            media_type="application/pdf",
            url=b64url(b"<svg/>", "image/svg+xml"),
        ),
        RemoteFilePart(name="c.pdf", url="data:application/pdf;base64,aGVs bG8="),
        RemoteFilePart(name="d.pdf", url="data:application/pdf;base64,@@@@"),
    ]
    report, _ = mat(parts, tmp_path, cfg=replace(CFG, receive_max_files=0))
    assert report.skipped == [
        ("a.pdf", "download_failed"),
        ("b.pdf", "unsupported_type"),
        ("d.pdf", "download_failed"),
    ]
    assert report.saved == [("c.pdf", "application/pdf", 5)]


@pytest.mark.parametrize(
    "name",
    [
        "re" + chr(0x202E) + "port.pdf",
        "a" + chr(0xE0041) + ".pdf",
        "a\x00b.pdf",
        "a" + chr(0x2028) + "b.pdf",
    ],
)
def test_names_with_format_controls_fall_back_to_generated(tmp_path, name):
    report, _ = mat(
        [RemoteFilePart(name=name, media_type="application/pdf", raw=b"1")], tmp_path
    )
    assert report.saved == [("a2a_remote_1.pdf", "application/pdf", 1)]


def test_write_error_not_hidden_by_link_fallback_log(tmp_path, caplog):
    def writer(out, name, data, on_link_fallback=None):
        if name == "a.txt":
            on_link_fallback("EPERM")
            return name
        raise OSError(errno.ENOSPC, "x")

    incoming_files.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.DEBUG):
            report, _ = mat(
                [
                    RemoteFilePart(name="a.txt", raw=b"1"),
                    RemoteFilePart(name="b.txt", raw=b"2"),
                ],
                tmp_path,
                writer=writer,
            )
    finally:
        incoming_files.logger.removeHandler(caplog.handler)
    assert "EPERM" in caplog.text and "ENOSPC" in caplog.text
    assert report.skipped == [("b.txt", "write_failed")]


def test_reserve_up_to_waits_then_times_out():
    cfg = replace(CFG, receive_max_total_bytes=100)
    budget = TurnReceiveBudget(cfg)

    async def go():
        assert await budget.reserve_up_to(100, time.monotonic() + 1) == 100
        assert await budget.reserve_up_to(100, time.monotonic() + 0.05) is None
        waiter = asyncio.ensure_future(budget.reserve_up_to(100, time.monotonic() + 5))
        await asyncio.sleep(0.01)
        budget.settle(100, 10)
        return await waiter

    assert asyncio.run(go()) == 90


def test_inline_part_waits_for_pending_downloads(tmp_path):
    cfg = replace(
        CFG,
        receive_max_files=0,
        receive_max_file_bytes=100,
        receive_max_total_bytes=200,
    )
    budget = TurnReceiveBudget(cfg)
    dl = Downloader(delay=0.05)

    async def go():
        calls = []
        for k in range(2):
            d = tmp_path / f"u{k}"
            d.mkdir()
            calls.append(
                IncomingFileMaterializer(cfg, downloader=dl).materialize(
                    [RemoteFilePart(name=f"{k}.csv", url=f"https://f.example.org/{k}")],
                    working_dir=str(d),
                    spec=_spec(),
                    tool_name="t",
                    budget=budget,
                    deadline=time.monotonic() + 10,
                )
            )
        d = tmp_path / "inline"
        d.mkdir()

        async def inline():
            await asyncio.sleep(0.01)  # both downloads hold 100 each by now
            return await IncomingFileMaterializer(cfg, downloader=dl).materialize(
                [RemoteFilePart(name="i.txt", raw=b"x" * 50)],
                working_dir=str(d),
                spec=_spec(),
                tool_name="t",
                budget=budget,
                deadline=time.monotonic() + 10,
            )

        return await asyncio.gather(*calls, inline())

    reports = asyncio.run(go())
    assert [len(r.saved) for r in reports] == [1, 1, 1]
    assert all(not r.skipped for r in reports)
    assert budget.bytes_in_use == 4 + 4 + 50


def test_reserve_exact_total_limit_and_timeout():
    cfg = replace(CFG, receive_max_total_bytes=100)
    budget = TurnReceiveBudget(cfg)

    async def go():
        assert await budget.reserve_exact(100, time.monotonic() + 1) is True
        assert (
            await budget.reserve_exact(1, time.monotonic() + 1) is False
        )  # nothing pending
        granted = await budget.reserve_up_to(1, time.monotonic() + 1)
        assert granted == 0
        budget.release_bytes(100)
        g = await budget.reserve_up_to(100, time.monotonic() + 1)
        assert (
            await budget.reserve_exact(1, time.monotonic() + 0.05) is None
        )  # pending, deadline passes
        budget.abort(g)

    asyncio.run(go())


def test_downloader_overshooting_max_bytes_is_refused(tmp_path):
    url = "https://f.example.org/big"

    class Overshoot(Downloader):
        async def __call__(self, url, **kw):
            return ssrf_guard.FetchedFile(
                b"x" * (kw["max_bytes"] + 1), "text/csv", None, url
            )

    budget = TurnReceiveBudget(CFG)
    report, _ = mat(
        [RemoteFilePart(name="b.csv", url=url)], tmp_path, Overshoot(), budget=budget
    )
    assert report.skipped == [("b.csv", "too_large")]
    assert (budget.files_in_use, budget.bytes_in_use) == (0, 0)


def test_double_cancel_during_write_keeps_accounting(tmp_path):
    import threading

    budget = TurnReceiveBudget(CFG)
    started, release = threading.Event(), threading.Event()

    def slow_writer(out, name, data, **kw):
        started.set()
        release.wait(5)
        return write_new_file(out, name, data)

    async def go():
        m = IncomingFileMaterializer(CFG, downloader=Downloader(), writer=slow_writer)
        task = asyncio.ensure_future(
            m.materialize(
                [RemoteFilePart(name="a.txt", raw=b"abc")],
                working_dir=str(tmp_path),
                spec=_spec(),
                tool_name="t",
                budget=budget,
                deadline=time.monotonic() + 30,
            )
        )
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert (budget.files_in_use, budget.bytes_in_use) == (1, 3)


def test_data_url_size_checked_after_whitespace_strip(tmp_path):
    ok = "data:application/pdf;base64," + base64.b64encode(b"x" * 100).decode()
    padded = ok.replace("eHh4", "eHh4 \n", 1)  # a few blanks: loose pre-check passes
    spaced = "data:application/pdf;base64," + base64.b64encode(b"x" * 101).decode()
    spaced = spaced[:30] + " " * 3 + spaced[30:]
    report, _ = mat(
        [
            RemoteFilePart(name="a.pdf", url=padded),
            RemoteFilePart(name="b.pdf", url=spaced),
        ],
        tmp_path,
        cfg=replace(CFG, receive_max_files=0),
    )
    assert report.saved == [("a.pdf", "application/pdf", 100)]
    assert report.skipped == [("b.pdf", "too_large")]
