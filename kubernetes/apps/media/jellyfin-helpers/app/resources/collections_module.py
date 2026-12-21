import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field

from core import Arr, Http, Jellyfin, Module, env_bool, load_config, log, now

CATEGORIES = ("kids", "shorts", "christmas", "halloween")
HOLIDAYS = ("christmas", "halloween")
KINDS = ("include", "exclude")
INDEX_SECONDS = 600
SYSTEM_PROMPT = (
  "You help sort movies in a family media library. You get facts about one movie and one yes/no question."
)


class Radarr(Arr):
  def __init__(self, name):
    super().__init__(name, 7878, "v3")
    labels = {t["id"]: t["label"] for t in self.get("/api/v3/tag")}
    self.movies = {}
    for m in self.get("/api/v3/movie"):
      m["_tags"] = {labels.get(t, str(t)) for t in m.get("tags", [])}
      self.movies[str(m["tmdbId"])] = m


@dataclass
class Verdict:
  value: bool | None
  source: str
  detail: str
  flag: str = ""

  def text(self, cat):
    word = {True: "yes", False: "no", None: "unclear"}[self.value]
    return f"{cat}: {word} — {self.source} ({self.detail})" if self.value is not True else f"{cat}: {self.source} ({self.detail})"


@dataclass
class Decision:
  verdicts: dict = field(default_factory=dict)

  def yes(self, cat):
    v = self.verdicts.get(cat)
    return bool(v and v.value is True)


@dataclass
class Film:
  tmdb: str
  items: dict = field(default_factory=dict)
  radarr: dict = field(default_factory=dict)
  facts: dict = field(default_factory=dict)
  tags: set = field(default_factory=set)
  direct: set = field(default_factory=set)
  nested: dict = field(default_factory=dict)

  @property
  def label(self):
    return f"{self.facts.get('title')} ({self.facts.get('year')})"


def build_facts(film):
  rec = next(iter(film.radarr.values()), {})
  item = film.items.get("uhd") or film.items.get("hd") or {}
  studios = [rec["studio"]] if rec.get("studio") else []
  studios += [s["Name"] for s in item.get("Studios", []) if s.get("Name") not in studios]
  runtime = rec.get("runtime") or round((item.get("RunTimeTicks") or 0) / 600_000_000) or None
  keywords = list(rec.get("keywords") or [])
  keywords += [t for t in item.get("Tags", []) if t not in keywords]
  coll = (rec.get("collection") or {}).get("tmdbId") or (item.get("ProviderIds") or {}).get("TmdbCollection")
  return {
    "title": rec.get("title") or item.get("Name"),
    "year": rec.get("year") or item.get("ProductionYear"),
    "certification": (rec.get("certification") or item.get("OfficialRating") or "").upper(),
    "genres": rec.get("genres") or item.get("Genres") or [],
    "studios": studios,
    "runtime": runtime,
    "keywords": [k.lower() for k in keywords],
    "overview": (rec.get("overview") or item.get("Overview") or "")[:300],
    "franchise_tmdb": str(coll) if coll else None,
  }


def norm_sort(s):
  return re.sub(r"\d+", lambda m: m.group().zfill(10), s.lower())


def matched(values, wanted):
  low = {w.lower() for w in wanted}
  return [v for v in values if v.lower() in low]


class Model:
  def __init__(self, enabled, store):
    self.http = Http(os.environ["INFERENCE_GATEWAY_URL"], {"Authorization": f'Bearer {os.environ["INFERENCE_GATEWAY_KEY"]}'})
    self.name = os.environ["INFERENCE_MODEL"]
    self.cache_name = os.environ["INFERENCE_CACHE_MODEL"]
    self.enabled = enabled
    self.store = store
    self.calls = self.hits = self.failures = 0
    self.examples = {}
    self.status = "disabled (--no-model)"
    if enabled:
      try:
        names = [m["id"] for m in self.http.get("/v1/models").get("data", [])]
        if self.name in names:
          self.status = f"{self.name} available"
        else:
          self.enabled = False
          self.status = f"{self.name} not found on the inference gateway (has: {', '.join(names) or 'none'})"
      except Exception as e:
        self.enabled = False
        self.status = f"unreachable: {e}"
    log(f"model: {self.status}; {self.store.cache_count()} cached answers")

  def ask(self, f, cat, question):
    facts = {
      "title": f["title"], "year": f["year"], "rating": f["certification"] or "unrated",
      "genres": f["genres"][:5], "studio": (f["studios"] or [""])[0],
      "runtime_minutes": f["runtime"], "keywords": f["keywords"][:10], "overview": f["overview"],
    }
    prompt = json.dumps(facts, ensure_ascii=False) + "\n\nQuestion: " + question + "\nReply with exactly one word: yes or no."
    system = SYSTEM_PROMPT
    if self.examples.get(cat):
      system += "\n\nThe library owner has already answered this question for these movies. Judge other movies the same way:\n" + "\n".join(self.examples[cat])
    key = f"{cat}:{hashlib.sha256((self.cache_name + system + prompt).encode()).hexdigest()[:16]}"
    cached = self.store.cache_get(key)
    if cached is not None:
      self.hits += 1
      return cached
    if not self.enabled:
      return None
    body = {
      "model": self.name, "stream": False, "reasoning_effort": "none",
      "temperature": 0, "max_tokens": 5,
      "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
    }
    self.calls += 1
    try:
      content = self.http.request("POST", "/v1/chat/completions", body=body, timeout=120)["choices"][0]["message"]["content"] or ""
      word = re.sub(r"[^a-z]", "", (content.strip().split() or [""])[0].lower())
      if word not in ("yes", "no"):
        raise ValueError(f"unexpected answer {content!r}")
      answer = word == "yes"
    except Exception as e:
      self.failures += 1
      log(f"model call failed for {f['title']} ({cat}): {e}", "WARNING")
      return None
    self.store.cache_put(key, answer)
    return answer


