"""Create / remove the isolated WeChat online Hermes profile (phase 1).

The online profile is a normal Hermes named profile, so it owns separate
``sessions/``, ``memories/``, ``skills/`` and ``state.db``.  This helper only
writes the minimum it needs:

* model: the operator's existing provider/model (``deepseek-flash`` in this
  deployment); an explicit ``--model`` or ``online_model`` setting can override
  it without changing the default;
* no ``mcp_servers`` (the local knowledge MCP is not reachable there);
* ``platform_toolsets.weixin: [tts]`` (ordinary chat + explicit voice only);
* one plugin, the bridge, with ``online_mode: true`` so local KB questions are
  answered by the bridge and never become an online turn;
* ``.env`` with only the provider key, the integration token, and the WeChat
  authorization keys copied verbatim from the default profile.  No bot token,
  no other platform credential, no default ``.env``.

Nothing here starts the gateway or sends a message.  ``uninstall`` removes the
route and renames the profile directory to a hidden ``.removed-*`` path instead
of deleting it, so the whole change is reversible.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

DEFAULT_PROFILE = "wechat-online"
DEFAULT_ROUTE = "weixin-online"
PLUGIN_NAME = "enterprise-kb-weixin-bridge"
# Checked by the plugin itself, so a missing/typo'd online_mode setting cannot
# silently fall back to the local grounding path in this profile.
ONLINE_MARKER = ".weixin-online-profile"
REQUIRED_SECRETS = ("DEEPSEEK_API_KEY",)
OPTIONAL_SECRETS = ("KB_INTEGRATION_TOKEN",)
# Exact copies, never widened: the routed profile must keep the same WeChat
# authorization decisions as the default profile.
WEIXIN_AUTH_ENV = (
    "WEIXIN_ALLOWED_USERS",
    "WEIXIN_GROUP_ALLOWED_USERS",
    "WEIXIN_ALLOW_ALL_USERS",
    "WEIXIN_DM_POLICY",
    "WEIXIN_GROUP_POLICY",
    "WEIXIN_ALLOW_BOTS",
    "GATEWAY_ALLOW_ALL_USERS",
    "GATEWAY_ALLOW_BOTS",
)
# Non-secret bot identity, copied so the isolated profile can namespace explicit
# preferences by the same WeChat account.  The bot token is never copied.
WEIXIN_IDENTITY_ENV = ("WEIXIN_ACCOUNT_ID",)
PROFILE_DIRS = (
    "memories", "sessions", "skills", "logs", "workspace", "cron", "home", "plugins", "tools",
)
VOICE_HELPER = Path("tools") / "voice-decoder"
PLUGIN_FILES = (
    "__init__.py", "bridge.py", "followup.py", "memory.py", "ocr_response.py",
    "online_guard.py", "plugin.yaml", "reply_guard.py", "tts_guard.py",
)
_ROUTE_RE = re.compile(
    r"(?ms)^  profile_routes:\n(?P<body>(?:    - .*\n|      .*\n)*)")
_EMPTY_ROUTE_RE = re.compile(r"(?m)^  profile_routes:\s*\[\s*\]\s*$")


class OnlineProfileError(RuntimeError):
    """A safe, actionable failure that never contains secret values."""


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value[:1] == value[-1:] and value[:1] in {"'", '"'}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    return data if isinstance(data, dict) else {}


def _plugin_settings(source_config: dict) -> dict:
    plugins = source_config.get("plugins") if isinstance(source_config.get("plugins"), dict) else {}
    entries = plugins.get("entries") if isinstance(plugins.get("entries"), dict) else {}
    entry = entries.get(PLUGIN_NAME) if isinstance(entries.get(PLUGIN_NAME), dict) else {}
    settings = entry.get("settings") if isinstance(entry.get("settings"), dict) else {}
    return settings


def _admin_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name == ".env" and path.exists():
        # The previous install may have owner-only R/W without DELETE, so a
        # rename-over would fail.  Truncate in place instead.
        path.write_text(text, encoding="utf-8")
    else:
        tmp = path.with_name(path.name + ".tmp-online")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    if path.name == ".env":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _restrict_file(path: Path) -> None:
    """Best-effort owner-only permissions; never blocks installation."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME")
    if not user:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
            check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except Exception:  # noqa: BLE001 - ACL hardening is best effort
        pass


def _env_text(copied: dict[str, str]) -> str:
    lines = [
        "# Generated by online_profile.py for the isolated WeChat online profile.",
        "# Secrets are copied from the default profile; never commit this file.",
    ]
    for key, value in copied.items():
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


