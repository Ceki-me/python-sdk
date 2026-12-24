"""Cloudflare interstitial detection and click-through.

A managed/Turnstile challenge is satisfiable from a real browser: it is a
checkbox, not an unsolvable puzzle. What it does not do is resolve on its own —
waiting produces nothing. The widget sits near the horizontal centre at roughly
42–46% of viewport height, so a small grid around that point is enough to click
it without shipping a visual matcher.

Everything here is opt-in: none of these functions run unless the caller asks
for it (``navigate(..., solve_challenge=True)`` or ``browser.solve_challenge()``).
The default navigation path stays untouched.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ._browser import _unwrap_evaluate

# Click grid fractions, relative to the CSS layout viewport.
CHALLENGE_CLICK_POINTS: tuple[tuple[float, float], ...] = (
    (0.5, 0.42), (0.5, 0.44), (0.5, 0.46), (0.5, 0.4),
    (0.5, 0.48), (0.44, 0.44), (0.56, 0.44), (0.5, 0.38),
)

CHALLENGE_CLICK_WAIT = 3.5


def _now() -> float:
    """Monotonic clock used for the solve budget (patchable in tests)."""
    return time.monotonic()

# One line per JS check: this is an embedded script, so long lines are fine.
# ruff: noqa: E501
_CLASSIFY_EXPRESSION = r"""(() => {
  const text = document.body ? document.body.innerText.slice(0, 800) : '';
  const title = document.title || '';

  // Geo refusal: plain text, no challenge machinery at all.
  if (/does not provide services in your region|not available in your (country|region)|unavailable for legal reasons/i.test(text)) {
    return 'blocked-geo';
  }

  // Non-Cloudflare blocks. These carry no challenge markers at all, so every
  // CF-shaped check misses them.
  if (/you'?ve been blocked by network security|blocked by network security|access to this page has been denied|request blocked|your request has been blocked/i.test(text)) {
    return 'blocked-ip';
  }

  // Cloudflare refuses and offers no interactive widget.
  if (/additional verification required/i.test(text)) return 'blocked-verification';
  if (/error 1020|access denied/i.test(text) && /ray id/i.test(text)) return 'blocked-ip';

  // "Humans only" block page: it carries a Ray ID but no clickable widget.
  // A real interstitial always renders one somewhere; this one never does.
  const hasRayId = /ray id:\s*[a-f0-9]{8,}/i.test(text);
  const widgetVisible =
    !!document.querySelector('[id^=cf-chl-widget]') ||
    !!document.querySelector('iframe[src*="challenges.cloudflare.com"]');
  const anyVisible = [...document.querySelectorAll('body *')].some((el) => {
    const r = el.getBoundingClientRect();
    return r.width > 40 && r.height > 20 &&
      (el.tagName === 'IFRAME' || el.tagName === 'INPUT' || el.tagName === 'BUTTON');
  });
  if (hasRayId && !widgetVisible && !anyVisible &&
      /humans only|mistakenly block|security protections/i.test(text)) {
    return 'blocked-ip';
  }

  // Challenge markers in both the live DOM and the serialized document.
  const html = document.documentElement
    ? document.documentElement.outerHTML.slice(0, 20000)
    : '';
  const hasWidget =
    !!document.querySelector('[id^=cf-chl-widget]') ||
    !!document.querySelector('iframe[src*="challenges.cloudflare.com"]') ||
    html.includes('cf-chl-widget') ||
    html.includes('challenges.cloudflare.com') ||
    html.includes('/cdn-cgi/challenge-platform/');

  const interstitial = /just a moment|attention required|humans only|checking your browser|verify you are human|performing security verification/i
    .test(title + ' ' + text.slice(0, 400));

  return hasWidget && interstitial ? 'challenge' : 'ok';
})()"""


def looks_like_challenge(html: str) -> bool:
    """Does this markup look like a Cloudflare interstitial?

    A pure function over the delivered HTML, so it can be applied to the
    artifact itself rather than to a live page that may change under us.
    Requires both a challenge marker and the interstitial copy: a real page can
    mention "Just a moment" in a blog post, and a challenge page always carries
    the widget or the challenge-platform script.
    """
    head = html[:20_000]
    has_marker = (
        "cf-chl-widget" in head
        or "challenges.cloudflare.com" in head
        or "/cdn-cgi/challenge-platform/" in head
    )
    if not has_marker:
        return False
    lowered = head.lower()
    return any(
        phrase in lowered
        for phrase in (
            "just a moment",
            "attention required",
            "humans only",
            "checking your browser",
            "verify you are human",
            "performing security verification",
        )
    )


async def _read_string(browser: Any, expression: str, timeout: float) -> str | None:
    """Read a string out of ``Runtime.evaluate``, or None when the call failed."""
    try:
        resp = await browser.send(
            {"method": "Runtime.evaluate", "params": {
                "expression": expression, "returnByValue": True,
            }},
            timeout=timeout,
        )
        value = _unwrap_evaluate(resp if isinstance(resp, dict) else None).get("value")
        return value if isinstance(value, str) else None
    except Exception:
        return None


async def classify_page(browser: Any, timeout: float = 15.0) -> dict[str, str | None]:
    """Classify the current page as a solvable challenge, a hard block, or neither.

    Returns ``{"state": "ok" | "challenge" | "blocked" | "unknown", "kind": ...}``
    where ``kind`` is one of ``geo`` / ``ip`` / ``verification`` for blocked
    pages.

    The distinction matters twice over. A solvable challenge has a Turnstile
    widget and can be clicked through. A hard block cannot — clicking around on
    it navigates to Cloudflare's help pages.

    Three refusal shapes are recognised, and they are not interchangeable:

      geo           "does not provide services in your region" — the egress
                    region is wrong; retrying or clicking will not help.
      ip            Cloudflare's "Humans only" page: a Ray ID is printed, and
                    no interactive widget is rendered anywhere. Detected
                    quickly so the click grid is not fired into empty space.
      verification  "Additional Verification Required": Cloudflare refuses and
                    offers no widget. Reads as a policy refusal, not a burn.

    The widget markers are checked in BOTH the live DOM and the serialized
    document. Light-DOM queries alone miss managed/Turnstile challenges: the
    widget lives in a closed shadow root, so ``[id^=cf-chl-widget]`` and
    ``iframe[src*="challenges.cloudflare.com"]`` do not match, while
    ``/cdn-cgi/challenge-platform/`` is still in the markup. Keep the marker
    list in sync with :func:`looks_like_challenge`.

    A CDP failure yields ``unknown``, never ``ok``: an unreadable page is not a
    verified-clean page.
    """
    value = await _read_string(browser, _CLASSIFY_EXPRESSION, timeout)

    if value == "challenge":
        return {"state": "challenge", "kind": None}
    if value == "blocked-geo":
        return {"state": "blocked", "kind": "geo"}
    if value == "blocked-ip":
        return {"state": "blocked", "kind": "ip"}
    if value == "blocked-verification":
        return {"state": "blocked", "kind": "verification"}
    if value is None:
        return {"state": "unknown", "kind": None}
    return {"state": "ok", "kind": None}


async def solve_challenge(browser: Any, deadline: float) -> bool:
    """Click through a Cloudflare interstitial until the page reads back clean.

    ``deadline`` is a ``time.monotonic()`` timestamp. Returns True when the page
    is ``ok`` again, False when the budget runs out or the page never clears.

    Every call is bounded: an unbounded ``Page.getLayoutMetrics`` or click on a
    stalled transport would hang past the caller's budget.
    """
    def step_budget() -> float:
        return max(1.5, min(8.0, deadline - _now()))

    metrics = None
    try:
        metrics = await browser.send(
            {"method": "Page.getLayoutMetrics"}, timeout=step_budget(),
        )
    except Exception:
        metrics = None
    if metrics is None:
        return False
    if not isinstance(metrics, dict):
        return False
    # The metrics reply is the CDP result itself: either flat at the top or
    # nested under `result` in the P2P DataChannel envelope.
    inner = metrics.get("result")
    has_viewport = isinstance(inner, dict) and (
        "cssLayoutViewport" in inner or "layoutViewport" in inner
    )
    root = inner if has_viewport else metrics
    viewport = root.get("cssLayoutViewport") or root.get("layoutViewport") or {}
    if not isinstance(viewport, dict):
        viewport = {}
    width = float(viewport.get("clientWidth") or 1920)
    height = float(viewport.get("clientHeight") or 1080)

    for fx, fy in CHALLENGE_CLICK_POINTS:
        # Leave room for the post-click wait and detection; starting a click we
        # cannot finish is worse than giving up.
        if _now() + 4.0 >= deadline:
            return False

        try:
            await browser.click(round(width * fx), round(height * fy))
        except Exception:
            # A click outside any target is harmless; keep trying other points.
            pass

        # Give the challenge a moment to re-evaluate before checking again.
        await asyncio.sleep(CHALLENGE_CLICK_WAIT)

        # Only a page that reads back as clean counts as solved. `unknown`
        # means the check could not run, which is not the same as "no
        # challenge here".
        if (await classify_page(browser, timeout=step_budget()))["state"] == "ok":
            return True

    return False
