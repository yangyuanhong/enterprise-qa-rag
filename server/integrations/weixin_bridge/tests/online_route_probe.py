"""Verify the installed Hermes route/profile without starting the gateway.

Run with a Hermes interpreter that can import ``gateway``:

    python tests\\online_route_probe.py --home <runtime/hermes>

It reads the live ``config.yaml``, resolves the WeChat route through Hermes'
own ``parse_profile_routes``/``match_profile_route``, and checks the online
profile's isolation keys.  No gateway, adapter, network or model is started.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", default="")
    parser.add_argument("--profile", default="wechat-online")
    args = parser.parse_args()
    home = Path(args.home).resolve() if args.home else None
    if home is None:
        print("--home is required", file=sys.stderr)
        return 2
    import os
    os.environ["HERMES_HOME"] = str(home)

    from gateway.config import load_gateway_config
    from gateway.profile_routing import match_profile_route
    from hermes_cli.config import read_user_config_raw
    from hermes_cli.profiles import profiles_to_serve

    config = load_gateway_config()
    route = match_profile_route(config.profile_routes, "weixin")
    profile_dir = home / "profiles" / args.profile
    raw = read_user_config_raw(profile_dir / "config.yaml") or {}
    plugins = (raw.get("plugins") or {}).get("entries") or {}
    settings = ((plugins.get("enterprise-kb-weixin-bridge") or {}).get("settings") or {})
    checks = {
        "multiplex_profiles": bool(getattr(config, "multiplex_profiles", False)),
        "weixin_route_profile": route.profile if route else None,
        "route_targets_online_profile": bool(route and route.profile == args.profile),
        "online_profile_served": args.profile in {name for name, _ in profiles_to_serve(True)},
        "mcp_servers_empty": not (raw.get("mcp_servers") or {}),
        "weixin_toolsets": (raw.get("platform_toolsets") or {}).get("weixin"),
        "online_mode": bool(settings.get("online_mode")),
        "allow_online_excerpts": bool(settings.get("allow_online_excerpts")),
        "marker_present": (profile_dir / ".weixin-online-profile").is_file(),
        "no_session_files": not any((profile_dir / "sessions").glob("*")),
        "no_memory_files": not any((profile_dir / "memories").glob("*")),
    }
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    ok = (
        checks["multiplex_profiles"]
        and checks["route_targets_online_profile"]
        and checks["online_profile_served"]
        and checks["mcp_servers_empty"]
        and checks["weixin_toolsets"] == ["tts"]
        and checks["online_mode"]
        and not checks["allow_online_excerpts"]
        and checks["marker_present"]
        and checks["no_session_files"]
        and checks["no_memory_files"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