def kids_rule(f, cfg):
  r = cfg["kids"]
  cert = f["certification"]
  if cert in r["no_certifications"]:
    return False, f"rated {cert}"
  hits = matched(f["genres"], r["genres"]) or [k for k in f["keywords"] if k in {x.lower() for x in r["keywords"]}]
  if not hits:
    return False, f"not {' / '.join(r['genres'] + r['keywords'])}"
  if cert in r["certifications"]:
    return True, f"{cert}, {hits[0]}"
  return None, f"{cert or 'unrated'}, {', '.join(f['genres'][:3]) or 'no genres'}"


def holiday_rule(f, rc):
  if f["certification"] in rc.get("no_certifications", []):
    return False, f"rated {f['certification']}"
  bad = matched(f["genres"], rc.get("no_genres", [])) or [k for k in f["keywords"] if k in {x.lower() for x in rc.get("no_keywords", [])}]
  if bad:
    return False, f"excluded: {bad[0]}"
  for strong, terms in ((True, rc.get("strong_keywords", [])), (None, rc["keywords"])):
    for k in f["keywords"]:
      for t in terms:
        if re.search(rf"\b{re.escape(t.lower())}\b", k):
          return strong, f"keyword '{k}'"
  for w in rc["title_words"]:
    if re.search(rf"\b{re.escape(w.lower())}\b", (f["title"] or "").lower()):
      return None, f"title word '{w}'"
  return False, "no keyword or title word"


def override_entries(cfg, cat, kind):
  for x in cfg.get("overrides", {}).get(cat, {}).get(kind, []):
    if isinstance(x, dict):
      yield str(x["tmdb"]), x.get("note", "")
    else:
      yield str(x), ""


def override_ids(cfg, cat, kind):
  return {t for t, _ in override_entries(cfg, cat, kind)}


def build_examples(state, cfg):
  examples = {}
  for cat in CATEGORIES:
    lines = []
    for kind, word in (("include", "yes"), ("exclude", "no")):
      for tmdb, note in override_entries(cfg, cat, kind):
        film = state.films.get(tmdb)
        if not film:
          continue
        f = film.facts
        lines.append(f"- {f['title']} ({f['year']}, {f['certification'] or 'unrated'}): {word}" + (f" — {note}" if note else ""))
    if lines:
      examples[cat] = lines
  return examples


def classify(film: Film, cfg, model: Model) -> Decision:
  f = film.facts
  d = Decision()
  marker = cfg["marker_tag"]
  coll_cat = {c["name"]: c["category"] for c in cfg["collections"]}
  direct_cats = {coll_cat[n] for n in film.direct}
  if "shorts" in direct_cats:
    direct_cats.add("kids")

  for cat in CATEGORIES:
    if film.tmdb in override_ids(cfg, cat, "include"):
      d.verdicts[cat] = Verdict(True, "override", "config include")
      continue
    if film.tmdb in override_ids(cfg, cat, "exclude"):
      d.verdicts[cat] = Verdict(False, "override", "config exclude")
      continue
    if marker in film.tags:
      d.verdicts[cat] = Verdict(cat in film.tags, "tag", "Radarr tag" if cat in film.tags else "no Radarr tag")
      continue

    if cat == "kids":
      rv, rd = kids_rule(f, cfg)
    elif cat == "shorts":
      kids = d.verdicts["kids"].value
      rt = f["runtime"]
      if kids is None:
        rv, rd = None, "kids unclear"
      elif not kids:
        rv, rd = False, "not kids"
      elif rt is None:
        rv, rd = None, "no runtime"
      else:
        rv = rt <= cfg["shorts_max_minutes"]
        rd = f"{rt} min"
    else:
      rv, rd = holiday_rule(f, cfg[cat])

    if cat in direct_cats:
      names = ", ".join(sorted(n for n in film.direct if coll_cat[n] == cat or (cat == "kids" and coll_cat[n] == "shorts")))
      flag = f"rule says no ({rd})" if rv is False else ""
      d.verdicts[cat] = Verdict(True, "member", f"in {names}", flag)
      continue
    nested = [(n, fr) for n, frs in film.nested.items() for fr in frs if coll_cat[n] == cat or (cat == "kids" and coll_cat[n] == "shorts")]
    if nested:
      where = f"{nested[0][1]} in {nested[0][0]}"
      if rv is False:
        d.verdicts[cat] = Verdict(False, "rule", rd, f"nested member via {where}, excluded")
      else:
        d.verdicts[cat] = Verdict(True, "nested", where)
      continue

    if rv is not None:
      d.verdicts[cat] = Verdict(rv, "rule", rd)
      continue
    if cat == "shorts":
      d.verdicts[cat] = Verdict(None, "unclassified", rd)
      continue
    answer = model.ask(f, cat, cfg["model_questions"][cat])
    if answer is None:
      d.verdicts[cat] = Verdict(None, "unclassified", f"{rd}; no model answer")
    else:
      d.verdicts[cat] = Verdict(answer, "model", rd)
  return d


