#!/usr/bin/env python3
"""
Whetstone - a cross-platform desktop cert-drill app. Open it, drill a few
multiple-choice questions, close it. Your progress is tracked locally and
selection leans toward the parts of the blade that are still dull.

Design goals (why it's built this way):
  * Offline-first. The core loop needs no network and no API key: it serves
    from a local questions.json bank and tracks you in a local SQLite file.
    The model call is OPTIONAL - used only to generate custom questions.
  * Portable by construction. The UI is served by a tiny stdlib HTTP server on
    127.0.0.1; pywebview shows it in a native window if installed, otherwise it
    opens in your default browser. No native GUI toolkit is required, so the
    same code runs on Windows, macOS, and Linux. --selftest needs no packages.
  * Standalone. There's no in-app scheduler or tray. If you want an hourly
    nudge, point your OS scheduler (Task Scheduler / cron / launchd) at
    `python whetstone.py` - see DESIGN.md.
  * Spaced-repetition weighting. Selection leans toward weak topics and
    missed/never-seen questions, so it sharpens the dull parts of the blade.

Run modes:
  python whetstone.py              # open a drill session (native window or browser)
  python whetstone.py --selftest   # headless engine check (no GUI deps)
  python whetstone.py --stats      # print your running stats to the console

Optional, for a native window instead of a browser tab:
  pip install pywebview
"""

import argparse
import json
import os
import random
import secrets
import sqlite3
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# ---------------------------------------------------------------------------
# Paths
#   Install dir  : ships whetstone.py + questions.json; may be read-only.
#   Per-user dir : writable; holds the SQLite DB, config, and generated Qs.
# Splitting them lets the app run from a read-only/packaged location (Program
# Files, a PyInstaller one-file temp dir, /usr/lib) without losing state.
# ---------------------------------------------------------------------------
APP_DIR = os.path.dirname(os.path.abspath(__file__))
BANK_PATH = os.path.join(APP_DIR, "questions.json")


def data_dir():
    """Per-user writable data directory, created on first use.
    Windows -> %APPDATA%\\Whetstone; macOS -> ~/Library/Application Support/
    Whetstone; Linux/other -> $XDG_DATA_HOME or ~/.local/share/whetstone."""
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "Whetstone")
    elif sys.platform == "darwin":
        path = os.path.expanduser("~/Library/Application Support/Whetstone")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        path = os.path.join(base, "whetstone")
    os.makedirs(path, exist_ok=True)
    return path


DATA_DIR = data_dir()
DB_PATH = os.path.join(DATA_DIR, "whetstone.db")
CONFIG_PATH = os.path.join(DATA_DIR, "whetstone_config.json")
GENERATED_PATH = os.path.join(DATA_DIR, "generated.json")  # model-made questions

