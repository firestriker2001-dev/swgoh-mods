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
COLORS = {1: "E", 2: "D", 3: "C", 4: "B", 5: "A"}   # tier letters, as shown in the game
STAT_NAMES = {5: "Speed", 16: "Critical Damage", 17: "Potency", 18: "Tenacity", 48: "Offense", 49: "Defense",
              52: "Accuracy", 53: "Critical Chance", 54: "Critical Avoidance", 55: "Health", 56: "Protection"}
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


def read_wants(data, roster, also_fine_sets=None):
    """Return {character id: {"sets": {set number: how many}, "stats": {slot number: [main stats]}}} from main_stats.json.

    also_fine_sets in settings.json can list another setup you chose for a character, such as
    "Finn": ["Potency", "Potency", "Potency"]. That setup then replaces the most popular one.
    """
    chosen = {name.lower(): sets for name, sets in (also_fine_sets or {}).items()}
    ids = {c["name"].lower(): c["id"] for c in roster}
    set_numbers = {name: number for number, name in SETS.items()}
    wants = {}
    for name, info in data.get("characters", {}).items():
        if name.lower() in ids and info.get("Sets"):
            sets = Counter()
            for label in chosen.get(name.lower(), info["Sets"]):
                sets[set_numbers[label]] += SET_SIZE[set_numbers[label]]
            wants[ids[name.lower()]] = {"sets": dict(sets), "stats": {n: info[SLOTS[n]] for n in SLOTS if SLOTS[n] in info}}
    return wants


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


def read_squads(settings, roster):
    """Return (squads, missing names). Top squads get priority 1, the others 2."""
    squads, missing = [], []
    for priority, group in ((1, "top_squads"), (2, "other_squads")):
        for name, members in settings.get(group, {}).items():
            ids = []
            for member in members:
                found, not_found = match_names([member], roster)
                ids += sorted(found)
                missing += not_found
            squads.append({"name": name, "priority": priority, "ids": ids})
    return squads, missing


def spare_in_set(mods, mod):
    """True if removing this mod would not break a finished set."""
    count = sum(m["set"] == mod["set"] for m in mods.values())
    return count % SET_SIZE.get(mod["set"], 2) != 0


def read_main_stats(data, roster, also_fine=None):
    """Return {(character id, slot number): [good main stats]} from main_stats.json,
    plus your own exceptions from also_fine in settings.json."""
    ids = {c["name"].lower(): c["id"] for c in roster}
    slot_numbers = {name: number for number, name in SLOTS.items()}
    good = {(ids[name.lower()], slot_numbers[slot]): list(stats)
            for name, slots in data.get("characters", {}).items() if name.lower() in ids
            for slot, stats in slots.items() if slot in slot_numbers}
    for name, slots in (also_fine or {}).items():
        for slot, stats in slots.items():
            key = (ids.get(name.lower()), slot_numbers.get(slot))
            if key in good:
                good[key] += stats
    return good


def find_wrong_stats(roster, main_list, priority, squad_of, locked, good_stats, moves):
    """List squad mods whose main stat top players rarely use, with a swap when one is available.

    Speed arrows are never listed: they're a safe choice while you look for a better arrow.
    """
    used_mods = {move["mod"]["id"] for move in moves}
    already_fixed = {(move["to_id"], move["mod"]["slot"]) for move in moves}
    spares = [(c["name"], m) for c in roster if c["id"] not in priority and c["id"] not in locked
              for m in c["mods"].values() if m["dots"] >= 5 and m["id"] not in used_mods]
    taken, rows = set(), []
    for c in main_list:
        for slot, mod in sorted(c["mods"].items()):
            good = good_stats.get((c["id"], slot))
            have = STAT_NAMES.get(mod["primary"], "?")
            if not good or have in good or mod["primary"] == SPEED or (c["id"], slot) in already_fixed:
                continue
            fits = [(m["total_speed"], name, m) for name, m in spares
                    if m["slot"] == slot and m["set"] == mod["set"] and m["id"] not in taken
                    and STAT_NAMES.get(m["primary"]) in good and m["total_speed"] >= mod["total_speed"]]
            swap = "no close match equipped, check your spares"
            if fits:
                _, name, best = max(fits, key=lambda f: (f[0], f[1]))
                taken.add(best["id"])
                swap = f"{describe(best)} from {name}"
            rows.append((c["name"], ("⭐ " if priority[c["id"]] == 1 else "") + squad_of[c["id"]],
                         SLOTS[slot], have, " or ".join(good), swap, bool(fits)))
    return sorted(rows, key=lambda r: (not r[1].startswith("⭐"), not r[6]))


