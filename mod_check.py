"""Weekly SWGOH mod check. Reads public data through Comlink and writes REPORT.md.

It never logs in to the game and never changes anything on the account.
Edit settings.json to change the rules. No extra packages are needed.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone

COMLINK = os.environ.get("COMLINK_URL", "http://localhost:3000")
SETS = {1: "Health", 2: "Offense", 3: "Defense", 4: "Speed", 5: "Crit Chance",
        6: "Crit Damage", 7: "Potency", 8: "Tenacity"}
SET_SIZE = {1: 2, 2: 4, 3: 2, 4: 4, 5: 2, 6: 4, 7: 2, 8: 2}
SLOTS = {1: "Square", 2: "Arrow", 3: "Diamond", 4: "Triangle", 5: "Circle", 6: "Cross"}
COLORS = {1: "gray", 2: "green", 3: "blue", 4: "purple", 5: "gold"}
SPEED = 5             # the game's id for the speed stat
UNITS_ONLY = "137438953472"   # Comlink's code for "send just the unit list"


# ---------- getting the data ----------

def post(path, body, wait=0):
    """Send one request to Comlink. Keeps retrying for `wait` seconds."""
    request = urllib.request.Request(f"{COMLINK}/{path}", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
    deadline = time.time() + wait
    while True:
        try:
            with urllib.request.urlopen(request, timeout=180) as reply:
                return json.load(reply)
        except (urllib.error.URLError, OSError, ValueError) as error:
            if time.time() >= deadline:
                detail = error.read().decode(errors="replace")[:300] if hasattr(error, "read") else ""
                raise RuntimeError(f"Comlink request '{path}' failed: {error} {detail}") from error
            time.sleep(5)


def get_unit_info(meta):
    """Return {unit id: (display name, is_character)}. Falls back to ids if this fails."""
    try:
        data = post("data", {"payload": {"version": meta["latestGamedataVersion"], "devicePlatform": "Android",
                                         "includePveUnits": False, "items": UNITS_ONLY}, "enums": False}, 30)
        text = post("localization", {"unzip": True, "enums": False, "payload": {
            "id": meta["latestLocalizationBundleVersion"] + ":ENG_US"}}, 30)
        names = {}
        for content in text.values():
            if isinstance(content, str):
                for line in content.splitlines():
                    key, bar, value = line.partition("|")
                    if bar and not key.startswith("#"):
                        names[key] = value.strip()
        info = {u["baseId"]: (names.get(u.get("nameKey"), u["baseId"]), u.get("combatType") == 1)
                for u in data.get("units", [])}
        if not info:
            raise RuntimeError("the unit list came back empty")
        return info
    except (RuntimeError, KeyError, AttributeError, TypeError) as error:
        print(f"Warning: could not load character names, using game ids instead. {error}")
        return {}


def read_mod(raw):
    code = str(raw["definitionId"])          # three digits: set, dots, slot
    primary = raw["primaryStat"]["stat"]
    speed = sum(int(s["stat"]["unscaledDecimalValue"]) / 1e8 for s in raw.get("secondaryStat", [])
                if s["stat"]["unitStatId"] == SPEED)
    main_speed = int(primary["unscaledDecimalValue"]) / 1e8 if primary["unitStatId"] == SPEED else 0
    return {"id": raw["id"], "set": int(code[0]), "dots": int(code[1]), "slot": int(code[2]),
            "level": raw["level"], "tier": raw["tier"], "primary": primary["unitStatId"],
            "speed": round(speed), "total_speed": round(speed + main_speed)}


def read_roster(player, info):
    roster = []
    for unit in player.get("rosterUnit", []):
        base = unit["definitionId"].split(":")[0]
        mods = [read_mod(m) for m in unit.get("equippedStatMod") or []]
        relic = (unit.get("relic") or {}).get("currentTier")
        name, is_character = info.get(base, (base, bool(mods or relic)))
        if is_character:
            roster.append({"id": base, "name": name, "gear": unit.get("currentTier", 0),
                           "relic": max(0, (relic or 0) - 2), "level": unit.get("currentLevel", 0),
                           "mods": {m["slot"]: m for m in mods}})
    return roster


# ---------- the rules ----------

def match_names(wanted, roster):
    found, missing = set(), []
    for text in wanted:
        hit = [c["id"] for c in roster if text.strip().lower() in (c["name"].lower(), c["id"].lower())]
        found.update(hit)
        if not hit:
            missing.append(text)
    return found, missing


def pick_mains(roster, settings):
    chosen, missing = match_names(settings["main_characters"], roster)
    if settings["main_characters"]:
        return chosen, missing
    ranked = sorted(roster, key=lambda c: (c["relic"], c["gear"], sum(m["total_speed"] for m in c["mods"].values())),
                    reverse=True)
    return {c["id"] for c in ranked[:settings["auto_main_count"]] if c["level"] >= 50}, []


def spare_in_set(mods, mod):
    """True if removing this mod would not break a finished set."""
    count = sum(m["set"] == mod["set"] for m in mods.values())
    return count % SET_SIZE.get(mod["set"], 2) != 0


def find_moves(roster, mains, locked, settings):
    """Pair fast mods on side characters with slower slots on main characters, biggest gain first."""
    loadout = {c["id"]: dict(c["mods"]) for c in roster}
    options = []
    for giver in roster:
        if giver["id"] in mains or giver["id"] in locked:
            continue
        for mod in giver["mods"].values():
            if mod["total_speed"] < settings["fast_mod_speed"] or mod["dots"] < 5:
                continue
            for taker in roster:
                if taker["id"] not in mains or taker["id"] in locked:
                    continue
                old = taker["mods"].get(mod["slot"])
                gain = mod["total_speed"] - (old["total_speed"] if old else 0)
                same_primary = old is None or old["primary"] == mod["primary"] or mod["primary"] == SPEED
                if gain >= settings["minimum_speed_gain"] and same_primary:
                    options.append((gain, taker["relic"], giver, taker, mod, old))
    options.sort(key=lambda o: (-o[0], -o[1], o[2]["name"], o[3]["name"]))
    moves, used_mods, filled = [], set(), set()
    for gain, _, giver, taker, mod, old in options:
        slot = (taker["id"], mod["slot"])
        if mod["id"] in used_mods or slot in filled:
            continue
        current = loadout[taker["id"]]
        if old and old["set"] != mod["set"] and not spare_in_set(current, old):
            continue
        used_mods.add(mod["id"])
        filled.add(slot)
        current[mod["slot"]] = mod
        moves.append({"gain": gain, "from": giver["name"], "to": taker["name"], "mod": mod, "old": old})
        if len(moves) == settings["moves_per_week"]:
            break
    return moves


def describe(mod):
    color = COLORS.get(mod["tier"], "")
    if mod["primary"] == SPEED:
        speed = "speed arrow"
    else:
        speed = f"+{mod['speed']} speed" if mod["speed"] else "no speed"
    return f"{mod['dots']}-dot {color} {SETS.get(mod['set'], '?')} {SLOTS.get(mod['slot'], '?')} ({speed})"


# ---------- the report ----------

def table(headers, rows):
    if not rows:
        return ["Nothing this week.", ""]
    clean = lambda cell: str(cell).replace("|", "/")
    return ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers),
            *["| " + " | ".join(map(clean, row)) + " |" for row in rows], ""]


def build_report(player, roster, mains, missing, locked, settings, previous, counts):
    main_list = sorted((c for c in roster if c["id"] in mains), key=lambda c: (-c["relic"], c["name"]))
    moves = find_moves(roster, mains, locked, settings)
    fixes, upgrades, weak = [], [], []
    for c in main_list:
        empty = [SLOTS[s] for s in SLOTS if s not in c["mods"]]
        if empty:
            fixes.append((c["name"], "Empty: " + ", ".join(empty)))
        low = [SLOTS[m["slot"]] for m in c["mods"].values() if m["level"] < 15]
        if low:
            fixes.append((c["name"], "Below level 15: " + ", ".join(low)))
        sets = Counter(m["set"] for m in c["mods"].values())
        if not empty and sum(n // SET_SIZE.get(s, 2) * SET_SIZE.get(s, 2) for s, n in sets.items()) < 6:
            fixes.append((c["name"], "Set bonus incomplete: " + ", ".join(f"{n} {SETS.get(s, '?')}" for s, n in sets.items())))
        for m in c["mods"].values():
            if m["dots"] == 5 and m["level"] == 15:
                if m["tier"] == 5 and m["speed"] >= settings["fast_mod_speed"]:
                    upgrades.append((m["speed"], c["name"], describe(m), "Slice to 6 dots"))
                elif m["tier"] < 5 and m["speed"] >= settings["decent_mod_speed"]:
                    upgrades.append((m["speed"], c["name"], describe(m), "Slice up a color"))
            if m["total_speed"] == 0 and m["dots"] < 6:
                weak.append((c["name"], describe(m)))
    upgrades.sort(key=lambda u: -u[0])

    lines = [f"# Mod check for {player.get('name', 'player')}", "",
             f"Updated {datetime.now(timezone.utc):%B %d, %Y}. Equipped mods only: the game doesn't share your loose mods.", ""]
    if missing:
        lines += [f"**Name not found, check the spelling in settings.json:** {', '.join(missing)}", ""]
    if not settings["main_characters"]:
        lines += [f"**Main characters are a guess:** your {len(mains)} highest by relic level. "
                  "List your real teams in settings.json for better advice.", ""]
    lines += ["## Speed mods you have equipped", ""]
    lines += table(["Speed bonus", "Now", "Change since last check"],
                   [(f"{k}+", v, f"{v - previous[k]:+d}" if k in previous else "first check") for k, v in counts.items()])
    lines += [f"## Top {settings['moves_per_week']} mod moves", "",
              "Each keeps finished sets on the receiving character intact. Moving mods costs credits, so start at the top.", ""]
    lines += table(["Speed gained", "Move this mod", "From", "To", "Replaces"],
                   [(f"+{m['gain']}", describe(m["mod"]), m["from"], m["to"],
                     describe(m["old"]) if m["old"] else "empty slot") for m in moves])
    lines += ["## Quick fixes on main characters", ""] + table(["Character", "Problem"], fixes[:20])
    lines += ["## Best mods to upgrade", ""] + table(["Speed", "On", "Mod", "Do this"], upgrades[:10])
    lines += ["## Mods with no speed on main characters", "",
              "Replace these when you can. Some tanks and special builds are fine without speed.", ""]
    lines += table(["Character", "Mod"], weak[:20])
    lines += ["<details><summary>Characters treated as main</summary>", "",
              ", ".join(c["name"] for c in main_list), "", "</details>", ""]
    return "\n".join(lines)


def load(path, default):
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return default


def main():
    try:
        settings = load("settings.json", None)
    except ValueError as error:
        sys.exit(f"settings.json has a typo (often a missing comma or quote): {error}")
    if settings is None:
        sys.exit("settings.json is missing.")
    ally_code = "".join(ch for ch in str(settings["ally_code"]) if ch.isdigit())
    if len(ally_code) != 9:
        sys.exit("ally_code in settings.json should have 9 digits.")

    meta = post("metadata", {"payload": {}, "enums": False}, wait=120)
    player = post("player", {"payload": {"allyCode": ally_code}, "enums": False}, wait=30)
    roster = read_roster(player, get_unit_info(meta))
    if not any(c["mods"] for c in roster):
        sys.exit("No equipped mods came back, so the old report was left alone.")

    mains, missing = pick_mains(roster, settings)
    locked, missing_locked = match_names(settings["never_touch"], roster)
    speeds = [m["speed"] for c in roster for m in c["mods"].values()]
    counts = {str(n): sum(s >= n for s in speeds) for n in (10, 15, 20, 25)}
    history = load("history.json", [])
    previous = history[-1]["counts"] if history else {}
    report = build_report(player, roster, mains, missing + missing_locked, locked, settings, previous, counts)

    history.append({"date": f"{datetime.now(timezone.utc):%Y-%m-%d}", "counts": counts})
    with open("REPORT.md", "w", encoding="utf-8") as file:
        file.write(report)
    with open("history.json", "w", encoding="utf-8") as file:
        json.dump(history[-104:], file, indent=1)
    with open("roster.json", "w", encoding="utf-8") as file:
        json.dump([{**c, "mods": list(c["mods"].values())} for c in roster], file, indent=1)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(report)
    print(f"Done: {len(roster)} characters, {len(speeds)} mods checked. Open REPORT.md.")


if __name__ == "__main__":
    main()
