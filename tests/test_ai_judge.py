"""Optional AI check on requests: a local model answers yes/no about matching titles."""

import io
import json
import time

from discord_bridge import ai_judge
from discord_bridge.ai_judge import AiJudge, check_id, question
from discord_bridge.elite_signal import EliteSignal
from discord_bridge.request_render import render_request_message
from discord_bridge.request_store import RequestStore, request_snapshot

KEY = "e" * 40


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Ollama:
    """Fake Ollama /api/chat: one question per call, answered by a (title, question) -> yes/no function."""

    def __init__(self, decide=None, fail=False):
        self.calls, self.decide, self.fail = [], decide or (lambda title, q: "yes"), fail

    def __call__(self, req, timeout):
        body = json.loads(req.data)
        self.calls.append(body)
        if self.fail:
            raise OSError("connection refused")
        prompt = body["messages"][1]["content"]
        title = prompt.split("\n", 1)[0].removeprefix("Listing title: ")
        text = prompt.split("Question: ", 1)[1].split("\n", 1)[0]
        content = json.dumps({"product": "something", "answer": self.decide(title, text)})
        return Response(json.dumps({"message": {"content": content}}).encode())


def test_question_wording_matches_the_elite_service():
    assert question(None, False) is None and question("", False, "grill") is None
    assert question("a salt and pepper grinder", False) == "Is this item a salt and pepper grinder?"
    assert question(None, True, "air fryer").startswith("Is this product an air fryer itself, not a part")
    assert question(" a  coffee grinder ", True).startswith("Is this product a coffee grinder itself")
    assert len(check_id("x")) == 16


def test_judge_asks_once_per_title_caches_and_backs_off_when_down():
    clock = [0.0]
    fake = Ollama(lambda title, q: "yes" if "Pepper" in title else "no")
    judge = AiJudge("http://ollama:11434", opener=fake, clock=lambda: clock[0])
    qs = {"a": "Is this item a salt and pepper grinder?", "b": "Is this item a pepper mill?"}
    assert judge.judge("Salt and Pepper Grinder Set", qs) == {"a": 0.9, "b": 0.9}
    assert judge.judge("Angle Grinder Sanding Pads", qs) == {"a": 0.1, "b": 0.1}
    assert judge.judge("Salt and Pepper Grinder Set", qs) == {"a": 0.9, "b": 0.9}  # cached
    # One question per call: asked together, the model answered by position instead of by title.
    assert len(fake.calls) == 4 and fake.calls[0]["think"] is False and fake.calls[0]["model"] == "qwen3:4b"
    assert fake.calls[0]["keep_alive"] == -1 and fake.calls[0]["format"]["required"] == ["product", "answer"]
    down = AiJudge("http://ollama:11434", opener=Ollama(fail=True), clock=lambda: clock[0])
    assert down.judge("Coffee Grinder", qs) is None
    calls = down.opener.calls
    assert down.judge("Coffee Grinder", qs) is None and len(calls) == 1  # skipped while backing off
    clock[0] += ai_judge.RETRY_AFTER_SECONDS + 1
    down.opener.fail = False
    assert down.judge("Coffee Grinder", qs) == {"a": 0.9, "b": 0.9}


def watch_with(check):
    return {"watches": [], "searches": [], "categoryMap": {"kitchen": "kitchen-appliances"},
            "aiChecks": [check]}


def test_forwarded_items_carry_answers_for_the_checks_their_title_concerns(monkeypatch):
    monkeypatch.setattr(EliteSignal, "_run", lambda self: None)
    fake = Ollama(lambda title, q: "yes" if "Pepper" in title else "no")
    signal = EliteSignal("https://elite.example/v2/signals/items", KEY,
                         ai_judge=AiJudge("http://ollama:11434", opener=fake))
    text = "Is this item a salt and pepper grinder?"
    signal.set_watch(watch_with({"id": check_id(text), "question": text, "words": ["grinder"],
                                 "categoryIds": []}))
    payload = [{"itemId": "1", "title": "Salt and Pepper Grinders, 2 pack", "category": "kitchen"},
               {"itemId": "2", "title": "Angle Grinder Sanding Pads", "category": "tools"},
               {"itemId": "3", "title": "Throw Pillow", "category": "home"}]
    signal.ai_answers(payload)
    assert payload[0]["ai"] == {check_id(text): 0.9} and payload[1]["ai"] == {check_id(text): 0.1}
    assert "ai" not in payload[2] and len(fake.calls) == 2  # "Throw Pillow" never mentions a grinder
    # A department-limited check skips other departments.
    signal.set_watch(watch_with({"id": check_id(text), "question": text, "words": [],
                                 "categoryIds": ["kitchen-appliances"]}))
    payload = [{"itemId": "4", "title": "Grinder", "category": "tools"}]
    signal.ai_answers(payload)
    assert "ai" not in payload[0]


def test_discord_requests_go_to_elite_only_when_changed(monkeypatch, tmp_path):
    monkeypatch.setattr(EliteSignal, "_run", lambda self: None)
    posts = []

    def opener(req, timeout):
        posts.append((req.full_url, json.loads(req.data)))
        return Response(b'{"stored": 1}')

    store = RequestStore(tmp_path / "q.sqlite3", guild_id="1" * 18)
    store.add("2" * 18, "grinder", description="a salt and pepper grinder")
    store.add("2" * 18, "vacuum", item_only=True, min_value=50)
    signal = EliteSignal("https://elite.example/v2/signals/items", KEY, opener=opener)
    signal.discord_requests = lambda: request_snapshot(store.path)
    assert signal.send_discord_requests(now=100) is True
    url, body = posts[0]
    assert url == "https://elite.example/v2/signals/discord-requests"
    assert body["members"]["2" * 18] == [
        {"id": "1", "query": "grinder", "minValueCents": None, "description": "a salt and pepper grinder",
         "itemOnly": False},
        {"id": "2", "query": "vacuum", "minValueCents": 5000, "description": None, "itemOnly": True}]
    assert signal.send_discord_requests(now=200) is False  # unchanged
    store.add("2" * 18, "tablet")
    assert signal.send_discord_requests(now=300) is True and len(posts) == 2


