import json
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ua_outages import DaySchedule, Outage  # noqa: E402

import logic  # noqa: E402
from assistant import Assistant  # noqa: E402
from outages import OutagesError, to_intervals  # noqa: E402
from service import Service  # noqa: E402
from storage import Storage  # noqa: E402

K = logic.KYIV
DEC17, DEC18 = date(2026, 12, 17), date(2026, 12, 18)
ZAK, LVIV = "zakarpattia-oe", "lviv-oe"


def sched(day: date, **groups) -> DaySchedule:
    """sched(DEC17, _1_1=[(840, 1020)]) -> a DaySchedule like the library returns."""
    out = {}
    for key, intervals in groups.items():
        g = key.lstrip("_").replace("_", ".")
        out[g] = tuple(Outage(logic.at(day, a), logic.at(day, b)) for a, b in intervals)
    return DaySchedule(day, groups=out)


# ---------- time logic ----------

def test_timeline_joins_over_midnight_and_marks_open_end():
    tl = logic.timeline({DEC17: [(1350, 1440)], DEC18: [(0, 120), (600, 1440)]})
    assert [(o.start, o.end, o.open_end) for o in tl] == [
        (datetime(2026, 12, 17, 22, 30, tzinfo=K), datetime(2026, 12, 18, 2, 0, tzinfo=K), False),
        (datetime(2026, 12, 18, 10, 0, tzinfo=K), datetime(2026, 12, 19, 0, 0, tzinfo=K), True),
    ]


def test_state_and_events():
    tl = logic.timeline({DEC17: [(360, 510), (840, 1020)]})
    now = datetime(2026, 12, 17, 13, 30, tzinfo=K)
    assert logic.state(now, tl) == logic.State(False, datetime(2026, 12, 17, 14, 0, tzinfo=K))
    assert [e.kind for e in logic.due_events(now, tl, 30)] == ["off"]
    assert logic.due_events(now, tl, 15) == []
    later = datetime(2026, 12, 17, 16, 45, tzinfo=K)
    assert [(e.kind, e.at.hour) for e in logic.due_events(later, tl, 30)] == [("on", 17)]


def test_no_power_on_warning_at_end_of_known_schedule():
    tl = logic.timeline({DEC17: [(1350, 1440)]})
    now = datetime(2026, 12, 17, 23, 40, tzinfo=K)
    assert logic.due_events(now, tl, 30) == [] and logic.state(now, tl).uncertain


def test_groups_and_texts():
    std = tuple(f"{q}.{s}" for q in range(1, 7) for s in (1, 2))
    assert logic.valid_group("3-2", std) == "3.2" and logic.valid_group("7.1", std) is None
    assert logic.valid_group("19", tuple(f"{n}.1" for n in range(1, 61))) == "19.1"  # Kyiv: "група 19"
    assert logic.duration(timedelta(minutes=150)) == "2 год 30 хв"
    text = logic.format_day(DEC17, DEC17, "1.1", [(360, 510), (840, 1020)], "група")
    assert "група 1.1" in text and "06:00 – 08:30" in text and "Без світла: 5 год 30 хв" in text


def test_library_schedule_to_intervals():
    s = sched(DEC17, _1_1=[(360, 510), (1410, 1440)])
    assert to_intervals(s, "1.1") == [(360, 510), (1410, 1440)]
    assert to_intervals(s, "2.1") is None


# ---------- storage ----------

