"""Issue #54: the student app's live progress in a real Chromium, over the real API's progress stream.

- While the diagnostic's answers generate the lesson (the response POST runs the lesson inline), the page shows the
  stream's progress lines, then reaches the session.
- A stream cut in the middle of the lesson (once by the server's maximum lifetime, `reconnect`, and once by a dropped
  connection) resumes with `Last-Event-ID`, and no progress line is shown twice.
- With the stream route failing, the page falls back to polling and still gets there.
- A deletion from another tab while the page follows a cycle sends the page to its error state.
- Of two renderings of the cycle in a row, only the newest follows the stream."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx

from app.services.progress_stream import InvalidCursor, StreamCursor
from scripts.run_learning_cycle_demo import ScriptedLearner
from tests.browser.test_student_app import answer_sheet, page_for, site  # noqa: F401 - fixtures
from tests.learning_cycle_fixtures import LEARNER

FAST = {"stream_settle_seconds": 0.2, "stream_poll_seconds": 0.05}


def slow_llm(env, seconds: float = 0.15, gate: Gate | None = None) -> None:
    """Each model call takes a moment, so the lesson takes long enough to watch it being generated. With a `gate`,
    a call may also wait for it (`Gate.pause`)."""
    generate = env.llm.generate

    async def slow(request):
        await asyncio.sleep(seconds)
        if gate is not None:
            await gate.pause()
        return await generate(request)

    env.llm.generate = slow


class Gate:
    """A valve on the lesson's model calls, so the diagnostic POST stays in flight until the test has seen what it
    needs. Closed from the first call made once the cycle has new progress (an event of a task or cycle stored after
    `arm()`): that call waits. `open()` lets calls through until `close()`; `release()` lets everything through for
    good. A call never waits once LIMIT seconds have passed since the first wait: every call then goes through and
    `timed_out` is recorded. It waits with `asyncio.sleep`, so the server's event loop (the stream, the other
    requests) keeps running."""

    LIMIT = 20.0

    def __init__(self, env) -> None:
        self._events = env.events  # every event, as the event store stored it (tests/learning_cycle_fixtures.py)
        self._from: int | None = None
        self._open = threading.Event()
        self._released = threading.Event()
        self.held_at: float | None = None
        self.held_calls = 0
        self.timed_out = False
        self.log: list[tuple[float, str]] = []

    def arm(self) -> None:
        self._from = len(self._events)

    def open(self) -> None:
        self.log.append((time.monotonic(), "open"))
        self._open.set()

    def close(self) -> None:
        self.log.append((time.monotonic(), "close"))
        self._open.clear()

    def release(self) -> None:
        self.log.append((time.monotonic(), "release"))
        self._released.set()

    def _progress(self) -> list:
        return [] if self._from is None else [e for e in self._events[self._from:] if e.task_id]

    def _passes(self) -> bool:
        return self._released.is_set() or self._open.is_set()

    async def pause(self) -> None:
        if self._passes() or not self._progress():
            return
        self.held_calls += 1
        if self.held_at is None:
            self.held_at = time.monotonic()
        while not self._passes():
            if time.monotonic() - self.held_at >= self.LIMIT:
                self.timed_out = True
                return
            await asyncio.sleep(0.02)

    def state(self, t0: float) -> dict:
        return {"held_at": None if self.held_at is None else round(self.held_at - t0, 3), "calls": self.held_calls,
                "timed_out": self.timed_out, "log": [(round(t - t0, 3), what) for t, what in self.log],
                "events": len(self._progress())}


def open_cycle(env, site, page_for):  # noqa: F811
    url, token = site(env.container, LEARNER)
    page = page_for(url, token)
    [cycle] = env.container.learning_cycle_service.repository.for_learner(LEARNER)
    page.goto(f"{url}/app/#/cycle/{cycle.cycle_id}")
    return page, url, token, cycle


def lines(page) -> list[str]:
    """The shown progress lines' event ids, read in one step (the page may re-render between two reads)."""
    return page.eval_on_selector_all("[data-testid=progress-line]", "els => els.map(e => e.dataset.eventId)")


def positions(cursor: str | None) -> dict[str, int]:
    """A stream cursor's positions ({} for none, or one this test cannot read)."""
    try:
        return StreamCursor.decode(cursor)
    except InvalidCursor:
        return {}