def test_dm_drops_items_the_ai_said_no_to_and_marks_checked_ones(tmp_path):
    from test_discord_requests import USER, observe, product, ready

    store = ready(tmp_path)
    store.add(USER, "grinder", description="a salt and pepper grinder", now=10)
    text = "Is this item a salt and pepper grinder?"
    observe(store, [product("Salt and Pepper Grinder Set", "101101101", available=True),
                    product("Angle Grinder Sanding Pads", "202202202", available=True)], now=20)
    sent, dropped = [], []
    for _ in range(2):
        job = store.claim(now=21)
        [(item_id, title, questions)] = store.ai_pending(job)
        assert questions == {check_id(text): text}
        store.save_ai(item_id, {check_id(text): 0.9 if "Pepper" in title else 0.1}, now=21)
        assert store.ai_pending(job) == []
        checked = store.validate(job, now=22)
        if checked is None:
            dropped.append(title)
            continue
        sent.append(title)
        assert checked["ai_checked"] == ["a salt and pepper grinder"]
        body = render_request_message(checked)["embeds"][0]["description"]
        assert "✓ AI-checked: a salt and pepper grinder" in body
        store.settle(checked, "sent", now=23)
    assert sent == ["Salt and Pepper Grinder Set"] and dropped == ["Angle Grinder Sanding Pads"]


def test_no_ai_answer_still_sends_without_the_mark(tmp_path):
    from test_discord_requests import USER, observe, product, ready

    store = ready(tmp_path)
    store.add(USER, "vacuum", item_only=True, now=10)
    observe(store, [product("Shark Vacuum Filter", "303303303", available=True)], now=20)
    job = store.validate(store.claim(now=21), now=22)
    assert job is not None and job["ai_checked"] == []


def test_warm_up_runs_one_real_question_and_clears_a_back_off():
    fake = Ollama()
    judge = AiJudge("http://ollama:11434", opener=fake)
    judge._down_until = 99.0
    assert judge.warm_up() is True and judge._down_until == 0.0
    assert fake.calls[0]["keep_alive"] == -1 and len(fake.calls) == 1

def test_health_reports_an_outage_until_an_answer_arrives_and_emits_recovery():
    clock, wall, events = [0.0], [1000.0], []
    fake = Ollama(fail=True)
    judge = AiJudge("http://ollama:11434", lambda event, **f: events.append(f["outcome"]), opener=fake,
                    clock=lambda: clock[0], wall=lambda: wall[0])
    assert judge.status()["ok"] is True  # starting up is not an outage
    assert judge.probe() is False
    wall[0] += 200
    status = judge.status()
    assert status["ok"] is False and status["failing_seconds"] == 200 and status["error_type"] == "OSError"
    fake.fail = False
    clock[0] += ai_judge.RETRY_AFTER_SECONDS + 1
    assert judge.judge("Pepper Mill", {"a": "Is this item a pepper mill?"}) == {"a": 0.9}
    assert judge.status()["ok"] is True and judge.status()["error_type"] is None
    assert events == ["probe_failed", "recovered", "answered"]


def test_a_failure_part_way_keeps_the_answers_already_given():
    fake = Ollama()
    judge = AiJudge("http://ollama:11434", opener=fake)
    calls = []

    def flaky(req, timeout):
        calls.append(1)
        if len(calls) == 2:
            raise TimeoutError
        return fake(req, timeout)

    judge.opener = flaky
    assert judge.judge("Grinder", {"a": "Is this item a grinder?", "b": "Is this item a mill?"}) == {"a": 0.9}
    judge.opener = Ollama()
    assert judge.judge("Other", {"a": "Is this item a grinder?"}) is None  # backing off: no answers


def test_from_env_shares_one_judge_per_process(monkeypatch):
    monkeypatch.setattr(ai_judge, "_shared", {})
    monkeypatch.setattr(AiJudge, "watch", lambda self, stop=None: None)
    monkeypatch.delenv("AI_JUDGE_URL", raising=False)
    assert AiJudge.from_env() is None and AiJudge.current() is None
    monkeypatch.setenv("AI_JUDGE_URL", "http://ollama:11434")
    first = AiJudge.from_env()
    assert AiJudge.from_env() is first and AiJudge.current() is first


def test_dm_says_the_ai_check_was_skipped_when_the_ai_had_no_answer(tmp_path):
    from test_discord_requests import USER, observe, product, ready

    store = ready(tmp_path)
    store.add(USER, "grinder", description="a salt and pepper grinder", now=10)
    observe(store, [product("Salt and Pepper Grinder Set", "404404404", available=True)], now=20)
    job = store.validate(store.claim(now=21), now=22)
    assert job is not None and job["ai_checked"] == [] and job["ai_skipped"] == ["a salt and pepper grinder"]
    body = render_request_message(job)["embeds"][0]["description"]
    assert "AI check skipped: our AI checker had an internal issue" in body
