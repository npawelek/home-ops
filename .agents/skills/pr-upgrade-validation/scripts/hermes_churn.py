#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml"]
# ///
"""Diff Hermes Agent capability churn (skills, toolsets, plugins, config schema) between two
upstream tags and map it against the repo's Hermes config.yaml. Static only: fetches source via
`gh api` and parses it with ast/yaml; nothing from upstream is executed."""
import argparse
import ast
import functools
import json
import re
import subprocess
import sys
import urllib.parse

import yaml

REPO = "NousResearch/hermes-agent"
IMAGE_ROOT = "/opt/hermes"
DEFAULTS_FILES = ("hermes_cli/config_defaults.py", "hermes_cli/config.py")
TOOLSET_MODULES = ("tools/toolsets.py", "toolsets.py", "hermes_cli/tools_config.py")
SHIM_TARGET_RE = re.compile(r'import_module\("([\w.]+)"\)')
PRIVACY_RE = re.compile(r"telemetry|metric|analytic|update|catalog|share|report|remote|cloud|sync|upload|phone|track", re.I)
GATING_RE = re.compile(r"platform_toolsets|known_builtin_toolsets|known_plugin_toolsets|disabled_toolsets|skills|plugins|toolset", re.I)


def gh(path, raw=False, jq=None):
  cmd = ["gh", "api", path]
  if raw:
    cmd += ["-H", "Accept: application/vnd.github.raw"]
  if jq:
    cmd += ["--jq", jq]
  r = subprocess.run(cmd, capture_output=True, text=True)
  if r.returncode != 0:
    return None
  return r.stdout


@functools.cache
def raw(path, ref):
  return gh(f"repos/{REPO}/contents/{path}?ref={urllib.parse.quote(ref, safe='')}", raw=True)


def module_src(path, ref):
  src = raw(path, ref)
  for _ in range(3):
    m = SHIM_TARGET_RE.search(src or "")
    if not (m and "generate_shims" in src.split("\n", 1)[0]):
      break
    src = raw(m.group(1).replace(".", "/") + ".py", ref)
  return src


def tree(ref):
  out = gh(f"repos/{REPO}/git/trees/{urllib.parse.quote(ref, safe='')}?recursive=1")
  if out is None:
    sys.exit(f"cannot read tree for {ref}")
  data = json.loads(out)
  if data.get("truncated"):
    sys.exit(f"tree for {ref} is truncated; fall back to a blobless clone")
  return {e["path"]: e["sha"] for e in data["tree"] if e["type"] == "blob"}


def skill_dirs(paths, root):
  return {p[: -len("/SKILL.md")] for p in paths if p.startswith(root + "/") and p.endswith("/SKILL.md")}


def differs(d, old_t, new_t):
  files = lambda t: {p: s for p, s in t.items() if p.startswith(d + "/")}
  return files(old_t) != files(new_t)


def name_of(p):
  return p.rsplit("/", 1)[1]


def plugin_dirs(paths):
  return {p[: -len("/plugin.yaml")] for p in paths if p.startswith("plugins/") and p.endswith("/plugin.yaml")}


def frontmatter(text):
  if not text or not text.startswith("---"):
    return {}
  try:
    return yaml.safe_load(text.split("---", 2)[1]) or {}
  except yaml.YAMLError:
    return {}


def assigned(tree_, name):
  for n in tree_.body:
    tgt = n.targets[0] if isinstance(n, ast.Assign) else (n.target if isinstance(n, ast.AnnAssign) else None)
    if isinstance(tgt, ast.Name) and tgt.id == name:
      return n.value
  return None


def default_paths(ref):
  for f in DEFAULTS_FILES:
    src = raw(f, ref)
    if not src:
      continue
    node = assigned(ast.parse(src), "DEFAULT_CONFIG")
    if isinstance(node, ast.Dict):
      out = {}

      def walk(d, pre):
        for k, v in zip(d.keys, d.values):
          if isinstance(k, ast.Constant) and isinstance(k.value, str):
            p = pre + (k.value,)
            out[".".join(p)] = v.value if isinstance(v, ast.Constant) else None
            if isinstance(v, ast.Dict):
              walk(v, p)
      walk(node, ())
      return out
  return {}


def find_assigned(ref, name, modules=TOOLSET_MODULES):
  for p in modules:
    src = module_src(p, ref)
    node = assigned(ast.parse(src), name) if src else None
    if node is not None:
      return node
  return None