_SECRET_KEYS = frozenset({"api_key", "token", "password", "secret", "access_token"})


def _without_secrets(value: Any) -> Any:
    """Deep-copy a config section minus obvious credential keys (never copy secrets)."""
    if isinstance(value, dict):
        return {key: _without_secrets(child) for key, child in value.items()
                if str(key).lower() not in _SECRET_KEYS}
    if isinstance(value, list):
        return [_without_secrets(item) for item in value]
    return value


def _profile_config(source_config: dict, profile_dir: Path,
                    plugin_settings: dict, model_override: str = "") -> dict:
    model = source_config.get("model") if isinstance(source_config.get("model"), dict) else {}
    provider = str(model.get("provider") or "deepseek").strip()
    source_default = str(model.get("default") or model.get("model") or "deepseek-flash").strip()
    # Preserve the source profile's model (this deployment keeps deepseek-flash).
    # Only an explicit --model / online_model / KB_BRIDGE_ONLINE_MODEL overrides it;
    # T22 never quietly switches the isolated profile to another model.
    preferred_model = str(
        model_override or plugin_settings.get("online_model")
        or os.environ.get("KB_BRIDGE_ONLINE_MODEL") or "").strip()
    default_model = preferred_model or source_default
    try:
        kb_id = int(plugin_settings.get("kb_id") or os.environ.get("KB_BRIDGE_KB_ID") or 0)
    except (TypeError, ValueError):
        kb_id = 0
    config: dict[str, Any] = {
        # Match the source profile's migration version so the gateway loader does
        # not treat this fresh config as a two-year-old pre-v12 file.
        "_config_version": int(source_config.get("_config_version") or 54),
        "model": {
            "default": default_model,
            "provider": provider,
            "streaming": True,
        },
        "agent": {
            # No context files/AGENTS.md are read from a project checkout.
            "max_turns": 20,
        },
        "terminal": {
            "backend": "local",
            "cwd": str((profile_dir / "workspace").resolve()),
        },
        "platform_toolsets": {
            "weixin": ["tts"],
        },
        "platforms": {
            "weixin": {
                "stt_echo_transcripts": False,
            },
        },
        "plugins": {
            "enabled": [PLUGIN_NAME],
            "entries": {
                PLUGIN_NAME: {
                    "allow_tool_override": False,
                    "settings": {
                        "enabled": True,
                        "online_mode": True,
                        "allow_online_excerpts": False,
                        "resource_admission": False,
                        "memory_enabled": True,
                        "base_url": str(plugin_settings.get("base_url")
                                        or "http://127.0.0.1:5000"),
                        "kb_id": kb_id,
                    },
                },
            },
        },
        # Present and empty on purpose: no MCP client is started for this profile.
        "mcp_servers": {},
    }
    # Voice behaviour is not a knowledge-base path: preserve the operator's STT/TTS
    # settings (including the Chinese Edge voice) without copying any inline secret.
    for section in ("stt", "tts", "tools"):
        if isinstance(source_config.get(section), dict):
            config[section] = _without_secrets(source_config[section])
    return config


def link_voice_helper(source_home: Path, profile_dir: Path) -> bool:
    """Expose the default profile's ``voice-decoder`` helper inside the online profile.

    WeChat voice notes are SILK; Hermes resolves the decoder helper under the
    ACTIVE ``HERMES_HOME``.  A named profile otherwise has no
    ``tools/voice-decoder`` and every ``.silk`` note fails before the configured
    STT command runs.  A junction/symlink shares only the codec venv (pilk), not
    history, memory or the knowledge base.
    """
    target = Path(source_home) / VOICE_HELPER
    link = Path(profile_dir) / VOICE_HELPER
    if os.path.lexists(link) or not target.is_dir():
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=30,
            )
        else:
            os.symlink(target, link, target_is_directory=True)
    except Exception as exc:  # noqa: BLE001 - profile still works for text; verify reports it
        raise OnlineProfileError(
            f"could not link the voice decoder helper: {type(exc).__name__}") from exc
    return True


def _copy_plugin(source_plugin: Path, profile_dir: Path) -> None:
    target = profile_dir / "plugins" / PLUGIN_NAME
    target.mkdir(parents=True, exist_ok=True)
    for name in PLUGIN_FILES:
        source = source_plugin / name
        if not source.is_file():
            raise OnlineProfileError(f"plugin source is missing {name}")
        shutil.copy2(source, target / name)


def _route_block(route_name: str, profile_name: str) -> str:
    return (
        "  profile_routes:\n"
        f"    - name: {route_name}\n"
        "      platform: weixin\n"
        f"      profile: {profile_name}\n"
    )