def kind(frame: bytes) -> str | None:
    """An SSE frame's `event:` (None for a comment such as a heartbeat)."""
    for line in frame.decode("utf-8", "replace").split("\n"):
        if line.startswith("event:"):
            return line[len("event:"):].strip()
    return None


def frame_id(frame: bytes) -> str | None:
    """An SSE frame's `id:` (its cursor), if it has one."""
    for line in frame.decode("utf-8", "replace").split("\n"):
        if line.startswith("id:"):
            return line[len("id:"):].strip()
    return None


# Records the event id of every progress line the page paints, in order and duplicates included, even one replaced
# before a test could read it. Installed with `page.evaluate`: the cycle page is reached by a hash change, which
# does not run init scripts again.
PAINTED = """() => {
  window.__painted = [];
  const sel = "[data-testid=progress-line]";
  new MutationObserver((records) => {
    for (const r of records) for (const n of r.addedNodes) {
      if (n.nodeType !== 1) continue;
      for (const el of n.matches(sel) ? [n] : n.querySelectorAll(sel)) window.__painted.push(el.dataset.eventId);
    }
  }).observe(document.body, { childList: true, subtree: true });
}"""


def painted(page) -> list[str]:
    return page.evaluate("() => (window.__painted || []).slice()")


def readable(read):
    """For a failure's diagnostics: what `read()` returns, or why it could not be read."""
    try:
        return read()
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not hide the failure
        return f"<unreadable: {exc!r}>"


def test_progress_is_shown_while_the_lesson_is_generated(cycle_env_at, site, page_for) -> None:  # noqa: F811
    env = cycle_env_at("diagnostic", **FAST)
    slow_llm(env)
    page, *_ = open_cycle(env, site, page_for)
    page.get_by_test_id("diagnostic").wait_for()
    streams = []
    page.on("request", lambda r: streams.append(r) if "/stream" in r.url else None)
    answer_sheet(page, ScriptedLearner(prefix="b"))
    page.get_by_test_id("progress-line").first.wait_for()  # while the POST still runs
    assert page.get_by_test_id("chat").count() == 0
    seen = lines(page)
    assert seen and len(seen) == len(set(seen))
    assert "Lesson: " in page.get_by_test_id("progress").inner_text()
    page.get_by_test_id("chat").wait_for()  # the POST's response: the session's first question
    assert streams and all("after_version=" in r.url for r in streams)
    assert all("token" not in r.url.lower() and r.headers.get("authorization") for r in streams)
    assert page.problems == []