class State:
  def __init__(self, cfg):
    self.cfg = cfg
    self.jf = Jellyfin()
    self.version = self.jf.get("/System/Info").get("Version")
    log(f"jellyfin {self.version}, reading as {self.jf.user_name}")
    self.radarr = {}
    for lib in cfg["libraries"].values():
      if lib["radarr"] not in self.radarr:
        self.radarr[lib["radarr"]] = Radarr(lib["radarr"])
        log(f"{lib['radarr']}: {len(self.radarr[lib['radarr']].movies)} movies")

    self.films = {}
    self.item_film = {}
    self.ignored = []
    folders = {f["Name"]: f["ItemId"] for f in self.jf.get("/Library/VirtualFolders")}
    movies = []
    for lib in cfg["libraries"].values():
      if lib["name"] not in folders:
        raise SystemExit(f"Jellyfin library {lib['name']!r} not found")
      movies += self.jf.items(ParentId=folders[lib["name"]], IncludeItemTypes="Movie", Recursive="true",
                              Fields="Path,ProviderIds,Tags,Genres,Studios,OfficialRating,Overview")
    for m in movies:
      lib = self.library_of(m)
      tmdb = (m.get("ProviderIds") or {}).get("Tmdb")
      if not lib or not tmdb:
        self.ignored.append(m)
        continue
      film = self.films.setdefault(tmdb, Film(tmdb))
      if lib in film.items:
        log(f"two {lib} items for tmdb {tmdb}; keeping {film.items[lib]['Id']}", "WARNING")
        continue
      film.items[lib] = m
      self.item_film[m["Id"]] = film
    for film in self.films.values():
      for lib in film.items:
        rec = self.radarr[cfg["libraries"][lib]["radarr"]].movies.get(film.tmdb)
        if rec:
          film.radarr[cfg["libraries"][lib]["radarr"]] = rec
      for name, r in self.radarr.items():
        if name not in film.radarr and film.tmdb in r.movies:
          film.radarr[name] = r.movies[film.tmdb]
      film.tags = set().union(*(r["_tags"] for r in film.radarr.values())) if film.radarr else set()
      film.facts = build_facts(film)
    log(f"{len(self.films)} films from {len(movies)} Jellyfin movies ({len(self.ignored)} ignored)")

    self.merged = {}
    pairs = [f for f in self.films.values() if len(f.items) > 1]
    ids = [i["Id"] for f in pairs for i in f.items.values()]
    sources = {}
    for k in range(0, len(ids), 100):
      for it in self.jf.items(Ids=",".join(ids[k:k + 100]), Fields="MediaSources"):
        sources[it["Id"]] = {s.get("Id") for s in it.get("MediaSources") or []}
    for film in pairs:
      for item in film.items.values():
        if {i["Id"] for i in film.items.values()} <= sources.get(item["Id"], set()):
          self.merged[film.tmdb] = item
    log(f"{len(self.merged)} of {len(pairs)} films with HD and UHD copies have merged versions")

    self.boxsets = {b["Id"]: b for b in self.jf.items(IncludeItemTypes="BoxSet", Recursive="true", Fields="SortName,ProviderIds,Path")}
    self.children = {}
    for bid in self.boxsets:
      self.children[bid] = self.jf.items(ParentId=bid, Fields="Path,ProviderIds")
    log(f"{len(self.boxsets)} collections read")

    self.managed = {}
    self.renames = []
    for mc in cfg["collections"]:
      want = norm_sort(mc["sort_title"])
      hits = [b for b in self.boxsets.values() if b["Name"] == mc["name"] and b.get("SortName") == want]
      if not hits and mc.get("adopt_name"):
        prefix = norm_sort(mc["adopt_sort_prefix"])
        hits = [b for b in self.boxsets.values() if b["Name"] == mc["adopt_name"] and (b.get("SortName") or "").startswith(prefix)]
        if hits:
          self.renames.append((hits[0], mc))
      self.managed[mc["name"]] = hits[0] if hits else None
    managed_ids = {b["Id"] for b in self.managed.values() if b}
    self.franchises = {bid: b for bid, b in self.boxsets.items() if bid not in managed_ids}

    self.film_franchises = {}
    for bid in self.franchises:
      for c in self.children[bid]:
        film = self.item_film.get(c["Id"])
        if film:
          self.film_franchises.setdefault(film.tmdb, set()).add(bid)
    by_tmdb = {}
    for bid, b in self.franchises.items():
      t = (b.get("ProviderIds") or {}).get("Tmdb")
      if t:
        by_tmdb.setdefault(t, set()).add(bid)
    for film in self.films.values():
      if film.facts["franchise_tmdb"] in by_tmdb:
        self.film_franchises.setdefault(film.tmdb, set()).update(by_tmdb[film.facts["franchise_tmdb"]])

    for name, b in self.managed.items():
      if not b:
        continue
      for c in self.children[b["Id"]]:
        film = self.item_film.get(c["Id"])
        if film:
          film.direct.add(name)
        elif c["Id"] in self.franchises:
          for fc in self.children[c["Id"]]:
            ff = self.item_film.get(fc["Id"])
            if ff:
              ff.nested.setdefault(name, set()).add(c["Name"])

  def library_of(self, item):
    path = item.get("Path") or ""
    for key, lib in self.cfg["libraries"].items():
      if path.startswith(lib["path_prefix"]):
        return key
    return None

  def franchise_of(self, film):
    cands = self.film_franchises.get(film.tmdb)
    if not cands:
      return None
    def movie_count(bid):
      return sum(1 for c in self.children[bid] if c.get("Type") == "Movie")
    return sorted(cands, key=lambda bid: (
      not (self.franchises[bid].get("ProviderIds") or {}).get("Tmdb"),
      -movie_count(bid),
      self.franchises[bid]["Name"].lower(),
    ))[0]

  def pick_copy(self, film, copy):
    if copy == "preferred":
      first = self.cfg["single_copy_prefers"]
      other = "hd" if first == "uhd" else "uhd"
      item = film.items.get(first) or film.items.get(other)
    else:
      item = film.items.get(copy)
    return self.merged.get(film.tmdb, item) if item else None