DEFAULT_CONFIG = {
    "enabled_topics": [],              # empty = all topics in the bank
    "anthropic_api_key": "",           # optional; enables "Generate"
    "api_model": "claude-sonnet-5",    # current model id (docs.claude.com/models)
}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except (json.JSONDecodeError, OSError) as e:
            print(f"[whetstone] config unreadable, using defaults: {e}", file=sys.stderr)
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError as e:
        print(f"[whetstone] could not save config: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Question bank
# ---------------------------------------------------------------------------
class Bank:
    def __init__(self, path=BANK_PATH, generated_path=GENERATED_PATH):
        self.path = path                      # shipped bank (may be read-only)
        self.generated_path = generated_path  # per-user, model-generated pack
        self.questions = []
        self.load()

    @staticmethod
    def _validate(q):
        # Fail loud on a malformed question rather than silently serving nothing.
        for key in ("id", "topic", "question", "options", "answer"):
            if key not in q:
                raise ValueError(f"question missing '{key}': {q.get('id', q)}")
        if q["answer"] not in q["options"]:
            raise ValueError(f"answer '{q['answer']}' not in options for {q['id']}")

    @staticmethod
    def _read(path):
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("questions", [])

    def load(self):
        # Shipped bank + any per-user generated questions, deduped by id so a
        # generated pack can never shadow or duplicate a shipped question.
        self.questions = []
        seen = set()
        for q in self._read(self.path) + self._read(self.generated_path):
            self._validate(q)
            if q["id"] in seen:
                print(f"[whetstone] duplicate id ignored: {q['id']}", file=sys.stderr)
                continue
            seen.add(q["id"])
            self.questions.append(q)

    def topics(self):
        return sorted({q["topic"] for q in self.questions})

    def by_id(self, qid):
        return next((q for q in self.questions if q["id"] == qid), None)

    def add(self, q):
        """Append a generated question and persist it to the per-user generated
        pack (never rewrites the shipped, possibly read-only, bank)."""
        self._validate(q)
        self.questions.append(q)
        generated = [x for x in self.questions if str(x["id"]).startswith("gen-")]
        with open(self.generated_path, "w", encoding="utf-8") as f:
            json.dump({"schema_version": 1, "questions": generated}, f, indent=2)


# ---------------------------------------------------------------------------
# Tracking store (SQLite - stdlib, no dependency)
# ---------------------------------------------------------------------------
class Store:
    def __init__(self, path=DB_PATH):
        # One shared connection across the HTTP server's request threads, so a
        # lock serializes access (sqlite + check_same_thread=False is not safe
        # for concurrent use on its own).
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question_id TEXT NOT NULL,
                topic TEXT NOT NULL,
                correct INTEGER NOT NULL,
                ts REAL NOT NULL
            )
        """)
        self.conn.commit()

    def record(self, question_id, topic, correct):
        with self._lock:
            self.conn.execute(
                "INSERT INTO attempts (question_id, topic, correct, ts) VALUES (?,?,?,?)",
                (question_id, topic, 1 if correct else 0, time.time()),
            )
            self.conn.commit()

    def question_stats(self):
        """{question_id: (attempts, correct, last_seen_ts)}"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT question_id, COUNT(*), SUM(correct), MAX(ts) FROM attempts GROUP BY question_id"
            ).fetchall()
        return {qid: (n, c or 0, last) for qid, n, c, last in rows}

    def topic_stats(self):
        """{topic: (attempts, correct)} for reporting."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT topic, COUNT(*), SUM(correct) FROM attempts GROUP BY topic ORDER BY topic"
            ).fetchall()
        return {t: (n, c or 0) for t, n, c in rows}

    def totals(self):
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*), SUM(correct) FROM attempts"
            ).fetchone()
        n = row[0] or 0
        c = row[1] or 0
        return n, c


# ---------------------------------------------------------------------------
# Engine - selection, scoring, optional generation
# ---------------------------------------------------------------------------
class Engine:
    def __init__(self, bank, store, config):
        self.bank = bank
        self.store = store
        self.config = config
        self._last_served = None

    def active_topics(self):
        enabled = self.config.get("enabled_topics") or []
        return set(enabled) if enabled else set(self.bank.topics())

    def _weight(self, q, stats, now):
        """Higher weight = more likely to be served.
        Never-seen questions get a coverage boost; missed questions get an
        accuracy penalty that pulls them back around; recently-seen ones are
        damped so you don't get the same card twice in a row."""
        rec = stats.get(q["id"])
        if rec is None:
            return 2.5  # unseen: prioritize breadth of coverage
        attempts, correct, last_seen = rec
        accuracy = correct / attempts if attempts else 0.0
        weight = 1.0 + (1.0 - accuracy) * 2.0          # weak questions weighted up
        hours_since = max(0.0, (now - last_seen) / 3600.0)
        weight *= min(1.0 + hours_since / 24.0, 3.0)   # stale questions resurface
        return max(weight, 0.05)

    def pick(self):
        pool = [q for q in self.bank.questions if q["topic"] in self.active_topics()]
        if not pool:
            return None
        if len(pool) > 1 and self._last_served:
            pool = [q for q in pool if q["id"] != self._last_served] or pool
        stats = self.store.question_stats()
        now = time.time()
        weights = [self._weight(q, stats, now) for q in pool]
        choice = random.choices(pool, weights=weights, k=1)[0]
        self._last_served = choice["id"]
        return choice

    def grade(self, question_id, chosen_key):
        q = self.bank.by_id(question_id)
        if q is None:
            return None
        correct = (chosen_key == q["answer"])
        self.store.record(question_id, q["topic"], correct)
        return {
            "correct": correct,
            "answer": q["answer"],
            "explanation": q.get("explanation", ""),
        }

    # --- optional model-backed generation (only path that touches the network) ---
    def generate(self, topic):
        """Ask the Anthropic API for one fresh question on `topic`.
        Requires anthropic_api_key in config. Returns the new question dict or
        raises RuntimeError with a human-readable reason."""
        key = self.config.get("anthropic_api_key", "").strip()
        if not key:
            raise RuntimeError("No API key set. Add one in Settings to generate custom questions.")
        import urllib.request  # local import: never needed in offline mode

        prompt = (
            "You are writing one challenging certification-exam multiple-choice "
            f"question on the topic: {topic}. Return ONLY a JSON object with keys: "
            "topic, domain, difficulty (easy|medium|hard), question, "
            "options (object with keys A,B,C,D), answer (one of A,B,C,D), explanation. "
            "Make exactly one option correct and the distractors plausible."
        )
        body = json.dumps({
            "model": self.config.get("api_model", DEFAULT_CONFIG["api_model"]),
            "max_tokens": 800,
            "messages": [{"role": "user", "content": prompt}],
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=body,
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.load(resp)
        except Exception as e:  # network/auth/rate errors surfaced to the UI
            raise RuntimeError(f"Generation failed: {e}")

        text = "".join(block.get("text", "") for block in payload.get("content", []))
        text = text.strip().strip("`")
        if text.startswith("json"):
            text = text[4:]
        try:
            q = json.loads(text)
        except json.JSONDecodeError:
            raise RuntimeError("Model returned unparseable output; try again.")
        q["id"] = f"gen-{int(time.time())}"
        q.setdefault("topic", topic)
        self.bank.add(q)
        return q


# ---------------------------------------------------------------------------
# Front end - a single HTML/JS page served by the local HTTP server (below).
# The same page is loaded by pywebview (native window) or the default browser;
# it talks to the server over fetch(), carrying the per-launch token.
# ---------------------------------------------------------------------------
HTML_UI = r"""
<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Whetstone</title><style>
  :root { --bg:#0f1419; --card:#1a2029; --line:#2a3340; --txt:#e6edf3;
          --dim:#8b98a5; --accent:#4c9aff; --good:#3fb950; --bad:#f85149; }
  * { box-sizing:border-box; font-family:'Segoe UI',system-ui,sans-serif; }
  body { margin:0; background:var(--bg); color:var(--txt); padding:22px; }
  .tag { display:inline-block; background:var(--accent); color:#04101f;
         font-weight:700; font-size:12px; padding:3px 10px; border-radius:20px; }
  .meta { color:var(--dim); font-size:12px; margin-left:8px; }
  h1 { font-size:19px; line-height:1.45; margin:16px 0 20px; font-weight:600; }
  .opt { display:block; width:100%; text-align:left; background:var(--card);
         border:1px solid var(--line); color:var(--txt); border-radius:10px;
         padding:13px 15px; margin:9px 0; font-size:15px; cursor:pointer;
         transition:.12s; }
  .opt:hover:not(:disabled) { border-color:var(--accent); }
  .opt .k { font-weight:700; color:var(--accent); margin-right:10px; }
  .opt.correct { border-color:var(--good); background:#132a19; }
  .opt.wrong { border-color:var(--bad); background:#2a1416; }
  .opt:disabled { cursor:default; }
  .expl { background:var(--card); border-left:3px solid var(--accent);
          padding:14px 16px; border-radius:8px; margin-top:16px;
          font-size:14px; line-height:1.6; color:#cdd9e5; display:none; }
  .bar { display:flex; justify-content:space-between; align-items:center;
         margin-top:20px; }
  .btn { background:var(--accent); color:#04101f; border:none; font-weight:700;
         padding:10px 22px; border-radius:8px; cursor:pointer; font-size:14px; }
  .btn.ghost { background:transparent; color:var(--dim); border:1px solid var(--line); }
  .foot { color:var(--dim); font-size:12px; }
  #settings, #bye { display:none; }
  .topic-row { display:flex; align-items:center; gap:9px; padding:7px 0;
               font-size:14px; }
  #err, #serr { color:var(--bad); font-size:13px; margin-top:10px; min-height:16px; }
  h2.sec { font-size:12px; text-transform:uppercase; letter-spacing:.06em;
           color:var(--dim); font-weight:700; margin:20px 0 8px; }
  .fld { display:block; font-size:12px; color:var(--dim); margin-top:8px; }
  input[type=text], input[type=password] { width:100%; background:var(--card);
    border:1px solid var(--line); color:var(--txt); border-radius:8px;
    padding:9px 11px; font-size:14px; margin:4px 0; font-family:inherit; }
  input[type=text]:focus, input[type=password]:focus { outline:none;
    border-color:var(--accent); }
  .row { display:flex; gap:8px; align-items:stretch; }
  .row input { flex:1; margin:0; }
  #genmsg { font-size:13px; margin-top:8px; min-height:16px; }
</style></head>
<body>
  <div id="quiz">
    <div><span class="tag" id="topic"></span><span class="meta" id="meta"></span></div>
    <h1 id="q"></h1>
    <div id="opts"></div>
    <div class="expl" id="expl"></div>
    <div class="bar">
      <span class="foot" id="score"></span>
      <div>
        <button class="btn ghost" onclick="showSettings()">Menu</button>
        <button class="btn" id="next" onclick="load()">Next</button>
      </div>
    </div>
    <div id="err"></div>
  </div>

  <div id="settings">
    <div><span class="tag">Menu</span></div>
    <h1>Settings</h1>

    <h2 class="sec">Topics to drill</h2>
    <div id="topiclist"></div>
    <div class="foot">Leave all checked for everything.</div>

    <h2 class="sec">Generate a question (optional)</h2>
    <div class="row">
      <input type="text" id="gentopic" placeholder="e.g. TLS handshake, ISA-95, OSPF areas">
      <button class="btn" id="genbtn" onclick="generate()">Generate</button>
    </div>
    <div id="genmsg" class="foot"></div>

    <h2 class="sec">Anthropic API key (only needed for Generate)</h2>
    <label class="fld">Key — stored locally in your config file</label>
    <input type="password" id="apikey" placeholder="sk-ant-...">
    <label class="fld">Model</label>
    <input type="text" id="apimodel" placeholder="claude-sonnet-5">

    <div class="bar">
      <button class="btn ghost" onclick="quit()">Done (quit)</button>
      <button class="btn" onclick="saveSettings()">Save &amp; back</button>
    </div>
    <div id="serr"></div>
  </div>

  <div id="bye">
    <h1>Whetstone closed.</h1>
    <p class="foot">Your progress is saved. You can close this tab.</p>
  </div>

<script>
  const TOKEN = new URLSearchParams(location.search).get('t') || '';

  async function api(path, method, body) {
    const opts = { method: method || 'GET', headers: { 'X-Whetstone-Token': TOKEN } };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(path, opts);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
    return data;
  }

  let current = null, answered = false;

  function show(view) {
    for (const v of ['quiz', 'settings', 'bye'])
      document.getElementById(v).style.display = (v === view ? 'block' : 'none');
  }

  async function load() {
    show('quiz');
    document.getElementById('err').textContent = '';
    let q;
    try { q = await api('/question'); }
    catch (e) { document.getElementById('err').textContent = e.message; return; }
    if (!q || !q.id) {
      document.getElementById('err').textContent = 'No questions match your selected topics.';
      return;
    }
    renderQuestion(q);
  }

  function renderQuestion(q) {
    current = q; answered = false;
    show('quiz');
    document.getElementById('err').textContent = '';
    document.getElementById('expl').style.display = 'none';
    document.getElementById('next').style.visibility = 'hidden';
    document.getElementById('topic').textContent = q.topic;
    document.getElementById('meta').textContent =
      (q.domain || '') + (q.difficulty ? '  ·  ' + q.difficulty : '');
    document.getElementById('q').textContent = q.question;
    const box = document.getElementById('opts'); box.innerHTML = '';
    for (const k of Object.keys(q.options)) {
      const b = document.createElement('button');
      b.className = 'opt'; b.id = 'opt-' + k;
      b.innerHTML = '<span class="k">' + k + '</span>' + q.options[k];
      b.onclick = () => choose(k);
      box.appendChild(b);
    }
    refreshScore();
  }

  async function choose(k) {
    if (answered) return;
    answered = true;
    let res;
    try { res = await api('/answer', 'POST', { id: current.id, choice: k }); }
    catch (e) { document.getElementById('err').textContent = e.message; answered = false; return; }
    document.querySelectorAll('.opt').forEach(o => o.disabled = true);
    document.getElementById('opt-' + res.answer).classList.add('correct');
    if (!res.correct) document.getElementById('opt-' + k).classList.add('wrong');
    const e = document.getElementById('expl');
    e.textContent = (res.correct ? 'Correct. ' : 'Not quite. ') + res.explanation;
    e.style.display = 'block';
    document.getElementById('next').style.visibility = 'visible';
    refreshScore();
  }

  async function refreshScore() {
    try {
      const s = await api('/stats');
      document.getElementById('score').textContent =
        s.total ? (s.correct + '/' + s.total + ' correct (' + s.pct + '%)') : 'First question';
    } catch (e) { /* non-fatal */ }
  }

  async function showSettings() {
    show('settings');
    document.getElementById('serr').textContent = '';
    document.getElementById('genmsg').textContent = '';
    const t = await api('/topics');
    const list = document.getElementById('topiclist'); list.innerHTML = '';
    t.all.forEach(name => {
      const row = document.createElement('label'); row.className = 'topic-row';
      const cb = document.createElement('input'); cb.type = 'checkbox';
      cb.value = name; cb.checked = t.enabled.length === 0 || t.enabled.includes(name);
      row.appendChild(cb); row.appendChild(document.createTextNode(name));
      list.appendChild(row);
    });
    const c = await api('/config');
    document.getElementById('apikey').value = c.has_key ? '********' : '';
    document.getElementById('apimodel').value = c.api_model || '';
  }

  async function saveSettings() {
    try {
      const checked = [...document.querySelectorAll('#topiclist input:checked')].map(c => c.value);
      const total = document.querySelectorAll('#topiclist input').length;
      await api('/topics', 'POST', { topics: checked.length === total ? [] : checked });
      const key = document.getElementById('apikey').value;
      const model = document.getElementById('apimodel').value.trim();
      const body = { api_model: model };
      if (key && key !== '********') body.anthropic_api_key = key;  // never save the mask
      await api('/config', 'POST', body);
      load();
    } catch (e) { document.getElementById('serr').textContent = e.message; }
  }

  async function generate() {
    const topic = document.getElementById('gentopic').value.trim();
    const msg = document.getElementById('genmsg');
    if (!topic) { msg.textContent = 'Enter a topic first.'; return; }
    const btn = document.getElementById('genbtn');
    btn.disabled = true; msg.textContent = 'Generating…';
    try {
      const q = await api('/generate', 'POST', { topic });
      msg.textContent = '';
      renderQuestion(q);            // serve the freshly generated question
    } catch (e) { msg.textContent = e.message; }
    finally { btn.disabled = false; }
  }

  async function quit() {
    try { await api('/quit', 'POST', {}); } catch (e) { /* server is going away */ }
    show('bye');
    try { window.close(); } catch (e) { /* browsers ignore this for user-opened tabs */ }
  }

  window.addEventListener('DOMContentLoaded', load);
</script>
</body></html>
"""


# ---------------------------------------------------------------------------
# HTTP layer - one stdlib server on 127.0.0.1 backs both the native window and
# the browser fallback. Every request must carry the per-launch token, so no
# other local process or stray browser tab can drive the API (or, via
# /generate, spend Anthropic API credits).
# ---------------------------------------------------------------------------
def make_handler(engine, token, request_quit):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):          # keep the console quiet
            pass

        def _authorized(self):
            supplied = self.headers.get("X-Whetstone-Token")
            if supplied is None:
                supplied = parse_qs(urlparse(self.path).query).get("t", [""])[0]
            return secrets.compare_digest(supplied or "", token)

        def _send(self, code, payload=None, ctype="application/json"):
            if payload is None:
                body = b""
            elif isinstance(payload, (bytes, bytearray)):
                body = bytes(payload)
            else:
                body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json_body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return {}

        def do_GET(self):
            if not self._authorized():
                return self._send(403, {"error": "forbidden"})
            path = urlparse(self.path).path
            if path == "/":
                return self._send(200, HTML_UI.encode("utf-8"),
                                  "text/html; charset=utf-8")
            if path == "/question":
                return self._send(200, engine.pick() or {})
            if path == "/stats":
                n, c = engine.store.totals()
                return self._send(200, {"total": n, "correct": c,
                                        "pct": round(100 * c / n) if n else 0})
            if path == "/topics":
                return self._send(200, {"all": engine.bank.topics(),
                                        "enabled": engine.config.get("enabled_topics") or []})
            if path == "/config":
                # Never echo the key back; just report whether one is set.
                return self._send(200, {"has_key": bool(engine.config.get("anthropic_api_key")),
                                        "api_model": engine.config.get("api_model", "")})
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return self._send(403, {"error": "forbidden"})
            path = urlparse(self.path).path
            data = self._json_body()
            if path == "/answer":
                res = engine.grade(data.get("id"), data.get("choice"))
                return self._send(200 if res else 400, res or {"error": "unknown question"})
            if path == "/topics":
                engine.config["enabled_topics"] = data.get("topics") or []
                save_config(engine.config)
                return self._send(200, {"ok": True})
            if path == "/config":
                if "anthropic_api_key" in data:
                    engine.config["anthropic_api_key"] = (data["anthropic_api_key"] or "").strip()
                if data.get("api_model"):
                    engine.config["api_model"] = data["api_model"].strip()
                save_config(engine.config)
                return self._send(200, {"ok": True})
            if path == "/generate":
                try:
                    return self._send(200, engine.generate((data.get("topic") or "").strip()))
                except RuntimeError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/quit":
                request_quit()
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})

    return Handler


