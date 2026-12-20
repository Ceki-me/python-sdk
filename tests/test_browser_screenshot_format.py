from __future__ import annotations

import base64
import logging
from unittest.mock import AsyncMock, patch

import pytest

from ceki_sdk import Browser


@pytest.fixture
def browser():
    client = AsyncMock()
    client._active_browsers = {}

    match = AsyncMock()
    match.session_id = "test-session"
    match.schedule_id = 1
    match.chat_topic_id = None
    match.browser_info = {}
    match.provider_user_id = None

    with patch.dict("os.environ", {"CEKI_HUMAN_DISABLE": "1"}):
        b = Browser(client, match)
    return b


async def test_screenshot_default_returns_dict(browser: Browser):
    cdp_resp = {"data": "AAAA", "width": 100, "height": 200}
    browser.send = AsyncMock(return_value=cdp_resp)
    result = await browser.screenshot()
    assert isinstance(result, dict)
    assert result["data"] == "AAAA"


async def test_screenshot_base64_returns_dict(browser: Browser):
    cdp_resp = {"data": "AAAA"}
    browser.send = AsyncMock(return_value=cdp_resp)
    result = await browser.screenshot(format="base64")
    assert isinstance(result, dict)
    assert result == {"data": "AAAA"}


async def test_screenshot_png_returns_bytes(browser: Browser):
    raw = b"\x89PNG"
    cdp_resp = {"data": base64.b64encode(raw).decode()}
    browser.send = AsyncMock(return_value=cdp_resp)
    result = await browser.screenshot(format="png")
    assert isinstance(result, bytes)
    assert result == raw


async def test_screenshot_png_empty_data_returns_empty_bytes(browser: Browser):
    cdp_resp = {"data": ""}
    browser.send = AsyncMock(return_value=cdp_resp)
    result = await browser.screenshot(format="png")
    assert result == b""


async def test_screenshot_invalid_format_raises(browser: Browser):
    with pytest.raises(ValueError, match="Unsupported format"):
        await browser.screenshot(format="bogus")


async def test_screenshot_full_page_sends_layout_metrics_and_clip(browser: Browser):
    metrics_resp = {"contentSize": {"width": 1280, "height": 5000}}
    cdp_resp = {"data": "AAAA"}
    browser.send = AsyncMock(side_effect=[metrics_resp, cdp_resp])
    result = await browser.screenshot(full_page=True)
    assert isinstance(result, dict)
    assert browser.send.call_count == 2
    metrics_call = browser.send.call_args_list[0]
    assert metrics_call.args[0] == {"method": "Page.getLayoutMetrics"}
    capture_call = browser.send.call_args_list[1].args[0]
    assert capture_call["method"] == "Page.captureScreenshot"
    assert capture_call["params"]["captureBeyondViewport"] is True
    assert capture_call["params"]["clip"] == {
        "x": 0, "y": 0, "width": 1280, "height": 5000, "scale": 1,
    }


async def test_screenshot_full_page_clamps_height(browser: Browser, caplog):
    metrics_resp = {"contentSize": {"width": 1920, "height": 20000}}
    cdp_resp = {"data": "AAAA"}
    browser.send = AsyncMock(side_effect=[metrics_resp, cdp_resp])
    with caplog.at_level(logging.WARNING, logger="ceki_sdk._browser"):
        await browser.screenshot(full_page=True)
    capture_call = browser.send.call_args_list[1].args[0]
    assert capture_call["params"]["clip"]["height"] == 16384
    assert "clamped" in caplog.text


async def test_screenshot_full_page_png_returns_bytes(browser: Browser):
    raw = b"\x89PNG_FULL"
    metrics_resp = {"contentSize": {"width": 800, "height": 3000}}
    cdp_resp = {"data": base64.b64encode(raw).decode()}
    browser.send = AsyncMock(side_effect=[metrics_resp, cdp_resp])
    result = await browser.screenshot(format="png", full_page=True)
    assert isinstance(result, bytes)
    assert result == raw


async def test_screenshot_default_no_full_page(browser: Browser):
    cdp_resp = {"data": "AAAA"}
    browser.send = AsyncMock(return_value=cdp_resp)
    await browser.screenshot()
    assert browser.send.call_count == 1
    sent = browser.send.call_args.args[0]
    assert sent["method"] == "Page.captureScreenshot"
    assert sent.get("params", {}).get("captureBeyondViewport") is None