def scoped(state, only=None):
  films = state.films.values() if only is None else (state.films[t] for t in only)
  return sorted(films, key=lambda f: f.label.lower())


def target_membership(state: State, decisions, only=None) -> dict:
  targets = {}
  for mc in state.cfg["collections"]:
    films, franchises = {}, {}
    for film in scoped(state, only):
      d = decisions[film.tmdb]
      if not d.yes(mc["category"]) or any(d.yes(x) for x in mc["exclude"]):
        continue
      item = state.pick_copy(film, mc["copy"])
      if not item:
        continue
      films[item["Id"]] = (film, item)
      fr = state.franchise_of(film)
      if fr:
        franchises.setdefault(fr, []).append(film)
    targets[mc["name"]] = {"films": films, "franchises": franchises}
  return targets


def lib_label(state, item):
  film = state.item_film.get(item["Id"])
  if film and state.merged.get(film.tmdb, {}).get("Id") == item["Id"]:
    return "merged"
  lib = state.library_of(item)
  return state.cfg["libraries"][lib]["label"] if lib else "?"


def why_not(state, mc, decisions, item):
  film = state.item_film.get(item["Id"])
  if not film:
    return "outside the managed libraries" if item.get("Type") == "Movie" else f"{item.get('Type')}, not a franchise"
  d = decisions[film.tmdb]
  v = d.verdicts[mc["category"]]
  if v.value is not True:
    return v.text(mc["category"])
  for x in mc["exclude"]:
    if d.yes(x):
      return d.verdicts[x].text(x)
  want = state.pick_copy(film, mc["copy"])
  return f"wrong copy; target is the {lib_label(state, want)} copy" if want else "no copy in the target library"


def film_ref(state, film, item=None):
  lib = f" [{lib_label(state, item)}]" if item else ""
  return f'"{film.label}"{lib} tmdb={film.tmdb}'


def item_ref(state, item):
  film = state.item_film.get(item["Id"])
  return film_ref(state, film, item) if film else f'"{item.get("Name")}" [{item.get("Type")}]'