def find_moves(roster, priority, locked, settings, good_stats):
    """Pair fast mods on characters outside your squads with slower slots inside them.

    `priority` is {character id: 1 or 2}. Up to half the list goes to top squads, which
    also get first pick of the mods. The other squads fill the rest.
    """
    loadout = {c["id"]: dict(c["mods"]) for c in roster}
    options = []
    for giver in roster:
        if giver["id"] in priority or giver["id"] in locked:
            continue
        for mod in giver["mods"].values():
            if mod["total_speed"] < settings["fast_mod_speed"] or mod["dots"] < 5:
                continue
            for taker in roster:
                if taker["id"] not in priority or taker["id"] in locked:
                    continue
                old = taker["mods"].get(mod["slot"])
                gain = mod["total_speed"] - (old["total_speed"] if old else 0)
                good = good_stats.get((taker["id"], mod["slot"]))
                if good:        # never suggest a main stat top players avoid
                    right_stat = STAT_NAMES.get(mod["primary"]) in good
                    kept = settings.get("also_fine", {}).get(taker["name"], {}).get(SLOTS[mod["slot"]], [])
                    if old and STAT_NAMES.get(old["primary"]) in kept:
                        continue
                else:
                    right_stat = old is None or old["primary"] == mod["primary"] or mod["primary"] == SPEED
                if gain >= settings["minimum_speed_gain"] and right_stat:
                    options.append((gain, taker["relic"], giver, taker, mod, old))
    options.sort(key=lambda o: (-o[0], -o[1], o[2]["name"], o[3]["name"]))

    moves, used_mods, filled = [], set(), set()
    total = settings["moves_per_week"]
    for level, limit in ((1, (total + 1) // 2), (2, total), (1, total)):
        for gain, _, giver, taker, mod, old in options:
            if len(moves) >= limit:
                break
            slot = (taker["id"], mod["slot"])
            if priority[taker["id"]] != level or mod["id"] in used_mods or slot in filled:
                continue
            current = loadout[taker["id"]]
            if old and old["set"] != mod["set"] and not spare_in_set(current, old):
                continue
            used_mods.add(mod["id"])
            filled.add(slot)
            current[mod["slot"]] = mod
            moves.append({"gain": gain, "from": giver["name"], "to": taker["name"], "to_id": taker["id"],
                          "level": level, "mod": mod, "old": old})
    return sorted(moves, key=lambda m: (m["level"], -m["gain"]))


def find_borrows(roster, priority, locked, settings, good_stats, moves, limit=5):
    """Bigger upgrades for top squads that would come from your other squads."""
    if not settings.get("borrow_speed_gain"):
        return []
    done = {(m["to_id"], m["mod"]["slot"]) for m in moves}
    options = []
    for giver in roster:
        if priority.get(giver["id"]) != 2 or giver["id"] in locked:
            continue
        for mod in giver["mods"].values():
            for taker in roster:
                old = taker["mods"].get(mod["slot"])
                if priority.get(taker["id"]) != 1 or taker["id"] in locked or (taker["id"], mod["slot"]) in done or not old:
                    continue
                gain = mod["total_speed"] - old["total_speed"]
                good = good_stats.get((taker["id"], mod["slot"]))
                if (gain >= settings["borrow_speed_gain"] and mod["set"] == old["set"] and mod["dots"] >= old["dots"]
                        and (not good or STAT_NAMES.get(mod["primary"]) in good)):
                    options.append((gain, giver["name"], taker, mod, old))
    options.sort(key=lambda o: (-o[0], o[1], o[2]["name"]))
    picks, used, filled = [], set(), set()
    for gain, giver_name, taker, mod, old in options:
        if mod["id"] in used or (taker["id"], mod["slot"]) in filled:
            continue
        used.add(mod["id"])
        filled.add((taker["id"], mod["slot"]))
        picks.append((f"+{gain}", describe(mod), giver_name, taker["name"], describe(old)))
        if len(picks) == limit:
            break
    return picks


def find_gaps(roster, wants):
    """For every empty slot on a leveled character, pick the set to look for.

    Prefers a set that the empty slots can finish. Returns {slot: {set name: [characters]}}.
    """
    gaps = {}
    for c in sorted(roster, key=lambda c: (-c["relic"], -c["gear"], c["name"])):
        if c["level"] < 85 or c["id"] not in wants:
            continue
        have = Counter(m["set"] for m in c["mods"].values())
        need = {s: n - have[s] for s, n in wants[c["id"]]["sets"].items() if n > have[s]}
        empty = [n for n in SLOTS if n not in c["mods"]]
        while empty and need:
            # how many more mods until this set's next bonus
            step = {s: (n % SET_SIZE[s]) or SET_SIZE[s] for s, n in need.items()}
            pick = min(need, key=lambda s: (step[s] > len(empty), step[s], -SET_SIZE[s]))
            finishes = step[pick] <= len(empty)
            for _ in range(min(step[pick], len(empty))):
                slot = empty.pop(0)
                stats = wants[c["id"]]["stats"].get(slot) or []
                note = "" if slot in (1, 3) or not stats else f" ({' or '.join(stats[:2]).lower()})"
                gaps.setdefault(slot, {}).setdefault(SETS[pick], []).append(c["name"] + note + (" ✓" if finishes else ""))
            need[pick] -= step[pick]
            if need[pick] <= 0:
                del need[pick]
        for slot in empty:
            gaps.setdefault(slot, {}).setdefault("Any set", []).append(c["name"])
    return gaps


def count_off_set(roster, wants):
    """Characters with six mods whose finished sets don't match what top players use or your own picks."""
    off = []
    for c in sorted(roster, key=lambda c: (-c["relic"], -c["gear"], c["name"])):
        if c["id"] in wants and len(c["mods"]) == 6:
            have = Counter(m["set"] for m in c["mods"].values())
            match = sum(min(have[s], n) for s, n in wants[c["id"]]["sets"].items())
            if match <= 2:
                want = " + ".join(f"{n} {SETS.get(s, '?')}" for s, n in wants[c["id"]]["sets"].items())
                off.append((c["name"], want))
    return off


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


def build_report(player, roster, squads, missing, locked, slow, settings, previous, counts, stats_data, wants):
    by_id = {c["id"]: c for c in roster}
    priority, squad_of = {}, {}
    for squad in squads:
        for unit_id in squad["ids"]:
            priority.setdefault(unit_id, squad["priority"])
            squad_of.setdefault(unit_id, squad["name"])
    main_list = [by_id[i] for i in priority]        # top squads come first
    good_stats = read_main_stats(stats_data, roster, settings.get("also_fine"))
    moves = find_moves(roster, priority, locked | slow, settings, good_stats)
    wrong = find_wrong_stats(roster, main_list, priority, squad_of, locked, good_stats, moves)
    fixes, upgrades, weak = [], [], []
    for c in main_list:
        empty = [SLOTS[s] for s in SLOTS if s not in c["mods"]]
        if empty:
            fixes.append((c["name"], squad_of[c["id"]], "Empty: " + ", ".join(empty)))
        low = [SLOTS[m["slot"]] for m in c["mods"].values() if m["level"] < 15]
        if low:
            fixes.append((c["name"], squad_of[c["id"]], "Below level 15: " + ", ".join(low)))
        sets = Counter(m["set"] for m in c["mods"].values())
        if not empty and sum(n // SET_SIZE.get(s, 2) * SET_SIZE.get(s, 2) for s, n in sets.items()) < 6:
            fixes.append((c["name"], squad_of[c["id"]], "Set bonus incomplete: " + ", ".join(f"{n} {SETS.get(s, '?')}" for s, n in sets.items())))
        for m in c["mods"].values():
            if m["dots"] == 5 and m["level"] == 15:
                if m["tier"] == 5 and m["speed"] >= settings["fast_mod_speed"]:
                    upgrades.append((m["speed"], c["name"], squad_of[c["id"]], describe(m), "Slice to 6 dots"))
                elif m["tier"] < 5 and m["speed"] >= settings["decent_mod_speed"]:
                    upgrades.append((m["speed"], c["name"], squad_of[c["id"]], describe(m), "Slice up a tier"))
            if m["total_speed"] == 0 and m["dots"] < 6 and c["id"] not in slow:
                weak.append((c["name"], squad_of[c["id"]], describe(m)))
    fixes.sort(key=lambda f: 0 if f[2].startswith("Empty") else 1)      # empty slots first
    top_names = {q["name"] for q in squads if q["priority"] == 1}
    upgrades.sort(key=lambda u: (u[2] not in top_names, -u[0]))         # top squads first
    slow_names = {by_id[i]["name"] for i in slow}
    speeds = []
    for squad in squads:
        members = [(sum(m["total_speed"] for m in by_id[i]["mods"].values()), by_id[i]["name"]) for i in squad["ids"]]
        if members:
            slowest = min([x for x in members if x[1] not in slow_names] or members)
            speeds.append((("⭐ " if squad["priority"] == 1 else "") + squad["name"],
                           round(sum(x[0] for x in members) / len(members)), f"{slowest[1]} (+{slowest[0]})"))

    lines = [f"# Mod check for {player.get('name', 'player')}", "",
             f"Updated {datetime.now(timezone.utc):%B %d, %Y}. Equipped mods only: the game doesn't share your loose mods.", ""]
    if missing:
        lines += [f"**Name not found, check the spelling in settings.json:** {', '.join(missing)}", ""]
    lines += ["## Speed mods you have equipped", ""]
    lines += table(["Speed bonus", "Now", "Change since last check"],
                   [(f"{k}+", v, f"{v - previous[k]:+d}" if k in previous else "first check") for k, v in counts.items()])
    lines += [f"## Top {settings['moves_per_week']} mod moves", "",
              "⭐ marks your top squads, which get first pick. Good mods only come from holding characters (anyone "
              "not in a squad), who take the old mod in return. Finished sets in your squads stay intact. "
              "Moving mods costs credits.", ""]
    lines += table(["Speed gained", "Move this mod", "From", "To", "Squad", "Old mod to hand back"],
                   [(f"+{m['gain']}", describe(m["mod"]), m["from"], m["to"],
                     ("⭐ " if m["level"] == 1 else "") + squad_of[m["to_id"]],
                     describe(m["old"]) if m["old"] else "none, use a spare") for m in moves])
    borrows = find_borrows(roster, priority, locked | slow, settings, good_stats, moves)
    if settings.get("borrow_speed_gain"):
        lines += ["## Bigger upgrades for top squads", "",
                  f"These gain {settings['borrow_speed_gain']}+ speed but come from your other squads, so that team gets slower. "
                  "Straight swaps, same set. Your call.", ""]
        lines += table(["Speed gained", "Move this mod", "From", "To", "Old mod to hand back"], borrows)
    lines += ["## Quick fixes", ""] + table(["Character", "Squad", "Problem"], fixes[:20])
    if stats_data:
        lines += ["## Wrong main stats", "",
                  f"{len(wrong)} mods in your squads have a main stat top players rarely use. Swaps keep the same set and "
                  "the same speed or better. Treat this as a guide: your own builds can differ. "
                  f"Source: {stats_data['source']}, checked {stats_data['checked']}.", ""]
        lines += table(["Character", "Squad", "Slot", "You have", "Top players use", "Possible swap"],
                       [row[:6] for row in wrong[:30]])
        if len(wrong) > 30:
            lines += [f"...and {len(wrong) - 30} more, shown as you fix these.", ""]
    lines += ["## Best mods to upgrade", ""] + table(["Speed", "On", "Squad", "Mod", "Do this"], upgrades[:10])
    lines += ["## Squad speed", "", "Speed added by mods. Characters marked slow on purpose aren't listed as the slowest.", ""]
    lines += table(["Squad", "Average", "Slowest member"], speeds)
    lines += ["## Mods with no speed", "",
              "Replace these when you can. Some tanks and special builds are fine without speed.", ""]
    lines += table(["Character", "Squad", "Mod"], weak[:20])
    if len(weak) > 20:
        lines += [f"...and {len(weak) - 20} more.", ""]
    gaps = find_gaps(roster, wants)
    total = sum(len(names) for sets in gaps.values() for names in sets.values())
    if not wants:
        lines += ["**The Kyber set list (main_stats.json) is missing or out of date,** so the next section is empty.", ""]
    lines += ["## Empty slots, by set to look for", "",
              f"{total} empty slots on characters at level 85, squads included. Sets and main stats come from top Kyber "
              "players, or from your own picks in also_fine_sets, strongest characters first. ✓ means it completes a set bonus.", ""]
    for slot in sorted(gaps, key=lambda n: -sum(map(len, gaps[n].values()))):
        lines += [f"### {SLOTS[slot]} ({sum(map(len, gaps[slot].values()))})", ""]
        for label, names in sorted(gaps[slot].items(), key=lambda g: (g[0] == "Any set", -len(g[1]))):
            lines += [f"- **{label}** ({len(names)}): " + "; ".join(names)]
        lines += [""]
    holding = [c for c in roster if c["id"] not in priority]
    off = count_off_set(holding, wants)
    lines += ["## Holding characters wearing the wrong sets", "",
              f"{len(off)} characters have six mods, but two or fewer match the sets top players use or the ones you picked in settings.json. Worth fixing only when you use them.", ""]
    lines += [f"- {name}: wants {want}" for name, want in off[:15]] + [""]
    if settings["never_touch"]:
        lines += ["**Protected, so never used in a move:** " + "; ".join(settings["never_touch"]), ""]
    if slow:
        lines += ["**Slow on purpose, so never told to add speed:** " + "; ".join(sorted(slow_names)), ""]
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
    stats_data = load("main_stats.json", {})
    try:
        wants = read_wants(stats_data, roster, settings.get("also_fine_sets"))
    except KeyError as error:
        sys.exit(f"also_fine_sets in settings.json has a set name I don't know: {error}. Use: {', '.join(SETS.values())}")
    if not any(c["mods"] for c in roster):
        sys.exit("No equipped mods came back, so the old report was left alone.")

    squads, missing = read_squads(settings, roster)
    if not any(squad["ids"] for squad in squads):
        sys.exit("No squads found. Add at least one to top_squads or other_squads in settings.json.")
    locked, missing_locked = match_names(settings["never_touch"], roster)
    slow, missing_slow = match_names(settings.get("slow_on_purpose", []), roster)
    speeds = [m["speed"] for c in roster for m in c["mods"].values()]
    counts = {str(n): sum(s >= n for s in speeds) for n in (10, 15, 20, 25)}
    history = load("history.json", [])
    today = f"{datetime.now(timezone.utc):%Y-%m-%d}"
    history = [entry for entry in history if entry["date"] != today]    # a re-run replaces today's entry
    previous = history[-1]["counts"] if history else {}
    report = build_report(player, roster, squads, missing + missing_locked + missing_slow, locked, slow, settings, previous, counts,
                          stats_data, wants)

    history.append({"date": today, "counts": counts})
    with open("REPORT.md", "w", encoding="utf-8") as file:
        file.write(report)
    with open("history.json", "w", encoding="utf-8") as file:
        json.dump(history[-104:], file, indent=1)
    with open("roster.json", "w", encoding="utf-8") as file:
        json.dump([{**c, "mods": list(c["mods"].values()), "wants": wants.get(c["id"])} for c in roster], file, indent=1)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(report)
    print(f"Done: {len(roster)} characters, {len(speeds)} mods checked. Open REPORT.md.")


if __name__ == "__main__":
    main()