def test_a_cut_stream_resumes_without_repeating_progress(cycle_env_at, site, page_for) -> None:  # noqa: F811
    """Issue #85: the scenario is made to happen in order instead of hoping it fits the timing. Once the lesson has
    progress, its model calls are held (`Gate`) except while `drop_once` reads the connection it cuts, so the
    diagnostic POST is still in flight when the page has painted a line, one connection was dropped after a progress
    frame and the page resumed with `Last-Event-ID`. The resume is sent on with the cursor from before the dropped
    frame, so the server repeats that event and the page's deduplication is exercised. Every painted line is
    recorded by a MutationObserver, so the checks run after the POST returns, on everything the page ever showed."""
    env = cycle_env_at("diagnostic", stream_max_seconds=1.0, **FAST)  # `reconnect` every second
    gate = Gate(env)
    slow_llm(env, gate=gate)
    page, _, token, _ = open_cycle(env, site, page_for)
    page.get_by_test_id("diagnostic").wait_for()
    t0 = time.monotonic()

    def at() -> float:
        return round(time.monotonic() - t0, 3)

    streams: list[dict] = []  # every stream request: when, its cursor, and the cursor's positions
    post: dict = {}  # the diagnostic POST: sent, finished, status
    cut: dict = {"done": False, "passed": []}  # the dropped connection, and the cursored ones let through

    def on_request(r):
        if "/stream" in r.url:
            c = r.headers.get("last-event-id")
            streams.append({"at": at(), "cursor": c, "positions": positions(c)})
        elif r.method == "POST" and r.url.endswith("/responses"):
            post["sent"] = at()

    def on_response(r):
        if r.request.method == "POST" and r.url.endswith("/responses"):
            post["status"], post["answered"] = r.status, at()

    page.on("request", on_request)
    page.on("response", on_response)

    def drop_once(route):
        """The first stream whose cursor is past a progress event: its frames up to and including the first
        `progress` frame, then the connection closes without `end` or `reconnect` (a dropped stream). A connection
        that reaches `reconnect` or `end` first is passed on whole and the next eligible one is tried."""
        c = route.request.headers.get("last-event-id")
        if cut["done"] and "resumed_with" not in cut and c:
            # The page's resume: it must carry the cursor of the last frame it received (the cut's progress frame).
            # It is sent on with the cursor from before that frame, as if that frame's cursor had been lost, so the
            # server sends the event again (delivery is at least once) and the page must not show it twice.
            cut["resumed_with"] = c
            return route.continue_(headers={**route.request.headers, "last-event-id": cut["request_cursor"]})
        if cut["done"] or not any(positions(c).values()):
            return route.continue_()
        headers = {"Authorization": f"Bearer {token}", "Last-Event-ID": c}
        body, frames = b"", []
        gate.open()  # the lesson goes on while this connection is read, so it has progress to deliver
        try:
            with httpx.Client(timeout=10) as client, client.stream("GET", route.request.url, headers=headers) as r:
                for chunk in r.iter_raw():
                    body += chunk
                    frames = body.split(b"\n\n")[:-1]  # the complete frames so far
                    if any(kind(f) in ("progress", "reconnect", "end") for f in frames):
                        break
        finally:
            gate.close()  # held again until the page has resumed after the drop
        kinds = [kind(f) for f in frames]
        if "progress" in kinds and not {"reconnect", "end"} & set(kinds[:kinds.index("progress") + 1]):
            frames = frames[:kinds.index("progress") + 1]
            cut.update(done=True, at=at(), cursor=positions(c), frames=kinds[:len(frames)], request_cursor=c,
                       last_id=frame_id(frames[-1]))
            body = b"".join(f + b"\n\n" for f in frames)
        else:
            cut["passed"].append({"at": at(), "cursor": positions(c), "frames": kinds})
        route.fulfill(status=200, headers={"content-type": "text/event-stream"}, body=body)

    page.route("**/stream*", drop_once)
    page.evaluate(PAINTED)  # before the submit: every line the page paints from here on
    try:
        gate.arm()
        try:
            answer_sheet(page, ScriptedLearner(prefix="b"))
            deadline = time.monotonic() + Gate.LIMIT
            while time.monotonic() < deadline:
                if cut["done"] and painted(page) and any(s["cursor"] and s["at"] > cut["at"] for s in streams):
                    break
                page.wait_for_timeout(50)
        finally:
            gate.release()  # the lesson goes on, whatever happened
        page.get_by_test_id("chat").wait_for()  # the POST's response: the session's first question
        seen = painted(page)
        assert not gate.timed_out, "the lesson was held until the gate's limit: the scenario did not happen"
        assert seen, "no progress line was painted while the lesson was generated"
        assert len(seen) == len(set(seen)), seen  # never a line twice
        assert cut["done"], "no connection was dropped after a progress frame"
        assert cut["frames"].count("progress") >= 1 and not {"reconnect", "end"} & set(cut["frames"]), cut
        assert any(s["cursor"] and s["at"] > cut["at"] for s in streams), "no stream resumed after the drop"
        assert cut.get("resumed_with") == cut["last_id"], cut  # resumed from the last frame the page received
        assert len(streams) >= 2
        assert len([s for s in streams if s["cursor"]]) >= 2  # with Last-Event-ID: after the lifetime and the cut
        assert page.problems == []
    except BaseException:
        print("MAIN:", readable(lambda: page.locator("main").inner_html()[:3000]))
        print("PROBLEMS:", page.problems)
        print("STREAMS:", *streams, sep="\n  ")
        print("CUT:", cut)
        print("POST:", post, "now", at())
        print("GATE:", gate.state(t0))
        print("PAINTED:", readable(lambda: painted(page)))
        raise


def test_the_page_falls_back_to_polling_when_the_stream_fails(cycle_env_at, site, page_for) -> None:  # noqa: F811
    env = cycle_env_at("diagnostic", **FAST)
    page, *_ = open_cycle(env, site, page_for)
    page.get_by_test_id("diagnostic").wait_for()
    failed = []

    def fail(route):
        failed.append(route.request.url)
        route.fulfill(status=503, headers={"content-type": "application/json"}, body=json.dumps({"error": "x"}))

    page.route("**/stream*", fail)
    answer_sheet(page, ScriptedLearner(prefix="b"))
    page.get_by_test_id("chat").wait_for()  # the POST's own response still renders the session
    assert failed
    assert page.get_by_test_id("error").count() == 0