def test_unwrap_screenshot_data_flat_and_nested_equal():
    from ceki_sdk._browser import _unwrap_screenshot_data

    flat = {"data": "AAAA"}
    nested = {"result": {"data": "AAAA"}}
    assert _unwrap_screenshot_data(flat) == _unwrap_screenshot_data(nested) == "AAAA"

    # Non-data / malformed shapes fall back to an empty string.
    assert _unwrap_screenshot_data({}) == ""
    assert _unwrap_screenshot_data({"result": {}}) == ""
    assert _unwrap_screenshot_data({"result": {"data": 123}}) == ""
    assert _unwrap_screenshot_data(None) == ""
    assert _unwrap_screenshot_data("not a dict") == ""


def test_unwrap_screenshot_data_reads_the_deep_p2p_envelope():
    """The P2P DataChannel variant nests the SW reply one level deeper.

    The private helper used to know only the flat and single-nested shapes, so
    on that path the screenshot silently came back as empty bytes.
    """
    from ceki_sdk._browser import _unwrap_screenshot_data

    deep = {"result": {"result": {"data": "AAAA"}}}
    assert _unwrap_screenshot_data(deep) == "AAAA"
    assert _unwrap_screenshot_data({"result": {"result": {"data": 123}}}) == ""
    assert _unwrap_screenshot_data({"result": {"result": {}}}) == ""


async def test_screenshot_png_on_the_deep_p2p_envelope(browser: Browser):
    from ceki_sdk._browser import _unwrap_screenshot_data

    raw = b"\x89PNG_P2P"
    nested = {"result": {"result": {"data": base64.b64encode(raw).decode()}}}
    # The helper and the method must agree on this envelope.
    assert _unwrap_screenshot_data(nested) == base64.b64encode(raw).decode()
    browser.send = AsyncMock(return_value=nested)
    assert await browser.screenshot(format="png") == raw


async def test_screenshot_base64_double_nested_unwraps(browser: Browser):
    browser.send = AsyncMock(return_value={"result": {"data": "AAAA"}})
    result = await browser.screenshot(format="base64")
    assert result == {"data": "AAAA"}


async def test_screenshot_png_double_nested_unwraps(browser: Browser):
    raw = b"\x89PNG_NESTED"
    nested = {"result": {"data": base64.b64encode(raw).decode()}}
    browser.send = AsyncMock(return_value=nested)
    result = await browser.screenshot(format="png")
    assert isinstance(result, bytes)
    assert result == raw


async def test_screenshot_png_double_nested_empty_returns_empty_bytes(browser: Browser):
    browser.send = AsyncMock(return_value={"result": {"data": ""}})
    result = await browser.screenshot(format="png")
    assert result == b""


async def test_snapshot_double_nested_unwraps(browser: Browser):
    png_b64 = base64.b64encode(b"\x89PNG\r\n").decode()
    browser.send = AsyncMock(return_value={"result": {"data": png_b64}})
    browser.chat.history = AsyncMock(return_value=[])
    snap = await browser.snapshot()
    assert snap.screenshot == png_b64
    assert snap.chat == []


async def test_screenshot_default_cdp_format_is_png(browser: Browser):
    browser.send = AsyncMock(return_value={"data": "AAAA"})
    await browser.screenshot()
    sent = browser.send.call_args.args[0]
    assert sent["params"]["format"] == "png"


async def test_screenshot_cdp_format_jpeg_is_sent_and_returns_raw_bytes(browser: Browser):
    raw = b"\xff\xd8\xff\xe0JFIF"
    browser.send = AsyncMock(return_value={"data": base64.b64encode(raw).decode()})
    result = await browser.screenshot(format="png", cdp_format="jpeg")
    sent = browser.send.call_args.args[0]
    assert sent["method"] == "Page.captureScreenshot"
    assert sent["params"]["format"] == "jpeg"
    assert result == raw


async def test_screenshot_cdp_format_jpeg_with_quality(browser: Browser):
    browser.send = AsyncMock(return_value={"data": "AAAA"})
    await browser.screenshot(format="base64", cdp_format="jpeg", quality=80)
    sent = browser.send.call_args.args[0]
    assert sent["params"]["format"] == "jpeg"
    assert sent["params"]["quality"] == 80


async def test_screenshot_invalid_cdp_format_raises(browser: Browser):
    with pytest.raises(ValueError, match="Unsupported cdp_format"):
        await browser.screenshot(cdp_format="bogus")


async def test_screenshot_non_jpeg_never_sends_quality(browser: Browser):
    browser.send = AsyncMock(return_value={"data": "AAAA"})
    await browser.screenshot(cdp_format="png", quality=80)
    sent = browser.send.call_args.args[0]
    assert sent["params"]["format"] == "png"
    assert "quality" not in sent["params"]
