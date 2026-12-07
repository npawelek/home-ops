import functools
import hashlib
import os
import re
import time
import urllib.error
import urllib.request

from core import PERMANENT, RECHECK, Arr, Jellyfin, Module, Tally, actor, env_bool, failure_text, load_config, log, now, parse_time

THEME = "theme.mp3"
TMP = ".theme.mp3.jellyfin-helpers.tmp"
INDEX_SECONDS = 600


class Sonarr(Arr):
  def __init__(self, name):
    super().__init__(name, 8989, "v5")
    self.series = self.get("/api/v5/series")
    for s in self.series:
      s["_sonarr"] = name


def fetch(url, etag=None, method="GET"):
  headers = {"User-Agent": "jellyfin-helpers"}
  if etag:
    headers["If-None-Match"] = etag
  try:
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers, method=method), timeout=60) as r:
      return r.status, r.headers, r.read()
  except urllib.error.HTTPError as e:
    return e.code, e.headers, b""


def md5(path):
  h = hashlib.md5(usedforsecurity=False)
  with open(path, "rb") as f:
    for chunk in iter(lambda: f.read(1 << 20), b""):
      h.update(chunk)
  return h.hexdigest()


def user_themes(folder):
  out = []
  for name in os.listdir(folder):
    full = os.path.join(folder, name)
    if name.lower() == "theme-music" and os.path.isdir(full):
      out.append(name)
    elif os.path.splitext(name)[0].lower() == "theme" and os.path.isfile(full):
      out.append(name)
  return out


def series_title(s):
  title, year = s["title"], s.get("year")
  return title if not year or title.endswith(f"({year})") else f"{title} ({year})"


def series_label(s):
  return f'"{series_title(s)}" tvdb={s["tvdbId"]}'


class Scope:
  def __init__(self, cfg, store_name):
    self.jf = Jellyfin()
    folders = {f["Name"]: f for f in self.jf.get("/Library/VirtualFolders")}
    self.prefixes = []
    for name in cfg["libraries"]:
      if name not in folders:
        log(f"{store_name}: Jellyfin library {name!r} not found; skipped", "ERROR")
        continue
      self.prefixes += [loc.rstrip("/") + "/" for loc in folders[name]["Locations"]]
    self.series = []
    for name in cfg["sonarr"]:
      found = Sonarr(name).series
      mine = [s for s in found if self.covers(s["path"])]
      log(f"{name}: {len(found)} series, {len(mine)} in theme libraries")
      self.series += mine
    self._ids = None

  def covers(self, path):
    return any((path.rstrip("/") + "/").startswith(p) for p in self.prefixes)

  def jellyfin_id(self, path):
    if self._ids is None:
      self._ids = {(i.get("Path") or "").rstrip("/"): i["Id"] for i in self.jf.items(IncludeItemTypes="Series", Recursive="true", Fields="Path")}
    return self._ids.get(path.rstrip("/"))