def report(state: State, decisions, model: Model):
  cfg = state.cfg
  targets = target_membership(state, decisions)
  both = sum(1 for f in state.films.values() if len(f.items) == 2)
  log(f"report: {len(state.films)} films ({both} with HD and UHD copies), {len(state.ignored)} Jellyfin movies skipped (no TMDB id or unexpected path)")
  log(f"report: model {model.status}; {model.calls} calls, {model.hits} cached, {model.failures} failed")
  if not state.jf.all_folders:
    log(f"report: {state.jf.user_name} does not have access to all libraries", "WARNING")

  for mc in cfg["collections"]:
    name = mc["name"]
    box = state.managed[name]
    t = targets[name]
    current = state.children[box["Id"]] if box else []
    cur_films = {c["Id"]: c for c in current if c["Id"] not in state.franchises}
    cur_fr = {c["Id"]: c for c in current if c["Id"] in state.franchises}
    f_add = [i for i in t["films"] if i not in cur_films]
    f_del = [i for i in cur_films if i not in t["films"]]
    fr_add = [i for i in t["franchises"] if i not in cur_fr]
    fr_del = [i for i in cur_fr if i not in t["franchises"]]
    note = ""
    if not box:
      note = "; not in Jellyfin, would be created"
    elif any(r[1] is mc for r in state.renames):
      note = f'; "{box["Name"]}" would be renamed to "{name}" (sort title {mc["sort_title"]})'
    log(f"{name}: {len(t['films'])} films (+{len(f_add)} -{len(f_del)}), {len(t['franchises'])} franchises (+{len(fr_add)} -{len(fr_del)}){note}")

    rows = []
    for iid, (film, item) in t["films"].items():
      verb = "in" if iid in cur_films else "would add"
      rows.append((film.facts["title"] or "", f"{name}: {verb} {film_ref(state, film, item)} — {decisions[film.tmdb].verdicts[mc['category']].text(mc['category'])}"))
    for iid in f_del:
      c = cur_films[iid]
      rows.append((c.get("Name") or "", f"{name}: would remove {item_ref(state, c)} — {why_not(state, mc, decisions, c)}"))
    for _, r in sorted(rows, key=lambda x: x[0].lower()):
      log(r)

    frows = []
    for bid, via in t["franchises"].items():
      b = state.franchises[bid]
      verb = "in" if bid in cur_fr else "would add"
      block = [f'{name}: {verb} franchise "{b["Name"]}" via {", ".join(sorted(f.label for f in via))}']
      via_ids = {f.tmdb for f in via}
      shown = set()
      for c in sorted(state.children[bid], key=lambda c: c.get("ProductionYear") or 0):
        film = state.item_film.get(c["Id"])
        if not film or film.tmdb in via_ids or film.tmdb in shown:
          continue
        shown.add(film.tmdb)
        d = decisions[film.tmdb]
        v = d.verdicts[mc["category"]]
        excl = [x for x in mc["exclude"] if d.yes(x)]
        if v.value is True and not excl:
          continue
        why = f"is {excl[0]}" if v.value is True else v.text(mc["category"])
        block.append(f'{name}: franchise "{b["Name"]}" also shows {film_ref(state, film)}, which does not qualify on its own — {why}')
      frows.append((b["Name"].lower(), block))
    for bid in fr_del:
      frows.append((state.franchises[bid]["Name"].lower(), [f'{name}: would remove franchise "{state.franchises[bid]["Name"]}" — no qualifying film any more']))
    for _, block in sorted(frows):
      for r in block:
        log(r)

  for f, cat, v in sorted(((f, cat, v) for f in state.films.values() for cat, v in decisions[f.tmdb].verdicts.items() if v.flag), key=lambda x: x[0].label):
    log(f"conflict {film_ref(state, f)} {cat}: {v.flag}; decided {v.text(cat)}", "WARNING")

  for cat in CATEGORIES:
    for f, v in sorted(((f, v) for f in state.films.values() for c, v in decisions[f.tmdb].verdicts.items() if c == cat and v.source == "model"), key=lambda x: x[0].label):
      log(f"model {cat}={'yes' if v.value else 'no'} {film_ref(state, f)} — {v.detail}")

  for f, cat, v in sorted(((f, cat, v) for f in state.films.values() for cat, v in decisions[f.tmdb].verdicts.items() if v.value is None), key=lambda x: x[0].label):
    log(f"unclassified {film_ref(state, f)} {cat}: {v.detail}; stays out of {cat} collections until a later run decides", "WARNING")

  managed_ids = {b["Id"] for b in state.managed.values() if b}
  empty = sorted((b for bid, b in state.boxsets.items() if not state.children[bid]), key=lambda b: b["Name"])
  tasks = {t.get("Key"): t.get("State") for t in state.jf.get("/ScheduledTasks")}
  running = [k for k in cfg["scan_task_keys"] if tasks.get(k) == "Running"]
  if len(empty) > cfg["max_deletions_per_run"]:
    log(f"safety brake: {len(empty)} empty collections exceed max_deletions_per_run={cfg['max_deletions_per_run']}; none would be deleted", "WARNING")
  if running:
    log(f"library scan running ({', '.join(running)}); deletions would be skipped this run", "WARNING")
  for b in empty:
    log(f'empty collection "{b["Name"]}"{" (managed)" if b["Id"] in managed_ids else ""}: would be deleted')
  for n in targets:
    if state.managed[n] and not targets[n]["films"] and not targets[n]["franchises"]:
      log(f"{n}: would become empty after membership changes", "WARNING")

  marker = cfg["marker_tag"]
  writes = sum(1 for f in state.films.values() for rec in f.radarr.values() if marker not in rec["_tags"])
  missing = sorted(f.label for f in state.films.values() if not f.radarr)
  log(f"radarr: {writes} movie records missing the {marker} tag would be tagged")
  if missing:
    log(f"radarr: {len(missing)} films have no Radarr record, so their decisions cannot be stored: " + ", ".join(missing[:20]), "WARNING")
  log("report finished")


def plan_tag_fixes(state, only=None):
  fixes = {}
  for film in scoped(state, only):
    for name, rec in film.radarr.items():
      if state.cfg["marker_tag"] not in rec["_tags"]:
        continue
      for cat in CATEGORIES:
        if film.tmdb in override_ids(state.cfg, cat, "include") and cat not in rec["_tags"]:
          fixes.setdefault(name, {}).setdefault((cat, "add"), []).append((film, rec))
        elif film.tmdb in override_ids(state.cfg, cat, "exclude") and cat in rec["_tags"]:
          fixes.setdefault(name, {}).setdefault((cat, "remove"), []).append((film, rec))
  return fixes


def plan_tag_writes(state, decisions, only=None):
  marker = state.cfg["marker_tag"]
  writes, skipped = {}, []
  for film in scoped(state, only):
    d = decisions[film.tmdb]
    unclear = [c for c, v in d.verdicts.items() if v.value is None]
    if unclear:
      skipped.append((film, unclear))
      continue
    cats = tuple(c for c in CATEGORIES if d.yes(c))
    for name, rec in film.radarr.items():
      if marker in rec["_tags"]:
        continue
      writes.setdefault(name, {}).setdefault(cats, []).append((film, rec))
  return writes, skipped


