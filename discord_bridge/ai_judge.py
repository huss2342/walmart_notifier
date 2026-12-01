"""Client for the local AI judge: a small open model (Qwen3 4B by default) served by Ollama on this machine.

Requests can carry an optional plain-words description ("a salt and pepper grinder") and/or "only the item
itself" (no parts, cases, covers...). Each matching title is then asked one yes/no question per such request;
only a yes lets the item through. The judge is optional and never a blocker: unset AI_JUDGE_URL, or a judge that
is down or slow, means no answers (None), and the item goes on as if the request had no AI check (Discord marks
the DM "AI check skipped"; Elite marks the claim). status() feeds /health, so the alert server watch tells the
owner when the judge stays down.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
import urllib.request
from collections import OrderedDict

TIMEOUT_SECONDS = 6.0  # per question; answers take ~0.4 s on the GPU
PROBE_TIMEOUT_SECONDS = 30.0  # the health probe waits longer, so a busy moment is not reported as an outage
PROBE_EVERY_SECONDS = 60  # without a recent answer, ask one test question this often (also keeps it loaded)
RETRY_AFTER_SECONDS = 30  # after a failure, skip the judge for this long instead of slowing every item
THRESHOLD = 0.5
YES, NO = 0.9, 0.1  # the model answers yes/no; P(yes) is kept as a number so callers share one threshold
CACHE_MAX = 20_000
DEFAULT_MODEL = "qwen3:4b"
ITEM_ONLY = "itself, not a part, accessory, case, cover, filter, refill or supply for one"
# One question per call: asked together, the model's answers followed their position instead of the title
# (tested 2026-12-01). Naming the product first lifted description accuracy from 97.0% to 98.5% on 132
# labelled alert titles, at ~0.4 s instead of ~0.27 s.
SYSTEM = (
    "You check Walmart product listings for shoppers. For the question about the listing title, answer "
    "yes or no. Answer yes only if the listing sells that kind of product itself. A part, accessory, "
    "attachment, case, cover, refill or supply for it, or a different product that only mentions it "
    "(\"for\", \"compatible with\", \"fits\"), is no. Judge what the item is, not words it shares. "
    "First name what the listing actually sells in a few words, then answer."
)
FORMAT = {
    "type": "object",
    "properties": {"product": {"type": "string", "maxLength": 50}, "answer": {"enum": ["yes", "no"]}},
    "required": ["product", "answer"],
}

_shared: dict[tuple[str, str], AiJudge] = {}
_shared_lock = threading.Lock()


def _article(phrase: str) -> str:
    return ("an " if phrase[:1].lower() in "aeiou" else "a ") + phrase


def question(description: str | None, item_only: bool, word: str | None = None) -> str | None:
    """The yes/no question for a request (same wording as the Elite service's rules.ai_question)."""
    description = " ".join((description or "").split())
    if description:
        return f"Is this product {description} {ITEM_ONLY}?" if item_only else f"Is this item {description}?"
    if item_only and word:
        return f"Is this product {_article(word)} {ITEM_ONLY}?"
    return None


def check_id(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class AiJudge:
    def __init__(self, url: str, event_sink=None, *, model=DEFAULT_MODEL, opener=None, clock=time.monotonic,
                 wall=time.time):
        if not url.startswith(("http://", "https://")):
            raise ValueError("AI_JUDGE_URL must be an http(s) URL")
        self.url = url.rstrip("/") + "/api/chat"
        self.model = model
        self.event_sink = event_sink
        self.opener = opener or urllib.request.urlopen
        self.clock = clock
        self.wall = wall
        self._down_until = 0.0
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._last_ok = None  # monotonic time of the last answer
        self._failing_since = None  # wall time the current outage started, None when answering
        self._error_type = None

    @classmethod
    def from_env(cls, event_sink=None):
        """The process-wide judge for AI_JUDGE_URL (one cache, one warm-up, one health state), or None."""
        url = os.environ.get("AI_JUDGE_URL", "").strip()
        if not url:
            return None
        model = os.environ.get("AI_JUDGE_MODEL", "").strip() or DEFAULT_MODEL
        with _shared_lock:
            judge = _shared.get((url, model))
            if judge is None:
                judge = _shared[(url, model)] = cls(url, event_sink, model=model)
                threading.Thread(target=judge.watch, name="ai-judge-watch", daemon=True).start()
        return judge

    @classmethod
    def current(cls):
        """The shared judge, if one was started (for /health)."""
        with _shared_lock:
            return next(iter(_shared.values()), None)

    def warm_up(self, timeout=180.0) -> bool:
        """Load the model into the GPU and run one real question now: after a load, the first answer takes
        ~30 s (later ones well under a second), far longer than a judging timeout."""
        return self.probe(timeout=timeout, outcome="warmed_up")

    def probe(self, timeout=PROBE_TIMEOUT_SECONDS, outcome="probe_ok") -> bool:
        started = self.clock()
        try:
            self._ask("Probe listing: stainless steel pepper mill", "Is this item a pepper mill?", timeout=timeout)
        except Exception as exc:
            self._failed(exc)
            self._emit(outcome="probe_failed" if outcome == "probe_ok" else "warm_up_failed",
                       error_type=type(exc).__name__)
            return False
        self._answered()
        with self._lock:
            self._down_until = 0.0
        if outcome != "probe_ok" or self._failing_since is not None:
            self._emit(outcome=outcome, elapsed_seconds=round(self.clock() - started, 3))
        return True

    def watch(self, stop: threading.Event | None = None) -> None:
        """Warm up, then probe whenever no answer arrived for a minute, so an outage is noticed (and the
        model stays loaded) even when no title needs judging."""
        stop = stop or threading.Event()
        self.warm_up()
        while not stop.wait(PROBE_EVERY_SECONDS):
            with self._lock:
                recent = self._last_ok is not None and self.clock() - self._last_ok < PROBE_EVERY_SECONDS
            if not recent:
                self.probe()

    def status(self) -> dict:
        with self._lock:
            failing_since = self._failing_since
            return {
                "enabled": True,
                "model": self.model,
                "ok": failing_since is None,
                "failing_seconds": round(self.wall() - failing_since) if failing_since is not None else 0,
                "error_type": self._error_type if failing_since is not None else None,
                "last_answer_age_seconds": round(self.clock() - self._last_ok) if self._last_ok is not None
                else None,
            }

    def _answered(self):
        with self._lock:
            recovered = self._failing_since is not None
            self._last_ok, self._failing_since, self._error_type = self.clock(), None, None
        if recovered:
            self._emit(outcome="recovered")

    def _failed(self, exc):
        with self._lock:
            self._down_until = self.clock() + RETRY_AFTER_SECONDS
            self._error_type = type(exc).__name__
            if self._failing_since is None:
                self._failing_since = self.wall()

    def _emit(self, **fields):
        if self.event_sink is not None:
            with contextlib.suppress(Exception):
                self.event_sink("ai_judge", **fields)

    def _ask(self, title: str, text: str, timeout: float | None = None) -> float:
        body = {
            "model": self.model,
            "stream": False,
            "think": False,
            "keep_alive": -1,
            "options": {"temperature": 0, "num_predict": 96},
            "format": FORMAT,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Listing title: {title}\n\nQuestion: {text}\n\nReply with JSON: "
                                            "{\"product\": what it sells, \"answer\": \"yes\" or \"no\"}"},
            ],
        }
        request = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
        with self.opener(request, timeout=timeout or TIMEOUT_SECONDS) as response:
            content = json.loads(response.read() or b"{}")["message"]["content"]
        answer = json.loads(content)["answer"]
        if answer not in ("yes", "no"):
            raise ValueError("answer is not yes or no")
        return YES if answer == "yes" else NO

    def judge(self, title: str, questions: dict[str, str]) -> dict[str, float] | None:
        """{id: P(yes)} for each question about this title, or None when the judge can't answer now
        (callers then go on as if the request had no AI check)."""
        if not questions or not isinstance(title, str) or not title.strip():
            return {}
        title = " ".join(title.split())[:500]
        result, missing = {}, {}
        with self._lock:
            for key, text in questions.items():
                cached = self._cache.get((title, text))
                if cached is None:
                    missing[key] = text
                else:
                    result[key] = cached
        if not missing:
            return result
        started = self.clock()
        asked = 0
        for key in list(missing)[:16]:
            if self.clock() < self._down_until:
                break
            try:
                p = self._ask(title, missing[key])
            except Exception as exc:
                self._failed(exc)
                self._emit(outcome="unavailable", error_type=type(exc).__name__,
                           elapsed_seconds=round(self.clock() - started, 3))
                break
            asked += 1
            result[key] = p
            with self._lock:
                self._cache[(title, missing[key])] = p
                while len(self._cache) > CACHE_MAX:
                    self._cache.popitem(last=False)
        if asked:
            self._answered()
            self._emit(outcome="answered", questions=asked,
                       yes=sum(result[key] >= THRESHOLD for key in list(missing)[:asked]),
                       elapsed_seconds=round(self.clock() - started, 3))
        return result or None