def configurable_toolsets(ref):
  node = find_assigned(ref, "CONFIGURABLE_TOOLSETS")
  keys = None
  if isinstance(node, ast.List):
    keys = set()
    for el in node.elts:
      if isinstance(el, ast.Tuple) and el.elts and isinstance(el.elts[0], ast.Constant):
        keys.add(el.elts[0].value)
  node = find_assigned(ref, "_RECENTLY_SHIPPED_TOOLSETS")
  recent = None if node is None else {c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
  return keys, recent


def toolset_keys(ref):
  node = find_assigned(ref, "TOOLSETS")
  if not isinstance(node, ast.Dict):
    return None
  return {k.value for k in node.keys if isinstance(k, ast.Constant)}


def migrations(ref):
  src = raw("hermes_cli/config_migrations.py", ref) or ""
  t = ast.parse(src)
  table = assigned(t, "MIGRATIONS")
  if not isinstance(table, ast.Tuple):
    return None
  defs = {n.name: n for n in t.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
  defs |= {n.targets[0].id: n for n in t.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)}
  lines = src.splitlines()
  out, prev = {}, table.lineno
  for el in table.elts:
    if not (isinstance(el, ast.Tuple) and len(el.elts) == 2 and isinstance(el.elts[0], ast.Constant)):
      continue
    step = el.elts[1]
    label = step.id if isinstance(step, ast.Name) else ast.unparse(getattr(step, "func", step))
    target = defs.get(step.id) if isinstance(step, ast.Name) else step
    body = (ast.get_source_segment(src, target) or "") if target else ""
    note = " ".join(l.strip().lstrip("#").strip() for l in lines[prev:el.lineno - 1] if l.strip().startswith("#"))
    out[el.elts[0].value] = (label, body, note)
    prev = el.end_lineno
  return out


def plugin_toolsets(pdir, paths, ref):
  names = set()
  for p in sorted(paths):
    if p.startswith(pdir + "/") and p.endswith(".py") and p.count("/") == pdir.count("/") + 1:
      src = raw(p, ref) or ""
      if "register_tool(" not in src:
        continue
      found = set(re.findall(r"toolset\s*=\s*[\"']([\w-]+)[\"']", src))
      found |= set(re.findall(r"^TOOLSET\s*=\s*[\"']([\w-]+)[\"']", src, re.M))
      names |= found or {"?"}
  return names


def ahead_by(old, new):
  q = lambda r: urllib.parse.quote(r, safe="")
  out = gh(f"repos/{REPO}/compare/{q(old)}...{q(new)}?per_page=1", jq=".ahead_by")
  return int(out) if out and out.strip().isdigit() else None


def init_catalog_names(init_src):
  names = set()
  for m in re.finditer(r"plugins install\b(.*)", init_src):
    names |= {t for t in m.group(1).split() if re.fullmatch(r"[a-z0-9][\w-]*", t)}
  return names


def catalog_pin(name, ref):
  meta = yaml.safe_load(raw(f"plugin-catalog/{name}.yaml", ref) or "") or {}
  return meta.get("sha"), meta.get("version")


def buzz_patch(init_src):
  src = re.search(r"^readonly BUZZ_PLUGIN_SRC=(\S+)$", init_src, re.M)
  marker = re.search(r"grep -qF '([^']+)' \"\$\{BUZZ_PLUGIN_SRC\}/adapter\.py\"", init_src)
  anchor = re.search(r'^anchor = "(.*)\\n"$', init_src, re.M)
  if not (src and marker and anchor and src.group(1).startswith(IMAGE_ROOT + "/")):
    return None
  return src.group(1)[len(IMAGE_ROOT) + 1:] + "/adapter.py", marker.group(1), anchor.group(1) + "\n"


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("old")
  ap.add_argument("new")
  ap.add_argument("--config", default="kubernetes/apps/ai/hermes/app/resources/config.yaml")
  ap.add_argument("--init", default="kubernetes/apps/ai/hermes/app/resources/init.sh")
  ap.add_argument("--installed", help="live plugins/.install-metadata.json, or - for stdin")
  ap.add_argument("--platform", default="buzz")
  a = ap.parse_args()

  cfg = yaml.safe_load(open(a.config)) or {}
  try:
    init_src = open(a.init).read()
  except OSError:
    init_src = ""
  installed = None
  if a.installed:
    installed = json.load(sys.stdin if a.installed == "-" else open(a.installed))
  plat = a.platform
  disabled_skills = set((cfg.get("skills") or {}).get("disabled") or [])
  external = (cfg.get("skills") or {}).get("external_dirs") or []
  opt_prefix = f"{IMAGE_ROOT}/optional-skills/"
  picked = {e[len(IMAGE_ROOT) + 1:] for e in external if e.startswith(opt_prefix)}
  allowed = set((cfg.get("platform_toolsets") or {}).get(plat) or [])
  disabled_ts = set((cfg.get("agent") or {}).get("disabled_toolsets") or [])
  known_builtin = set((cfg.get("known_builtin_toolsets") or {}).get(plat) or [])
  known_plugin = set((cfg.get("known_plugin_toolsets") or {}).get(plat) or [])
  enabled_plugins = set((cfg.get("plugins") or {}).get("enabled") or [])
  ours_version = cfg.get("_config_version")

  old_t, new_t = tree(a.old), tree(a.new)
  print(f"# Hermes churn {a.old} -> {a.new} (platform: {plat})\n")
  ahead = ahead_by(a.old, a.new)
  print(f"- window: {ahead if ahead is not None else '?'} commits ahead"
        + (" — **the compare API lists at most 250; scan the log from a blobless clone**" if ahead is None or ahead > 250 else ""))
  print()

  print("## Config schema migrations")
  od, nd = default_paths(a.old), default_paths(a.new)
  om, nm = migrations(a.old), migrations(a.new)
  for ref, m in ((a.old, om), (a.new, nm)):
    if m is None:
      print(f"- **MIGRATIONS table not found in hermes_cli/config_migrations.py at {ref}; read it by hand**")
  om, nm = om or {}, nm or {}
  old_v, new_v = max(om, default=0), max(nm, default=0)
  old_s, new_s = od.get("_config_version"), nd.get("_config_version")
  print(f"- latest MIGRATIONS entry: {a.old}={old_v}, {a.new}={new_v}; DEFAULT_CONFIG `_config_version`:"
        f" {a.old}={old_s}, {a.new}={new_s}; repo config `_config_version`={ours_version}")
  if new_s != new_v:
    print(f"- **DEFAULT_CONFIG stamp ({new_s}) != highest MIGRATIONS entry ({new_v}) at {a.new}: the parser is"
          " missing steps; read config_migrations.py by hand**")
  target = new_s or new_v
  if target and (ours_version or 0) < target:
    print(f"- set repo `_config_version: {target}` (the stamp Hermes writes after migrating)")
  new_migs = [v for v in sorted(nm) if v > (ours_version or old_v)]
  if not new_migs:
    print("- no new migrations")
  for v in new_migs:
    label, body, note = nm[v]
    flag = " **[touches gating keys]**" if GATING_RE.search(body) else ""
    first = ast.parse(body).body[0] if body else None
    doc = (ast.get_docstring(first) or "").split("\n")[0] if isinstance(first, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""
    comments = " ".join(l.strip().lstrip("# ") for l in body.splitlines()[1:6] if l.strip().startswith("#"))
    print(f"- `{v}` (`{label}`){flag}: {note or doc or comments or '(no description; read the source)'}")
  print()

  print("## Skills (served read-only from the image via skills.external_dirs)")
  if f"{IMAGE_ROOT}/skills" not in external:
    print(f"- **`{IMAGE_ROOT}/skills` is not in skills.external_dirs**: bundled skills get copied to the PVC"
          " and leave stale copies behind; add it back")
  dockerfile = raw("Dockerfile", a.new)
  if dockerfile is not None and IMAGE_ROOT not in dockerfile:
    print(f"- **Dockerfile at {a.new} no longer mentions `{IMAGE_ROOT}`**: every image skill path in"
          " skills.external_dirs may be dead; check where the image installs skills/")
  ob, nb = skill_dirs(old_t, "skills"), skill_dirs(new_t, "skills")
  oo, no = skill_dirs(old_t, "optional-skills"), skill_dirs(new_t, "optional-skills")
  base = lambda s: {name_of(p) for p in s}
  added = sorted(nb - ob, key=name_of)
  if not added:
    print("- no bundled skills added")
  for p in added:
    fm = frontmatter(raw(p + "/SKILL.md", a.new))
    name = fm.get("name") or p.rsplit("/", 1)[1]
    hermes = ((fm.get("metadata") or {}).get("hermes") or {})
    req = hermes.get("requires_toolsets") or fm.get("requires_toolsets")
    pre = fm.get("prerequisites")
    state = "disabled in config" if name in disabled_skills else "**NEW, ENABLED**"
    extra = [f"{k}={v}" for k, v in (("platforms", fm.get("platforms")), ("requires_toolsets", req), ("prerequisites", pre)) if v]
    print(f"- `{name}` ({p}) — {state}: {str(fm.get('description', '')).strip()}"
          + "".join(f" | {e}" for e in extra))
  for p in sorted(ob - nb, key=name_of):
    n = name_of(p)
    if n in disabled_skills:
      state = "was disabled; drop it from skills.disabled"
    elif n in base(no):
      dest = next(q for q in no if name_of(q) == n)
      state = (f"moved to optional; picked in skills.external_dirs" if dest in picked else
               f"**moved to optional; gone unless `{IMAGE_ROOT}/{dest}` is added to skills.external_dirs**")
    else:
      state = "**removed upstream; gone**"
    print(f"- removed from bundled: `{n}` — {state}")
  for p in sorted(picked, key=name_of):
    n = name_of(p)
    if p in no:
      if p in oo and differs(p, old_t, new_t):
        print(f"- picked optional `{n}`: updated in {a.new}")
    elif n in base(nb):
      print(f"- picked optional `{n}`: promoted to bundled; drop `{IMAGE_ROOT}/{p}` from skills.external_dirs")
    elif n in base(no):
      dest = next(q for q in no if name_of(q) == n)
      print(f"- picked optional `{n}`: **moved; change its external_dirs entry to `{IMAGE_ROOT}/{dest}`**")
    else:
      print(f"- picked optional `{n}`: **removed upstream; its external_dirs entry is now a silent no-op**")
  upd = sorted(name_of(p) for p in nb & ob if name_of(p) not in disabled_skills and differs(p, old_t, new_t))
  print(f"- enabled bundled skills updated in {a.new} ({len(upd)}): {', '.join(upd) or 'none'}")
  print(f"- optional-skills: +{len(no - oo)} / -{len(oo - no)} (invisible unless listed in skills.external_dirs)")
  stale = sorted(n for n in disabled_skills if n not in base(nb))
  if stale:
    print(f"- `skills.disabled` names not bundled in {a.new} (no-op entries; drop them): {stale}")
  print()

  print(f"## Built-in toolsets ({plat} uses an explicit platform_toolsets list)")
  oc, _ = configurable_toolsets(a.old)
  nc, recent = configurable_toolsets(a.new)
  ok, nk = toolset_keys(a.old), toolset_keys(a.new)
  found = (("TOOLSETS", a.old, ok), ("TOOLSETS", a.new, nk), ("CONFIGURABLE_TOOLSETS", a.old, oc),
           ("CONFIGURABLE_TOOLSETS", a.new, nc), ("_RECENTLY_SHIPPED_TOOLSETS", a.new, recent))
  missing = [f"`{n}` at {r}" for n, r, s in found if s is None]
  if missing:
    print(f"- **not found in {', '.join(TOOLSET_MODULES)}: {', '.join(missing)}; the module moved, find it by hand**")
  recent = recent or set()
  if any(s is None for s in (ok, nk, oc, nc)):
    oc = nc = ok = nk = set()
    print("- toolset diff skipped")
  for k in sorted((nc - oc) | (nk - ok)):
    state = ("enabled (listed)" if k in allowed else "denied (agent.disabled_toolsets)" if k in disabled_ts
             else "declined (known_builtin_toolsets)" if k in known_builtin else "off unless a migration or _RECENTLY_SHIPPED adds it")
    print(f"- new toolset `{k}`{' (configurable)' if k in nc else ''}: {state}")
  for k in sorted((oc - nc) | (ok - nk)):
    ref = [w for w, s in (("platform_toolsets", allowed), ("agent.disabled_toolsets", disabled_ts)) if k in s]
    print(f"- removed toolset `{k}`{' — referenced in ' + ', '.join(ref) if ref else ''}")
  if recent:
    for k in sorted(recent):
      hit = k in disabled_ts or k in known_builtin or k in allowed
      print(f"- `_RECENTLY_SHIPPED_TOOLSETS` has `{k}`: {'covered' if hit else '**AUTO-ENABLES on ' + plat + ' — add to agent.disabled_toolsets if unwanted**'}")
  if not ((nc ^ oc) | (nk ^ ok) | recent):
    print("- no toolset changes; `_RECENTLY_SHIPPED_TOOLSETS` empty")
  print()

  print("## Bundled plugins")
  op, np_ = plugin_dirs(old_t), plugin_dirs(new_t)
  for p in sorted(np_ - op):
    meta = yaml.safe_load(raw(p + "/plugin.yaml", a.new) or "") or {}
    ts = plugin_toolsets(p, new_t, a.new)
    desc = " ".join(str(meta.get("description", "")).split())[:160]
    line = f"- added `{meta.get('name', p)}` ({p}, kind={meta.get('kind', '?')}): {desc}"
    if ts:
      states = []
      for t_ in sorted(ts):
        covered = t_ in disabled_ts or t_ in known_plugin
        states.append(f"`{t_}` {'covered' if covered else '**default ON for ' + plat + ' unless platform-restricted**'}")
      line += " | registers toolset(s): " + ", ".join(states)
    print(line)
  for p in sorted(op - np_):
    n = p.rsplit("/", 1)[1]
    print(f"- removed `{p}`{' — listed in plugins.enabled' if n in enabled_plugins else ''}")
  if not (np_ ^ op):
    print("- no plugin changes")
  print()

  print("## Catalog plugin pins (installed plugins move only on reinstall or auto-update)")
  if (cfg.get("plugins") or {}).get("auto_update_check_hours", 0):
    print("- **plugins.auto_update_check_hours is non-zero: live plugins may move to the new pins on their own**")
  live = {}
  for k, v in (installed or {}).items():
    live[(v.get("catalog") or {}).get("name") or k] = v.get("revision")
  sources = {}
  for pname in enabled_plugins:
    sources.setdefault(pname, []).append("plugins.enabled")
  for pname in init_catalog_names(init_src):
    sources.setdefault(pname, []).append("init.sh")
  for pname in live:
    sources.setdefault(pname, []).append("installed")
  rows = 0
  for pname in sorted(sources):
    path = f"plugin-catalog/{pname}.yaml"
    if path not in old_t and path not in new_t:
      continue
    rows += 1
    (os_, ov), (ns, nv) = catalog_pin(pname, a.old), catalog_pin(pname, a.new)
    short = lambda s: (s or "none")[:7]
    pin = (f"pin unchanged {short(ns)} ({nv})" if os_ == ns else
           f"pin {short(os_)} ({ov}) -> {short(ns)} ({nv})")
    if installed is None:
      state = "live revision unknown (pass --installed)"
    elif pname not in live:
      state = "not installed"
    elif live[pname] == ns:
      state = f"live {short(live[pname])} = new pin"
    elif live[pname] == os_:
      state = f"**live {short(live[pname])} = old pin; the new pin needs a reinstall**"
    else:
      state = f"live {short(live[pname])} matches neither pin"
    print(f"- `{pname}` ({', '.join(sources[pname])}): {pin}; {state}")
  if not rows:
    print("- no catalog-installed plugins referenced")
  print()

  print("## Image patches (init.sh)")
  bp = buzz_patch(init_src)
  if not bp:
    print("- no Buzz adapter patch found in init.sh")
  else:
    path, marker, anchor = bp
    src = raw(path, a.new)
    changed = " (adapter changed since " + a.old + ")" if old_t.get(path) != new_t.get(path) else ""
    if src is None:
      print(f"- **`{path}` missing at {a.new}: patch_buzz_threads has nothing to patch**")
    elif marker in src:
      print(f"- Buzz adapter at {a.new} contains `{marker}`: upstream fix landed; remove patch_buzz_threads{changed}")
    elif src.count(anchor) != 1:
      print(f"- **Buzz patch anchor found {src.count(anchor)}x in `{path}` at {a.new}: the patch is skipped on boot;"
            f" update the anchor in init.sh**{changed}")
    else:
      print(f"- Buzz patch still applies at {a.new} (anchor found once, upstream fix absent){changed}")
  print()

  print("## Config keys")
  mine = set()

  def w(d, pre):
    for k, v in d.items():
      p = pre + (str(k),)
      mine.add(".".join(p))
      if isinstance(v, dict):
        w(v, p)
  w(cfg, ())
  dropped = sorted(k for k in mine if k in od and k not in nd)
  print(f"- repo keys dropped from DEFAULT_CONFIG (renamed, removed, or moved to a plugin; verify still read): {dropped or 'none'}")
  new_priv = sorted(k for k in set(nd) - set(od) if PRIVACY_RE.search(k))
  print(f"- new default keys matching privacy terms ({len(new_priv)}):")
  for k in new_priv:
    print(f"  - `{k}` = {nd[k]!r}{' (pinned in repo)' if k in mine else ''}")
  changed = sorted(k for k in set(od) & set(nd) if od[k] != nd[k] and od[k] is not None and nd[k] is not None and k not in mine)
  print(f"- changed constant defaults not pinned in repo ({len(changed)}):")
  for k in changed:
    print(f"  - `{k}`: {od[k]!r} -> {nd[k]!r}")


if __name__ == "__main__":
  main()