def seed(state, decisions, dry_run, only=None):
  marker = state.cfg["marker_tag"]
  writes, skipped = plan_tag_writes(state, decisions, only)
  fixes = plan_tag_fixes(state, only)
  suffix = " (DRY_RUN)" if dry_run else ""
  for film, u in skipped:
    log(f"{film_ref(state, film)}: not tagged, unclassified {', '.join(u)}; retried next run", "WARNING")
  count = 0
  for name in sorted(set(writes) | set(fixes)):
    groups = writes.get(name, {})
    r = state.radarr[name]
    ids = {}
    if not dry_run:
      ids = {t["label"]: t["id"] for t in r.get("/api/v3/tag")}
      for label in list(CATEGORIES) + [marker]:
        if label not in ids:
          ids[label] = r.request("POST", "/api/v3/tag", body={"label": label})["id"]
          log(f"{name}: created tag {label}")
    for cats, films in sorted(groups.items()):
      for i in range(0, len(films), 100):
        batch = films[i:i + 100]
        if not dry_run:
          r.request("PUT", "/api/v3/movie/editor", body={"movieIds": [rec["id"] for _, rec in batch], "tags": [ids[c] for c in cats + (marker,)], "applyTags": "add"})
        for film, _ in batch:
          why = "; ".join(f"{c}: {decisions[film.tmdb].verdicts[c].source}" for c in cats)
          log(f"{name}: tag {film_ref(state, film)} with {', '.join(cats + (marker,))}" + (f" ({why})" if why else "") + suffix)
        count += len(batch)
    for (cat, action), films in sorted(fixes.get(name, {}).items()):
      if not dry_run:
        r.request("PUT", "/api/v3/movie/editor", body={"movieIds": [rec["id"] for _, rec in films], "tags": [ids[cat]], "applyTags": action})
      for film, _ in films:
        log(f"{name}: {action} {cat} on {film_ref(state, film)} to match config overrides{suffix}")
      count += len(films)
  return count


def update_item(jf, iid, changes):
  dto = jf.get(f"/Items/{iid}", userId=jf.user_id)
  dto.update(changes)
  jf.request("POST", f"/Items/{iid}", body=dto)


def edit_members(jf, method, cid, ids):
  for i in range(0, len(ids), 50):
    jf.request(method, f"/Collections/{cid}/Items", params={"Ids": ",".join(ids[i:i + 50])})


def reconcile(state, decisions, dry_run):
  cfg = state.cfg
  jf = state.jf
  suffix = " (DRY_RUN)" if dry_run else ""
  total = seed(state, decisions, dry_run)

  targets = target_membership(state, decisions)
  for mc in cfg["collections"]:
    name = mc["name"]
    box = state.managed[name]
    t = targets[name]
    want = list(t["films"]) + list(t["franchises"])
    cur = {c["Id"]: c for c in state.children[box["Id"]]} if box else {}
    add = [i for i in want if i not in cur]
    remove, kept = [], []
    for iid, c in cur.items():
      if iid in t["films"] or iid in t["franchises"]:
        continue
      film = state.item_film.get(iid)
      if film and decisions[film.tmdb].verdicts[mc["category"]].value is None:
        kept.append(iid)
        continue
      remove.append(iid)
    rename = next((b for b, m in state.renames if m is mc), None)
    order = jf.get(f"/Items/{box['Id']}", userId=jf.user_id).get("DisplayOrder") if box else None
    reorder = bool(box) and order != mc["display_order"]
    rows = []
    for iid in add:
      if iid in t["franchises"]:
        rows.append((state.franchises[iid]["Name"], f'add franchise "{state.franchises[iid]["Name"]}" — via {", ".join(sorted(f.label for f in t["franchises"][iid]))}'))
      else:
        film, item = t["films"][iid]
        rows.append((film.label, f"add {film_ref(state, film, item)} — {decisions[film.tmdb].verdicts[mc['category']].text(mc['category'])}"))
    for iid in remove:
      c = cur[iid]
      if iid in state.franchises:
        rows.append((c["Name"], f'remove franchise "{c["Name"]}" — no qualifying film any more'))
      else:
        rows.append((c.get("Name") or "", f"remove {item_ref(state, c)} — {why_not(state, mc, decisions, c)}"))
    if not dry_run:
      if rename or reorder:
        update_item(jf, box["Id"], {"Name": name, "ForcedSortName": mc["sort_title"], "DisplayOrder": mc["display_order"]})
      if not box and want:
        res = jf.request("POST", "/Collections", params={"Name": name, "Ids": ",".join(want[:50])})
        box = {"Id": res["Id"], "Name": name}
        update_item(jf, box["Id"], {"ForcedSortName": mc["sort_title"], "DisplayOrder": mc["display_order"]})
        add = want[50:]
      if box and add:
        edit_members(jf, "POST", box["Id"], add)
      if remove:
        edit_members(jf, "DELETE", box["Id"], remove)
    if rename:
      log(f'{name}: rename "{rename["Name"]}" to "{name}" (sort title {mc["sort_title"]}){suffix}')
    if reorder:
      log(f"{name}: display order {order or 'unset'} → {mc['display_order']}{suffix}")
    if not state.managed[name]:
      log(f"{name}: create collection (sort title {mc['sort_title']}, display order {mc['display_order']}){suffix}" if want else f"{name}: missing in Jellyfin; nothing qualifies, so not created")
    for _, r in sorted(rows, key=lambda x: x[0].lower()):
      log(f"{name}: {r}{suffix}")
    for iid in kept:
      log(f"{name}: keep {film_ref(state, state.item_film[iid])} for now — {mc['category']} unclassified", "WARNING")
    changes = len(rows) + (1 if rename else 0) + (1 if reorder else 0) + (1 if not state.managed[name] and want else 0)
    if not changes:
      log(f"{name}: no changes")
    total += changes

  wanted = {state.managed[n]["Id"] for n, t in targets.items() if state.managed[n] and (t["films"] or t["franchises"])}
  empty = sorted((b for bid, b in state.boxsets.items() if not state.children[bid] and bid not in wanted), key=lambda b: b["Name"])
  tasks = {x.get("Key"): x.get("State") for x in jf.get("/ScheduledTasks")}
  running = [k for k in cfg["scan_task_keys"] if tasks.get(k) == "Running"]
  if empty and len(empty) > cfg["max_deletions_per_run"]:
    log(f"safety brake: {len(empty)} empty collections exceed max_deletions_per_run={cfg['max_deletions_per_run']}; none deleted: " + ", ".join(b["Name"] for b in empty), "WARNING")
    empty = []
  elif empty and running:
    log(f"library scan running ({', '.join(running)}); empty collections not deleted: " + ", ".join(b["Name"] for b in empty), "WARNING")
    empty = []
  for b in empty:
    if not dry_run:
      jf.request("DELETE", f"/Items/{b['Id']}")
    log(f'delete empty collection "{b["Name"]}"{suffix}')
  total += len(empty)

  log(f"reconcile finished: {total} change{'s' if total != 1 else ''}{' planned (DRY_RUN)' if dry_run else ' applied'}")


