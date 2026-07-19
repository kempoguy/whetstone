# Whetstone

A small, offline-first desktop app that keeps professional certification
knowledge sharp. Open it, drill a few multiple-choice questions, close it. Your
answers are tracked locally and selection leans toward the topics you're weakest
on — it sharpens the dull parts of the blade.

Built for OT/ICS and security certs, but the question bank is just JSON, so it
drills whatever you put in it.

- **Offline-first** — the core needs no network and no account.
- **Cross-platform** — Windows, macOS, Linux.
- **No install to try it** — pure Python standard library; opens in your browser.
- **Weak-spot targeting** — spaced-repetition-style weighting toward missed and
  unseen questions.

Topics in the seed bank: **CISSP · GICSP · IEC 62443 · NIST 800-82 · GRID ·
NERC CIP · CISM · CCNA**.

---

## Quick start

You need **Python 3.8+**. Then:

```bash
git clone <this-repo>        # or download and unzip
cd whetstone
python whetstone.py
```

It prints a local URL and opens the drill in your **default browser**. Answer a
question and the correct option lights up green (a wrong pick shows red) with an
explanation; **Next** serves another. Click **Done (quit)** in the app, or press
**Ctrl+C** in the terminal, to stop.

That's it. No packages to install for the core experience.

### Other commands

```bash
python whetstone.py --selftest   # headless engine check (no GUI)
python whetstone.py --stats      # print your running accuracy
```

---

## How it works

The UI is a single HTML page served by a tiny local HTTP server on
`127.0.0.1` (bound to localhost only, and guarded by a per-launch token so
nothing else on your machine can poke it). Whatever opens that URL is just a
front end:

| You have… | You get… |
|---|---|
| Python only | The app in your **default browser** ✅ |
| Python + `pip install pywebview` | The same app in a **native window** |
| No Python | Build a standalone executable (see below) |

Your progress lives in a per-user data directory (created on first run), **not**
in the app folder:

- **Windows:** `%APPDATA%\Whetstone`
- **macOS:** `~/Library/Application Support/Whetstone`
- **Linux:** `$XDG_DATA_HOME` or `~/.local/share/whetstone`

It holds `whetstone.db` (your attempts), `whetstone_config.json` (topics + any
API key), and `generated.json` (AI-made questions). Delete `whetstone.db` to
reset your stats.

---

## Optional extras

### Native window instead of a browser tab
```bash
pip install pywebview
python whetstone.py
```
On Windows 11 this uses the built-in Edge WebView2 runtime. On Linux it needs a
GTK or Qt WebKit backend installed at the OS level; if that's a hassle, just skip
it — the browser path works everywhere.

### Generate custom questions with Claude (optional, online)
Whetstone can author a fresh question on any topic via the Anthropic API. Open
**Menu → Settings**, paste an API key, set a current model id (e.g.
`claude-sonnet-5` — check <https://docs.claude.com/models>), then use the
**Generate** box. This is the *only* feature that uses the network, and it costs
per question against your own Anthropic key.

### Drill on a schedule
Whetstone has no built-in timer by design. Point your OS scheduler at it if you
want a recurring nudge:

- **Windows (Task Scheduler):**
  `schtasks /Create /TN Whetstone /TR "pythonw C:\path\to\whetstone.py" /SC HOURLY /ST 09:00`
- **Linux (cron), hourly 9–17 on weekdays:**
  `0 9-17 * * 1-5 DISPLAY=:0 python /path/to/whetstone.py`
- **macOS:** a `launchd` user agent with `StartCalendarInterval`, or the cron line.

### Build a standalone executable (no Python needed by the recipient)
```bash
pip install pyinstaller
pyinstaller --onefile --add-data "questions.json:." whetstone.py
```
(On Windows use `--add-data "questions.json;."` — a semicolon.) Build on each OS
you want to target; PyInstaller can't cross-compile. The app already reads/writes
its data in the per-user directory, so it works fine from a read-only bundle.

---

## Adding your own questions

The bank is plain JSON. Copy `questions.json`, or drop questions into it, using
this shape:

```json
{ "schema_version": 1,
  "questions": [
    { "id": "cissp-001", "topic": "CISSP", "domain": "Security & Risk Management",
      "difficulty": "medium", "question": "…",
      "options": { "A": "…", "B": "…", "C": "…", "D": "…" },
      "answer": "B", "explanation": "…" } ] }
```

- `id` must be unique. `topic` is the filter label shown in the app — keep it
  consistent so topic selection works.
- `answer` must be one of the keys in `options`. The app validates this on load
  and fails loudly if a question is malformed.

A note on correctness: a wrong "correct answer" is worse than no question. If you
contribute questions, make sure each has one defensible key and a correct
explanation.

---

## Design

See [DESIGN.md](DESIGN.md) for the architecture, data schema, selection
algorithm, and design decisions.

## License

MIT — see [LICENSE](LICENSE). Use it, fork it, give it away.

Made by Marty Rickard ("Marty the OT Guy" · <https://martylab.com>).
