"""QQWebClient._post 与 pd.qq.com 线面的契约（2026-12-27 实证）。

EdgeOne WAF 对 urllib 默认 UA 返回 200 + text/html JS 挑战页；_post 原先只捕获
HTTPError/URLError，挑战页绕过重试直接抛裸 JSONDecodeError；错误信封 retcode 不被
识别，10006 登录态非法被静默当空页。本套件经真实 __init__ 路径装配（build_opener
打桩）守住这三条，零网络。
"""

from __future__ import annotations

import io
import json
import logging
import urllib.request
from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import Final

import pytest

from src.web_scraper import client as client_module
from src.web_scraper.client import QQWebClient

GUILD: Final = "1000000000000001"
GUILD_PAGE: Final = b"<html>guild page</html>"
CHALLENGE_HTML: Final = (
    b"<!DOCTYPE html><html><body><script>window._x = function (){return new Date()};"
)
FEEDS_PAGE: Final = json.dumps(
    {"message": "", "data": {"vecFeed": [{"id": "B_1"}], "feedAttchInfo": "", "isFinish": False}}
).encode("utf-8")
ITEM_GONE_ENVELOPE: Final = json.dumps(
    {
        "retcode": 10014,
        "message": "[backend] 呀来晚了，数据已被删除",
        "error": {"message": "[backend] 呀来晚了，数据已被删除", "code": 10014},
    }
).encode("utf-8")


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def make_client(monkeypatch: pytest.MonkeyPatch) -> Callable[[Sequence[bytes]], SimpleNamespace]:
    """make_client(post_bodies) -> namespace(client, gets, posts, sleeps)。

    真实 __init__ 装配，opener 为记录型假件；post_bodies 依次作 POST 响应体（最后一个
    重复），sleep 只记录请求的退避秒数、不等待。
    """
    gets: list[urllib.request.Request] = []
    posts: list[urllib.request.Request] = []
    sleeps: list[float] = []
    monkeypatch.setattr(client_module, "time", SimpleNamespace(sleep=sleeps.append))

    def _make(post_bodies: Sequence[bytes]) -> SimpleNamespace:
        queue = [GUILD_PAGE, *post_bodies]

        def _open(req: urllib.request.Request, timeout: float | None = None) -> _Resp:
            (posts if req.get_method() == "POST" else gets).append(req)
            return _Resp(queue.pop(0) if len(queue) > 1 else queue[0])

        class _Opener:
            open = staticmethod(_open)

        monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: _Opener())
        client = QQWebClient(GUILD, "Takagi3channel")
        return SimpleNamespace(client=client, gets=gets, posts=posts, sleeps=sleeps)

    return _make


def test_post_carries_same_browser_user_agent_as_session_get(make_client):
    """MD-162：GET 种 cookie 与每个 POST 携带同一 Mozilla UA；成功信封不计 gateway_rejects。"""
    h = make_client([FEEDS_PAGE])
    h.client.get_feeds()

    get_ua = h.gets[0].get_header("User-agent")
    post_ua = h.posts[0].get_header("User-agent")
    assert post_ua == get_ua
    assert post_ua is not None and post_ua.startswith("Mozilla/")
    assert h.client.gateway_rejects == 0


def test_non_json_200_body_is_retried_then_raised(make_client, caplog):
    """MD-163：200 + 挑战页 → 3 次尝试、退避 1s/2s、逐次 WARNING 含响应体片段 → 耗尽后 re-raise。"""
    h = make_client([CHALLENGE_HTML])
    with caplog.at_level(logging.WARNING, logger="src.web_scraper.client"):
        with pytest.raises(json.JSONDecodeError):
            h.client.get_feeds()

    assert len(h.posts) == 3
    assert h.sleeps == [1.0, 2.0]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3
    assert all("<!DOCTYPE html>" in message for message in warnings)


def test_non_json_200_body_recovers_on_retry(make_client):
    """MD-164：首个挑战页后重试拿到合法 JSON → 返回解析数据（2 次尝试、单次退避）。"""
    h = make_client([CHALLENGE_HTML, FEEDS_PAGE])
    vec_feed, _, _ = h.client.get_feeds()

    assert [feed["id"] for feed in vec_feed] == ["B_1"]
    assert len(h.posts) == 2
    assert h.sleeps == [1.0]


def test_retcode_error_envelope_counts_as_gateway_reject(make_client, caplog):
    """MD-165：线上真实信封 {retcode:10006, message, error:{code}} → gateway_rejects +1、WARNING 含 code 与 message；安全默认值照常返回。"""
    envelope = json.dumps(
        {
            "retcode": 10006,
            "message": "[backend] 登录态非法",
            "tipId": "10000",
            "error": {"message": "[backend] 登录态非法", "code": 10006},
            "tipMsg": "请求失败，请稍后重试",
        }
    ).encode("utf-8")
    h = make_client([envelope])
    with caplog.at_level(logging.WARNING, logger="src.web_scraper.client"):
        vec_feed, attach, finish = h.client.get_feeds()

    assert h.client.gateway_rejects == 1
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1
    assert "10006" in warned[0] and "登录态非法" in warned[0]
    assert (vec_feed, attach, finish) == ([], "", False)


def test_item_gone_comment_code_is_not_a_gateway_reject(make_client, caplog):
    """MD-166：GetFeedComments + 10014（单帖已删，真实空页）→ 不计 gateway_rejects、无 WARNING、DEBUG 可见。"""
    h = make_client([ITEM_GONE_ENVELOPE])
    with caplog.at_level(logging.DEBUG, logger="src.web_scraper.client"):
        h.client.get_feed_comments("B_gone")

    assert h.client.gateway_rejects == 0
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    debugged = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("10014" in message for message in debugged)


def test_item_gone_code_on_feed_listing_still_counts_as_reject(make_client, caplog):
    """MD-167：同一 10014 出现在 GetGuildFeeds → 照常计入 gateway_rejects 并打 WARNING（豁免按端点限定）。"""
    h = make_client([ITEM_GONE_ENVELOPE])
    with caplog.at_level(logging.WARNING, logger="src.web_scraper.client"):
        h.client.get_feeds()

    assert h.client.gateway_rejects == 1
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1
    assert "10014" in warned[0]
