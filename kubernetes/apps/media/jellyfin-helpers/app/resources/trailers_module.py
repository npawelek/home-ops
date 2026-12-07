import functools
import os
import re
import shutil
import subprocess
import time

from core import PERMANENT, RECHECK, Arr, Jellyfin, Module, Tally, actor, env_bool, failure_text, load_config, log, summary

SCRATCH = os.environ.get("SCRATCH_DIR", "/scratch")
TRAILER = "trailer.mkv"
TMP = ".trailer.mkv.jellyfin-helpers.tmp"
VIDEO_EXT = (".mkv", ".mp4", ".webm", ".m4v", ".mov", ".avi")
SUFFIXES = ("-trailer", ".trailer", "_trailer", "- trailer")
LEGACY = re.compile(r"\[([A-Za-z0-9_-]{11})\]-trailer\.[^.]+$")
YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")
FORMAT = "(bv*[vcodec~='^((he|a)vc|h26[45])']+ba) / (bv*+ba/b)"
DOWNLOAD_SECONDS = 900
INDEX_SECONDS = 600
ERRORS = (
  ("bot_check", ("not a bot",)),
  ("age_restricted", ("confirm your age", "age-restricted", "inappropriate for some users")),
  ("private", ("private video", "video is private")),
  ("geo_blocked", ("available in your country",)),
  ("unavailable", ("video unavailable", "video is unavailable", "has been removed", "claimed content", "has been terminated", "no longer available")),
  ("network", ("http error 429", "http error 5", "timed out", "connection", "temporary failure", "network is unreachable")),
)


def classify(text):
  errors = "\n".join(l for l in text.splitlines() if l.startswith("ERROR:")).lower() or text.lower()
  return next((reason for reason, needles in ERRORS if any(n in errors for n in needles)), "other")


def error_line(text):
  lines = [l.strip() for l in text.splitlines() if l.strip()]
  return ([l for l in lines if l.startswith("ERROR:")] or lines or ["no output"])[-1]


def is_trailer_name(name):
  stem, ext = os.path.splitext(name)
  stem = stem.lower()
  return ext.lower() in VIDEO_EXT and (stem == "trailer" or stem.endswith(SUFFIXES))


def trailer_files(folder):
  out = []
  for name in os.listdir(folder):
    full = os.path.join(folder, name)
    if name.lower() == "trailers" and os.path.isdir(full):
      out += [os.path.join(full, n) for n in os.listdir(full) if os.path.splitext(n)[1].lower() in VIDEO_EXT and os.path.isfile(os.path.join(full, n))]
    elif is_trailer_name(name) and os.path.isfile(full):
      out.append(full)
  return sorted(out)


def trickplay(path):
  return os.path.splitext(path)[0] + ".trickplay"


def legacy_id(path):
  m = LEGACY.search(os.path.basename(path))
  return m.group(1) if m else None


def youtube_id(text):
  text = str(text or "").strip()
  m = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})", text)
  if m:
    return m.group(1)
  return text if YOUTUBE_ID.fullmatch(text) else None


def probe_id(path):
  r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=YOUTUBE_ID", "-of", "default=nw=1:nk=1", path],
                     capture_output=True, text=True, timeout=60)
  found = r.stdout.strip()
  return found if YOUTUBE_ID.fullmatch(found) else None


def tag(src, dst, yid):
  r = subprocess.run(
    ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-map", "0:v", "-map", "0:a?", "-c", "copy",
     "-map_metadata", "-1", "-map_chapters", "-1", "-metadata", f"YOUTUBE_ID={yid}", "-f", "matroska", dst],
    capture_output=True, text=True, timeout=600)
  if r.returncode != 0:
    if os.path.exists(dst):
      os.remove(dst)
    return "ffmpeg: " + error_line(r.stderr)
  with open(dst, "rb") as f:
    os.fsync(f.fileno())
  if probe_id(dst) != yid:
    os.remove(dst)
    return "ffprobe cannot read YOUTUBE_ID back"
  return None


def movie_title(m):
  return f"{m['title']} ({m['year']})" if m.get("year") else m["title"]


def movie_label(m):
  return f'"{movie_title(m)}" tmdb={m["tmdbId"]}'


def candidates(m, o, remote):
  if o.get("action") == "youtube":
    return [y for y in [youtube_id(o.get("youtube_id"))] if y]
  return list(dict.fromkeys(y for y in [youtube_id(m.get("youTubeTrailerId")), *remote] if y))


