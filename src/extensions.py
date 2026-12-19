"""Optional add-ons that live outside this repository.

Every `*.py` file in `$MONASH_MONITOR_HOME/extensions/` (names starting with `_` are skipped) is loaded as
an extension, so personal features and settings never have to be added to, or published with, this code.
There are none by default. An extension runs with the bot's own access: only put your own code there.

A module may define any of these (see docs/extensions.md):

    NAME = "notes"                     config section and check name; default: the file name
    DEFAULTS = {"enabled": True}       defaults for config.json's section of that name
    COMMANDS = {"notes": ("中文", "English", handler)}         handler(cfg, tz, state) -> message
    def check(section, state, tz, run_json, esc, dry_run): ... -> [line, ...]     every monitor run
    def briefing(kind, section, state, tz, esc): ...           -> [block, ...]    "daily" / "weekly"
    def events(section, state, tz): ...                        -> [ics line, ...] whole VEVENTs
    def okta_renewed(): ...                                    -> line or None    after a new Okta login

One that fails to load, or whose briefing / events / okta_renewed raises, is logged and skipped. An error in
check() is handled like any other check's.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from types import ModuleType
from typing import Any

import paths

_loaded: list[ModuleType] | None = None


def _warn(what: str, exc: Exception) -> None:
    print(f"WARN extension {what}: {type(exc).__name__}: {exc}", file=sys.stderr)


def load() -> list[ModuleType]:
    """The extensions, imported once per process, in file-name order."""
    global _loaded
    if _loaded is not None:
        return _loaded
    _loaded = []
    names: set[str] = set()
    for path in sorted(paths.EXTENSIONS.glob("*.py")) if paths.EXTENSIONS.is_dir() else []:
        if path.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"monash_ext_{path.stem}", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module  # dataclasses look their module up while it is loading
            spec.loader.exec_module(module)
            module.NAME = str(getattr(module, "NAME", path.stem))
            if not re.fullmatch(r"[a-z][a-z0-9_]*", module.NAME) or module.NAME in names:
                raise ValueError(f"bad or repeated NAME {module.NAME!r}")
            names.add(module.NAME)
            _loaded.append(module)
        except Exception as exc:
            _warn(path.name, exc)
    return _loaded


def defaults(core: dict[str, Any]) -> dict[str, Any]:
    """{name: DEFAULTS}. An extension can't replace one of the bot's own sections."""
    return {m.NAME: dict(getattr(m, "DEFAULTS", {})) for m in active(core)}


def active(core: dict[str, Any]) -> list[ModuleType]:
    out = []
    for m in load():
        if m.NAME in core:
            print(f"WARN extension {m.NAME}: the name is taken by a built-in section, skipped", file=sys.stderr)
        else:
            out.append(m)
    return out


def _each(hook: str, cfg: dict):
    for m in load():
        section = cfg.get(m.NAME, {})
        if hasattr(m, hook) and section.get("enabled", True):
            yield m, section


def briefing(kind: str, cfg: dict, state, tz, esc) -> list[str]:
    out: list[str] = []
    for m, section in _each("briefing", cfg):
        try:
            out += [b for b in m.briefing(kind, section, state, tz, esc) or [] if b]
        except Exception as exc:
            _warn(m.NAME, exc)
    return out


def events(cfg: dict, state, tz) -> list[str]:
    out: list[str] = []
    for m, section in _each("events", cfg):
        try:
            out += m.events(section, state, tz) or []
        except Exception as exc:
            _warn(m.NAME, exc)
    return out


def commands() -> dict[str, tuple]:
    """{command: (Chinese, English, handler)}; the bot's own commands win over these."""
    return {name: spec for m in load() for name, spec in getattr(m, "COMMANDS", {}).items()}


def okta_renewed() -> list[str]:
    """Result lines of extensions that sign in through the Okta session that was just saved."""
    out = []
    for m in load():
        if hasattr(m, "okta_renewed"):
            try:
                line = m.okta_renewed()
                if line:
                    out.append(line)
            except Exception as exc:
                _warn(m.NAME, exc)
                out.append(f"{m.NAME} ✗ {type(exc).__name__}")
    return out
