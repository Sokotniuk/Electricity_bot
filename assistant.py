"""The AI assistant: understands "Мукачево", "Львів, Шевченка 10" or "kyiv group 19" and finds
the operator and the group with tools, never by guessing.

Any OpenAI-compatible chat API with tool calling works: Groq (free tier, the default), Google
Gemini's OpenAI endpoint, OpenRouter, a local Ollama. The model only proposes a subscription: the
user confirms it with a button, and every id it passes is checked against the registry first.
"""

from __future__ import annotations

import json
import re
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import timedelta

import logic
from outages import Outages, OutagesError, get_operator, get_region, regions
from storage import Storage

log = logging.getLogger(__name__)

MAX_STEPS = 8
MAX_TOOL_CHARS = 12000
MAX_CHOICES_SHOWN = 12
PER_USER_PER_HOUR = 20

SYSTEM = """Ти — помічник Telegram-бота про графіки погодинних відключень світла в Україні.
Користувач пише область, місто, адресу або чергу українською, російською чи іншою мовою, з помилками й скороченнями
(Киев = Київ, Львов = Львів, Днепр = Дніпро, улица = вулиця, очередь/группа = черга/група).
Твоє завдання: за допомогою інструментів знайти оператора й чергу (групу) і запропонувати підписку.

Як діяти:
1. Сам визнач область за назвою міста чи села (Мукачево → Закарпатська, Бровари → Київська).
   Виклич region_operators з id області (латиницею, напр. zakarpatska, kyiv — це саме місто Київ, kyivska — область),
   щоб узяти точні id операторів. В області може бути кілька операторів.
2. Якщо в оператора has_address_search=true і користувач дав адресу — пройди кроки пошуку:
   search_address для кроку 0 (path=[]), обери відповідний варіант, потім крок 1 з path=[id0] і т. д.,
   а коли кроки скінчилися — resolve_address. Якщо назва варіанта точно збігається з написаним
   (Львів → «Львів (Львівська громада)»), бери його й іди далі, не перепитуючи. Питай користувача
   лише коли справді незрозуміло, перелічивши 2–5 варіантів.
   Якщо exact_match=false для номера будинку — скажи, що такого номера в довіднику оператора немає,
   і запропонуй найближчі номери з choices.
3. Коли черга відома (знайдена за адресою або користувач сам її назвав) — виклич propose_subscription.
   Якщо пошуку за адресою немає і черги не знаєш — propose_subscription без group: бот покаже кнопки черг.
   Не перепитуй, якщо черга очевидна («група 19» у Києві → 19.1): одразу пропонуй.
4. Якщо оператор не публікує графіків (available=false) — поясни коротко, використавши note.
5. Можеш показати графік вже відомої черги через get_schedule.

Ніколи не вигадуй id, черг чи годин — лише з відповідей інструментів. Відповідай коротко,
тією ж мовою, якою пише користувач (по-русски — по-русски, українською — українською), без markdown.
У search_address передавай назви так, як вони в довіднику — українською (Шевченко → Шевченка, Киев → Київ)."""

TOOLS = [
    {"type": "function", "function": {
        "name": "region_operators",
        "description": "Оператори (обленерго, ДТЕК, YASNO) однієї області: id, чи публікує графіки, черги, чи є пошук за адресою.",
        "parameters": {"type": "object", "properties": {
            "region_id": {"type": "string", "enum": [r.id for r in regions()]}},
            "required": ["region_id"]}}},
    {"type": "function", "function": {
        "name": "search_address",
        "description": "Один крок пошуку адреси в довіднику оператора. Повертає варіанти {id, label} і що питає наступний крок.",
        "parameters": {"type": "object", "properties": {
            "operator_id": {"type": "string"},
            "path": {"type": "array", "items": {"type": "string"},
                     "description": "id, обрані на попередніх кроках (порожній для кроку 0)"},
            "query": {"type": "string", "description": "що шукати на цьому кроці: місто, вулицю чи номер будинку"}},
            "required": ["operator_id", "path", "query"]}}},
    {"type": "function", "function": {
        "name": "resolve_address",
        "description": "Черги повністю обраної адреси (path з id усіх кроків).",
        "parameters": {"type": "object", "properties": {
            "operator_id": {"type": "string"},
            "path": {"type": "array", "items": {"type": "string"}}},
            "required": ["operator_id", "path"]}}},
    {"type": "function", "function": {
        "name": "get_schedule",
        "description": "Графік черги на сьогодні й завтра, якщо бот його вже знає.",
        "parameters": {"type": "object", "properties": {
            "operator_id": {"type": "string"}, "group": {"type": "string"}},
            "required": ["operator_id", "group"]}}},
    {"type": "function", "function": {
        "name": "propose_subscription",
        "description": "Запропонувати користувачу підписку (він підтвердить кнопкою).",
        "parameters": {"type": "object", "properties": {
            "operator_id": {"type": "string"},
            "group": {"type": "string", "description": "черга/група, якщо відома"},
            "address_label": {"type": "string", "description": "людська адреса, напр. 'Тернопіль, вул. Руська, 1'"},
            "address_key": {"type": "string", "description": "address з resolve_address, якщо він був"}},
            "required": ["operator_id"]}}},
]