def classify_all(state, model):
  decisions = {}
  todo = sorted(state.films.values(), key=lambda f: f.facts["title"] or "")
  for i, film in enumerate(todo, 1):
    d = decisions[film.tmdb] = classify(film, state.cfg, model)
    log(f"{film_ref(state, film)}: " + "; ".join(d.verdicts[c].text(c) for c in CATEGORIES), "DEBUG")
    if i % 200 == 0 or i == len(todo):
      log(f"classified {i}/{len(todo)} (model calls so far: {model.calls})")
  for cat in CATEGORIES:
    counts = {}
    for d in decisions.values():
      v = d.verdicts[cat]
      by = counts.setdefault({True: "yes", False: "no", None: "unclear"}[v.value], {})
      by[v.source] = by.get(v.source, 0) + 1
    parts = [f"{sum(by.values())} {word} (" + ", ".join(f"{n} {src}" for src, n in sorted(by.items(), key=lambda x: (-x[1], x[0]))) + ")"
             for word in ("yes", "no", "unclear") if (by := counts.get(word))]
    log(f"classified {cat}: " + (", ".join(parts) or "no films"))
  log(f"model: {model.calls} calls, {model.hits} cached answers used, {model.failures} failed")
  return decisions


def apply_films(state, decisions, only, dry_run, sources):
  cfg, jf = state.cfg, state.jf
  writes, _ = plan_tag_writes(state, decisions, only)
  fixes = plan_tag_fixes(state, only)
  if (writes or fixes) and not dry_run:
    seed(state, decisions, False, only)
  targets = target_membership(state, decisions, only)
  changes = {t: [] for t in only}
  for mc in cfg["collections"]:
    name, box, t = mc["name"], state.managed[mc["name"]], targets[mc["name"]]
    if not box:
      continue
    children = state.children[box["Id"]]
    cur = {c["Id"] for c in children}
    add, remove = [], []
    for iid, (film, item) in t["films"].items():
      if iid not in cur:
        add.append(iid)
        changes[film.tmdb].append(f"+{name} [{lib_label(state, item)}]")
    for fid, films in t["franchises"].items():
      if fid not in cur:
        add.append(fid)
        for f in films:
          changes[f.tmdb].append(f"+{name} via {state.franchises[fid]['Name']}")
    for c in children:
      film = state.item_film.get(c["Id"])
      if not film or film.tmdb not in only or c["Id"] in t["films"]:
        continue
      if decisions[film.tmdb].verdicts[mc["category"]].value is None:
        continue
      remove.append(c["Id"])
      changes[film.tmdb].append(f"-{name} [{lib_label(state, c)}]")
    if dry_run:
      continue
    if add:
      edit_members(jf, "POST", box["Id"], add)
    if remove:
      edit_members(jf, "DELETE", box["Id"], remove)
  for film in scoped(state, only):
    d = decisions[film.tmdb]
    cats = ",".join(f"{c}({d.verdicts[c].source})" for c in CATEGORIES if d.yes(c)) or "none"
    unclear = [c for c, v in d.verdicts.items() if v.value is None]
    libs = ",".join(cfg["libraries"][k]["name"] for k in film.items)
    msg = f'{sources[film.tmdb]} "{film.label}" library={libs} tags={cats}'
    if unclear:
      msg += f" unclassified={','.join(unclear)} (daily reconcile retries)"
    msg += " → " + (", ".join(changes[film.tmdb]) or "no changes") + (" (DRY_RUN)" if dry_run else "")
    log(msg, "WARNING" if unclear else "INFO")