class ThemesModule(Module):
  name = "themes"
  item_types = ("Series",)
  rebuildable = True

  def valid_key(self, key):
    return str(int(key)) if re.fullmatch(r"[0-9]+", key or "") else None

  def run(self, dry_run, only=None):
    with self.lock:
      cfg = self.config()
      scope = Scope(cfg, self.name)
      series = [s for s in scope.series if only is None or str(s["tvdbId"]) == only]
      if only is not None and not series:
        raise SystemExit(f"no series with TVDB id {only} in the theme libraries")
      t = Tally(self.name, verbose=only is not None)
      for s in series:
        try:
          outcome = self.process(scope, s, cfg, dry_run, t)
        except OSError as e:
          log(f"themes: {series_label(s)}: {e}", "WARNING")
          outcome = "error"
        t.count(outcome)
      order = ("downloaded", "replaced", "would download", "would replace", "would recheck", "unchanged",
               "user theme", "skipped", "no folder")
      t.finish("reconcile", order, dry_run)

  def rebuild(self, dry_run=False):
    with self.lock:
      cfg = self.config()
      scope = Scope(cfg, self.name)
      t = Tally(self.name)
      for s in scope.series:
        try:
          outcome = self.adopt(s, cfg, dry_run)
        except OSError as e:
          log(f"themes: {series_label(s)}: {e}", "WARNING")
          outcome = "error"
        t.count(outcome)
      order = ("adopted", "would adopt", "already owned", "differs from source", "not on server", "no theme", "skipped", "no folder")
      t.finish("rebuild", order, dry_run)

  def adopt(self, s, cfg, dry_run):
    key = str(s["tvdbId"])
    folder = s["path"].rstrip("/")
    o = cfg["overrides"].get(key) or {}
    if o.get("action") == "skip":
      return "skipped"
    if not os.path.isdir(folder):
      return "no folder"
    path = os.path.join(folder, THEME)
    if not os.path.isfile(path):
      return "no theme"
    if self.store.owned(self.name, path):
      return "already owned"
    source = o["url"] if o.get("action") == "url" else cfg["url_template"].format(tvdbId=key)
    try:
      status, headers, _ = fetch(source, method="HEAD")
    except Exception as e:
      log(f"themes: {series_label(s)}: {source} unreachable: {e}", "WARNING")
      return "network"
    etag = headers.get("ETag") or ""
    if status != 200 or not etag:
      return "not on server"
    if md5(path) != etag.strip('"'):
      log(f"themes: {series_label(s)} has a theme.mp3 that differs from {source}; left as the user's")
      return "differs from source"
    if dry_run:
      log(f"themes: would adopt {series_label(s)} {path} (DRY_RUN)")
      return "would adopt"
    self.store.own(self.name, key, path, source, etag)
    self.store.event(self.name, key, "adopted", f"{path} matches {source}", actor())
    log(f"themes: adopted {series_label(s)} {path}")
    return "adopted"

  def process(self, scope, s, cfg, dry_run, t):
    key = str(s["tvdbId"])
    folder = s["path"].rstrip("/")
    note = functools.partial(t.note, series_label(s))
    o = cfg["overrides"].get(key) or {}
    if o.get("action") == "skip":
      return note("skipped", "skip override", o.get("note"))
    if not os.path.isdir(folder):
      return note("no folder", "folder missing", folder, "INFO")
    path = os.path.join(folder, THEME)
    tmp = os.path.join(folder, TMP)
    if os.path.exists(tmp) and not dry_run:
      os.remove(tmp)
    mine = self.store.owned(self.name, path)
    if not mine and self.store.recorded(self.name, path) and not dry_run:
      self.store.disown(self.name, path)
    others = [n for n in user_themes(folder) if not (mine and n == THEME)]
    if others:
      return note("user theme", "user's own theme kept", ", ".join(others), "INFO" if dry_run else None)
    if mine and o.get("action") == "keep":
      return note("unchanged", "keep override", mine["source"])
    source = o["url"] if o.get("action") == "url" else cfg["url_template"].format(tvdbId=key)
    etag = None
    if mine and mine["source"] == source:
      due = (parse_time(mine["checked_at"]) or 0) + cfg["recheck_days"] * 86400
      if time.time() < due:
        return note("unchanged", "checked recently", f"last {mine['checked_at']}, next {now(due)}")
      etag, verb = mine["etag"], "recheck"
    else:
      verb = "replace" if mine else "download"
    if not self.store.should_try(self.name, key, source):
      f = self.store.failure(self.name, key, source)
      if f["reason"] in PERMANENT:
        return note(f["reason"], "not retried", failure_text(f))
      if f["reason"] in RECHECK:
        return note(f["reason"], "waiting for recheck", failure_text(f))
      return note(f["reason"], "backing off, not tried this run", failure_text(f), "INFO")
    if dry_run:
      if verb != "recheck":
        log(f"themes: would {verb} {series_label(s)} from {source} (DRY_RUN)")
      return f"would {verb}"
    try:
      status, headers, body = fetch(source, etag)
    except Exception as e:
      return self.failed(s, key, source, "network", str(e))
    if status == 304:
      self.store.checked(self.name, path)
      return note("unchanged", "source not modified", "HTTP 304")
    ctype = headers.get("Content-Type", "")
    if status != 200 or not ctype.startswith("audio/") or not body:
      if verb == "recheck":
        self.store.checked(self.name, path)
        return note("unchanged", "recheck failed, keeps current", f"HTTP {status}" if status != 200 else f"not audio ({ctype or 'no type'})")
      reason = "not_found" if status == 404 else "network" if status == 429 or status >= 500 else "other"
      return self.failed(s, key, source, reason, f"HTTP {status}" if status != 200 else f"not audio ({ctype or 'no type'}, {len(body)} bytes)")
    with open(tmp, "wb") as f:
      f.write(body)
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, path)
    self.store.own(self.name, key, path, source, headers.get("ETag"))
    self.store.succeed(self.name, key)
    action = "downloaded" if verb == "download" else "replaced"
    self.store.event(self.name, key, action, f"{path} ({len(body)} bytes) from {source}", actor())
    log(f"themes: {action} {series_label(s)} → {path} ({len(body)} bytes)")
    self.refresh(scope, folder, s)
    return action

  def failed(self, s, key, source, reason, message):
    self.store.fail(self.name, key, source, reason, message)
    self.store.event(self.name, key, "failed", f"{reason}: {message}", actor())
    log(f"themes: {series_label(s)} failed: {reason} ({message})")
    return reason

  def refresh(self, scope, folder, s):
    iid = scope.jellyfin_id(folder)
    if not iid:
      return log(f"themes: {series_label(s)} not found in Jellyfin by path; it will pick up the theme on its next scan", "WARNING")
    try:
      scope.jf.request("POST", f"/Items/{iid}/Refresh", {
        "metadataRefreshMode": "Default", "imageRefreshMode": "None", "replaceAllMetadata": "false", "replaceAllImages": "false",
      })
    except Exception as e:
      log(f"themes: Jellyfin refresh of {series_label(s)} failed: {e}", "WARNING")

  def reconcile(self, dry_run=False):
    self.run(dry_run or self.dry_run())

  def reevaluate(self, key, dry_run=False):
    self.run(dry_run or self.dry_run(), only=key)

  def handle_item(self, iid, attempt=0):
    jf = Jellyfin()
    found = jf.items(Ids=iid, Fields="Path")
    path = (found[0].get("Path") or "").rstrip("/") if found else ""
    if not path:
      return self.retry_later(iid, "series not found in Jellyfin", attempt)
    cfg = load_config()[self.name]
    locations = [loc.rstrip("/") + "/" for f in jf.get("/Library/VirtualFolders") if f["Name"] in cfg["libraries"] for loc in f["Locations"]]
    if not any((path + "/").startswith(p) for p in locations):
      return log(f"themes: webhook item={iid} at {path} is not in a theme library; ignored")
    for name in cfg["sonarr"]:
      for s in Sonarr(name).series:
        if s["path"].rstrip("/") == path:
          log(f'themes: webhook item={iid} is {series_label(s)}')
          return self.run(self.dry_run(), only=str(s["tvdbId"]))
    self.retry_later(iid, f"no Sonarr series at {path}", attempt)

  def index(self):
    cached = getattr(self, "_index", None)
    if cached and time.time() - cached[0] < INDEX_SECONDS:
      return cached[1]
    found = {}
    for name in load_config()[self.name]["sonarr"]:
      for s in Sonarr(name).series:
        key = str(s["tvdbId"])
        found.setdefault(key, {"key": key, "title": series_title(s), "where": []})["where"].append(name)
    self._index = (time.time(), found)
    return found

  def items(self, q):
    q = q.strip().lower()
    if not q:
      return []
    found = self.index()
    if q.isdigit() and q in found:
      return [found[q]]
    return sorted((s for s in found.values() if q in s["title"].lower()), key=lambda s: s["title"])[:25]

  def title(self, key):
    try:
      return (self.index().get(key) or {}).get("title")
    except Exception as e:
      log(f"themes: title lookup failed: {e}", "WARNING")
      return None

  def override_fields(self):
    return [{"name": "action", "options": ["skip", "keep", "url"]}, {"name": "url"}, {"name": "note"}]

  def override_put(self, ov, key, body, actor_name):
    if body.get("action") == "url":
      if not re.fullmatch(r"https?://\S+", str(body.get("url") or "").strip()):
        raise ValueError("url must be an http or https address when action is url")
    else:
      body = {k: v for k, v in body.items() if k != "url"}
    return super().override_put(ov, key, body, actor_name)

  def cli(self, command, key=None, apply=False, **_):
    dry_run = not apply or env_bool("DRY_RUN")
    if command == "rebuild":
      return self.rebuild(dry_run)
    if command != "reconcile":
      raise SystemExit(f"unknown themes command {command!r}; use reconcile [--key <tvdbId>] [--apply] or rebuild [--apply]")
    if key:
      tvdb = self.valid_key(key)
      if not tvdb:
        raise SystemExit("--key must be a numeric TVDB id")
      return self.run(dry_run, only=tvdb)
    self.run(dry_run)