@dataclass
class Proposal:
    operator_id: str
    group: str | None = None
    address_label: str | None = None
    address_key: str | None = None


@dataclass
class Reply:
    text: str
    proposal: Proposal | None = None


def T(user_text: str, uk: str, ru: str) -> str:
    return ru if logic.is_russian(user_text) else uk


class Assistant:
    def __init__(self, client, model: str, outages: Outages, storage: Storage):
        self.client, self.model, self.outages, self.storage = client, model, outages, storage
        self._history: dict[int, list] = {}
        self._calls: dict[int, deque] = defaultdict(deque)

    @classmethod
    def from_settings(cls, api_key: str, base_url: str, model: str, outages: Outages, storage: Storage):
        from openai import OpenAI

        return cls(OpenAI(api_key=api_key, base_url=base_url, timeout=60, max_retries=4), model, outages, storage)

    # ---------- tools ----------

    def _region_operators(self, region_id: str) -> dict:
        r = get_region(region_id)
        if r is None:
            return {"error": "невідома область"}
        ops = []
        for op_id in r.operators:
            op = get_operator(op_id)
            item = {"id": op.id, "name": op.name}
            if not op.available:
                item["available"] = False
                item["note"] = (op.note or "")[:200]
            else:
                item["groups"] = f"{op.group_label} {op.groups[0]}…{op.groups[-1]}"
                if op.lookup is not None:
                    item["has_address_search"] = True
                if op.by_address:
                    item["needs_address"] = True
            ops.append(item)
        return {"region": r.name, "occupied": r.occupied, "operators": ops}

    def _search(self, operator_id: str, path: list, query: str) -> dict:
        op = get_operator(operator_id)
        if op is None or op.lookup is None:
            return {"error": "в цього оператора немає пошуку за адресою"}
        steps = op.lookup.steps
        if len(path) >= len(steps):
            return {"error": "усі кроки вже пройдено — виклич resolve_address"}
        step = steps[len(path)]
        try:
            choices = self.outages.options(operator_id, [str(p) for p in path], query)
        except OutagesError as err:
            return {"error": f"довідник не відповідає: {err}"}
        norm = lambda t: re.sub(r"[\s\-]", "", t).casefold()
        exact = [c for c in choices if norm(c.label) == norm(query)]
        if exact:
            choices = exact
        return {
            "step": len(path), "asks": step.prompt, "is_last_step": len(path) == len(steps) - 1,
            "exact_match": bool(exact),
            "choices": [{"id": c.id, "label": c.label} for c in choices[:MAX_CHOICES_SHOWN]],
            "more": max(0, len(choices) - MAX_CHOICES_SHOWN),
        }

    def _resolve(self, operator_id: str, path: list) -> dict:
        try:
            res = self.outages.resolve(operator_id, [str(p) for p in path])
        except OutagesError as err:
            return {"error": str(err)}
        return {"groups": list(res.groups), "address_key": res.address, "other": list(res.other), "reason": res.reason}

    def _schedule(self, operator_id: str, group: str) -> dict:
        today = logic.now_kyiv().date()
        out = {}
        for offset, name in ((0, "today"), (1, "tomorrow")):
            day = today + timedelta(days=offset)
            sched = self.storage.schedule(operator_id, day)
            if group in sched:
                iv = sched[group]
                out[name] = "лише на картинці" if iv is None else [f"{logic.clock(a)}-{logic.clock(b)}" for a, b in iv] or "без відключень"
            else:
                out[name] = "невідомо (бот ще не завантажував або не опубліковано)"
        return out

    def _propose(self, args: dict) -> tuple[dict, Proposal | None]:
        op = get_operator(args.get("operator_id", ""))
        if op is None:
            return {"error": "невідомий operator_id, візьми його з region_operators"}, None
        if not op.available:
            return {"error": "оператор не публікує графіків", "note": op.note}, None
        group = args.get("group")
        if group:
            m = re.search(r"\d+(?:[.\-,/]\d+)?", str(group))
            group = logic.valid_group(m.group(0), op.groups) if m else None
            if group is None:
                return {"error": f"такої черги немає; черги оператора: {', '.join(op.groups[:20])}…"}, None
        key = args.get("address_key")
        if op.by_address and not (key and group):
            return {"error": "цей оператор дає графік лише за адресою: спершу знайди адресу й resolve_address"}, None
        label = (args.get("address_label") or "")[:80] or None
        return {"ok": True, "shown": "користувач побачить кнопку підтвердження"}, Proposal(op.id, group, label, key if op.by_address else None)

    def _call(self, name: str, args: dict) -> tuple[object, Proposal | None]:
        if name == "region_operators":
            return self._region_operators(str(args.get("region_id", ""))), None
        if name == "search_address":
            return self._search(args.get("operator_id", ""), list(args.get("path") or []), str(args.get("query", ""))), None
        if name == "resolve_address":
            return self._resolve(args.get("operator_id", ""), list(args.get("path") or [])), None
        if name == "get_schedule":
            return self._schedule(args.get("operator_id", ""), str(args.get("group", ""))), None
        if name == "propose_subscription":
            return self._propose(args)
        return {"error": f"немає інструмента {name}"}, None

    # ---------- the loop ----------

    def allowed(self, user_id: int) -> bool:
        now, calls = time.monotonic(), self._calls[user_id]
        while calls and now - calls[0] > 3600:
            calls.popleft()
        if len(calls) >= PER_USER_PER_HOUR:
            return False
        calls.append(now)
        return True

    def reset(self, user_id: int) -> None:
        self._history.pop(user_id, None)

    def ask(self, user_id: int, text: str) -> Reply:
        if not self.allowed(user_id):
            return Reply(T(text, "Забагато запитів за годину 🙂 Спробуйте пізніше або оберіть область кнопками: /region",
                           "Слишком много запросов за час 🙂 Попробуйте позже или выберите область кнопками: /region"))
        history = self._history.get(user_id, [])
        lang = ("\n\nКористувач пише російською: УСІ твої відповіді — російською мовою."
                if logic.is_russian(text) else "\n\nВідповідай українською.")
        messages = [{"role": "system", "content": SYSTEM + lang}, *history, {"role": "user", "content": text[:500]}]
        proposal = resolved = None
        try:
            for _ in range(MAX_STEPS):
                resp = self.client.chat.completions.create(
                    model=self.model, messages=messages, tools=TOOLS, tool_choice="auto", temperature=0.2,
                )
                msg = resp.choices[0].message
                calls = msg.tool_calls or []
                messages.append({"role": "assistant", "content": msg.content or "",
                                 **({"tool_calls": [c.model_dump() if hasattr(c, "model_dump") else c for c in calls]} if calls else {})})
                if not calls:
                    break
                for call in calls:
                    try:
                        args = json.loads(call.function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    log.info("tool %s %s", call.function.name, args)
                    result, proposed = self._call(call.function.name, args)
                    proposal = proposed or proposal
                    if call.function.name == "resolve_address" and len(result.get("groups") or []) == 1:
                        resolved = (args.get("operator_id", ""), result["groups"][0], result.get("address_key"))
                    messages.append({"role": "tool", "tool_call_id": call.id,
                                     "content": json.dumps(result, ensure_ascii=False)[:MAX_TOOL_CHARS]})
            else:
                messages.append({"role": "assistant", "content": "Не вдалося знайти за кілька кроків."})
        except Exception as err:  # API down, quota, bad model id …
            log.warning("LLM error: %s", err)
            return Reply(T(text, "ШІ-помічник зараз недоступний. Оберіть область кнопками: /region",
                           "ИИ-помощник сейчас недоступен. Выберите область кнопками: /region"))
        if proposal is None and resolved:  # the model found the queue but forgot to propose it
            proposal = self._propose({"operator_id": resolved[0], "group": resolved[1],
                                      "address_key": resolved[2], "address_label": text[:80]})[1]
        answer = (messages[-1].get("content") or "").strip() if messages[-1]["role"] == "assistant" else ""
        answer = re.sub(r"\*\*|__|`|\[Підписатися\]", "", answer).strip()
        if re.search(r"\b(?:propose_subscription|search_address|resolve_address|region_operators|get_schedule)\s*\(", answer):
            answer = ""  # the model wrote a tool call as text
        if not answer:
            answer = (T(text, "Знайшов 👇", "Нашёл 👇") if proposal else
                      T(text, "Не зрозумів. Напишіть місто й адресу, напр. «Мукачево» або «Львів, Шевченка 10».",
                        "Не понял. Напишите город и адрес, например «Мукачево» или «Львов, Шевченко 10»."))
        # Keep this turn whole (tool results too) so "1" or "Шевченка Т." can continue the search;
        # older turns only as plain text, to stay under the free tier's tokens per minute.
        plain = [m for m in history if m["role"] in ("user", "assistant") and not m.get("tool_calls")]
        turn = messages[1 + len(history):]
        if sum(len(str(m.get("content") or "")) for m in turn) > 8000:
            turn = [m for m in turn if m["role"] in ("user", "assistant") and not m.get("tool_calls")]
        kept = (plain + turn)[-14:]
        while kept and kept[0]["role"] != "user":  # never start with a tool result cut from its call
            kept.pop(0)
        self._history[user_id] = kept
        return Reply(answer, proposal)