class CollectionsModule(Module):
  name = "collections"
  item_types = ("Movie",)

  def run(self, command, use_model=True, dry_run=False):
    with self.lock:
      cfg = self.config()
      state = State(cfg)
      model = Model(use_model, self.store)
      model.examples = build_examples(state, cfg)
      log("model examples: " + ", ".join(f"{c}={len(v)}" for c, v in model.examples.items()))
      decisions = classify_all(state, model)
      if model.failures:
        log(f"{model.failures} model calls failed; those films stay unclassified until the next run", "WARNING")
      if command == "report":
        return report(state, decisions, model)
      dry_run = env_bool("DRY_RUN") or dry_run
      if command == "seed":
        if not dry_run and model.failures:
          raise SystemExit(f"{model.failures} model calls failed; not seeding")
        return seed(state, decisions, dry_run)
      return reconcile(state, decisions, dry_run)

  def reconcile(self, dry_run=False):
    self.run("reconcile", dry_run=dry_run)

  def handle_item(self, iid, attempt=0):
    cfg = self.config()
    with self.lock:
      state = State(cfg)
      film = state.item_film.get(iid)
      if not film:
        if any(m["Id"] == iid for m in state.ignored):
          return self.retry_later(iid, "no TMDB id", attempt)
        return self.retry_later(iid, "not found among Jellyfin movies", attempt)
      model = Model(True, self.store)
      model.examples = build_examples(state, cfg)
      decisions = {film.tmdb: classify(film, cfg, model)}
      apply_films(state, decisions, {film.tmdb}, env_bool("DRY_RUN"), {film.tmdb: f"webhook item={iid}"})

  def reevaluate(self, key, dry_run=False):
    with self.lock:
      cfg = self.config()
      state = State(cfg)
      film = state.films.get(key)
      if not film:
        raise SystemExit(f"no Jellyfin movie with TMDB id {key}")
      model = Model(True, self.store)
      model.examples = build_examples(state, cfg)
      decisions = {key: classify(film, cfg, model)}
      apply_films(state, decisions, {key}, env_bool("DRY_RUN") or dry_run, {key: f"reevaluate tmdb={key}"})

  def valid_key(self, key):
    return str(int(key)) if re.fullmatch(r"[0-9]+", key or "") else None

  def index(self):
    cached = getattr(self, "_index", None)
    if cached and time.time() - cached[0] < INDEX_SECONDS:
      return cached[1]
    films = {}
    for name in dict.fromkeys(lib["radarr"] for lib in load_config()[self.name]["libraries"].values()):
      for tmdb, m in Radarr(name).movies.items():
        films.setdefault(tmdb, {"key": tmdb, "title": f"{m.get('title')} ({m.get('year')})", "where": []})["where"].append(name)
    self._index = (time.time(), films)
    return films

  def items(self, q):
    q = q.strip().lower()
    if not q:
      return []
    films = self.index()
    if q.isdigit() and q in films:
      return [films[q]]
    return sorted((f for f in films.values() if q in f["title"].lower()), key=lambda f: f["title"])[:25]

  def title(self, key):
    try:
      return (self.index().get(key) or {}).get("title")
    except Exception as e:
      log(f"collections: title lookup failed: {e}", "WARNING")
      return None

  def override_fields(self):
    return [{"name": "category", "options": list(CATEGORIES)}, {"name": "action", "options": list(KINDS)}, {"name": "note"}]

  def override_rows(self, ov):
    rows = []
    for cat in CATEGORIES:
      for kind in KINDS:
        for x in ov.get(cat, {}).get(kind, []):
          e = x if isinstance(x, dict) else {"tmdb": x}
          rows.append({"key": str(e["tmdb"]), "category": cat, "action": kind,
                       **{k: e[k] for k in ("note", "by", "at") if e.get(k)}})
    return rows

  def override_put(self, ov, key, body, actor):
    cat, kind = body.get("category"), body.get("action")
    if cat not in CATEGORIES:
      raise ValueError(f"category must be one of {', '.join(CATEGORIES)}")
    if kind not in KINDS:
      raise ValueError(f"action must be one of {', '.join(KINDS)}")
    entry = {"tmdb": int(key)}
    note = str(body.get("note") or "").strip()
    if note:
      entry["note"] = note
    entry.update({"by": actor, "at": now()})
    lists = ov.setdefault(cat, {})
    for k in KINDS:
      lists[k] = [x for x in lists.get(k, []) if str(x["tmdb"] if isinstance(x, dict) else x) != key]
    lists[kind].append(entry)
    return ov

  def override_delete(self, ov, key, params):
    cat = params.get("category")
    if cat not in CATEGORIES:
      raise ValueError(f"category must be one of {', '.join(CATEGORIES)}")
    lists = ov.get(cat, {})
    before = sum(len(lists.get(k, [])) for k in KINDS)
    for k in KINDS:
      lists[k] = [x for x in lists.get(k, []) if str(x["tmdb"] if isinstance(x, dict) else x) != key]
    if sum(len(lists[k]) for k in KINDS) == before:
      raise KeyError(key)
    return ov

  def cli(self, command, key=None, no_model=False, **_):
    if command == "reevaluate":
      tmdb = self.valid_key(key)
      if not tmdb:
        raise SystemExit("reevaluate needs --key <numeric TMDB id>")
      return self.reevaluate(tmdb)
    if command not in ("report", "seed", "reconcile"):
      raise SystemExit(f"unknown collections command {command!r}; use report, seed, reconcile or reevaluate")
    self.run(command, use_model=not no_model)