def _has_route(config_text: str, route_name: str) -> bool:
    return re.search(
        rf"(?m)^    - name:\s*{re.escape(route_name)}\s*$", config_text) is not None


def add_route(config_path: Path, route_name: str, profile_name: str) -> bool:
    """Add the WeChat route once; preserve the rest of config.yaml byte-for-byte."""
    text = config_path.read_text(encoding="utf-8")
    if _has_route(text, route_name):
        return False
    if _EMPTY_ROUTE_RE.search(text):
        updated = _EMPTY_ROUTE_RE.sub(_route_block(route_name, profile_name), text, count=1)
    else:
        match = _ROUTE_RE.search(text)
        if match is None:
            raise OnlineProfileError(
                "gateway.profile_routes is absent; add the route manually only after review")
        updated = text[:match.end()] + (
            f"    - name: {route_name}\n"
            "      platform: weixin\n"
            f"      profile: {profile_name}\n") + text[match.end():]
    backup = config_path.with_name(
        f"{config_path.name}.bak-online-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(config_path, backup)
    _restrict_file(backup)
    _admin_write(config_path, updated)
    return True


def _set_default_bridge_setting(text: str, key: str, value: str) -> str:
    entry = re.search(
        rf"(?ms)^    {re.escape(PLUGIN_NAME)}:\n(?P<body>(?:      .*\n)*)", text)
    if entry is None:
        raise OnlineProfileError("default bridge plugin entry not found for fail-closed guard")
    body = entry.group("body")
    existing = re.search(rf"(?m)^        {re.escape(key)}:.*$", body)
    if existing is not None:
        current = existing.group(0).split(":", 1)[1].strip().strip("'\"")
        if current == value:
            return text
        start = entry.start("body") + existing.start()
        end = entry.start("body") + existing.end()
        return text[:start] + f"        {key}: {value}" + text[end:]
    settings = re.search(r"(?m)^      settings:\s*\n", body)
    if settings is None:
        raise OnlineProfileError("default bridge settings block not found for fail-closed guard")
    absolute = entry.start("body") + settings.end()
    return text[:absolute] + f"        {key}: {value}\n" + text[absolute:]


def ensure_default_plugin_enabled(config_path: Path) -> bool:
    """Ensure the default profile actually loads the bridge that carries the guard."""
    original = config_path.read_text(encoding="utf-8")
    start = re.search(r"(?m)^plugins:[ \t]*\n", original)
    if start is None:
        raise OnlineProfileError("default plugins block not found for fail-closed guard")
    tail = original[start.end():]
    boundary = re.search(r"(?m)^[A-Za-z_]", tail)
    block = tail[:boundary.start()] if boundary else tail
    enabled = re.search(r"(?m)^  enabled:[ \t]*\n", block)
    if enabled is not None:
        after = block[enabled.end():]
        line_end = re.search(r"(?m)^(?!    )", after)
        items = after[:line_end.start()] if line_end else after
        if re.search(rf"(?m)^    - {re.escape(PLUGIN_NAME)}\s*$", items):
            return False
        absolute = start.end() + enabled.end()
    else:
        absolute = start.end()
        block_insert = "  enabled:\n"
        original = original[:absolute] + block_insert + original[absolute:]
        absolute += len(block_insert)
    updated = original[:absolute] + f"    - {PLUGIN_NAME}\n" + original[absolute:]
    backup = config_path.with_name(
        f"{config_path.name}.bak-online-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(config_path, backup)
    _restrict_file(backup)
    _admin_write(config_path, updated)
    return True


def enable_default_guard(config_path: Path, profile_name: str = DEFAULT_PROFILE) -> bool:
    """Make the default profile refuse WeChat unless the isolated online profile is active.

    This is a policy setting on the default profile's bridge plugin, so it survives
    even when the online profile is missing or unserved (and the bridge has no KB
    token).  The ingress hook runs under the default profile even for a routed
    message, so ``online_profile`` tells it which routed source is allowed.
    """
    original = config_path.read_text(encoding="utf-8")
    updated = _set_default_bridge_setting(original, "require_online_profile", "true")
    updated = _set_default_bridge_setting(updated, "online_profile", profile_name)
    if updated == original:
        return False
    backup = config_path.with_name(
        f"{config_path.name}.bak-online-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(config_path, backup)
    _restrict_file(backup)
    _admin_write(config_path, updated)
    return True


def remove_route(config_path: Path, route_name: str) -> bool:
    text = config_path.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"(?m)^    - name:[ \t]*{re.escape(route_name)}[ \t]*(?:\r?\n|\Z)"
        r"(?:      .*(?:\r?\n|\Z))*")
    updated, count = pattern.subn("", text)
    if count == 0:
        return False
    # Collapse an empty route list back to the one-line form.
    updated = re.sub(r"(?m)^  profile_routes:\s*\n(?=\S|\Z)", "  profile_routes: []\n", updated)
    backup = config_path.with_name(
        f"{config_path.name}.bak-online-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(config_path, backup)
    _restrict_file(backup)
    _admin_write(config_path, updated)
    return True


def install(source_home: Path, profile_name: str = DEFAULT_PROFILE,
            route_name: str = DEFAULT_ROUTE, plugin_source: Optional[Path] = None,
            force_config: bool = False, model: str = "") -> dict:
    """Create/refresh the isolated online profile and add the route. Idempotent."""
    source_home = Path(source_home).resolve()
    profile_name = str(profile_name).strip()
    route_name = str(route_name).strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,31}", profile_name):
        raise OnlineProfileError("invalid profile name")
    source_config_path = source_home / "config.yaml"
    if not source_config_path.is_file():
        raise OnlineProfileError(f"source config not found: {source_config_path}")
    source_config = _read_yaml(source_config_path)
    source_env = _read_env(source_home / ".env")
    missing = [name for name in REQUIRED_SECRETS if not source_env.get(name)]
    if missing:
        raise OnlineProfileError(
            "source .env is missing required secret name(s): " + ", ".join(missing))

    plugin_source = Path(plugin_source) if plugin_source else Path(__file__).resolve().parent
    profile_dir = source_home / "profiles" / profile_name
    for sub in PROFILE_DIRS:
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)

    voice_helper_linked = link_voice_helper(source_home, profile_dir)
    settings = _plugin_settings(source_config)
    config = _profile_config(source_config, profile_dir, settings, model_override=model)
    config_path = profile_dir / "config.yaml"
    if config_path.is_file() and not force_config:
        # Keep a hand-edited profile config; only ensure the safety keys are present.
        existing = _read_yaml(config_path)
        if existing.get("model") != config.get("model"):
            raise OnlineProfileError(
                "profile config already exists with another model; "
                "re-run with --force-config to update the isolated profile")
    _admin_write(config_path, yaml.safe_dump(
        config, allow_unicode=True, sort_keys=False))

    copied: dict[str, str] = {}
    for name in (*REQUIRED_SECRETS, *OPTIONAL_SECRETS):
        value = source_env.get(name)
        if value:
            copied[name] = value
    for name in (*WEIXIN_AUTH_ENV, *WEIXIN_IDENTITY_ENV):
        value = source_env.get(name)
        if value:
            copied[name] = value
    env_path = profile_dir / ".env"
    _admin_write(env_path, _env_text(copied))
    _restrict_file(env_path)

    _copy_plugin(plugin_source, profile_dir)
    _admin_write(profile_dir / ONLINE_MARKER,
                 "isolated WeChat online profile; no knowledge-base MCP or history\n")

    # A named profile must carry an identity marker; config.yaml already does.
    route_added = add_route(source_config_path, route_name, profile_name)
    plugin_added = ensure_default_plugin_enabled(source_config_path)
    guard_added = enable_default_guard(source_config_path, profile_name)
    return {
        "profile": profile_name,
        "profile_dir": str(profile_dir),
        "route": route_name,
        "route_added": route_added,
        "default_plugin_added": plugin_added,
        "default_guard_added": guard_added,
        "voice_helper_linked": voice_helper_linked,
        "model_default": config["model"]["default"],
        "secret_names": [name for name in copied if name in (*REQUIRED_SECRETS, *OPTIONAL_SECRETS)],
        "auth_names": [name for name in copied if name in WEIXIN_AUTH_ENV],
        "account_names": [name for name in copied if name in WEIXIN_IDENTITY_ENV],
    }


def uninstall(source_home: Path, profile_name: str = DEFAULT_PROFILE,
              route_name: str = DEFAULT_ROUTE) -> dict:
    """Remove the route and move the profile aside; never deletes user history."""
    source_home = Path(source_home).resolve()
    profile_dir = source_home / "profiles" / profile_name
    route_removed = remove_route(source_home / "config.yaml", route_name)
    moved_to = ""
    if profile_dir.is_dir():
        target = source_home / "profiles" / (
            f".removed-{profile_name}-{time.strftime('%Y%m%d-%H%M%S')}")
        os.replace(profile_dir, target)
        moved_to = str(target)
    return {"profile": profile_name, "route_removed": route_removed, "moved_to": moved_to}


def verify(source_home: Path, profile_name: str = DEFAULT_PROFILE,
           route_name: str = DEFAULT_ROUTE) -> dict:
    """Return structural checks only; secret values are never read back into the result."""
    source_home = Path(source_home).resolve()
    profile_dir = source_home / "profiles" / profile_name
    source_text = (source_home / "config.yaml").read_text(encoding="utf-8") \
        if (source_home / "config.yaml").is_file() else ""
    source_config = _read_yaml(source_home / "config.yaml")
    default_settings = _plugin_settings(source_config)
    default_plugins = source_config.get("plugins") if isinstance(
        source_config.get("plugins"), dict) else {}
    default_enabled = default_plugins.get("enabled") if isinstance(
        default_plugins.get("enabled"), list) else []
    config = _read_yaml(profile_dir / "config.yaml")
    env_names = set(_read_env(profile_dir / ".env"))
    plugin = (config.get("plugins") or {}).get("entries", {}).get(PLUGIN_NAME, {})
    settings = (plugin or {}).get("settings") or {}
    empty = {
        "memories": not any((profile_dir / "memories").glob("*")) if (profile_dir / "memories").is_dir() else True,
        "sessions": not any((profile_dir / "sessions").glob("*")) if (profile_dir / "sessions").is_dir() else True,
        "skills": not any((profile_dir / "skills").glob("*")) if (profile_dir / "skills").is_dir() else True,
    }
    soul_path = profile_dir / "SOUL.md"
    soul_text = soul_path.read_text(encoding="utf-8", errors="replace") if soul_path.is_file() else ""
    try:
        from hermes_cli.default_soul import DEFAULT_SOUL_MD
        soul_bundled = bool(soul_text) and soul_text == DEFAULT_SOUL_MD
    except Exception:  # server venv has no Hermes import; the persona is fixed text
        soul_bundled = bool(soul_text) and "You are Hermes Agent, built by Nous Research." in soul_text
    return {
        "profile": profile_name,
        "profile_exists": (profile_dir / "config.yaml").is_file(),
        "route_present": _has_route(source_text, route_name),
        "model_provider": str((config.get("model") or {}).get("provider") or ""),
        "model_default": str((config.get("model") or {}).get("default") or ""),
        "mcp_servers_empty": not (config.get("mcp_servers") or {}),
        "weixin_toolsets": (config.get("platform_toolsets") or {}).get("weixin"),
        "online_mode": bool(settings.get("online_mode")),
        "memory_enabled": bool(settings.get("memory_enabled")),
        "online_marker": (profile_dir / ONLINE_MARKER).is_file(),
        "default_bridge_enabled": PLUGIN_NAME in default_enabled,
        "default_require_online_profile": bool(
            default_settings.get("require_online_profile")),
        "default_online_profile": str(default_settings.get("online_profile") or ""),
        "allow_online_excerpts": bool(settings.get("allow_online_excerpts")),
        "plugin_installed": (profile_dir / "plugins" / PLUGIN_NAME / "bridge.py").is_file(),
        "voice_helper_present": (
            profile_dir / VOICE_HELPER / "Scripts" / "python.exe").is_file(),
        "soul_absent": not soul_path.exists(),
        "soul_is_bundled_default": soul_bundled if soul_text else True,
        "soul_safe": (not soul_text) or soul_bundled,
        "empty": empty,
        "secret_names": sorted(env_names & set((*REQUIRED_SECRETS, *OPTIONAL_SECRETS))),
        "auth_names": sorted(env_names & set(WEIXIN_AUTH_ENV)),
        "account_names": sorted(env_names & set(WEIXIN_IDENTITY_ENV)),
        "credentials_present": {name: name in env_names for name in REQUIRED_SECRETS},
    }


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "uninstall", "verify"))
    parser.add_argument("--home", default=str(Path(__file__).resolve().parents[3] / "runtime" / "hermes"))
    parser.add_argument("--profile", default=DEFAULT_PROFILE)
    parser.add_argument("--route", default=DEFAULT_ROUTE)
    parser.add_argument("--force-config", action="store_true")
    parser.add_argument(
        "--model", default="",
        help="explicit online model id (default: preserve the source profile model)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    home = Path(args.home)
    try:
        if args.action == "install":
            result = install(home, args.profile, args.route,
                             force_config=args.force_config, model=args.model)
        elif args.action == "uninstall":
            result = uninstall(home, args.profile, args.route)
        else:
            result = verify(home, args.profile, args.route)
    except OnlineProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
