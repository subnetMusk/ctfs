import os
import requests
import json
import re
import time
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlparse


# ============================================================
# CONFIGURAZIONE
# ============================================================

API_KEY = os.environ.get("STEAM_API_KEY", "")
PLAYER_PROFILE = "76561198634935143"

# PLAYER_PROFILE accetta:
# "76561198000000000"
# "username"
# "https://steamcommunity.com/id/username/"
# "https://steamcommunity.com/profiles/76561198000000000/"

OUTPUT_DIR = Path("steam_output")

REQUEST_DELAY = 2
REQUEST_TIMEOUT = 30
PAGE_SIZE = 2000

ENABLE_LEGACY_API = True

API_BASE = "https://api.steampowered.com"
COMMUNITY_BASE = "https://steamcommunity.com"

# Inventari da interrogare se il discovery automatico fallisce.
FALLBACK_INVENTORIES = {
    753: ("Steam Community", [6]),
    730: ("Counter-Strike 2", [2]),
    440: ("Team Fortress 2", [2]),
    570: ("Dota 2", [2]),
    620: ("Portal 2", [2]),
    252490: ("Rust", [2]),
    578080: ("PUBG", [2]),
    304930: ("Unturned", [2]),
    218620: ("PAYDAY 2", [2]),
    1046930: ("Dota Underlords", [2]),
}

LEGACY_APP_IDS = {440, 570, 620, 730, 1046930}

session = requests.Session()
session.headers.update({
    "User-Agent": "SteamInventoryClient/1.0",
    "Accept-Language": "en-US,en;q=0.9"
})


# ============================================================
# HTTP CLIENT
# ============================================================

def request(url, params=None, parse_json=True):
    """Esegue una richiesta GET senza esporre la API key nei log."""

    time.sleep(REQUEST_DELAY)

    try:
        response = session.get(
            url,
            params=params,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False
        )

        if response.status_code == 429:
            print("[!] Rate limit raggiunto.")
            retry_after = response.headers.get("Retry-After", "60")

            try:
                delay = int(retry_after)
            except ValueError:
                delay = 60

            if delay > 120:
                return {"error": "Rate limit", "http_status": 429}

            time.sleep(max(delay, 1))

            response = session.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False
            )

        if response.status_code != 200:
            return {
                "error": "HTTP request failed",
                "http_status": response.status_code
            }

        return response.json() if parse_json else response.text

    except ValueError:
        return {"error": "Invalid JSON response"}

    except requests.RequestException as exc:
        return {"error": type(exc).__name__}


def api(interface, method, version=1, **params):
    """Interroga una Steam Web API autenticata."""

    if not API_KEY:
        return {"error": "API key not configured"}

    url = f"{API_BASE}/{interface}/{method}/v{version}/"

    return request(url, {
        "key": API_KEY,
        "format": "json",
        **params
    })


# ============================================================
# RISOLUZIONE STEAMID64
# ============================================================

def resolve_steamid(profile):
    profile = profile.strip().rstrip("/")

    # SteamID64 fornito direttamente.
    if re.fullmatch(r"[0-9]{17}", profile):
        return profile

    # Estrazione dell'identificativo da un URL.
    if "://" in profile:
        parsed = urlparse(profile)

        if parsed.hostname not in {
            "steamcommunity.com",
            "www.steamcommunity.com"
        }:
            raise ValueError("Invalid Steam Community URL")

        parts = parsed.path.strip("/").split("/")

        if len(parts) < 2:
            raise ValueError("Invalid profile URL")

        if parts[0] == "profiles":
            if re.fullmatch(r"[0-9]{17}", parts[1]):
                return parts[1]

            raise ValueError("Invalid SteamID64")

        if parts[0] == "id":
            profile = parts[1]
        else:
            raise ValueError("Unsupported profile URL")

    # Risoluzione del vanity username.
    data = api(
        "ISteamUser",
        "ResolveVanityURL",
        vanityurl=profile
    )

    result = data.get("response", {})

    if result.get("success") == 1:
        return result["steamid"]

    raise ValueError("Unable to resolve SteamID64")


# ============================================================
# INFORMAZIONI DEL PROFILO
# ============================================================

def get_player_summary(steamid):
    return api(
        "ISteamUser",
        "GetPlayerSummaries",
        version=2,
        steamids=steamid
    )


def get_player_bans(steamid):
    return api(
        "ISteamUser",
        "GetPlayerBans",
        steamids=steamid
    )


def get_owned_games(steamid):
    return api(
        "IPlayerService",
        "GetOwnedGames",
        steamid=steamid,
        include_appinfo=1,
        include_played_free_games=1
    )


# ============================================================
# INVENTORY DISCOVERY
# ============================================================

def discover_inventories(steamid):
    """Estrae AppID e ContextID dalla pagina dell'inventario."""

    url = f"{COMMUNITY_BASE}/profiles/{steamid}/inventory/"

    html = request(url, parse_json=False)

    if not isinstance(html, str):
        return {}

    match = re.search(
        r"\bg_rgAppContextData\s*=\s*",
        html
    )

    if not match:
        return {}

    try:
        # Decodifica direttamente l'oggetto JSON contenuto nel JS.
        # Non esegue il codice JavaScript della pagina.
        data, _ = json.JSONDecoder().raw_decode(
            html[match.end():]
        )

    except ValueError:
        return {}

    if not isinstance(data, dict):
        return {}

    inventories = {}

    for appid, app in data.items():

        if not isinstance(app, dict):
            continue

        contexts = app.get("rgContexts", {})

        if not contexts:
            continue

        try:
            inventories[int(appid)] = (
                app.get("name", f"App {appid}"),
                [int(contextid) for contextid in contexts]
            )
        except (ValueError, TypeError):
            continue

    return inventories


