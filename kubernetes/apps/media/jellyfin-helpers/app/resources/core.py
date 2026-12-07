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

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/app/config.json")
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
WEBHOOK_RETRIES = 5
WEBHOOK_RETRY_SECONDS = 30


def log(msg, level="INFO"):
  print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {level} {msg}", flush=True)


def now():
  return time.strftime("%Y-%m-%dT%H:%M:%S%z")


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


class Module:
  name = ""
  item_types = ()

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

  def handle_item(self, iid, attempt=0):
    raise NotImplementedError

  def reconcile(self, dry_run=False):
    raise NotImplementedError

  def reevaluate(self, key, dry_run=False):
    raise NotImplementedError

  def cli(self, command, key=None, no_model=False):
    raise NotImplementedError


def run_job(module, job):
  jid, kind, by, dry_run, key = job["id"], job["kind"], job["by"], job["dry_run"], job.get("key")
  log(f"job={jid} {kind} started by={by} module={module.name}" + (f" key={key}" if key else "") + (" (DRY_RUN)" if dry_run else ""))
  try:
    if kind == "reconcile":
      module.reconcile(dry_run=dry_run)
    else:
      module.reevaluate(key, dry_run=dry_run)
  except SystemExit as e:
    return log(f"job={jid} failed: {e}", "WARNING")
  except BaseException as e:
    return log(f"job={jid} failed: {e!r}", "ERROR")
  module.store.event(module.name, key or "", kind, "dry run" if dry_run else "applied", by)
  log(f"job={jid} done")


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


def daily(module, hour):
  while True:
    at = next_run_at(hour)
    log(f"{module.name}: next reconcile at {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(at))}")
    time.sleep(max(0, at - time.time()))
    log(f"{module.name}: daily reconcile started")
    try:
      module.reconcile()
    except BaseException as e:
      log(f"{module.name}: reconcile failed: {e!r}", "ERROR")


def item_type(iid):
  try:
    found = Jellyfin().items(Ids=iid)
  except Exception as e:
    log(f"webhook item={iid}: type lookup failed: {e}", "WARNING")
    return None
  return found[0].get("Type") if found else None


def serve(modules):
  paths = ("/healthz", "/webhook", "/reconcile", "/reevaluate")

  class Handler(http.server.BaseHTTPRequestHandler):
    def reply(self, code, body):
      data = json.dumps(body).encode()
      self.send_response(code)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(data)))
      self.end_headers()
      self.wfile.write(data)

    def do_GET(self):
      if self.path == "/healthz":
        self.reply(200, {"ok": True, "dry_run": env_bool("DRY_RUN"), "modules": sorted(modules)})
      else:
        self.reply(404, {"error": "not found"})

    def do_POST(self):
      url = urllib.parse.urlparse(self.path)
      if url.path in ("/reconcile", "/reevaluate"):
        return self.admin(url)
      if url.path != "/webhook":
        return self.reply(404, {"error": "not found"})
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

    def admin(self, url):
      kind = url.path.lstrip("/")
      by = self.headers.get("X-authentik-username", "")
      if not by:
        log(f"{kind} rejected 403: no X-authentik-username header", "WARNING")
        return self.reply(403, {"error": "requests must come through the Authentik proxy"})
      q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
      module = modules.get(q.get("module", ""))
      if not module:
        log(f"{kind} rejected 400 by={by}: module must be one of {', '.join(sorted(modules))}", "WARNING")
        return self.reply(400, {"error": f"module must be one of {', '.join(sorted(modules))}"})
      if q.get("dry_run", "false") not in ("true", "false"):
        return self.reply(400, {"error": "dry_run must be true or false"})
      job = {"id": os.urandom(4).hex(), "kind": kind, "by": by, "dry_run": q.get("dry_run") == "true" or env_bool("DRY_RUN")}
      if kind == "reevaluate":
        key = module.valid_key(q.get("key", ""))
        if not key:
          log(f"reevaluate rejected 400 by={by}: key missing or invalid for {module.name}", "WARNING")
          return self.reply(400, {"error": f"key missing or invalid for {module.name}"})
        job["key"] = key
      log(f"{kind} received 202 job={job['id']} by={by} module={module.name}" + (f" key={job['key']}" if "key" in job else "") + (" (DRY_RUN)" if job["dry_run"] else ""))
      module.queue.put(job)
      self.reply(202, {"job": job["id"], "queued": kind, "module": module.name, "dry_run": job["dry_run"]})

    def log_message(self, fmt, *args):
      if urllib.parse.urlparse(self.path).path not in paths:
        log(fmt % args)

  server = http.server.ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler)
  log(f"serving on :{server.server_port} (dry_run={env_bool('DRY_RUN')}, modules={', '.join(sorted(modules))})")
  threading.Thread(target=server.serve_forever, daemon=True).start()
  cfg = load_config()
  for m in modules.values():
    threading.Thread(target=daily, args=(m, int(cfg[m.name].get("reconcile_hour", 4))), daemon=True).start()
    threading.Thread(target=worker, args=(m,), daemon=True).start()
  while True:
    time.sleep(3600)