def run_session(engine):
    """Start the local UI server and open it. pywebview gives a native window
    if installed; otherwise the same URL opens in the default browser."""
    token = secrets.token_urlsafe(16)
    stopping = threading.Event()
    holder = {}   # lets request_quit() reach the server once it's constructed

    def request_quit():
        # shutdown() must not run on a serving thread; fire it once, off-thread.
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=lambda: holder["srv"].shutdown(), daemon=True).start()

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(engine, token, request_quit))
    holder["srv"] = server
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/?t={token}"

    try:
        import webview
    except ImportError:
        webview = None

    if webview is not None:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        webview.create_window("Whetstone", url, width=560, height=680)
        webview.start()          # blocks on the main thread until the window closes
        request_quit()
        server.server_close()
    else:
        print("[whetstone] pywebview not installed - opening in your default browser.")
        print(f"[whetstone] {url}")
        print("[whetstone] Click 'Done (quit)' in the app, or press Ctrl+C here, to stop.")
        webbrowser.open(url)
        try:
            server.serve_forever()      # blocks until /quit triggers shutdown()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()


# ---------------------------------------------------------------------------
# Headless self-test - proves the engine end to end with no GUI deps.
# ---------------------------------------------------------------------------
def selftest():
    bank = Bank()
    print(f"Loaded {len(bank.questions)} questions across topics: {', '.join(bank.topics())}")
    # Use a throwaway in-memory DB so the test never pollutes real stats.
    store = Store(":memory:")
    engine = Engine(bank, store, dict(DEFAULT_CONFIG))
    seen = set()
    for i in range(8):
        q = engine.pick()
        assert q is not None, "pick() returned None on a non-empty bank"
        # Grade: answer correctly on even turns, wrongly on odd, to exercise both paths.
        chosen = q["answer"] if i % 2 == 0 else next(k for k in q["options"] if k != q["answer"])
        res = engine.grade(q["id"], chosen)
        assert res["correct"] == (chosen == q["answer"])
        seen.add(q["id"])
        print(f"  {i+1}. [{q['topic']}] {q['id']} -> chose {chosen} "
              f"({'correct' if res['correct'] else 'wrong'})")
    n, c = store.totals()
    print(f"Recorded {n} attempts, {c} correct. Distinct served: {len(seen)}.")
    # Topic filter check.
    engine.config["enabled_topics"] = ["CCNA"]
    for _ in range(5):
        assert engine.pick()["topic"] == "CCNA", "topic filter leaked"
    print("Topic filter OK (CCNA-only selection held).")
    print("SELFTEST PASSED")


def print_stats():
    store = Store()
    n, c = store.totals()
    print(f"Overall: {c}/{n} correct ({round(100*c/n) if n else 0}%)")
    for topic, (tn, tc) in store.topic_stats().items():
        print(f"  {topic:<14} {tc}/{tn} ({round(100*tc/tn) if tn else 0}%)")


def main():
    ap = argparse.ArgumentParser(description="Whetstone cert-drill app")
    ap.add_argument("--selftest", action="store_true", help="headless engine check")
    ap.add_argument("--stats", action="store_true", help="print running stats")
    args = ap.parse_args()

    if args.selftest:
        selftest(); return
    if args.stats:
        print_stats(); return

    engine = Engine(Bank(), Store(), load_config())
    run_session(engine)


if __name__ == "__main__":
    main()