def test_migrates_zakarpattia_only_database(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE users (user_id INTEGER PRIMARY KEY, grp TEXT, lead INTEGER NOT NULL DEFAULT 30,
            warn_off INTEGER NOT NULL DEFAULT 1, warn_on INTEGER NOT NULL DEFAULT 1,
            notify_new INTEGER NOT NULL DEFAULT 1, quiet INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE schedules (day TEXT, grp TEXT, intervals TEXT);
        INSERT INTO users(user_id, grp, lead) VALUES (7, '3.2', 15);
    """)
    db.commit()
    db.close()
    user = Storage(path).user(7)
    assert (user.operator, user.grp, user.lead, user.subscribed) == (ZAK, "3.2", 15, True)


# ---------- service ----------

class FakeOutages:
    def __init__(self):
        self.data: dict[str, dict] = {}
        self.calls: list = []
        self.error = False

    def fetch(self, operator_id, addresses=()):
        self.calls.append((operator_id, tuple(addresses)))
        if self.error:
            raise OutagesError("down")
        return self.data.get(operator_id, {})


class Clock:
    def __init__(self, moment):
        self.moment, self.mono = moment, 1000.0

    def __call__(self):
        return self.moment


@pytest.fixture
def env(tmp_path):
    storage, fake, outbox = Storage(str(tmp_path / "t.db")), FakeOutages(), []
    clock = Clock(datetime(2026, 12, 17, 13, 0, tzinfo=K))
    service = Service(storage, fake, lambda uid, text: outbox.append((uid, text)), now=clock, clock=lambda: clock.mono)
    return storage, fake, outbox, clock, service


def test_fetches_only_operators_in_use_and_respects_interval(env):
    storage, fake, outbox, clock, service = env
    storage.subscribe(1, ZAK, "1.1")
    storage.subscribe(2, LVIV, "2.1")
    service.refresh()
    assert sorted(op for op, _ in fake.calls) == [LVIV, ZAK]
    service.refresh()
    assert len(fake.calls) == 2  # too soon: nobody is asked again
    clock.mono += 600
    service.refresh()
    assert len(fake.calls) == 4


def test_per_address_operator_gets_its_addresses(env):
    storage, fake, _, _, service = env
    storage.subscribe(1, "ternopil-oe", "2.2", address="12345", address_label="Тернопіль, вул. Руська, 1")
    service.refresh()
    assert fake.calls == [("ternopil-oe", ("12345",))]


def test_announces_new_and_changed_only_to_affected_users(env):
    storage, fake, outbox, clock, service = env
    storage.subscribe(1, ZAK, "1.1")
    storage.subscribe(2, ZAK, "2.1")
    storage.subscribe(3, LVIV, "1.1")
    fake.data[ZAK] = {DEC17: sched(DEC17, _1_1=[(840, 1020)], _2_1=[])}
    service.refresh()
    assert outbox == []  # first run of an operator is silent

    fake.data[ZAK][DEC18] = sched(DEC18, _1_1=[(600, 720)], _2_1=[(60, 120)])
    clock.mono += 600
    service.refresh()
    assert sorted(uid for uid, _ in outbox) == [1, 2] and all("Опубліковано" in t for _, t in outbox)

    outbox.clear()
    fake.data[ZAK][DEC18] = sched(DEC18, _1_1=[(600, 780)], _2_1=[(60, 120)])
    clock.mono += 600
    service.refresh()
    assert [uid for uid, _ in outbox] == [1] and "змінився" in outbox[0][1]


def test_source_down_keeps_going(env):
    storage, fake, outbox, _, service = env
    storage.subscribe(1, ZAK, "1.1")
    fake.error = True
    assert "помилка" in service.refresh() and outbox == []


def test_warnings_once_and_respect_settings(env):
    storage, fake, outbox, clock, service = env
    for uid in (1, 2, 3):
        storage.subscribe(uid, ZAK, "1.1")
    storage.toggle(2, "warn_off")
    storage.set_lead(3, 15)
    fake.data[ZAK] = {DEC17: sched(DEC17, _1_1=[(840, 1020)])}
    service.refresh()

    clock.moment = datetime(2026, 12, 17, 13, 31, tzinfo=K)
    assert service.tick() == 1 and outbox[0][0] == 1 and "вимкнуть" in outbox[0][1] and "до 17:00" in outbox[0][1]
    assert service.tick() == 0
    clock.moment = datetime(2026, 12, 17, 13, 46, tzinfo=K)
    service.tick()
    assert [uid for uid, _ in outbox] == [1, 3]
    outbox.clear()
    clock.moment = datetime(2026, 12, 17, 16, 40, tzinfo=K)
    service.tick()
    assert sorted(uid for uid, _ in outbox) == [1, 2] and all("увімкнути" in t for _, t in outbox)


def test_quiet_mode(env):
    storage, fake, outbox, clock, service = env
    storage.subscribe(1, ZAK, "2.1")
    storage.subscribe(2, ZAK, "2.1")
    storage.toggle(2, "quiet")
    fake.data[ZAK] = {DEC17: sched(DEC17, _2_1=[(1410, 1440)])}
    service.refresh()
    clock.moment = datetime(2026, 12, 17, 23, 5, tzinfo=K)
    service.tick()
    assert [uid for uid, _ in outbox] == [1]


def test_status_text_names_operator(env):
    storage, fake, _, clock, service = env
    storage.subscribe(1, LVIV, "1.1")
    assert "Львівобленерго" in service.status_text(storage.user(1))
    fake.data[LVIV] = {DEC17: sched(DEC17, _1_1=[(840, 1020)])}
    service.refresh()
    clock.moment = datetime(2026, 12, 17, 15, 0, tzinfo=K)
    text = service.status_text(storage.user(1))
    assert "світла немає" in text and "о 17:00" in text and "група 1.1" in text  # LOE says "група"


# ---------- assistant with a scripted model ----------

def tool_call(name, args, i=0):
    raw = json.dumps(args, ensure_ascii=False)
    return SimpleNamespace(id=f"c{i}", type="function", function=SimpleNamespace(name=name, arguments=raw),
                           model_dump=lambda: {"id": f"c{i}", "type": "function",
                                               "function": {"name": name, "arguments": raw}})


class ScriptedLLM:
    """Answers with the given steps in order; records what the bot sent back."""

    def __init__(self, steps):
        self.steps, self.seen = list(steps), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        self.seen.append(list(kwargs["messages"]))
        step = self.steps.pop(0)
        msg = (SimpleNamespace(content=None, tool_calls=[tool_call(*step)]) if isinstance(step, tuple)
               else SimpleNamespace(content=step, tool_calls=None))
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class FakeLookup:
    def options(self, operator_id, path, query):
        return [SimpleNamespace(id="10", label="Тернопіль")]

    def resolve(self, operator_id, path):
        return SimpleNamespace(groups=("2.2",), address="T-1", other=(), reason=None)


def make(steps, tmp_path):
    llm = ScriptedLLM(steps)
    return Assistant(llm, "test-model", FakeLookup(), Storage(str(tmp_path / "a.db"))), llm


def test_assistant_proposes_after_tools(tmp_path):
    a, llm = make([("region_operators", {"region_id": "zakarpatska"}),
                   ("propose_subscription", {"operator_id": ZAK, "group": "черга 3-2"}),
                   "Мукачево — Закарпаттяобленерго, черга 3.2"], tmp_path)
    reply = a.ask(1, "мукачево 3.2")
    assert reply.proposal.operator_id == ZAK and reply.proposal.group == "3.2"
    assert "Закарпат" in reply.text
    region = json.loads(llm.seen[1][-1]["content"])
    assert region["operators"][0]["id"] == ZAK


def test_assistant_rejects_made_up_ids(tmp_path):
    a, llm = make([("propose_subscription", {"operator_id": "mars-oe", "group": "1.1"}), "Не знайшов"], tmp_path)
    reply = a.ask(1, "Марс")
    assert reply.proposal is None and "error" in llm.seen[1][-1]["content"]


def test_assistant_walks_address_search(tmp_path):
    a, llm = make([
        ("search_address", {"operator_id": "ternopil-oe", "path": [], "query": "Тернопіль"}),
        ("propose_subscription", {"operator_id": "ternopil-oe", "group": "2.2"}),  # no address: refused
        ("resolve_address", {"operator_id": "ternopil-oe", "path": ["10", "20", "1"]}),
        ("propose_subscription", {"operator_id": "ternopil-oe", "group": "2.2", "address_key": "T-1",
                                  "address_label": "Тернопіль, вул. Руська, 1"}),
        "Ваша черга 2.2",
    ], tmp_path)
    reply = a.ask(1, "Тернопіль, Руська 1")
    assert "Тернопіль" in llm.seen[1][-1]["content"]  # search result went back to the model
    assert "лише за адресою" in llm.seen[2][-1]["content"]
    assert reply.proposal.address_key == "T-1" and reply.proposal.group == "2.2"


def test_assistant_survives_api_errors(tmp_path):
    def boom(**kwargs):
        raise RuntimeError("quota")
    a = Assistant(SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=boom))),
                  "m", FakeLookup(), Storage(str(tmp_path / "b.db")))
    assert "/region" in a.ask(1, "Київ").text


def test_assistant_rate_limit(tmp_path):
    a, _ = make(["ok"] * 30, tmp_path)
    texts = [a.ask(1, "x").text for _ in range(21)]
    assert "Забагато" in texts[-1] and "Забагато" not in texts[0]


def test_assistant_proposes_when_model_forgets(tmp_path):
    a, _ = make([("resolve_address", {"operator_id": "lviv-oe", "path": ["1", "2", "3"]}), "Ваша група 2.2"], tmp_path)
    reply = a.ask(1, "Львів, Шевченка 9")
    assert reply.proposal.operator_id == "lviv-oe" and reply.proposal.group == "2.2"


def test_russian_and_worded_groups():
    std = tuple(f"{q}.{s}" for q in range(1, 7) for s in (1, 2))
    assert logic.valid_group("очередь 3.2", std) == "3.2"
    assert logic.valid_group("Черга 3-2", std) == "3.2"
    assert logic.valid_group("группа 19", tuple(f"{n}.1" for n in range(1, 61))) == "19.1"
    assert logic.valid_group("Шевченка 10", std) is None  # an address is not a group
    assert logic.is_russian("Львов, улица Шевченко") and not logic.is_russian("Львів, вулиця Шевченка")


def test_guess_region_in_russian(monkeypatch, tmp_path):
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "bot.db"))
    monkeypatch.setenv("LLM_API_KEY", "")
    import importlib
    bot = importlib.import_module("bot")
    assert bot.guess_region("Харьков") == "kharkivska" and bot.guess_region("Одесса") == "odeska"
    assert bot.guess_region("Киев, Крещатик") == "kyiv"


def test_assistant_language_and_leaked_calls(tmp_path):
    a, llm = make([("resolve_address", {"operator_id": "lviv-oe", "path": ["1"]}),
                   'propose_subscription({"operator_id":"lviv-oe"})'], tmp_path)
    reply = a.ask(1, "Львов, улица Шевченко 9")
    assert "російською" in llm.seen[0][0]["content"]
    assert reply.text == "Нашёл 👇" and reply.proposal.group == "2.2"