# ============================================================
# COMMUNITY INVENTORY API
# ============================================================

def get_inventory(steamid, appid, contextid):
    """Recupera un inventario pubblico gestendo la paginazione."""

    url = (
        f"{COMMUNITY_BASE}/inventory/"
        f"{steamid}/{appid}/{contextid}"
    )

    assets = {}
    descriptions = {}

    seen_cursors = set()
    cursor = None
    total_count = None
    pages = 0

    result = {
        "appid": appid,
        "contextid": contextid,
        "status": "incomplete"
    }

    while True:
        params = {
            "l": "english",
            "count": PAGE_SIZE
        }

        if cursor is not None:
            params["start_assetid"] = cursor

        data = request(url, params)

        if "error" in data:
            result["error"] = data
            break

        if data.get("success") != 1:
            result["error"] = data
            break

        pages += 1
        total_count = data.get("total_inventory_count", total_count)

        # Deduplicazione degli asset.
        for asset in data.get("assets", []):
            assets[str(asset["assetid"])] = asset

        # Indicizzazione delle descrizioni.
        for description in data.get("descriptions", []):
            key = (
                str(description["classid"]),
                str(description.get("instanceid", "0"))
            )

            descriptions[key] = description

        if not data.get("more_items"):
            result["status"] = "complete"
            break

        cursor = data.get("last_assetid")

        # Protezione da paginazioni anomale o cicliche.
        if not cursor or str(cursor) in seen_cursors:
            result["error"] = "Invalid pagination cursor"
            break

        seen_cursors.add(str(cursor))

    # Join tra asset e relativa descrizione.
    items = []

    for asset in assets.values():
        key = (
            str(asset["classid"]),
            str(asset.get("instanceid", "0"))
        )

        description = descriptions.get(key, {})

        items.append({
            **asset,
            "description": description
        })

    result.update({
        "pages": pages,
        "total_inventory_count": total_count,
        "retrieved_assets": len(items),
        "items": items
    })

    return result


# ============================================================
# LEGACY ECONOMY API
# ============================================================

def get_legacy_inventory(steamid, appid):
    """Interroga IEconItems, dove ancora disponibile."""

    return api(
        f"IEconItems_{appid}",
        "GetPlayerItems",
        steamid=steamid
    )


def get_equipped_items(steamid, appid):
    """Recupera gli oggetti equipaggiati, se supportato."""

    return api(
        f"IEconItems_{appid}",
        "GetEquippedPlayerItems",
        steamid=steamid
    )


# ============================================================
# SALVATAGGIO
# ============================================================

def save_json(filename, data):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    path = OUTPUT_DIR / filename

    with path.open("w", encoding="utf-8") as file:
        json.dump(
            data,
            file,
            indent=2,
            ensure_ascii=False
        )

    return path


# ============================================================
# MAIN
# ============================================================

def main():

    if not PLAYER_PROFILE.strip():
        raise SystemExit("Configure PLAYER_PROFILE first.")

    steamid = resolve_steamid(PLAYER_PROFILE)

    print(f"[+] SteamID64: {steamid}")

    report = {
        "steamid": steamid,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "profile": {},
        "bans": {},
        "owned_games": {},
        "inventories": {},
        "legacy_inventories": {}
    }

    # Informazioni complementari.
    print("[*] Retrieving player summary...")
    report["profile"] = get_player_summary(steamid)

    print("[*] Retrieving player bans...")
    report["bans"] = get_player_bans(steamid)

    print("[*] Retrieving owned games...")
    report["owned_games"] = get_owned_games(steamid)

    # Individuazione degli inventari disponibili.
    print("[*] Discovering inventories...")

    inventories = discover_inventories(steamid)

    if not inventories:
        print("[!] Discovery unavailable. Using fallback list.")
        inventories = FALLBACK_INVENTORIES
        report["discovery_method"] = "fallback"
    else:
        report["discovery_method"] = "automatic"

    print(f"[+] Applications to query: {len(inventories)}")

    # Interrogazione degli inventari.
    for appid, (name, contexts) in inventories.items():

        for contextid in contexts:

            identifier = f"{appid}_{contextid}"

            print(f"[*] {name} ({appid}/{contextid})")

            inventory = get_inventory(
                steamid,
                appid,
                contextid
            )

            inventory["app_name"] = name

            report["inventories"][identifier] = inventory

            if inventory["status"] == "complete":
                count = inventory["retrieved_assets"]
                print(f"    [+] {count} assets")
            else:
                print(f"    [!] Incomplete or unavailable")

            save_json(
                f"{steamid}_{identifier}.json",
                inventory
            )

    # Interrogazione delle API legacy.
    if ENABLE_LEGACY_API and API_KEY:

        for appid in sorted(LEGACY_APP_IDS & set(inventories)):

            print(f"[*] Legacy API: {appid}")

            report["legacy_inventories"][str(appid)] = {
                "player_items": get_legacy_inventory(
                    steamid, appid
                ),
                "equipped_items": get_equipped_items(
                    steamid, appid
                )
            }

    # Report complessivo.
    path = save_json(f"{steamid}_full.json", report)

    print(f"\n[+] Report saved: {path}")

    total = sum(
        inv["retrieved_assets"]
        for inv in report["inventories"].values()
    )

    print(f"[+] Total retrieved assets: {total}")


if __name__ == "__main__":
    main()