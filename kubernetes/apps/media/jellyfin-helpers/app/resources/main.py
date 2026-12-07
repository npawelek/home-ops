#!/usr/bin/env python3
import argparse

import core
from collections_module import CollectionsModule

MODULES = {m.name: m for m in (CollectionsModule,)}


def build():
  cfg = core.load_config()
  seed = {name: cfg[name]["overrides"] for name in MODULES if "overrides" in cfg.get(name, {})}
  store = core.Store()
  overrides = core.Overrides(seed=seed or None)
  return {name: cls(store, overrides) for name, cls in MODULES.items() if cfg.get(name, {}).get("enabled")}


def main():
  p = argparse.ArgumentParser(description="Jellyfin helper modules")
  p.add_argument("target", help="serve, or a module name: " + ", ".join(MODULES))
  p.add_argument("command", nargs="?", help="module command, e.g. report, reconcile, reevaluate")
  p.add_argument("--key", help="item key for reevaluate (collections: TMDB id)")
  p.add_argument("--no-model", action="store_true", help="collections: skip Ollama calls; unclear films stay unclassified")
  args = p.parse_args()
  modules = build()
  if args.target == "serve":
    return core.serve(modules)
  if args.target not in modules:
    p.error(f"unknown or disabled module {args.target!r}; enabled: {', '.join(modules) or 'none'}")
  if not args.command:
    p.error("a module command is required")
  modules[args.target].cli(args.command, key=args.key, no_model=args.no_model)


if __name__ == "__main__":
  main()
