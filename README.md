# ⚡ Electricity bot

A Telegram bot for **power outage schedules in every region of Ukraine** (графіки погодинних
відключень, ГПВ), with an **AI assistant** that finds your queue from free text.

Write *«Мукачево»*, *«Львів, Шевченка 10»* or *«Київ, група 19»*: the assistant works out the
region and operator, walks the operator's address directory with tool calls and offers to
subscribe. Then the bot tells you whether there is power now, sends today's and tomorrow's
schedule and warns you **before the power goes off and before it comes back**.

The bot speaks Ukrainian, like its users.

## Features

- 🤖 **AI search** by city or address via LLM tool-calling: the model never invents ids or
  queues. Every id comes from a tool and is checked against the registry, and the user
  confirms the subscription with a button.
- 🗺 **All regions**: 20+ operators (oblenergos, DTEK, YASNO) through
  [ukraine-energy-monitor](https://github.com/fastiuk/ukraine-energy-monitor); occupied
  territories and operators that publish nothing are explained, not hidden
- 🔘 **Works without AI too**: region → operator → queue buttons, or a step-by-step address search
- ⚡ **/status**: is there power now and when it changes
- ⚠️ **Warnings before power-off and power-on**, 5 / 15 / 30 / 60 minutes ahead
- 🆕 **New and changed schedule alerts**, only to users whose queue changed
- 🌙 **Quiet mode** 23:00–07:00, 📅 /today /tomorrow, 🖼 /image with the operator's original table
- Admin: /refresh, /stats

## How it works

```
"Львів, Шевченка 10" ──► LLM (Groq / Gemini / Ollama) ──tools──► address directory ──► queue
                                                                                         │
operator sources (API / site / picture / channel) ──► ua_outages ──► SQLite ──► warnings every minute
```

| File | What it does |
| --- | --- |
| `bot.py` | Telegram commands, buttons, address search flow, background worker |
| `assistant.py` | LLM agent: tools `list_regions`, `search_address`, `resolve_address`, `get_schedule`, `propose_subscription` |
| `outages.py` | Sync adapter over the async `ua_outages` library: schedules and address lookup |
| `service.py` | Polls every operator in use (at its own allowed interval), announces changes, sends warnings |
| `logic.py` | Pure time logic and message texts |
| `storage.py` | SQLite: users, schedules per operator, sent warnings (never sent twice) |

## Run it

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Python **3.13+**, then `pip install -r requirements.txt`.
3. Copy `.env.example` to `.env`; set `BOT_TOKEN` (and `ADMIN_ID` if you like).
4. Optional, for the AI assistant: a free key from [Groq](https://console.groq.com/keys) as
   `LLM_API_KEY`. Any OpenAI-compatible API works: Gemini's free tier or a local Ollama
   (see `.env.example`).
5. `python bot.py`

`.env` and `bot.db` are git-ignored: never commit the token or keys.

Some operators' sites answer only connections from Ukraine: run the bot on a server there for
those regions.

## Deploy to a server

Any Ubuntu/Debian server works, for example Oracle Cloud's free *Always Free* VM. Over SSH:

```
curl -fsSL https://raw.githubusercontent.com/Sokotniuk/Electricity_bot/main/deploy/setup.sh | bash
nano ~/Electricity_bot/.env          # BOT_TOKEN, ADMIN_ID, LLM_API_KEY
sudo systemctl start electricity-bot
journalctl -u electricity-bot -f     # logs
```

The bot runs as a systemd service and restarts by itself after a crash or a reboot. Run the
same `curl … | bash` line again to update. Only one copy of the bot may run with one token:
stop it everywhere else first.

## Tests

```
pip install -r requirements-dev.txt
pytest
```

They cover the time logic (outages across midnight, no false "power back" warning at the end
of the known schedule), the notification flow with a fake Telegram, the database migration, and
the assistant with a scripted model: proposals after tool calls, rejecting made-up ids,
walking an address search, API errors and rate limits.

## Privacy

What users type to the assistant (a city or address) is sent to the configured LLM provider.
Nothing else is: no Telegram ids, names or account numbers.

## Credits

Schedules and address directories come from
[ukraine-energy-monitor](https://github.com/fastiuk/ukraine-energy-monitor) by Yevhen Fastiuk
(MIT License).