def test_a_deletion_in_another_tab_sends_the_page_to_its_error_state(cycle_env_at, site, page_for) -> None:  # noqa: F811
    env = cycle_env_at("session", **FAST)
    cycle = running_undriven(env)  # a read would fold the waiting session back in: kept RUNNING
    url, token = site(env.container, LEARNER)
    page = page_for(url, token)
    page.route("**/resume", lambda route: None)  # the page's resume never arrives: nobody drives the cycle
    page.goto(f"{url}/app/#/cycle/{cycle.cycle_id}")
    page.get_by_test_id("progress-line").first.wait_for()  # following the stream
    deleted = httpx.delete(f"{url}/learners/{LEARNER}", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    assert deleted.status_code == 200, deleted.text
    page.get_by_test_id("error").wait_for()
    assert "could not be found" in page.get_by_test_id("error").inner_text()
    assert page.get_by_test_id("progress").count() == 0  # not a frozen progress view


def running_undriven(env):
    """The session-stage cycle as a RUNNING cycle nobody drives, kept so by every read."""
    service = env.container.learning_cycle_service
    [cycle] = service.repository.for_learner(LEARNER)
    from app.curriculum import cycle as engine
    from app.schemas.common import utcnow

    service.repository.apply(engine.receive(cycle, utcnow()), expected_version=cycle.version)

    async def as_stored(cycle_id):
        record = service.cycle(cycle_id)
        return record, await service._view(record)

    service.read = as_stored
    return cycle


def test_a_stream_that_drops_after_each_status_still_falls_back(cycle_env_at, site, page_for) -> None:  # noqa: F811
    """Each connection opens and sends `status`, then closes without `end`: that is a failure every time (no new
    cursor, no end), so the page falls back after its retries instead of reconnecting forever."""
    env = cycle_env_at("session", **FAST)
    cycle = running_undriven(env)
    url, token = site(env.container, LEARNER)
    page = page_for(url, token)
    page.route("**/resume", lambda route: None)  # nobody drives it
    status = json.dumps(env.container.learning_cycle_service.cycle(cycle.cycle_id).model_dump(mode="json"))
    opened = []

    def status_then_drop(route):
        opened.append(route.request.url)
        route.fulfill(status=200, headers={"content-type": "text/event-stream"},
                      body=f"event: status\ndata: {status}\n\n")

    page.route("**/stream*", status_then_drop)
    page.goto(f"{url}/app/#/cycle/{cycle.cycle_id}")
    page.wait_for_timeout(6000)
    settled = len(opened)
    page.wait_for_timeout(4000)
    # STREAM_RETRIES requests (plus one of a rendering the page replaced), with backoff; then no more streams
    assert 1 <= settled <= 4 and len(opened) == settled, opened
    assert page.get_by_test_id("error").count() == 0


def test_only_the_newest_rendering_follows_the_stream(cycle_env_at, site, page_for) -> None:  # noqa: F811
    """Two routes in a row (the start's own and a hash change) render the cycle twice. When the older rendering's
    read returns last, it paints nothing and must not take the stream over: its progress would go to a panel that is
    never shown (the flake seen in CI)."""
    env = cycle_env_at("session", **FAST)
    cycle = running_undriven(env)
    url, token = site(env.container, LEARNER)
    page = page_for(url, token)
    page.get_by_test_id("active-cycle").wait_for()  # started: routes from here on are the page's own
    page.route("**/resume", lambda route: None)  # nobody drives the cycle
    held = []

    def hold_first(route):
        if not held:
            held.append(route)  # the older rendering's read: answered last
            return
        route.continue_()

    page.route(f"**/learning-cycles/{cycle.cycle_id}", hold_first)
    streams = []
    page.on("request", lambda r: streams.append(r.url) if r.url.endswith("/stream") else None)
    page.evaluate(f"location.hash = '#/cycle/{cycle.cycle_id}'")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(20)
    assert held
    page.evaluate("window.dispatchEvent(new HashChangeEvent('hashchange'))")  # the newer rendering
    page.get_by_test_id("progress-line").first.wait_for()
    held[0].continue_()
    page.wait_for_timeout(1000)
    assert len(streams) == 1, streams  # the older rendering opened none
    assert page.get_by_test_id("progress-line").count() > 0
    assert page.problems == []
