"""Client for the local AI judge: a small open model (Qwen3 4B by default) served by Ollama on this machine.

Requests can carry an optional plain-words description ("a salt and pepper grinder") and/or "only the item
itself" (no parts, cases, covers...). Each matching title is then asked one yes/no question per such request;
only a yes lets the item through. The judge is optional: unset AI_JUDGE_URL, or a judge that is down or slow,
means no answers (None), and callers decide what that means (Discord alerts still go out; Elite never claims
on its own without a yes).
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

TIMEOUT_SECONDS = 6.0  # a cold model load takes a few seconds; answers take well under one
RETRY_AFTER_SECONDS = 30  # after a failure, skip the judge for this long instead of slowing every item
THRESHOLD = 0.5
YES, NO = 0.9, 0.1  # the model answers yes/no; P(yes) is kept as a number so callers share one threshold
CACHE_MAX = 20_000
DEFAULT_MODEL = "qwen3:4b"
ITEM_ONLY = "itself, not a part, accessory, case, cover, filter, refill or supply for one"
SYSTEM = (
    "You check Walmart product listings for shoppers. For each question about the listing title, answer "
    "yes or no. Answer yes only if the listing sells that kind of product itself. A part, accessory, "
    "attachment, case, cover, refill or supply for it, or a different product that only mentions it "
    "(\"for\", \"compatible with\", \"fits\"), is no. Judge what the item is, not words it shares."
)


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
    def __init__(self, url: str, event_sink=None, *, model=DEFAULT_MODEL, opener=None, clock=time.monotonic):
        if not url.startswith(("http://", "https://")):
            raise ValueError("AI_JUDGE_URL must be an http(s) URL")
        self.url = url.rstrip("/") + "/api/chat"
        self.model = model
        self.event_sink = event_sink
        self.opener = opener or urllib.request.urlopen
        self.clock = clock
        self._down_until = 0.0
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str], float] = OrderedDict()

    @classmethod
    def from_env(cls, event_sink=None):
        url = os.environ.get("AI_JUDGE_URL", "").strip()
        if not url:
            return None
        judge = cls(url, event_sink, model=os.environ.get("AI_JUDGE_MODEL", "").strip() or DEFAULT_MODEL)
        threading.Thread(target=judge.warm_up, name="ai-judge-warm", daemon=True).start()
        return judge

    def warm_up(self, timeout=180.0) -> bool:
        """Load the model into the GPU and run one real question now: after a load, the first answer takes
        ~30 s (later ones ~0.2 s), far longer than a judging timeout."""
        started = self.clock()
        try:
            self._ask("Warm up listing", ["Is this item a test?"], timeout=timeout)
        except Exception as exc:
            self._emit(outcome="warm_up_failed", error_type=type(exc).__name__)
            return False
        with self._lock:
            self._down_until = 0.0
        self._emit(outcome="warmed_up", elapsed_seconds=round(self.clock() - started, 3))
        return True

    def _emit(self, **fields):
        if self.event_sink is not None:
            with contextlib.suppress(Exception):
                self.event_sink("ai_judge", **fields)

    def _ask(self, title: str, texts: list[str], timeout: float | None = None) -> list[float]:
        numbered = "\n".join(f"{index}. {text}" for index, text in enumerate(texts, 1))
        body = {
            "model": self.model,
            "stream": False,
            "think": False,
            "keep_alive": -1,
            "options": {"temperature": 0, "num_predict": 16 + 8 * len(texts)},
            "format": {
                "type": "object",
                "properties": {"answers": {"type": "array", "items": {"enum": ["yes", "no"]},
                                           "minItems": len(texts), "maxItems": len(texts)}},
                "required": ["answers"],
            },
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Listing title: {title}\n\nQuestions:\n{numbered}\n\n"
                                            "Reply with JSON: {\"answers\": [one \"yes\" or \"no\" per question]}"},
            ],
        }
        request = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
        with self.opener(request, timeout=timeout or TIMEOUT_SECONDS) as response:
            content = json.loads(response.read() or b"{}")["message"]["content"]
        answers = json.loads(content)["answers"]
        if len(answers) != len(texts):
            raise ValueError("wrong number of answers")
        return [YES if str(answer).strip().lower() == "yes" else NO for answer in answers]

    def judge(self, title: str, questions: dict[str, str]) -> dict[str, float] | None:
        """{id: P(yes)} for each question about this title, or None when the judge can't answer now."""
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
        if self.clock() < self._down_until:
            return None
        started = self.clock()
        keys = list(missing)[:16]
        try:
            answers = self._ask(title, [missing[key] for key in keys])
        except Exception as exc:
            with self._lock:
                self._down_until = self.clock() + RETRY_AFTER_SECONDS
            self._emit(outcome="unavailable", error_type=type(exc).__name__,
                       elapsed_seconds=round(self.clock() - started, 3))
            return None
        with self._lock:
            for key, p in zip(keys, answers, strict=True):
                result[key] = p
                self._cache[(title, missing[key])] = p
            while len(self._cache) > CACHE_MAX:
                self._cache.popitem(last=False)
        self._emit(outcome="answered", questions=len(keys), yes=sum(p >= THRESHOLD for p in answers),
                   elapsed_seconds=round(self.clock() - started, 3))
        return result
