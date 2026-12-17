"""Electricity bot: power outage schedules for every region of Ukraine, warnings, AI search.

Run:  python bot.py   (needs BOT_TOKEN in .env, see .env.example; LLM_API_KEY is optional)
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from datetime import timedelta

import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException

import logic
import settings
from assistant import Assistant, Proposal
from outages import Outages, OutagesError, get_operator, get_region, regions
from service import Service
from storage import LEAD_CHOICES, Storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

if not settings.BOT_TOKEN:
    raise SystemExit("BOT_TOKEN is not set. Copy .env.example to .env and put your bot's token there.")

bot = telebot.TeleBot(settings.BOT_TOKEN, parse_mode=None)
storage = Storage(settings.DB_PATH)
outages = Outages()


def send(user_id: int, text: str, **kwargs) -> None:
    try:
        bot.send_message(user_id, text, **kwargs)
    except ApiTelegramException as err:
        if err.error_code == 403:  # the user blocked the bot
            log.info("User %s blocked the bot, removing", user_id)
            storage.remove_user(user_id)
        else:
            log.warning("Could not send to %s: %s", user_id, err)
    except Exception as err:
        log.warning("Could not send to %s: %s", user_id, err)


service = Service(storage, outages, send)
assistant = (Assistant.from_settings(settings.LLM_API_KEY, settings.LLM_BASE_URL, settings.LLM_MODEL, outages, storage)
             if settings.LLM_API_KEY else None)

# ---------- keyboards ----------

BTN_STATUS, BTN_TODAY, BTN_TOMORROW = "⚡ Статус", "📅 Сьогодні", "📅 Завтра"
BTN_IMAGE, BTN_SETTINGS, BTN_PLACE = "🖼 Таблиця", "⚙️ Налаштування", "📍 Змінити місце"


def main_menu() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(BTN_STATUS)
    kb.row(BTN_TODAY, BTN_TOMORROW)
    kb.row(BTN_IMAGE, BTN_SETTINGS, BTN_PLACE)
    return kb


def button(text: str, data: str) -> types.InlineKeyboardButton:
    return types.InlineKeyboardButton(text, callback_data=data)


def regions_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(*[button(("🔒 " if r.occupied else "") + r.name, f"r:{r.id}") for r in regions()])
    return kb


def groups_keyboard(op, current: str | None = None) -> types.InlineKeyboardMarkup:
    width = 6 if len(op.groups) > 24 else 4
    kb = types.InlineKeyboardMarkup(row_width=width)
    kb.add(*[button(("✓ " if g == current else "") + g, f"g:{op.id}:{g}") for g in op.groups])
    if op.lookup is not None:
        kb.row(button("🔎 Знайти чергу за адресою", f"a:{op.id}"))
    return kb


def settings_keyboard(user) -> types.InlineKeyboardMarkup:
    def mark(flag: bool) -> str:
        return "✅" if flag else "▫️"

    kb = types.InlineKeyboardMarkup()
    kb.row(*[button(("● " if user.lead == m else "") + f"{m} хв", f"lead:{m}") for m in LEAD_CHOICES])
    kb.row(button(f"{mark(user.warn_off)} Попереджати про вимкнення", "tog:warn_off"))
    kb.row(button(f"{mark(user.warn_on)} Попереджати про увімкнення", "tog:warn_on"))
    kb.row(button(f"{mark(user.notify_new)} Нові та змінені графіки", "tog:notify_new"))
    kb.row(button(f"{mark(user.quiet)} Тихий режим 23:00–07:00", "tog:quiet"))
    return kb


SETTINGS_TEXT = "⚙️ Налаштування\n\nЗа скільки хвилин попереджати:"
AI_HINT = ("Напишіть ваше місто або адресу (можна й російською), наприклад «Мукачево», «Львів, Шевченка 10» "
           "чи «Київ, група 19.1», і я знайду вашу чергу. Або оберіть область:")
NO_AI_HINT = "Оберіть вашу область:"

HELP = (
    "Я стежу за графіками погодинних відключень у всіх областях України і попереджаю заздалегідь.\n\n"
    "📍 /region — обрати область і чергу (або просто напишіть місто чи адресу)\n"
    "⚡ /status — чи є зараз світло і коли зміниться\n"
    "📅 /today, /tomorrow — графік вашої черги\n"
    "🖼 /image — оригінальна таблиця від оператора\n"
    "⚙️ /settings — за скільки хвилин попереджати, про що, тихий режим"
)

# ---------- choosing a place ----------

#: user -> address search in progress: {"op": id, "path": [...], "labels": [...], "choices": [Choice]}
address_flow: dict[int, dict] = {}
#: token -> what the assistant proposed (callback data is limited to 64 bytes)
proposals: dict[str, tuple[int, Proposal]] = {}


def ask_place(chat_id: int) -> None:
    send(chat_id, AI_HINT if assistant else NO_AI_HINT, reply_markup=regions_keyboard())


def need_place(message) -> bool:
    if storage.user(message.from_user.id).subscribed:
        return False
    ask_place(message.chat.id)
    return True


def show_region(chat_id: int, region_id: str) -> None:
    r = get_region(region_id)
    if r is None:
        return
    if r.occupied:
        send(chat_id, get_operator(r.operators[0]).note or "Тимчасово окупована територія.")
        return
    if len(r.operators) > 1:
        kb = types.InlineKeyboardMarkup()
        for op_id in r.operators:
            kb.row(button(get_operator(op_id).name, f"o:{op_id}"))
        send(chat_id, f"{r.name} область: оберіть оператора (він вказаний у рахунку за світло).", reply_markup=kb)
        return
    show_operator(chat_id, r.operators[0])


def show_operator(chat_id: int, operator_id: str) -> None:
    op = get_operator(operator_id)
    if op is None:
        return
    if not op.available:
        send(chat_id, f"{op.name}: {op.note or 'графіки недоступні.'}")
        return
    note = f"\n\nℹ️ {op.note}" if op.note else ""
    if op.by_address:
        send(chat_id, f"{op.name} показує графік лише за адресою.{note}")
        start_address(chat_id, chat_id, op.id)
        return
    send(chat_id, f"{op.name}: оберіть вашу {op.group_label}у.{note}", reply_markup=groups_keyboard(op))


def start_address(user_id: int, chat_id: int, operator_id: str) -> None:
    op = get_operator(operator_id)
    if op is None or op.lookup is None:
        return
    address_flow[user_id] = {"op": op.id, "path": [], "labels": [], "choices": []}
    ask_step(user_id, chat_id)


def ask_step(user_id: int, chat_id: int) -> None:
    flow = address_flow[user_id]
    op = get_operator(flow["op"])
    step = op.lookup.steps[len(flow["path"])]
    if step.browse:
        return show_choices(user_id, chat_id, "")
    example = f" (наприклад: {step.example})" if step.example else ""
    send(chat_id, f"🔎 {step.prompt}{example}")


def show_choices(user_id: int, chat_id: int, query: str) -> None:
    flow = address_flow[user_id]
    try:
        choices = outages.options(flow["op"], flow["path"], query)
    except OutagesError as err:
        address_flow.pop(user_id, None)
        send(chat_id, f"Довідник оператора не відповідає ({err}). Спробуйте пізніше або оберіть чергу кнопками: /region")
        return
    if not choices:
        send(chat_id, "Нічого не знайшов 🤔 Спробуйте написати інакше (без «вул.», лише назву).")
        return
    flow["choices"] = choices[:30]
    kb = types.InlineKeyboardMarkup(row_width=2 if len(flow["choices"]) > 8 else 1)
    kb.add(*[button(c.label[:60], f"s:{i}") for i, c in enumerate(flow["choices"])])
    send(chat_id, "Оберіть:" + (" (показано перші 30 — уточніть запит)" if len(choices) > 30 else ""), reply_markup=kb)


def choose_step(user_id: int, chat_id: int, index: int) -> None:
    flow = address_flow.get(user_id)
    if not flow or not 0 <= index < len(flow["choices"]):
        return
    choice = flow["choices"][index]
    op = get_operator(flow["op"])
    flow["path"].append(choice.id)
    if op.lookup.steps[len(flow["path"]) - 1].in_label:
        flow["labels"].append(choice.label)
    if len(flow["path"]) < len(op.lookup.steps):
        return ask_step(user_id, chat_id)
    address_flow.pop(user_id, None)
    try:
        res = outages.resolve(op.id, flow["path"])
    except OutagesError as err:
        send(chat_id, f"Не вдалося дізнатися чергу ({err}).")
        return
    place = ", ".join(flow["labels"])
    groups = [g for g in res.groups if g in op.groups]
    if not groups:
        send(chat_id, f"{place}: {res.reason or 'ця адреса не входить до жодної черги.'}")
        return
    if len(groups) == 1:
        return subscribe(user_id, chat_id, op.id, groups[0], res.address, place)
    kb = types.InlineKeyboardMarkup()
    for g in groups:
        token = secrets.token_hex(4)
        proposals[token] = (user_id, Proposal(op.id, g, place, res.address))
        kb.row(button(f"{op.group_label} {g}", f"p:{token}"))
    send(chat_id, f"{place} належить до кількох черг. Оберіть свою:", reply_markup=kb)


def subscribe(user_id: int, chat_id: int, operator_id: str, grp: str,
              address: str | None = None, place: str | None = None) -> None:
    op = get_operator(operator_id)
    storage.subscribe(user_id, operator_id, grp, address if op.by_address else None, place)
    send(chat_id, f"✅ Готово! {op.name}, {op.group_label} {grp}" + (f"\n📍 {place}" if place else ""),
         reply_markup=main_menu())
    send(chat_id, "⏳ Завантажую графік…")

    def load():
        service.refresh(force=True, only=operator_id)
        user = storage.user(user_id)
        send(chat_id, service.status_text(user))
        send(chat_id, service.day_text(user, 0))
        if storage.schedule(operator_id, logic.now_kyiv().date() + timedelta(days=1)):
            send(chat_id, service.day_text(user, 1))

    threading.Thread(target=load, daemon=True).start()


# ---------- the fallback without AI: guess the region from the text ----------

CITIES = {
    "київ": "kyiv", "kyiv": "kyiv", "kiev": "kyiv", "львів": "lvivska", "lviv": "lvivska",
    "одес": "odeska", "харків": "kharkivska", "дніпр": "dnipropetrovska", "запоріж": "zaporizka",
    "ужгород": "zakarpatska", "мукачев": "zakarpatska", "хуст": "zakarpatska", "берегов": "zakarpatska",
    "uzhhorod": "zakarpatska", "mukachevo": "zakarpatska", "вінниц": "vinnytska", "луцьк": "volynska",
    "житомир": "zhytomyrska", "франків": "ivano-frankivska", "кропивницьк": "kirovohradska",
    "миколаїв": "mykolaivska", "полтав": "poltavska", "рівне": "rivnenska", "суми": "sumska",
    "тернопіл": "ternopilska", "херсон": "khersonska", "хмельницьк": "khmelnytska",
    "черкас": "cherkaska", "чернівц": "chernivetska", "чернігів": "chernihivska",
    # по-русски
    "киев": "kyiv", "львов": "lvivska", "харьков": "kharkivska", "днепр": "dnipropetrovska",
    "запорож": "zaporizka", "винниц": "vinnytska", "франковск": "ivano-frankivska", "кропивницк": "kirovohradska",
    "николаев": "mykolaivska", "ровно": "rivnenska", "ривне": "rivnenska", "сумы": "sumska",
    "тернопол": "ternopilska", "хмельницк": "khmelnytska", "черновц": "chernivetska", "чернигов": "chernihivska",
    "закарпат": "zakarpatska", "берегово": "zakarpatska", "житомир": "zhytomyrska", "луцк": "volynska",
    "волын": "volynska", "кировоград": "kirovohradska", "одесс": "odeska",
}


def guess_region(text: str) -> str | None:
    t = text.casefold()
    for stem, region_id in CITIES.items():
        if stem in t:
            return region_id
    for r in regions():
        if r.name.casefold()[:6] in t:
            return r.id
    return None


# ---------- commands ----------

@bot.message_handler(commands=["start"])
def cmd_start(message):
    user = storage.user(message.from_user.id)
    send(message.chat.id, "👋 Привіт! " + HELP, reply_markup=main_menu())
    if user.subscribed:
        send(message.chat.id, service.status_text(user))
    else:
        ask_place(message.chat.id)


@bot.message_handler(commands=["help"])
def cmd_help(message):
    send(message.chat.id, HELP, reply_markup=main_menu())


@bot.message_handler(commands=["region", "group", "change"])
def cmd_region(message):
    address_flow.pop(message.from_user.id, None)
    if assistant:
        assistant.reset(message.from_user.id)
    ask_place(message.chat.id)


@bot.message_handler(commands=["status"])
def cmd_status(message):
    if not need_place(message):
        send(message.chat.id, service.status_text(storage.user(message.from_user.id)))


@bot.message_handler(commands=["today", "tomorrow"])
def cmd_day(message):
    if not need_place(message):
        offset = 1 if message.text.lstrip("/").startswith("tomorrow") else 0
        send(message.chat.id, service.day_text(storage.user(message.from_user.id), offset))


@bot.message_handler(commands=["image"])
def cmd_image(message):
    if need_place(message):
        return
    user = storage.user(message.from_user.id)
    today = logic.now_kyiv().date()
    sent = False
    for offset in (0, 1):
        day = today + timedelta(days=offset)
        url = storage.image_url(user.operator, day)
        if url:
            sent = True
            try:
                bot.send_photo(message.chat.id, url, caption=f"Графік на {logic.day_title(day, today)}")
            except Exception:
                send(message.chat.id, f"Таблиця на {logic.day_title(day, today)}: {url}")
    if not sent:
        op = get_operator(user.operator)
        send(message.chat.id, f"Цей оператор не публікує таблиці-картинки. Сайт: {op.site}" if op and op.site
             else "Картинки графіка немає.")


@bot.message_handler(commands=["settings"])
def cmd_settings(message):
    if not need_place(message):
        send(message.chat.id, SETTINGS_TEXT, reply_markup=settings_keyboard(storage.user(message.from_user.id)))


def is_admin(message) -> bool:
    return settings.ADMIN_ID != 0 and message.from_user.id == settings.ADMIN_ID


@bot.message_handler(commands=["refresh"])
def cmd_refresh(message):
    if not is_admin(message):
        send(message.chat.id, "Графіки оновлюються автоматично кожні кілька хвилин.")
        return
    send(message.chat.id, "Оновлюю… " + service.refresh(force=True))


@bot.message_handler(commands=["stats"])
def cmd_stats(message):
    if is_admin(message):
        stats = storage.stats()
        lines = "\n".join(f"{op}: {n}" for op, n in stats.items())
        ai = f"ІІ: {settings.LLM_MODEL}" if assistant else "ІІ вимкнено (немає LLM_API_KEY)"
        send(message.chat.id, f"Користувачів: {sum(stats.values())}\n{ai}\n\n{lines}")


# ---------- text ----------

MENU = {BTN_STATUS: cmd_status, BTN_IMAGE: cmd_image, BTN_SETTINGS: cmd_settings, BTN_PLACE: cmd_region}


@bot.message_handler(content_types=["text"])
def on_text(message):
    text, user_id, chat_id = message.text.strip(), message.from_user.id, message.chat.id
    if text in MENU:
        return MENU[text](message)
    if text in (BTN_TODAY, BTN_TOMORROW):
        if not need_place(message):
            send(chat_id, service.day_text(storage.user(user_id), int(text == BTN_TOMORROW)))
        return
    if user_id in address_flow:
        return show_choices(user_id, chat_id, text)
    user = storage.user(user_id)
    if user.subscribed and not user.address:  # "3.2" switches the group within the same operator
        op = get_operator(user.operator)
        grp = logic.valid_group(text, op.groups) if op else None
        if grp:
            return subscribe(user_id, chat_id, op.id, grp)
    if assistant:
        bot.send_chat_action(chat_id, "typing")
        reply = assistant.ask(user_id, text)
        return send_reply(user_id, chat_id, reply)
    region_id = guess_region(text)
    if region_id:
        return show_region(chat_id, region_id)
    send(chat_id, ("Не понял 🙂 Выберите вашу область:" if logic.is_russian(text) else "Не зрозумів 🙂 " + NO_AI_HINT),
         reply_markup=regions_keyboard())


def send_reply(user_id: int, chat_id: int, reply) -> None:
    p = reply.proposal
    if p is None:
        return send(chat_id, reply.text)
    op = get_operator(p.operator_id)
    if p.group is None:  # operator known, group not: let the user pick
        send(chat_id, reply.text)
        return show_operator(chat_id, op.id)
    token = secrets.token_hex(4)
    proposals[token] = (user_id, p)
    kb = types.InlineKeyboardMarkup()
    kb.row(button(f"✅ Підписатися: {op.group_label} {p.group}", f"p:{token}"))
    kb.row(button("Інша черга", f"o:{op.id}"))
    where = f"\n\n📍 {op.name}" + (f", {p.address_label}" if p.address_label else "")
    send(chat_id, reply.text + where, reply_markup=kb)


# ---------- buttons ----------

@bot.callback_query_handler(func=lambda call: True)
def on_callback(call):
    user_id, chat_id, data = call.from_user.id, call.message.chat.id, call.data or ""
    bot.answer_callback_query(call.id)
    kind, _, rest = data.partition(":")
    if kind == "r":
        return show_region(chat_id, rest)
    if kind == "o":
        return show_operator(chat_id, rest)
    if kind == "a":
        return start_address(user_id, chat_id, rest)
    if kind == "s":
        return choose_step(user_id, chat_id, int(rest)) if rest.isdigit() else None
    if kind == "g":
        op_id, _, grp = rest.rpartition(":")
        op = get_operator(op_id)
        if op and op.available and not op.by_address and grp in op.groups:
            return subscribe(user_id, chat_id, op.id, grp)
        return
    if kind == "p":
        entry = proposals.pop(rest, None)
        if entry is None or entry[0] != user_id:
            return send(chat_id, "Ця кнопка вже не діє. Напишіть адресу ще раз або /region")
        p = entry[1]
        return subscribe(user_id, chat_id, p.operator_id, p.group, p.address_key, p.address_label)
    if not storage.user(user_id).subscribed:
        return ask_place(chat_id)
    try:
        if kind == "lead":
            storage.set_lead(user_id, int(rest))
        elif kind == "tog":
            storage.toggle(user_id, rest)
        else:
            return
    except ValueError:
        return
    try:
        bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=settings_keyboard(storage.user(user_id)))
    except ApiTelegramException:
        pass


# ---------- background worker ----------

def worker() -> None:
    while True:
        try:
            result = service.refresh()
            if result != "немає підписок":
                log.info("Refresh: %s", result)
            sent = service.tick()
            if sent:
                log.info("Sent %d warnings", sent)
        except Exception:
            log.exception("Worker error")
        time.sleep(60 - time.time() % 60 + 1)


def main() -> None:
    bot.set_my_commands([
        types.BotCommand("status", "Чи є зараз світло"),
        types.BotCommand("today", "Графік на сьогодні"),
        types.BotCommand("tomorrow", "Графік на завтра"),
        types.BotCommand("region", "Змінити область / чергу"),
        types.BotCommand("image", "Таблиця від оператора"),
        types.BotCommand("settings", "Налаштування попереджень"),
        types.BotCommand("help", "Допомога"),
    ])
    threading.Thread(target=worker, daemon=True, name="worker").start()
    log.info("Bot started; AI assistant: %s", settings.LLM_MODEL if assistant else "off")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)


if __name__ == "__main__":
    main()
