#!/usr/bin/env python3
import argparse

import core
from collections_module import CollectionsModule
from themes_module import ThemesModule
from trailers_module import TrailersModule

MODULES = {m.name: m for m in (CollectionsModule, ThemesModule, TrailersModule)}


def build():
  cfg = core.load_config()
  seed = {name: cfg[name]["overrides"] for name in MODULES if "overrides" in cfg.get(name, {})}
  store = core.Store()
  overrides = core.Overrides(seed=seed or None)
  return {name: cls(store, overrides) for name, cls in MODULES.items() if cfg.get(name, {}).get("enabled")}


def main():
  p = argparse.ArgumentParser(description="Jellyfin helper modules")
  p.add_argument("target", help="serve, or a module name: " + ", ".join(MODULES))
  p.add_argument("command", nargs="?", help="module command, e.g. report, reconcile, reevaluate, rebuild, migrate")
  p.add_argument("--key", help="item key (collections and trailers: TMDB id, themes: TVDB id)")
  p.add_argument("--apply", action="store_true", help="themes and trailers: change files; without it the command is a dry run")
  p.add_argument("--no-model", action="store_true", help="collections: skip Ollama calls; unclear films stay unclassified")
  args = p.parse_args()
  modules = build()
  if args.target == "serve":
    return core.serve(modules)
  if args.target not in modules:
    p.error(f"unknown or disabled module {args.target!r}; enabled: {', '.join(modules) or 'none'}")
  if not args.command:
    p.error("a module command is required")
  core.DEFAULT_ACTOR = "cli"
  modules[args.target].cli(args.command, key=args.key, no_model=args.no_model, apply=args.apply)


if __name__ == "__main__":
  main()
