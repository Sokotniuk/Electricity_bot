<div align="center">

# ⚡ Electricity bot

**Telegram bot for power outage schedules in every region of Ukraine, with an AI assistant that finds your queue**

*Write «Мукачево», «Львів, Шевченка 10» or «Київ, група 19», and get warned before the lights go out and before they come back*

![Python](https://img.shields.io/badge/Python-3.13-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Bot-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)
![LLM](https://img.shields.io/badge/LLM-tool--calling-111827?style=for-the-badge)
![Groq](https://img.shields.io/badge/Groq-free_tier-F55036?style=for-the-badge)
![SQLite](https://img.shields.io/badge/SQLite-003B57?style=for-the-badge&logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-22_passing-22C55E?style=for-the-badge)

<img src="docs/chat.png" alt="The bot in Telegram: AI search, status, schedules, warnings and settings" width="100%"/>

<sub>The bot's real replies: today's Zakarpattia schedule, the status and warning texts and the AI answer, rendered as Telegram screens.</sub>

</div>

---

## The problem

Ukraine has scheduled power outages (графіки погодинних відключень). Every region publishes them in its own way:
a site, an API, a picture of a table, a Telegram channel. Schedules change during the day. People keep a dozen
tabs open, check them again and again, and still miss the moment the power goes out.

## What the bot does

- 🤖 **AI search by city or address.** The user writes a city, an address or a queue in Ukrainian or Russian. An LLM agent finds the region and the operator, walks the operator's address directory with tool calls and offers a subscription. The user confirms it with a button.
- 🗺 **All regions of Ukraine.** More than 20 operators (oblenergos, DTEK, YASNO) through [ukraine-energy-monitor](https://github.com/fastiuk/ukraine-energy-monitor). Occupied territories and operators that publish nothing are explained, not hidden.
- ⚠️ **Warnings before power-off and power-on**, 5, 15, 30 or 60 minutes ahead, never sent twice.
- 🆕 **New and changed schedules** go only to the users whose queue changed.
- ⚡ **/status**: is there power now and when it changes. 📅 **/today** and **/tomorrow** with hours without power. 🖼 **/image** with the operator's original table.
- 🌙 **Quiet mode** from 23:00 to 07:00.
- 🔘 **Works without AI too:** region → operator → queue buttons and a step-by-step address search.

## How the AI stays honest

| Rule | How it is enforced |
| --- | --- |
| The model never invents a queue | Every operator id and queue comes from a tool; `propose_subscription` checks it against the registry and rejects anything else |
| The user decides | The model only *proposes*; nothing is saved until the user presses «✅ Підписатися» |
| Addresses are looked up, not guessed | `search_address` and `resolve_address` walk the operator's own directory step by step |
| A forgotten step is caught | If the model found the queue but did not propose it, the bot offers the button itself |
| Free tier is respected | Compact tool answers fit the 8k tokens/minute limit; retries on 429; 20 requests per user per hour |
| Works when the API is down | Any API error falls back to the region buttons |

## Architecture

```
"Львів, Шевченка 10" ──► LLM (Groq / Gemini / Ollama) ──tools──► address directory ──► queue
                                                                                         │
operator sources (API / site / picture / channel) ──► ua_outages ──► SQLite ──► warnings every minute
```

| File | Content |
| --- | --- |
| `bot.py` | Telegram commands, buttons, address search flow, background worker |
| `assistant.py` | LLM agent with tools `region_operators`, `search_address`, `resolve_address`, `get_schedule`, `propose_subscription` |
| `outages.py` | Sync adapter over the async `ua_outages` library: schedules and address lookup |
| `service.py` | Polls every operator in use at its own allowed interval, announces changes, sends warnings |
| `logic.py` | Pure time logic and message texts: outages across midnight, states, events |
| `storage.py` | SQLite: users, schedules per operator, sent warnings; migrates the old one-region database |
| `deploy/setup.sh` | One-command install on a Linux server as a systemd service |
| `tests/` | 22 tests |

## Run it

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Python **3.13+**, then `pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` and set `BOT_TOKEN` (and `ADMIN_ID` if you like).
4. Optional, for the AI assistant: a free key from [Groq](https://console.groq.com/keys) as `LLM_API_KEY`.
   Any OpenAI-compatible API works: Gemini's free tier or a local Ollama (see `.env.example`).
5. `python bot.py`

`.env` and `bot.db` are git-ignored: never commit the token or keys.

Some operators' sites answer only connections from Ukraine: run the bot on a server there for those regions.

## Deploy to a server

Any Ubuntu/Debian server works. Over SSH:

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

<img src="docs/tests.png" alt="22 tests passing" width="80%"/>

They cover the time logic (outages across midnight, no false «power is back» warning at the end of the
known schedule), the notification flow with a fake Telegram, the database migration, and the assistant with
a scripted model: proposals after tool calls, rejecting made-up ids, walking an address search, API errors,
rate limits, Russian input and tool calls leaked as text.

## Privacy

What users type to the assistant (a city or an address) is sent to the configured LLM provider.
Nothing else is: no Telegram ids, names or account numbers.

## Credits

Schedules and address directories come from
[ukraine-energy-monitor](https://github.com/fastiuk/ukraine-energy-monitor) by Yevhen Fastiuk (MIT License).

---

<div align="center">

Made by **[Nikita Sokotniuk](https://github.com/Sokotniuk)** · [portfolio](https://sokotniuk.github.io) · GPL-3.0

</div>
