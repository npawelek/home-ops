import copy
import datetime
import hashlib
import html
import http.server
import json
import os
import queue
import re
import signal
import sqlite3
import sys

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

import threading
import time
import urllib.parse
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("CONFIG_PATH", os.path.join(APP_DIR, "config.json"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE model_cache (key TEXT PRIMARY KEY, answer INTEGER NOT NULL);
CREATE TABLE files (module TEXT, path TEXT, key TEXT, source TEXT, size INTEGER, mtime_ns INTEGER,
                    sha256 TEXT, etag TEXT, checked_at TEXT, PRIMARY KEY (module, path));
CREATE TABLE events (id INTEGER PRIMARY KEY, at TEXT, module TEXT, key TEXT, action TEXT, detail TEXT, actor TEXT);
CREATE INDEX events_item ON events (module, key);
CREATE TABLE failures (module TEXT, key TEXT, source TEXT, reason TEXT, message TEXT, first_at TEXT, last_at TEXT,
                       attempts INTEGER, next_at TEXT, PRIMARY KEY (module, key, source));
"""
PERMANENT = ("age_restricted", "private", "no_source")
RECHECK = ("unavailable", "geo_blocked", "not_found")
RECHECK_SECONDS = 30 * 86400
UNSERVED = "NOT EXISTS (SELECT 1 FROM files WHERE files.module = failures.module AND files.key = failures.key)"
BACKOFF_SECONDS = (3600, 6 * 3600, 24 * 3600, 72 * 3600, 7 * 86400)
WEBHOOK_RETRIES = 5
WEBHOOK_RETRY_SECONDS = 30
MAX_JOBS = 50
MAX_JOB_LINES = 5000
JOBS = {}
JOBS_LOCK = threading.Lock()
CURRENT = threading.local()
DEFAULT_ACTOR = "webhook"
LOG_DEBUG = os.environ.get("LOG_LEVEL", "info").strip().lower() == "debug"


def log(msg, level="INFO"):
  job = getattr(CURRENT, "job", None)
  if level == "DEBUG" and not (LOG_DEBUG or (job and job.get("verbose"))):
    return
  line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {level} {msg}"
  print(line, flush=True)
  if job is not None and len(job["lines"]) < MAX_JOB_LINES:
    job["lines"].append(line)


def actor():
  job = getattr(CURRENT, "job", None)
  return job["by"] if job else DEFAULT_ACTOR


def now(at=None):
  return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(at))


def parse_time(text):
  return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z").timestamp() if text else None


def summary(stats, order):
  stats = dict(stats)
  parts = [f"{stats.pop(k)} {k}" for k in order if k in stats] + [f"{v} {k}" for k, v in sorted(stats.items())]
  return ", ".join(parts) or "nothing in scope"


def failure_text(f):
  when = f"next try {f['next_at']}" if f["next_at"] else "not retried"
  source = f"{f['source']} " if f["source"] else ""
  return f"{source}{f['reason']}: {f['message']} (attempt {f['attempts']}, first {f['first_at']}, {when})"


class Tally:
  def __init__(self, module, verbose=False):
    self.module = module
    self.level = "INFO" if verbose else "DEBUG"
    self.stats, self.whys = {}, {}

  def count(self, outcome):
    self.stats[outcome] = self.stats.get(outcome, 0) + 1

  def note(self, label, outcome, why, detail=None, level=None):
    whys = self.whys.setdefault(outcome, {})
    whys[why] = whys.get(why, 0) + 1
    log(f"{self.module}: {label}: {outcome}, {why}" + (f" ({detail})" if detail else ""), level or self.level)
    return outcome

  def finish(self, verb, order, dry_run):
    log(f"{self.module}: {verb} finished: {summary(self.stats, order)}" + (" (DRY_RUN)" if dry_run else ""))
    for outcome in [k for k in order if k in self.whys] + sorted(set(self.whys) - set(order)):
      whys = sorted(self.whys[outcome].items(), key=lambda x: (-x[1], x[0]))
      log(f"{self.module}: {outcome}: " + ", ".join(f"{n} {why}" for why, n in whys))


def load_config() -> dict:
  with open(CONFIG_PATH) as f:
    return json.load(f)


def env_bool(name, default="true"):
  return os.environ.get(name, default).strip().lower() in ("1", "true", "yes")


class Http:
  def __init__(self, base, headers):
    self.base = base.rstrip("/")
    self.headers = headers

  def request(self, method, path, params=None, body=None, timeout=120):
    url = self.base + path
    if params:
      url += "?" + urllib.parse.urlencode(params, doseq=True)
    headers = {**self.headers, "Accept": "application/json"}
    data = None
    if body is not None:
      data = json.dumps(body).encode()
      headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
      raw = r.read()
    return json.loads(raw) if raw else None

  def get(self, path, **params):
    return self.request("GET", path, params)


class Jellyfin(Http):
  def __init__(self):
    super().__init__(
      os.environ.get("JELLYFIN_URL", "http://jellyfin.media.svc.cluster.local:8096"),
      {"Authorization": f'MediaBrowser Token="{os.environ["JELLYFIN_API_KEY"]}"'},
    )
    users = [u for u in self.get("/Users") if u["Policy"].get("IsAdministrator") and not u["Policy"].get("IsDisabled")]
    if not users:
      raise SystemExit("no enabled Jellyfin administrator to read collections through")
    users.sort(key=lambda u: (not u["Policy"].get("EnableAllFolders"), u["Name"]))
    self.user_id = users[0]["Id"]
    self.user_name = users[0]["Name"]
    self.all_folders = bool(users[0]["Policy"].get("EnableAllFolders"))

  def items(self, **params):
    out, start = [], 0
    while True:
      page = self.get("/Items", userId=self.user_id, StartIndex=start, Limit=500, **params)
      out += page.get("Items", [])
      start += 500
      if start >= page.get("TotalRecordCount", 0):
        return out


API_CHECKED = set()


class Arr(Http):
  def __init__(self, name, port, api):
    prefix = name.upper().replace("-", "_")
    super().__init__(
      os.environ.get(f"{prefix}_URL", f"http://{name}.downloads.svc.cluster.local:{port}"),
      {"X-Api-Key": os.environ[f"{prefix}_APIKEY"]},
    )
    self.name = name
    if name in API_CHECKED:
      return
    info = self.get("/api") or {}
    current, deprecated = info.get("current"), info.get("deprecated") or []
    if api != current and api not in deprecated:
      raise SystemExit(f"{name}: API {api} is not offered any more (current {current}, deprecated {', '.join(deprecated) or 'none'})")
    if api in deprecated:
      log(f"{name}: API {api} is deprecated (current {current})", "WARNING")
    API_CHECKED.add(name)


class Store:
  def __init__(self, path=None):
    self.path = path or os.path.join(DATA_DIR, "state.db")
    self.lock = threading.Lock()
    self.db = self.open()

  def connect(self):
    db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    return db

  def open(self, fresh=False):
    why = ""
    try:
      db = self.connect()
      ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
      version = db.execute("PRAGMA user_version").fetchone()[0]
      if ok and version == SCHEMA_VERSION:
        return db
      if ok and version == 0 and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
        db.executescript(SCHEMA)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        log(f"state: created {self.path}")
        return db
      db.close()
      why = "failed its integrity check" if not ok else f"has schema version {version}, expected {SCHEMA_VERSION}"
    except sqlite3.DatabaseError as e:
      if fresh:
        raise
      why = f"could not be opened ({e})"
    if fresh:
      raise SystemExit(f"state: a new {self.path} {why}")
    for suffix in ("", "-wal", "-shm"):
      if os.path.exists(self.path + suffix):
        os.replace(self.path + suffix, self.path + ".old" + suffix)
    log(f"state: {self.path} {why}; moved it to {os.path.basename(self.path)}.old and starting fresh", "WARNING")
    return self.open(fresh=True)

  def cache_get(self, key):
    with self.lock:
      row = self.db.execute("SELECT answer FROM model_cache WHERE key = ?", (key,)).fetchone()
    return None if row is None else bool(row[0])

  def cache_put(self, key, answer):
    with self.lock:
      self.db.execute("INSERT OR REPLACE INTO model_cache (key, answer) VALUES (?, ?)", (key, int(answer)))

  def cache_count(self):
    with self.lock:
      return self.db.execute("SELECT count(*) FROM model_cache").fetchone()[0]

  def event(self, module, key, action, detail, actor):
    with self.lock:
      self.db.execute(
        "INSERT INTO events (at, module, key, action, detail, actor) VALUES (?, ?, ?, ?, ?, ?)",
        (now(), module, key, action, detail, actor),
      )

  def history(self, module, key, limit=100):
    with self.lock:
      cur = self.db.execute(
        "SELECT at, action, detail, actor FROM events WHERE module = ? AND key = ? ORDER BY id DESC LIMIT ?",
        (module, key, limit),
      )
      cols = [c[0] for c in cur.description]
      return [dict(zip(cols, row)) for row in cur.fetchall()]

  def rows(self, sql, args=()):
    with self.lock:
      cur = self.db.execute(sql, args)
      cols = [c[0] for c in cur.description]
      return [dict(zip(cols, row)) for row in cur.fetchall()]

  def owned(self, module, path):
    rows = self.rows("SELECT * FROM files WHERE module = ? AND path = ?", (module, path))
    if not rows:
      return None
    try:
      st = os.stat(path)
    except FileNotFoundError:
      return None
    rec = rows[0]
    return rec if (st.st_size, st.st_mtime_ns) == (rec["size"], rec["mtime_ns"]) else None

  def recorded(self, module, path):
    rows = self.rows("SELECT * FROM files WHERE module = ? AND path = ?", (module, path))
    return rows[0] if rows else None

  def own(self, module, key, path, source, etag=None):
    st = os.stat(path)
    h = hashlib.sha256()
    with open(path, "rb") as f:
      for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
    with self.lock:
      self.db.execute(
        "INSERT OR REPLACE INTO files (module, path, key, source, size, mtime_ns, sha256, etag, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (module, path, key, source, st.st_size, st.st_mtime_ns, h.hexdigest(), etag, now()),
      )

  def checked(self, module, path):
    with self.lock:
      self.db.execute("UPDATE files SET checked_at = ? WHERE module = ? AND path = ?", (now(), module, path))

  def disown(self, module, path):
    with self.lock:
      self.db.execute("DELETE FROM files WHERE module = ? AND path = ?", (module, path))

  def fail(self, module, key, source, reason, message, exclusive=True):
    t = time.time()
    with self.lock:
      if exclusive:
        self.db.execute("DELETE FROM failures WHERE module = ? AND key = ? AND source != ?", (module, key, source))
      row = self.db.execute("SELECT attempts, first_at FROM failures WHERE module = ? AND key = ? AND source = ?", (module, key, source)).fetchone()
      attempts = (row[0] if row else 0) + 1
      if reason in PERMANENT:
        next_at = None
      elif reason in RECHECK:
        next_at = now(t + RECHECK_SECONDS)
      else:
        next_at = now(t + BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1])
      self.db.execute(
        "INSERT OR REPLACE INTO failures (module, key, source, reason, message, first_at, last_at, attempts, next_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (module, key, source, reason, message[:500], row[1] if row else now(t), now(t), attempts, next_at),
      )

  def should_try(self, module, key, source):
    with self.lock:
      row = self.db.execute("SELECT next_at FROM failures WHERE module = ? AND key = ? AND source = ?", (module, key, source)).fetchone()
    if not row:
      return True
    return row[0] is not None and parse_time(row[0]) <= time.time()

  def failure(self, module, key, source):
    rows = self.rows("SELECT * FROM failures WHERE module = ? AND key = ? AND source = ?", (module, key, source))
    return rows[0] if rows else None

  def prune(self, module, key, sources):
    marks = ",".join("?" * len(sources))
    with self.lock:
      self.db.execute(f"DELETE FROM failures WHERE module = ? AND key = ? AND source NOT IN ({marks})", (module, key, *sources))  # noqa: S608

  def succeed(self, module, key, source=None):
    with self.lock:
      if source is None:
        self.db.execute("DELETE FROM failures WHERE module = ? AND key = ?", (module, key))
      else:
        self.db.execute("DELETE FROM failures WHERE module = ? AND key = ? AND source IN (?, '')", (module, key, source))

  def last_event(self, module, action):
    rows = self.rows("SELECT at, detail, actor FROM events WHERE module = ? AND action = ? ORDER BY id DESC LIMIT 1", (module, action))
    return rows[0] if rows else None

  def counts(self, module):
    with self.lock:
      files = self.db.execute("SELECT count(*) FROM files WHERE module = ?", (module,)).fetchone()[0]
      reasons = dict(self.db.execute(f"SELECT reason, count(*) FROM failures WHERE module = ? AND {UNSERVED} GROUP BY reason", (module,)).fetchall())  # noqa: S608
    return files, reasons

  def attention(self):
    with self.lock:
      cur = self.db.execute(f"SELECT * FROM failures WHERE {UNSERVED} ORDER BY last_at DESC")  # noqa: S608
      cols = [c[0] for c in cur.description]
      return [dict(zip(cols, row)) for row in cur.fetchall()]

  def retry(self, module, key):
    with self.lock:
      return self.db.execute("UPDATE failures SET next_at = ? WHERE module = ? AND key = ?", (now(), module, key)).rowcount


class Overrides:
  def __init__(self, path=None, seed=None):
    self.path = path or os.path.join(DATA_DIR, "overrides.json")
    self.lock = threading.Lock()
    if not os.path.exists(self.path):
      self.write(seed or {})
      if seed:
        log(f"overrides imported from config.json into {self.path}")
    elif seed:
      log(f"config.json still has overrides for {', '.join(seed)}; ignored, {self.path} is used", "WARNING")

  def write(self, data):
    tmp = self.path + ".tmp"
    with open(tmp, "w") as f:
      json.dump(data, f, indent=2, ensure_ascii=False)
      f.write("\n")
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, self.path)

  def get(self, module):
    with self.lock, open(self.path) as f:
      return json.load(f).get(module, {})

  def update(self, module, fn):
    with self.lock:
      with open(self.path) as f:
        data = json.load(f)
      data[module] = fn(copy.deepcopy(data.get(module, {})))
      self.write(data)


class Module:
  name = ""
  item_types = ()
  rebuildable = False

  def __init__(self, store, overrides):
    self.store = store
    self.overrides = overrides
    self.queue = queue.Queue()
    self.lock = threading.Lock()

  def config(self):
    cfg = dict(load_config()[self.name])
    cfg["overrides"] = self.overrides.get(self.name)
    return cfg

  def retry_later(self, iid, why, attempt):
    if attempt < WEBHOOK_RETRIES:
      log(f"webhook item={iid}: {why}; retry {attempt + 1}/{WEBHOOK_RETRIES} in {WEBHOOK_RETRY_SECONDS}s")
      t = threading.Timer(WEBHOOK_RETRY_SECONDS, self.queue.put, args=((iid, attempt + 1),))
      t.daemon = True
      t.start()
      return
    log(f"webhook item={iid}: {why} after {WEBHOOK_RETRIES} retries; skipped, the daily reconcile will handle it", "WARNING")

  def valid_key(self, key):
    return key or None

  def dry_run(self):
    return env_bool("DRY_RUN") or bool(load_config()[self.name].get("dry_run"))

  def handle_item(self, iid, attempt=0):
    raise NotImplementedError

  def reconcile(self, dry_run=False):
    raise NotImplementedError

  def reevaluate(self, key, dry_run=False):
    raise NotImplementedError

  def rebuild(self, dry_run=False):
    log(f"{self.name}: nothing to rebuild")

  def items(self, q):
    return []

  def title(self, key):
    return None

  def override_fields(self):
    return [{"name": "action", "options": ["skip", "keep"]}, {"name": "note"}]

  def override_rows(self, ov):
    return [{"key": k, **v} for k, v in sorted(ov.items())]

  def override_put(self, ov, key, body, actor):
    fields = {f["name"]: f for f in self.override_fields()}
    entry = {}
    for name, f in fields.items():
      value = str(body.get(name) or "").strip()
      if "options" in f and value not in f["options"]:
        raise ValueError(f"{name} must be one of {', '.join(f['options'])}")
      if value:
        entry[name] = value
    ov[key] = {**entry, "by": actor, "at": now()}
    return ov

  def override_delete(self, ov, key, params):
    if key not in ov:
      raise KeyError(key)
    del ov[key]
    return ov

  def cli(self, command, key=None, **opts):
    raise NotImplementedError


def new_job(module, kind, by, dry_run, key=None, verbose=False):
  job = {
    "id": os.urandom(4).hex(), "module": module.name, "kind": kind, "key": key, "by": by, "dry_run": dry_run, "verbose": verbose,
    "status": "queued", "queued_at": now(), "started_at": None, "finished_at": None, "lines": [],
  }
  with JOBS_LOCK:
    JOBS[job["id"]] = job
    for jid in [j for j, v in JOBS.items() if v["status"] in ("done", "failed")][:max(0, len(JOBS) - MAX_JOBS)]:
      del JOBS[jid]
  return job


def run_job(module, job):
  jid, kind, by, dry_run, key = job["id"], job["kind"], job["by"], job["dry_run"], job.get("key")
  job["status"], job["started_at"] = "running", now()
  CURRENT.job = job
  log(f"job={jid} {kind} started by={by} module={module.name}" + (f" key={key}" if key else "") + (" (DRY_RUN)" if dry_run else "")
      + (" (verbose)" if job.get("verbose") else ""))
  try:
    if kind == "reconcile":
      module.reconcile(dry_run=dry_run)
    elif kind == "rebuild":
      module.rebuild(dry_run=dry_run)
    else:
      module.reevaluate(key, dry_run=dry_run)
  except SystemExit as e:
    job["status"] = "failed"
    log(f"job={jid} failed: {e}", "WARNING")
  except BaseException as e:
    job["status"] = "failed"
    log(f"job={jid} failed: {e!r}", "ERROR")
  else:
    job["status"] = "done"
    result = next((m.group(1) for line in reversed(job["lines"]) if (m := re.search(r"(?:reconcile|rebuild) finished: (.+?)(?: \(DRY_RUN\))?$", line))), "")
    detail = ("dry run" if dry_run else "applied") + (f": {result}" if result else "")
    module.store.event(module.name, key or "", kind, detail, by)
    log(f"job={jid} done")
  finally:
    job["finished_at"] = now()
    CURRENT.job = None


def worker(module):
  while True:
    item = module.queue.get()
    if isinstance(item, dict):
      run_job(module, item)
      continue
    iid, attempt = item if isinstance(item, tuple) else (item, 0)
    try:
      module.handle_item(iid, attempt)
    except BaseException as e:
      log(f"webhook item={iid} failed: {e!r}", "ERROR")


def next_run_at(hour):
  now_ = time.time()
  lt = time.localtime(now_)
  at = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, 0, 0, 0, 0, -1))
  if at <= now_:
    at = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, hour, 0, 0, 0, 0, -1))
  return at


def reconcile_hour(module):
  return int(load_config()[module.name].get("reconcile_hour", 4))


def daily(module):
  while True:
    at = next_run_at(reconcile_hour(module))
    log(f"{module.name}: next reconcile at {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(at))}")
    time.sleep(max(0, at - time.time()))
    log(f"{module.name}: daily reconcile started")
    run_job(module, new_job(module, "reconcile", "daily", module.dry_run(), verbose=True))


def item_type(iid):
  try:
    found = Jellyfin().items(Ids=iid)
  except Exception as e:
    log(f"webhook item={iid}: type lookup failed: {e}", "WARNING")
    return None
  return found[0].get("Type") if found else None


def job_view(job, lines=False):
  return {k: v for k, v in job.items() if lines or k != "lines"}


def serve(modules):
  page = os.path.join(APP_DIR, "admin.html")
  names = ", ".join(sorted(modules))

  class Handler(http.server.BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
      data = body if isinstance(body, bytes) else json.dumps(body).encode()
      self.send_response(code)
      self.send_header("Content-Type", ctype)
      self.send_header("Content-Length", str(len(data)))
      self.send_header("Cache-Control", "no-store")
      self.end_headers()
      self.wfile.write(data)

    def fail(self, code, msg, warn=True):
      if warn:
        log(f"{self.command} {self.url.path} rejected {code} by={self.user or '-'}: {msg}", "WARNING")
      return self.reply(code, {"error": msg})

    def parse(self):
      self.url = urllib.parse.urlparse(self.path)
      self.q = {k: v[-1] for k, v in urllib.parse.parse_qs(self.url.query).items()}
      self.user = self.headers.get("X-authentik-username", "")

    def body(self):
      raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
      return json.loads(raw or b"{}")

    def module(self, name):
      m = modules.get(name or "")
      if not m:
        self.fail(400, f"module must be one of {names}")
      return m

    def key(self, m, key):
      k = m.valid_key(key or "")
      if not k:
        self.fail(400, f"key missing or invalid for {m.name}")
      return k

    def guarded(self):
      if not self.user:
        self.fail(403, "requests must come through the Authentik proxy")
        return False
      origin = self.headers.get("Origin")
      if self.command != "GET" and origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
        self.fail(403, f"cross-site request from {origin}")
        return False
      return True

    def do_GET(self):
      self.parse()
      if self.url.path == "/healthz":
        return self.reply(200, {"ok": True, "dry_run": env_bool("DRY_RUN"), "modules": sorted(modules)})
      if not self.guarded():
        return
      if self.url.path in ("/", "/admin.html"):
        with open(page, "rb") as f:
          return self.reply(200, f.read(), "text/html; charset=utf-8")
      if self.url.path == "/api/status":
        out = []
        for m in modules.values():
          files, reasons = m.store.counts(m.name)
          out.append({
            "name": m.name, "dry_run": m.dry_run(), "reconcile_hour": reconcile_hour(m),
            "next_run": time.strftime("%Y-%m-%d %H:%M", time.localtime(next_run_at(reconcile_hour(m)))),
            "fields": m.override_fields(), "rebuildable": m.rebuildable,
            "last_run": m.store.last_event(m.name, "reconcile"), "files": files, "attention": reasons,
            "overrides": len(m.override_rows(m.overrides.get(m.name))),
          })
        return self.reply(200, {"user": self.user, "dry_run": env_bool("DRY_RUN"), "modules": out})
      if self.url.path == "/api/items":
        m = self.module(self.q.get("module"))
        return m and self.reply(200, m.items(self.q.get("q", "")))
      if self.url.path == "/api/history":
        m = self.module(self.q.get("module"))
        k = m and self.key(m, self.q.get("key"))
        return k and self.reply(200, {"key": k, "title": m.title(k), "history": m.store.history(m.name, k),
                                      "overrides": [r for r in m.override_rows(m.overrides.get(m.name)) if r["key"] == k]})
      if self.url.path == "/api/overrides":
        out = {}
        for m in modules.values():
          out[m.name] = [{**r, "title": m.title(r["key"])} for r in m.override_rows(m.overrides.get(m.name))]
        return self.reply(200, out)
      if self.url.path == "/api/attention":
        only = self.q.get("module")
        rows = [r for r in next(iter(modules.values())).store.attention() if r["module"] in modules and r["module"] == (only or r["module"])]
        return self.reply(200, [{**r, "title": modules[r["module"]].title(r["key"])} for r in rows])
      if self.url.path == "/api/jobs":
        with JOBS_LOCK:
          only = self.q.get("module")
          return self.reply(200, [job_view(j) for j in reversed(list(JOBS.values())) if j["module"] == (only or j["module"])])
      if self.url.path.startswith("/api/jobs/"):
        job = JOBS.get(self.url.path.rsplit("/", 1)[1])
        return self.reply(200, job_view(job, lines=True)) if job else self.fail(404, "no such job", warn=False)
      self.fail(404, "not found")

    def do_PUT(self):
      self.parse()
      if not self.guarded():
        return
      parts = self.url.path.split("/")
      if len(parts) != 5 or parts[1:3] != ["api", "overrides"]:
        return self.fail(404, "not found")
      m = self.module(parts[3])
      k = m and self.key(m, parts[4])
      if not k:
        return
      try:
        body = self.body()
        if not isinstance(body, dict):
          raise ValueError("body must be a JSON object")
        m.overrides.update(m.name, lambda ov: m.override_put(ov, k, body, self.user))
      except ValueError as e:
        return self.fail(400, str(e))
      detail = ", ".join(f"{f['name']}={body.get(f['name'])}" for f in m.override_fields() if body.get(f["name"]))
      m.store.event(m.name, k, "override set", detail, self.user)
      log(f"overrides: {m.name} {k} set by={self.user} ({detail})")
      self.reply(200, {"ok": True})

    def do_DELETE(self):
      self.parse()
      if not self.guarded():
        return
      parts = self.url.path.split("/")
      if len(parts) != 5 or parts[1:3] != ["api", "overrides"]:
        return self.fail(404, "not found")
      m = self.module(parts[3])
      k = m and self.key(m, parts[4])
      if not k:
        return
      try:
        m.overrides.update(m.name, lambda ov: m.override_delete(ov, k, self.q))
      except KeyError:
        return self.fail(404, f"no {m.name} override for {k}")
      except ValueError as e:
        return self.fail(400, str(e))
      detail = ", ".join(f"{n}={v}" for n, v in sorted(self.q.items()))
      m.store.event(m.name, k, "override removed", detail, self.user)
      log(f"overrides: {m.name} {k} removed by={self.user}" + (f" ({detail})" if detail else ""))
      self.reply(200, {"ok": True})

    def do_POST(self):
      self.parse()
      if self.url.path == "/webhook":
        return self.webhook()
      if self.url.path not in ("/reconcile", "/reevaluate", "/rebuild", "/api/retry"):
        return self.fail(404, "not found")
      if not self.guarded():
        return
      m = self.module(self.q.get("module"))
      if not m:
        return
      kind = self.url.path.rsplit("/", 1)[1]
      if kind == "retry":
        k = self.key(m, self.q.get("key"))
        if not k:
          return
        n = m.store.retry(m.name, k)
        m.store.event(m.name, k, "retry", f"{n} failures due now", self.user)
        log(f"retry: {m.name} {k} by={self.user}: {n} failures due now")
        return self.reply(200, {"ok": True, "due": n})
      for flag in ("dry_run", "verbose"):
        if self.q.get(flag, "false") not in ("true", "false"):
          return self.fail(400, f"{flag} must be true or false")
      key = None
      if kind == "reevaluate":
        key = self.key(m, self.q.get("key"))
        if not key:
          return
      forced = env_bool("DRY_RUN") if kind == "rebuild" else m.dry_run()
      job = new_job(m, kind, self.user, self.q.get("dry_run") == "true" or forced, key, self.q.get("verbose") == "true")
      log(f"{kind} received 202 job={job['id']} by={self.user} module={m.name}" + (f" key={key}" if key else "") + (" (DRY_RUN)" if job["dry_run"] else "")
          + (" (verbose)" if job["verbose"] else ""))
      m.queue.put(job)
      self.reply(202, {"job": job["id"], "queued": kind, "module": m.name, "dry_run": job["dry_run"], "verbose": job["verbose"]})

    def webhook(self):
      raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
      try:
        body = json.loads(raw or b"{}")
      except ValueError:
        log(f"webhook rejected 400: body is not JSON: {raw[:200]!r}", "WARNING")
        return self.reply(400, {"error": "body is not JSON"})
      iid = str(body.get("ItemId") or "").replace("-", "").lower() if isinstance(body, dict) else ""
      if not re.fullmatch(r"[0-9a-f]{32}", iid):
        log(f"webhook rejected 400: no valid ItemId in {str(body)[:200]}", "WARNING")
        return self.reply(400, {"error": "ItemId missing or invalid"})
      kind = body.get("ItemType") or item_type(iid)
      targets = [m for m in modules.values() if kind in m.item_types] if kind else list(modules.values())
      for m in targets:
        m.queue.put(iid)
      self.reply(202, {"queued": iid, "modules": [m.name for m in targets]})
      extra = "".join(f" {k.lower()}={body[k]}" for k in ("ItemType", "Year", "Tmdb") if body.get(k))
      route = ", ".join(m.name for m in targets) or "no module"
      log(f'webhook received 202 item={iid} "{html.unescape(str(body.get("Name", "")))}"{extra} → {route}')

    def log_message(self, fmt, *args):
      pass

  server = http.server.ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler)  # noqa: S104
  log(f"serving on :{server.server_port} (dry_run={env_bool('DRY_RUN')}, modules={names})")
  threading.Thread(target=server.serve_forever, daemon=True).start()
  for m in modules.values():
    threading.Thread(target=daily, args=(m,), daemon=True).start()
    threading.Thread(target=worker, args=(m,), daemon=True).start()
  while True:
    time.sleep(3600)