class Library:
  def __init__(self, cfg):
    self.movies = []
    for name in cfg["radarr"]:
      found = Arr(name, 7878, "v3").get("/api/v3/movie")
      for m in found:
        m["_radarr"] = name
      log(f"{name}: {len(found)} movies, {sum(1 for m in found if m.get('hasFile'))} with files")
      self.movies += found
    self.ids, self.remote = {}, {}
    try:
      found = Jellyfin().items(IncludeItemTypes="Movie", Recursive="true", Fields="Path,ProviderIds,RemoteTrailers")
    except Exception as e:
      return log(f"trailers: Jellyfin movies unavailable, using Radarr trailer IDs only: {e}", "WARNING")
    for i in found:
      path = (i.get("Path") or "").rstrip("/")
      self.ids.setdefault(path, i["Id"])
      self.ids.setdefault(os.path.dirname(path), i["Id"])
      tmdb = (i.get("ProviderIds") or {}).get("Tmdb")
      if tmdb:
        self.remote.setdefault(tmdb, []).extend(y for t in i.get("RemoteTrailers") or [] if (y := youtube_id(t.get("Url"))))
    log(f"jellyfin: {len(found)} movies, {sum(1 for v in self.remote.values() if v)} with trailer links")

  def jellyfin_id(self, folder):
    return self.ids.get(folder)


