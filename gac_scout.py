"""Grand Arena scout. Saves your units and, if you give an ally code, your opponent's to gac.json.

Reads the same public data as mod_check.py and never logs in to the game.
Opponent names and ally codes are not saved.
"""
import json
import os
import sys
from datetime import datetime, timezone

from mod_check import get_unit_info, load, post, read_mod


def digits(text):
    return "".join(ch for ch in str(text) if ch.isdigit())


def read_units(player, info):
    """Return {"characters": [...], "ships": [...], "datacrons": [...]}, strongest first."""
    characters, ships = [], []
    for unit in player.get("rosterUnit", []):
        base = unit["definitionId"].split(":")[0]
        mods = [read_mod(m) for m in unit.get("equippedStatMod") or []]
        relic = max(0, ((unit.get("relic") or {}).get("currentTier") or 0) - 2)
        name, is_character = info.get(base, (base, bool(mods or unit.get("relic"))))
        entry = {"name": name, "stars": unit.get("currentRarity", 0), "level": unit.get("currentLevel", 0)}
        if is_character:
            entry.update(gear=unit.get("currentTier", 0), relic=relic, mods=len(mods),
                         mod_speed=sum(m["total_speed"] for m in mods),
                         ultimate=bool(unit.get("purchasedAbilityId")))
            characters.append(entry)
        else:
            ships.append(entry)
    characters.sort(key=lambda c: (-c["relic"], -c["gear"], -c["mod_speed"], c["name"]))
    ships.sort(key=lambda s: (-s["stars"], -s["level"], s["name"]))
    datacrons = [{"set": d.get("setId"), "abilities": [a.get("abilityId") for a in d.get("affix") or [] if a.get("abilityId")],
                  "targets": [a.get("targetRule") for a in d.get("affix") or [] if a.get("targetRule")],
                  "level": len(d.get("affix") or [])} for d in player.get("datacron") or []]
    return {"characters": characters, "ships": ships, "datacrons": sorted(datacrons, key=lambda d: -d["level"])}


def main():
    mine = digits(load("settings.json", {}).get("ally_code", ""))
    theirs = digits(os.environ.get("OPPONENT", ""))
    if len(mine) != 9:
        sys.exit("ally_code in settings.json should have 9 digits.")
    if theirs and len(theirs) != 9:
        sys.exit("The opponent's ally code should have 9 digits.")
    info = get_unit_info(post("metadata", {"payload": {}, "enums": False}, wait=120))
    result = {"date": f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC", "you": None, "opponent": None}
    for who, code in (("you", mine), ("opponent", theirs)):
        if code:
            result[who] = read_units(post("player", {"payload": {"allyCode": code}, "enums": False}, wait=30), info)
            if not result[who]["characters"]:
                sys.exit(f"No characters came back for {who}. Check the ally code.")
            print(f"{who}: {len(result[who]['characters'])} characters, {len(result[who]['ships'])} ships")
    with open("gac.json", "w", encoding="utf-8") as file:
        json.dump(result, file, indent=1, ensure_ascii=False)


if __name__ == "__main__":
    main()