class TrailersModule(Module):
  name = "trailers"
  item_types = ("Movie",)
  rebuildable = True

  def valid_key(self, key):
    return str(int(key)) if re.fullmatch(r"[0-9]+", key or "") else None

  def movies(self, lib, only, with_file=True):
    movies = [m for m in lib.movies if (m.get("hasFile") or not with_file) and (only is None or str(m["tmdbId"]) == only)]
    if only is not None and not movies:
      raise SystemExit(f"no movie with TMDB id {only}" + (" and a file" if with_file else "") + " in the trailers Radarr instances")
    return movies

  def each(self, movies, fn, verb, order, dry_run, verbose=False):
    t = Tally(self.name, verbose)
    for m in movies:
      try:
        outcome = fn(m, t)
      except (OSError, subprocess.SubprocessError) as e:
        log(f"trailers: {movie_label(m)}: {e}", "WARNING")
        outcome = "error"
      if outcome:
        t.count(outcome)
    t.finish(verb, order, dry_run)

  def run(self, dry_run, only=None, iid=None):
    with self.lock:
      cfg = self.config()
      lib = Library(cfg)
      movies = self.movies(lib, only)
      if iid:
        lib.ids[movies[0]["path"].rstrip("/")] = iid
      order = ("downloaded", "replaced", "would download", "would replace", "unchanged", "owned after migration",
               "replace after migration", "user trailer", "skipped", "no folder")
      self.each(movies, lambda m, t: self.process(lib, m, cfg, dry_run, t), "reconcile", order, dry_run, verbose=only is not None)

  def process(self, lib, m, cfg, dry_run, t):
    key = str(m["tmdbId"])
    folder = m["path"].rstrip("/")
    note = functools.partial(t.note, movie_label(m))
    o = cfg["overrides"].get(key) or {}
    if o.get("action") == "skip":
      return note("skipped", "skip override", o.get("note"))
    if not os.path.isdir(folder):
      return note("no folder", "folder missing", folder, "INFO")
    tmp = os.path.join(folder, TMP)
    if os.path.exists(tmp) and not dry_run:
      os.remove(tmp)
    found = trailer_files(folder)
    mine = [p for p in found if self.store.owned(self.name, p)]
    if not dry_run:
      for rec in self.store.rows("SELECT path FROM files WHERE module = ? AND key = ?", (self.name, key)):
        if os.path.dirname(rec["path"]) == folder and rec["path"] not in mine:
          self.store.disown(self.name, rec["path"])
    others = [p for p in found if p not in mine]
    users = [os.path.basename(p) for p in others if not legacy_id(p)]
    cands = candidates(m, o, lib.remote.get(key, []))
    if users:
      return note("user trailer", "user's own trailer kept", ", ".join(users), "INFO" if dry_run else None)
    legacy = [legacy_id(p) for p in others]
    if legacy:
      if not cands or cands[0] in legacy or o.get("action") == "keep":
        return note("owned after migration", "old trailer awaiting migrate", ", ".join(legacy))
      return note("replace after migration", "better source than old trailer", f"would try {cands[0]} before keeping {', '.join(legacy)}",
                  "INFO" if dry_run else None)
    current = self.store.owned(self.name, mine[0]) if mine else None
    if current and o.get("action") == "keep":
      return note("unchanged", "keep override", f"YouTube {current['source']}")
    if current and not cands:
      return note("unchanged", "no source, keeps current", f"YouTube {current['source']}")
    if not cands:
      failure = self.store.failure(self.name, key, "")
      if not dry_run and self.store.should_try(self.name, key, ""):
        self.failed(m, key, "", "no_source", f"no YouTube trailer in {m['_radarr']} or Jellyfin")
      return note("no_source", "no YouTube link in Radarr or Jellyfin, looked again this run",
                  f"{m['_radarr']}, since {failure['first_at']}" if failure else m["_radarr"])
    if not dry_run:
      self.store.prune(self.name, key, cands)
    verb = "replace" if current else "download"
    reason, passed = None, []
    for yid in cands:
      if current and current["source"] == yid:
        if not passed:
          return note("unchanged", "best source", f"YouTube {yid}")
        return note("unchanged", "better source unavailable", f"keeps {yid}; " + "; ".join(passed))
      failure = self.store.failure(self.name, key, yid)
      if failure and not self.store.should_try(self.name, key, yid):
        if failure["reason"] not in PERMANENT + RECHECK:
          if current:
            return note("unchanged", "better source backing off", f"keeps {current['source']}; {failure_text(failure)}")
          return note(failure["reason"], "backing off, not tried this run", failure_text(failure), "INFO")
        passed.append(failure_text(failure))
        reason = reason or failure["reason"]
        continue
      if dry_run:
        log(f"trailers: would {verb} {movie_label(m)} with {yid}" + (f" (now {current['source']})" if current else "") + " (DRY_RUN)")
        return f"would {verb}"
      outcome = self.download(lib, m, key, folder, yid, mine, verb)
      if outcome in ("downloaded", "replaced"):
        return outcome
      if outcome not in PERMANENT + RECHECK:
        if current:
          return note("unchanged", "better source backing off", f"keeps {current['source']}; {yid} {outcome} this run")
        return note(outcome, "failed this run, backing off", yid)
      passed.append(f"{yid} {outcome} this run")
      reason = reason or outcome
    if current:
      return note("unchanged", "better source unavailable", f"keeps {current['source']}; " + "; ".join(passed))
    return note(reason, "every source failed", "; ".join(passed))

  def download(self, lib, m, key, folder, wanted, mine, verb):
    work = os.path.join(SCRATCH, key)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    path = os.path.join(folder, TRAILER)
    tmp = os.path.join(folder, TMP)
    try:
      try:
        r = subprocess.run(
          ["yt-dlp", "--no-progress", "--no-playlist", "-f", FORMAT, "--geo-bypass", "--retries", "10",
           "--concurrent-fragments", "5", "--paths", f"temp:{work}", "--paths", f"home:{work}",
           "--merge-output-format", "mkv", "--no-embed-metadata", "--output", "trailer.%(ext)s",
           f"https://www.youtube.com/watch?v={wanted}"],
          capture_output=True, text=True, timeout=DOWNLOAD_SECONDS)
      except subprocess.TimeoutExpired:
        return self.failed(m, key, wanted, "network", f"yt-dlp took longer than {DOWNLOAD_SECONDS}s")
      out = [os.path.join(work, n) for n in os.listdir(work) if n.startswith("trailer.") and os.path.splitext(n)[1].lower() in VIDEO_EXT]
      if r.returncode != 0 or len(out) != 1:
        text = r.stderr + r.stdout
        return self.failed(m, key, wanted, classify(text), error_line(text))
      err = tag(out[0], tmp, wanted)
      if err:
        return self.failed(m, key, wanted, "other", err)
      size = os.path.getsize(tmp)
      os.replace(tmp, path)
    finally:
      shutil.rmtree(work, ignore_errors=True)
    self.store.own(self.name, key, path, wanted)
    self.store.succeed(self.name, key, wanted)
    for old in mine:
      if old != path:
        os.remove(old)
        self.store.disown(self.name, old)
      shutil.rmtree(trickplay(old), ignore_errors=True)
    shutil.rmtree(trickplay(path), ignore_errors=True)
    action = "downloaded" if verb == "download" else "replaced"
    self.store.event(self.name, key, action, f"{path} ({size} bytes) from YouTube {wanted}", actor())
    log(f"trailers: {action} {movie_label(m)} → {path} ({size} bytes, YouTube {wanted})")
    self.refresh(lib, folder, m)
    return action

  def failed(self, m, key, source, reason, message):
    self.store.fail(self.name, key, source, reason, message, exclusive=not source)
    self.store.event(self.name, key, "failed", f"{reason}: {message}", actor())
    log(f"trailers: {movie_label(m)} failed: {reason} ({message})")
    return reason

  def refresh(self, lib, folder, m):
    try:
      iid = lib.jellyfin_id(folder)
      if not iid:
        return log(f"trailers: {movie_label(m)} not found in Jellyfin by path; it will pick up the trailer on its next scan", "WARNING")
      Jellyfin().request("POST", f"/Items/{iid}/Refresh", {
        "metadataRefreshMode": "Default", "imageRefreshMode": "None", "replaceAllMetadata": "false", "replaceAllImages": "false",
      })
    except Exception as e:
      log(f"trailers: Jellyfin refresh of {movie_label(m)} failed: {e}", "WARNING")

  def rebuild(self, dry_run=False):
    with self.lock:
      lib = Library(self.config())
      order = ("adopted", "would adopt", "already owned", "awaiting migration", "no tag", "no trailer", "no folder")
      self.each(self.movies(lib, None, with_file=False), lambda m, t: self.adopt(m, dry_run), "rebuild", order, dry_run)

  def adopt(self, m, dry_run):
    key = str(m["tmdbId"])
    folder = m["path"].rstrip("/")
    if not os.path.isdir(folder):
      return "no folder"
    found = trailer_files(folder)
    if not found:
      return "no trailer"
    if any(self.store.owned(self.name, p) for p in found):
      return "already owned"
    if any(legacy_id(p) for p in found):
      return "awaiting migration"
    tagged = [(p, probe_id(p)) for p in found]
    tagged = [(p, yid) for p, yid in tagged if yid]
    if len(tagged) != 1 or len(found) != 1:
      return "no tag"
    path, yid = tagged[0]
    if dry_run:
      log(f"trailers: would adopt {movie_label(m)} {path} (YouTube {yid}) (DRY_RUN)")
      return "would adopt"
    self.store.own(self.name, key, path, yid)
    self.store.event(self.name, key, "adopted", f"{path} tagged YOUTUBE_ID={yid}", actor())
    log(f"trailers: adopted {movie_label(m)} {path} (YouTube {yid})")
    return "adopted"

  def migrate(self, dry_run, only=None):
    with self.lock:
      cfg = self.config()
      lib = Library(cfg)
      stats = {}
      for m in self.movies(lib, only, with_file=False):
        try:
          self.migrate_one(lib, m, cfg, dry_run, stats)
        except OSError as e:
          log(f"trailers: {movie_label(m)}: {e}", "WARNING")
          stats["error"] = stats.get("error", 0) + 1
      order = ("migrated", "would migrate", "duplicates deleted", "duplicates to delete", "left alone")
      log(f"trailers: migrate finished: {summary(stats, order)}" + (" (DRY_RUN)" if dry_run else ""))

  def migrate_one(self, lib, m, cfg, dry_run, stats):
    key = str(m["tmdbId"])
    folder = m["path"].rstrip("/")
    if not os.path.isdir(folder):
      return
    found = trailer_files(folder)
    legacy = [p for p in found if legacy_id(p) and os.path.dirname(p) == folder]
    if not legacy:
      return
    count = lambda k, n=1: stats.__setitem__(k, stats.get(k, 0) + n)
    owned = [p for p in found if p not in legacy and self.store.owned(self.name, p)]
    users = [os.path.basename(p) for p in found if p not in legacy and p not in owned]
    if users:
      log(f"trailers: {movie_label(m)} also has {', '.join(users)}; its old trailers are left alone")
      return count("left alone")
    rel = lambda p: os.path.relpath(p, os.path.dirname(folder))
    mark = "would " if dry_run else ""
    target = os.path.join(folder, TRAILER)
    tmp = os.path.join(folder, TMP)
    if owned:
      keep, drop = None, legacy
      log(f"trailers: {movie_label(m)} already has {os.path.basename(owned[0])}; {mark}finish an interrupted migration")
    else:
      cands = candidates(m, cfg["overrides"].get(key) or {}, lib.remote.get(key, []))
      ranked = sorted((cands.index(legacy_id(p)), p) for p in legacy if legacy_id(p) in cands)
      keep = ranked[0][1] if ranked else max(legacy, key=os.path.getmtime)
      drop = [p for p in legacy if p != keep]
      why = "first candidate" if ranked and ranked[0][0] == 0 else f"candidate {ranked[0][0] + 1}" if ranked else "newest"
      log(f"trailers: {mark}tag YOUTUBE_ID={legacy_id(keep)} and move {rel(keep)} → {TRAILER} ({why})")
    for p in drop:
      log(f"trailers: {mark}delete {rel(p)}")
    if dry_run:
      count("would migrate")
      return count("duplicates to delete", len(drop)) if drop else None
    if keep:
      if os.path.exists(tmp):
        os.remove(tmp)
      err = tag(keep, tmp, legacy_id(keep))
      if err:
        log(f"trailers: {movie_label(m)}: {rel(keep)} not migrated: {err}", "WARNING")
        return count("error")
      os.replace(tmp, target)
      self.store.own(self.name, key, target, legacy_id(keep))
      shutil.rmtree(trickplay(keep), ignore_errors=True)
      shutil.rmtree(trickplay(target), ignore_errors=True)
      os.remove(keep)
    for p in drop:
      os.remove(p)
      shutil.rmtree(trickplay(p), ignore_errors=True)
    head = f"{os.path.basename(keep)} → {TRAILER} with YOUTUBE_ID={legacy_id(keep)}" if keep else "finished an interrupted migration"
    detail = head + (f"; deleted {len(drop)} duplicate(s)" if drop else "")
    self.store.event(self.name, key, "migrated", detail, actor())
    count("migrated")
    if drop:
      count("duplicates deleted", len(drop))

  def reconcile(self, dry_run=False):
    self.run(dry_run or self.dry_run())

  def reevaluate(self, key, dry_run=False):
    self.run(dry_run or self.dry_run(), only=key)

  def handle_item(self, iid, attempt=0):
    found = Jellyfin().items(Ids=iid, Fields="Path")
    path = (found[0].get("Path") or "").rstrip("/") if found else ""
    if not path:
      return self.retry_later(iid, "movie not found in Jellyfin", attempt)
    candidates = {path, os.path.dirname(path)}
    inside = False
    for name in load_config()[self.name]["radarr"]:
      radarr = Arr(name, 7878, "v3")
      roots = [r["path"].rstrip("/") + "/" for r in radarr.get("/api/v3/rootfolder")]
      if not any((path + "/").startswith(r) for r in roots):
        continue
      inside = True
      for m in radarr.get("/api/v3/movie"):
        if m["path"].rstrip("/") in candidates:
          log(f"trailers: webhook item={iid} is {movie_label(m)}")
          return self.run(self.dry_run(), only=str(m["tmdbId"]), iid=iid)
    if not inside:
      return log(f"trailers: webhook item={iid} at {path} is not in a Radarr root folder; ignored")
    self.retry_later(iid, f"no Radarr movie at {os.path.dirname(path)}", attempt)

  def index(self):
    cached = getattr(self, "_index", None)
    if cached and time.time() - cached[0] < INDEX_SECONDS:
      return cached[1]
    found = {}
    for name in load_config()[self.name]["radarr"]:
      for m in Arr(name, 7878, "v3").get("/api/v3/movie"):
        key = str(m["tmdbId"])
        found.setdefault(key, {"key": key, "title": movie_title(m), "where": []})["where"].append(name)
    self._index = (time.time(), found)
    return found

  def items(self, q):
    q = q.strip().lower()
    if not q:
      return []
    found = self.index()
    if q.isdigit() and q in found:
      return [found[q]]
    return sorted((m for m in found.values() if q in m["title"].lower()), key=lambda m: m["title"])[:25]

  def title(self, key):
    try:
      return (self.index().get(key) or {}).get("title")
    except Exception as e:
      log(f"trailers: title lookup failed: {e}", "WARNING")
      return None

  def override_fields(self):
    return [{"name": "action", "options": ["skip", "keep", "youtube"]}, {"name": "youtube_id"}, {"name": "note"}]

  def override_put(self, ov, key, body, actor_name):
    if body.get("action") == "youtube":
      yid = youtube_id(body.get("youtube_id"))
      if not yid:
        raise ValueError("youtube_id must be an 11-character YouTube ID or a YouTube link when action is youtube")
      body = {**body, "youtube_id": yid}
    else:
      body = {k: v for k, v in body.items() if k != "youtube_id"}
    return super().override_put(ov, key, body, actor_name)

  def cli(self, command, key=None, apply=False, **_):
    dry_run = not apply or env_bool("DRY_RUN")
    only = None
    if key:
      only = self.valid_key(key)
      if not only:
        raise SystemExit("--key must be a numeric TMDB id")
    if command == "rebuild":
      return self.rebuild(dry_run)
    if command == "migrate":
      return self.migrate(dry_run, only)
    if command != "reconcile":
      raise SystemExit(f"unknown trailers command {command!r}; use reconcile [--key <tmdbId>] [--apply], migrate [--key] [--apply] or rebuild [--apply]")
    self.run(dry_run, only)
