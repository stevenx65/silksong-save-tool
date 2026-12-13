#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Silksong save parser (READ-ONLY).

Decrypts Team Cherry .dat saves (BinaryFormatter header + varint +
Base64 + AES-256-ECB, key UKu52e...) and exports backpack / crests /
tools / journal as JSON + a visual HTML report. Never writes back
to the game save directory.

Localization (official EN/ZH names) is taken from the game's own
TextAssets (resources.assets_*_{EN,ZH}_*.txt, same AES key), either
from a pre-dumped loc dir or by extracting resources.assets with
UnityPy when --game-dir is given.
"""
import argparse
import base64
import glob
import html
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

KEY = b"UKu52ePUBwetZ9wNX88o54dnfKRu0T1l"
HEADER = bytes([0, 1, 0, 0, 0, 255, 255, 255, 255, 1, 0, 0, 0, 0, 0, 0, 0, 6, 1, 0, 0, 0])
FOOTER = bytes([11])
_cipher = AES.new(KEY, AES.MODE_ECB)


def _decrypt_payload(body: bytes) -> bytes:
    if not body:
        raise ValueError("empty body")
    start, ln = 0, 0
    while start < len(body) and start < 10:
        b = body[start]
        ln += (b & 0x7F) << (7 * start)
        start += 1
        if b & 0x80 == 0:
            break
    else:
        raise ValueError("bad varint length prefix")
    payload = body[start:]
    if len(payload) != ln:
        raise ValueError(f"length mismatch: header says {ln}, got {len(payload)}")
    try:
        raw = base64.b64decode(payload.strip(), validate=True)
    except Exception as e:
        raise ValueError(f"bad base64 payload: {e}") from e
    return unpad(_cipher.decrypt(raw), 16)


def decrypt_dat(path: Path) -> dict:
    data = path.read_bytes()
    if len(data) <= len(HEADER) + len(FOOTER) or data[: len(HEADER)] != HEADER or data[-len(FOOTER):] != FOOTER:
        raise ValueError(f"{path.name}: not a Silksong .dat (header/footer mismatch)")
    obj = json.loads(_decrypt_payload(data[len(HEADER):-len(FOOTER)]))
    # Restore-point saves: {data: "<base64 .dat bytes>", date, version,
    # number, identifier}; the inner payload is itself a full .dat file.
    if "data" in obj and isinstance(obj.get("data"), str):
        try:
            inner = base64.b64decode(obj["data"].strip(), validate=True)
        except Exception as e:
            raise ValueError(f"{path.name}: restore point payload is not valid base64") from e
        if len(inner) <= len(HEADER) + len(FOOTER) or inner[: len(HEADER)] != HEADER or inner[-len(FOOTER):] != FOOTER:
            raise ValueError(f"{path.name}: restore point payload is not a valid .dat")
        inner_obj = json.loads(_decrypt_payload(inner[len(HEADER):-len(FOOTER)]))
        return inner_obj.get("saveGameData", inner_obj)
    if "saveGameData" in obj:
        return obj["saveGameData"]
    return obj


def decrypt_loc_text(raw: bytes) -> str:
    return unpad(_cipher.decrypt(base64.b64decode(raw)), 16).decode("utf-8")


def norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _d(x) -> dict:
    return x if isinstance(x, dict) else {}


def _l(x) -> list:
    return x if isinstance(x, list) else []


# ---------------------------------------------------------------- loc
def load_loc_from_dump(loc_dir: Path) -> dict:
    """loc_dir holds resources.assets_{LANG}_{SHEET}.txt (encrypted)."""
    sheets = {}
    for f in glob.glob(str(loc_dir / "*.txt")):
        base = os.path.basename(f)
        m = re.search(r"_(EN|ZH)_([A-Za-z ]+)\.txt$", base)
        if not m:
            continue
        lang, sheet = m.group(1), m.group(2).strip()
        try:
            plain = decrypt_loc_text(Path(f).read_bytes())
            root = ET.fromstring(plain)
        except Exception as ex:
            print(f"WARN loc skip {base}: {ex}", file=sys.stderr)
            continue
        sheets[(lang, sheet)] = {
            e.get("name"): (e.text or "").strip()
            for e in root.findall("entry") if e.get("name")
        }
    return sheets


def load_loc_from_game(game_dir: Path) -> dict:
    import UnityPy

    assets = game_dir / "Hollow Knight Silksong_Data" / "resources.assets"
    env = UnityPy.load(str(assets))
    sheets = {}
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        try:
            d = obj.read()
            name = getattr(d, "m_Name", "")
            script = getattr(d, "m_Script", b"")
        except Exception:
            continue
        m = re.match(r"(EN|ZH)_([A-Za-z ]+)$", name or "")
        if not m or not script:
            continue
        try:
            plain = decrypt_loc_text(script if isinstance(script, bytes) else script.encode())
            root = ET.fromstring(plain)
        except Exception as ex:
            print(f"WARN loc skip {name}: {ex}", file=sys.stderr)
            continue
        sheets[(m.group(1), m.group(2).strip())] = {
            e.get("name"): (e.text or "").strip()
            for e in root.findall("entry") if e.get("name")
        }
    return sheets


def merged(sheets, lang, sheet_names):
    out = {}
    for s in sheet_names:
        out.update(sheets.get((lang, s), {}))
    return out


# ------------------------------------------------------------- catalogs
# Save-internal tool name -> localization key (Tools sheet, or UI skill).
TOOL_ALIASES = {
    "Silk Spear": "SKILL_THROW",
    "Thread Sphere": "SKILL_SPHERE",
    "Bone Necklace": "BONE_NECKLACE",
    "Rosary Magnet": "ROSARY_MAGNET",
    "Mosscreep Tool 1": "MOSSCREEP_TOOL_1",
    "Bell Bind": "BELL_BIND",
    "Weighted Anklet": "WEIGHTED_ANKLET",
    "Tri Pin": "TRI_PIN",
    "Curve Claws": "CURVE_CLAWS",
    "Dead Mans Purse": "DEAD_MANS_PURSE",
    "Multibind": "MULTIBIND",
    "Pimpilo": "PIMPILO",
    "Wallcling": "WALLCLING",
    "Quickbind": "QUICKBIND",
    "Lava Charm": "LAVA_CHARM",
    "White Ring": "WHITE_RING",
    "Silkshot": "SILKSHOT",
    "Needle Phial": "EXTRACTOR",
}

# Catalog keys that look like tools in the loc sheet but are NOT equippable
# tools (story/quest/achievement/map-reward popups living in the Bay sheet).
NON_TOOL_KEYS = {
    "DUSTPILO",  # cut from final game (replaced by Tacks), still in loc strings
    "BAY_DEFEAT_ANGEL", "BAY_DEFEAT_BLUEBLOOD", "BAY_GET_MEMENTO",
    "BAY_GET_SUB", "MAPPER_ITEM_MAP_BAYTOWN", "MAPPER_ITEM_MAP_UNDERSEA",
    "MQ_BAY_CREST", "MQ_BAY_PIRATES", "QUEST_COURIER_BAY",
    "QUEST_OBTAIN_LIGHTNING_SHIELD", "UI_MSG_SEAFARER_UPGRADE",
    "UI_MSG_TITLE_EXTRASLOT",
}

RED_EN = {
    "Straight Pin", "Threefold Pin", "Sting Shard", "Tacks", "Longpin",
    "Curveclaw", "Curvesickle", "Throwing Ring", "Pimpillo", "Dustpillo",
    "Saltpillo", "Conchcutter", "Silkshot", "Delver's Drill",
    "Cogwork Wheel", "Cogfly", "Rosary Cannon", "Voltvessels",
    "Flintslate", "Snare Setter", "Flea Brew", "Plasmium Phial",
    "Needle Phial", "Linecaster",
}
BLUE_EN = {
    "Druid's Eye", "Druid's Eyes", "Magma Bell", "Warding Bell",
    "Pollip Pouch", "Fractured Mask", "Multibinder", "Weavelight",
    "Sawtooth Circlet", "Injector Band", "Spool Extender", "Reserve Bind",
    "Claw Mirror", "Claw Mirrors", "Memory Crystal", "Snitch Pick",
    "Volt Filament", "Quick Sling", "Wreath of Purity", "Longclaw",
    "Salt Satchel", "Wispfire Lantern", "Egg of Flealia", "Pin Badge",
    "Deep Pearl",
}
YELLOW_EN = {
    "Compass", "Shard Pendant", "Magnetite Brooch", "Weighted Belt",
    "Barbed Bracelet", "Dead Bug's Purse", "Shell Satchel",
    "Magnetite Dice", "Scuttlebrace", "Ascendant's Grip",
    "Spider Strings", "Silkspeed Anklets", "Thief's Mark", "Trextant",
}
WHITE_EN = {
    "Silkspear", "Thread Storm", "Sharpdart", "Rune Rage", "Cross Stitch",
    "Pale Nails", "Needle Strike", "Sylphsong", "Clawline", "Silk Soar",
    "Swift Step", "Needolin", "Elegy of the Deep", "Beastling Call",
}


def tool_color(en_name: str) -> str:
    e = re.sub(r"[’‘ʼ`]", "'", (en_name or "")).replace("��", "'")
    if e in RED_EN:
        return "red"
    if e in BLUE_EN:
        return "blue"
    if e in YELLOW_EN:
        return "yellow"
    if e in WHITE_EN:
        return "white"
    return "unknown"


# 8 crest families. Hunter_v2 / Seafarer_v2 are EVOLVED forms of the same
# crest (separate ToolEquips entries in the save, one collectible each).
# tuple: (save id, EvolvedSaveId or "", loc key, bay loc key, en fallback)
CREST_FAMILIES = [
    ("Hunter", "Hunter_v2", "CREST_HUNTER", None, "Hunter"),
    ("Wanderer", "", "CREST_PILGRIM", None, "Wanderer"),
    ("Reaper", "", "CREST_REAPER", None, "Reaper"),
    ("Warrior", "", "CREST_WARRIOR", None, "Beast"),
    ("Witch", "", "CREST_WITCH", None, "Witch"),
    ("Architect", "", "CREST_TOOLMASTER", None, "Architect"),
    ("Shaman", "", "CREST_SPELL", None, "Shaman"),
    ("Seafarer", "Seafarer_v2", "CREST_SEAFARER", "CREST_SEAFARER", "Seafarer"),
]
CREST_FAMILY_OF = {}
for _fam, _evo, *_ in CREST_FAMILIES:
    CREST_FAMILY_OF[_fam] = _fam
    if _evo:
        CREST_FAMILY_OF[_evo] = _fam


# ------------------------------------------------------------------ wiki images
# File-title patterns verified against hollowknight.wiki (MediaWiki API):
#   crests : {Display}_Crest_File.png  (evolved: {Display}_Crest_2_File.png)
#   tools  : {Display_With_Underscores}.png
#   journal: HJ_{Display_With_Underscores}.png
_WIKI_API = "https://hollowknight.wiki/mw/api.php"
_WIKI_UA = {"User-Agent": "silksong-save-tool/1.0 (read-only local report)"}


CREST_IMG = {
    # family id -> (base file, evolved file or "")
    "Hunter": ("Hunter_Crest_1_File.png", "Hunter_Crest_2_File.png"),
    "Wanderer": ("Wanderer_Crest_File.png", ""),
    "Reaper": ("Reaper_Crest_File.png", ""),
    "Warrior": ("Beast_Crest_File.png", ""),
    "Witch": ("Witch_Crest_File.png", ""),
    "Architect": ("Architect_Crest_File.png", ""),
    "Shaman": ("Shaman_Crest_File.png", ""),
    "Seafarer": ("Seafarer_Crest_1_File.png", "Seafarer_Crest_2_File.png"),
}
OVERVIEW_FILES = {
    "rosaries": "Rosaries.png",
    "shards": "Shell_Shards.png",
    "silk": "Silk.png",
    "mask": "Mask_Shard.png",
    "spool": "Silk_Spool.png",
    "pouch": "Tool_Pouch.png",
    "flea": "Flea.png",
    "craftmetal": "Craftmetal.png",
    "vesticrest": "Vesticrest.png",
    "locket": "Memory_Locket.png",
    "journal": "Hunter's_Journal.png",
    "needle_icon": "Needle_Upgrade_Icon.png",
}
NEEDLE_FILES = {
    1: "Needle_1_Needle.png",
    2: "Needle_2_Sharpened_Needle.png",
    3: "Needle_3_Shining_Needle.png",
    4: "Needle_4_Hivesteel_Needle.png",
    5: "Needle_5_Pale_Steel_Needle.png",
}


def _wiki_title(en_name: str, kind: str, evolved: bool = False, fam: str = "") -> str:
    en_clean = re.sub(r"[’‘ʼ`]", "'", (en_name or "")).replace("��", "'")
    slug = en_clean.strip().replace(" ", "_")
    if kind == "crest":
        pair = CREST_IMG.get(fam) or CREST_IMG.get(en_name)
        if pair:
            fn = pair[1] if (evolved and pair[1]) else pair[0]
            return f"File:{fn}"
        return f"File:{slug}_Crest_{'2_' if evolved else '1_'}File.png" if evolved else f"File:{slug}_Crest_File.png"
    if kind == "journal":
        return f"File:HJ_{slug}.png"
    return f"File:{slug}.png"


def resolve_wiki_urls(titles):
    """Batch-resolve File titles to thumb URLs via MediaWiki API.

    MediaWiki normalizes underscores to spaces in returned titles, so we
    key results by pageid via the `normalized`/`redirects` echo instead of
    trusting the incoming string.
    """
    urls = {}
    titles = list(dict.fromkeys(titles))
    for i in range(0, len(titles), 40):
        batch = titles[i:i + 40]
        qs = urllib.parse.urlencode({
            "action": "query", "format": "json",
            "titles": "|".join(batch),
            "prop": "imageinfo", "iiprop": "url", "iiurlwidth": 96,
        })
        req = urllib.request.Request(f"{_WIKI_API}?{qs}", headers=_WIKI_UA)
        data = None
        last_exc = None
        for _attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.load(r)
                if isinstance(data, dict):
                    break
                last_exc = ValueError("non-dict API response")
            except Exception as ex:
                last_exc = ex
            import time as _time
            _time.sleep(1.5 * (_attempt + 1))
        if not isinstance(data, dict):
            print(f"WARN wiki batch {i // 40 + 1} skipped: {last_exc}", file=sys.stderr)
            continue
        norm_map = {}
        for n in data.get("query", {}).get("normalized", []):
            norm_map[n.get("to")] = n.get("from")
        for page in data.get("query", {}).get("pages", {}).values():
            if "missing" in page:
                continue
            title = page.get("title", "")
            ii = (page.get("imageinfo") or [{}])[0]
            url = ii.get("thumburl") or ii.get("url")
            if not url:
                continue
            orig = norm_map.get(title, title)
            urls[orig] = url
            urls[title] = url
    return urls


def _fetch_bytes(url: str, cache: Path, key: str) -> bytes | None:
    import hashlib
    digest = hashlib.sha1((key or url or "").encode("utf-8")).hexdigest()[:16]
    p = cache / f"{digest}.png"
    try:
        if p.exists() and p.stat().st_size > 100:
            blob = p.read_bytes()
            if blob.startswith(b"\x89PNG"):
                return blob
    except Exception:
        pass
    try:
        req = urllib.request.Request(url, headers=_WIKI_UA)
        with urllib.request.urlopen(req, timeout=15) as r:
            blob = r.read(2 << 20)
            if len(blob) >= (2 << 20):
                return None
    except Exception:
        return None
    if not blob or not blob.startswith(b"\x89PNG"):
        return None
    try:
        cache.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, p)
    except Exception:
        pass
    return blob


def inject_wiki_images(report: dict, cache_dir: Path | None = None) -> None:
    """Attach wiki CDN thumbnail URLs: crest['img'], tools[].img, journal[].img.

    Only files the wiki actually has get an image; missing ones stay None
    and the HTML falls back to a colored placeholder tile.
    """
    jobs = {}  # File title -> cache key
    crest_jobs = {}
    for c in report.get("crests", []):
        # family card uses initial form image; evolved form gets its own
        for f in c.get("forms", []):
            disp = c.get("en") or f.get("id", "")
            t = _wiki_title(disp, "crest", evolved=f.get("evolved", False), fam=c.get("id", ""))
            # Hunter evolved wiki file is Hunter_Crest_2_File / _3_File pair;
            # API lookup will simply miss if the guessed title is wrong.
            crest_jobs.setdefault(id(f), t)
            jobs[t] = f"crest_{f.get('id')}"
    tool_jobs = {}
    for t in report.get("tools", []):
        title = _wiki_title(t.get("en", ""), "tool")
        tool_jobs[id(t)] = title
        jobs[title] = f"tool_{t.get('key')}"
    journal_jobs = {}
    for j in report.get("journal", []):
        title = _wiki_title(j.get("en", ""), "journal")
        journal_jobs[id(j)] = title
        jobs[title] = f"journal_{j.get('key')}"
    # skill tiles in crest slots also get tool images via same titles
    for c in report.get("crests", []):
        for f in c.get("forms", []):
            for s in f.get("slots", []):
                if s.get("tool_en"):
                    title = _wiki_title(s["tool_en"], "tool")
                    jobs.setdefault(title, f"slot_{s.get('tool_internal')}")
    # extra (Vesticrest) slots + overview icons
    extra_jobs = {}
    for e in report.get("extra_slots", []):
        if e.get("tool_en"):
            title = _wiki_title(e["tool_en"], "tool")
            extra_jobs[id(e)] = title
            jobs.setdefault(title, f"extra_{e.get('tool_internal')}")
    overview_jobs = {}
    for key, fname in OVERVIEW_FILES.items():
        title = "File:" + fname
        overview_jobs[key] = title
        jobs.setdefault(title, f"ov_{key}")
    for n, fname in NEEDLE_FILES.items():
        jobs.setdefault("File:" + fname, f"ov_needle{n}")
    # backpack collectable icons (wiki silksong item sprites use display names)
    _COLL_FILE = {
        "Mossberry": "Mossberry.png", "Rosary_Set_Frayed": "Frayed_Rosary_String.png",
        "Rosary_Set_Small": "Rosary_String.png", "Rosary_Set_Medium": "Rosary_Necklace.png",
        "Rosary_Set_Large": "Heavy_Rosary_Necklace.png",
        "R Seal Chit": "Choral_Commandment.png", "Simple Key": "Simple_Key.png",
        "Pilgrim Rag": "Pilgrim_Shawl.png", "Tool Metal": "Craftmetal.png",
        "Common Spine": "Spine_Core.png", "Crest Socket Unlocker": "Memory_Locket.png",
        "Tool Pouch&Kit Inv": "Tool_Pouch.png", "R Bone Record": "Bone_Scroll.png",
        "Dresses": "Drifter's_Cloak.png", "Rock Roller Item": "Flintgem.png",
        "Shell Flower": "Pollip_Heart.png", "Crow Feather": "Ragpelt.png",
        "Silver Bellclapper": "Silver_Bell.png",
        "Silk Grub": "Silkeater.png", "Shard Pouch": "Shard_Bundle.png",
        "Great Shard": "Beast_Shard.png", "Cog Heart Pieces": "Cogheart_Pieces.png",
        "Ward Key": "White_Key.png", "Fine Pin": "Fine_Pin.png", "Pale_Oil": "Pale_Oil.png",
        "Quill": "Quill (Silksong).png", "Skull King Fragment": "Crown_Fragment.png",  # SK_FRAGMENT == Crown Fragment
    }
    coll_jobs = {}
    for c in report.get("collectables", []):
        fn = _COLL_FILE.get(c.get("name", ""))
        if fn:
            title = "File:" + fn
            coll_jobs[id(c)] = title
            jobs.setdefault(title, f"coll_{c.get('name')}")
    # quest icons: wiki groups wish art by wish type, not by quest name
    _QUEST_ICONS = {
        "Hunt": "Hunt_Quest_Icon.png", "Grand Hunt": "Grand_Hunt_Quest_Icon.png", "GrandHunt": "Grand_Hunt_Quest_Icon.png",
        "Delivery": "Delivery_Quest_Icon.png", "Gather": "Gather_Quest_Icon.png",
        "Donate": "Donate_Quest_Icon.png", "Learn": "Learn_Quest_Icon.png",
        "Might": "Might_Quest_Icon.png", "Fall": "Fall_Quest_Icon.png",
        "Finale": "Finale_Quest_Icon.png", "Gate": "Gate_Quest_Icon.png",
        "Architect": "Architect_Quest_Icon.png", "Beast": "Beast_Quest_Icon.png",
        "Conductor": "Conductor_Quest_Icon.png",
    }
    quest_jobs = {}
    for q in report.get("quests", []):
        fn = _QUEST_ICONS.get(q.get("quest_type") or "", "Gate_Quest_Icon.png")
        if fn:
            title = "File:" + fn
            quest_jobs[id(q)] = title
            jobs.setdefault(title, f"quest_{q.get('quest_type')}")
    # skill icons (Icon_SS_* sprites)
    _SKILL_FILES = {
        "hasThreadSphere": "Icon_SS_Thread_Storm.png", "hasNeedleThrow": "Icon_SS_Silkspear.png",
        "hasSilkSpecial": "Icon_SS_Sharpdart.png", "hasSilkBomb": "Icon_SS_Rune_Rage.png",
        "hasParry": "Icon_SS_Cross_Stitch.png", "hasChargeSlash": "Icon_SS_Needle_Strike_Art.png",
        "hasHarpoonDash": "Icon_SS_Clawline.png", "hasDash": "Icon_SS_Swift_Step.png",
        "hasNeedolin": "Icon_SS_Needolin.png", "hasSuperJump": "Icon_SS_Silk_Soar.png",
    }
    skill_jobs = {}
    for s in report.get("skills", []):
        fn = _SKILL_FILES.get(s.get("flag", ""))
        if fn:
            title = "File:" + fn
            skill_jobs[id(s)] = title
            jobs.setdefault(title, f"skill_{s.get('flag')}")
    if not jobs:
        return
    urls = resolve_wiki_urls(list(jobs.keys()))
    if not urls:
        return

    # External CDN URLs keep the HTML small (artifact/local preview both fine).
    # Optionally warm the local cache dir so files exist for offline use.
    if cache_dir is not None:
        def _warm(item):
            _title, url = item
            _fetch_bytes(url, cache_dir, _title)
        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(_warm, list(urls.items())))
    def _lookup(title):
        return urls.get(title) or urls.get(title.replace("_", " "))

    for c in report.get("crests", []):
        for f in c.get("forms", []):
            f["img"] = _lookup(crest_jobs.get(id(f), ""))
            for s in f.get("slots", []):
                if s.get("tool_en"):
                    s["img"] = _lookup(_wiki_title(s["tool_en"], "tool"))
    for t in report.get("tools", []):
        t["img"] = _lookup(tool_jobs.get(id(t), ""))
    for j in report.get("journal", []):
        j["img"] = _lookup(journal_jobs.get(id(j), ""))
    for e in report.get("extra_slots", []):
        e["img"] = _lookup(extra_jobs.get(id(e), ""))
    ov = {}
    for key, title in overview_jobs.items():
        ov[key] = _lookup(title)
    bp = report.get("backpack") or {}
    try:
        nidx = int(bp.get("needle_level") or 0) + 1
    except Exception:
        nidx = 1
    ov.setdefault("needle", _lookup("File:" + NEEDLE_FILES.get(min(5, max(1, nidx)), NEEDLE_FILES[1])))
    report["_overview_imgs"] = ov
    for c in report.get("collectables", []):
        c["img"] = _lookup(coll_jobs.get(id(c), ""))
    for q in report.get("quests", []):
        q["img"] = _lookup(quest_jobs.get(id(q), ""))
    for s in report.get("skills", []):
        s["img"] = _lookup(skill_jobs.get(id(s), ""))
    got = sum(1 for t in report.get("tools", []) if t.get("img"))
    got += sum(1 for j in report.get("journal", []) if j.get("img"))
    got += sum(1 for c in report.get("crests", []) for f in c.get("forms", []) if f.get("img"))
    report["_wiki_got"] = got
    report["_wiki_total"] = len(jobs)


# Save-internal quest name -> Quests-sheet key. Keys verified against
# EN/ZH Quests dump; main-line quests use MQ_*_NAME, wishes use QUEST_*.
QUEST_ALIASES = {
    "Citadel Seeker": "MQ_CITADEL_SEEKER",
    "Citadel Investigate": "MQ_CITADEL_INVESTIGATE",
    "Citadel Ascent": "MQ_CITADEL_ASCENT",
    # "Citadel Ascent Melodies" is a sub-objective record of the ascent;
    # deduped at build time instead of aliasing to the same title.
    "Grand Gate Bellshrines": "MQ_BELLSHRINES",
    "The Threadspun Town": "MQ_THREADSPUN_TOWN",
    "Save the Fleas Pre": "QUEST_FLEAS_PRE",
    "Save the Fleas": "QUEST_FLEAS",
    "Mossberry Collection Pre": "QUEST_MOSSBERRY1_PRE",
    "Mossberry Collection 1": "QUEST_MOSSBERRY1",
    "Building Materials": "QUEST_FIXER3",
    "Building Materials (Bridge)": "QUEST_FIXER3",
    "Pilgrim Rags": "QUEST_PILGRIM_RAGS",
    "Brolly Get": "QUEST_BROLLY_GET",
    "Journal": "QUEST_JOURNAL",
    "Rock Rollers": "QUEST_ROCK_ROLLERS",
    "Shiny Bell Goomba": "QUEST_SHINY_BELL_GOOMBAS",
    "Save Courier Short": "QUEST_SAVE_COURIER_SHORT",
    "Save Courier Tall": "QUEST_SAVE_COURIER_TALL",
    "Save City Merchant": "QUEST_SAVE_CITYMERCHANT",
    "A Pinsmiths Tools": "QUEST_PINSMITHTOOLS",
    "Skull King": "QUEST_SKULL_KING",
    "Crow Feathers Pre": "QUEST_CROW_PRE",
    "Crow Feathers": "QUEST_CROW",
    "Belltown House Start": "QUEST_BELL_HOUSE_START",
    "Belltown House Mid": "QUEST_BELL_HOUSE_CONT",
    "Great Gourmand": "QUEST_GOURMAND",
    "Songclave Donation 1": "QUEST_SONGCLAVE_DONATE_1",
    "Fine Pins": "QUEST_FINEPINS",
    "Beastfly Hunt": "QUEST_BEASTFLY",
}


def build_report(pd: dict, en_tools: dict, zh_tools: dict, en_ui: dict,
                 zh_ui: dict, en_journal: dict, zh_journal: dict,
                 save_name: str, en_quests: dict | None = None,
                 zh_quests: dict | None = None) -> dict:
    pd = _d(pd)
    tools_saved = {}
    for e in _l(_d(pd.get("Tools")).get("savedData")):
        e = _d(e)
        tools_saved[e.get("Name")] = _d(e.get("Data"))

    # loc key -> (en, zh)
    loc_name = {}
    for k, v in en_tools.items():
        if k.endswith("_NAME"):
            base = k[:-5]
            loc_name[base] = (v, zh_tools.get(k, ""))

    by_norm = {}
    for base, (en, zh) in loc_name.items():
        by_norm.setdefault(norm(base), base)
        by_norm.setdefault(norm(en), base)
    # UI skills live in the UI sheet as INV_NAME_SKILL_*.
    skill_loc = {}
    for k, v in en_ui.items():
        if k.startswith("INV_NAME_SKILL_"):
            base = k[len("INV_NAME_"):]
            skill_loc[base] = (v, zh_ui.get(k, ""))
            by_norm.setdefault(norm(base), base)

    def resolve_tool(save_internal: str):
        """Return dict(en, zh, color, loc_key) for a save-internal tool name."""
        if save_internal in TOOL_ALIASES:
            key = TOOL_ALIASES[save_internal]
            if key.startswith("SKILL_") and key in skill_loc:
                en, zh = skill_loc[key]
                return {"loc_key": key, "en": en, "zh": zh, "color": "white"}
            if key in loc_name:
                en, zh = loc_name[key]
                return {"loc_key": key, "en": en, "zh": zh, "color": tool_color(en)}
            # alias target missing (partial dump / renamed key): fall through to by_norm
        base = by_norm.get(norm(save_internal))
        if base and base in loc_name:
            en, zh = loc_name[base]
            return {"loc_key": base, "en": en, "zh": zh, "color": tool_color(en)}
        if base and base in skill_loc:
            en, zh = skill_loc[base]
            return {"loc_key": base, "en": en, "zh": zh, "color": "white"}
        return {"loc_key": None, "en": save_internal, "zh": "", "color": "unknown"}

    # ---- crests (visual): 8 families, Hunter_v2/Seafarer_v2 = evolved forms ----
    equips = {}
    for e in _l(_d(pd.get("ToolEquips")).get("savedData")):
        e = _d(e)
        equips[e.get("Name")] = _d(e.get("Data"))
    current_id = pd.get("CurrentCrestID", "")
    crests = []
    for fam, evo, tkey, bkey, en_fb in CREST_FAMILIES:
        en_name = zh_name = en_desc = zh_desc = ""
        if tkey:
            en_name = en_tools.get(tkey + "_NAME", "")
            zh_name = zh_tools.get(tkey + "_NAME", "")
            en_desc = en_tools.get(tkey + "_DESC", "")
            zh_desc = zh_tools.get(tkey + "_DESC", "")
        if not en_name and bkey:
            en_name = en_tools.get(bkey + "_NAME", "")
            zh_name = zh_tools.get(bkey + "_NAME", "")
            en_desc = en_tools.get(bkey + "_DESC", "")
            zh_desc = zh_tools.get(bkey + "_DESC", "")

        def slots_of(cid):
            data = equips.get(cid)
            out = []
            if data:
                for i, s in enumerate(_l(data.get("Slots"))):
                    s = _d(s)
                    tname = s.get("EquippedTool", "") or ""
                    info = resolve_tool(tname) if tname else None
                    amt = None
                    if tname and tname in tools_saved:
                        amt = tools_saved[tname].get("AmountLeft")
                    out.append({
                        "index": i,
                        "unlocked": bool(s.get("IsUnlocked", False)),
                        "tool_internal": tname,
                        "tool_en": info["en"] if info else "",
                        "tool_zh": info["zh"] if info else "",
                        "color": info["color"] if info else "empty",
                        "amount_left": amt,
                    })
            return out

        forms = []
        form_ids = [fam] + ([evo] if evo else [])
        for cid in form_ids:
            data = equips.get(cid)
            forms.append({
                "id": cid, "evolved": cid != fam,
                "owned": bool(data and data.get("IsUnlocked", False)),
                "is_current": cid == current_id,
                "slots": slots_of(cid),
            })
        fam_owned = any(f["owned"] for f in forms)
        cur_fam = CREST_FAMILY_OF.get(current_id, current_id)
        crests.append({
            "id": fam,  # family id
            "evolved_id": evo,
            "en": en_name or en_fb,
            "zh": zh_name,
            "desc_en": en_desc,
            "desc_zh": zh_desc,
            "owned": fam_owned,
            "is_current": cur_fam == fam,
            "forms": forms,
            # flat view for API compat (current form's slots)
            "slots": next((f["slots"] for f in forms if f["is_current"]),
                          forms[0]["slots"] if forms else []),
        })
    extra = []
    for e in _l(_d(pd.get("ExtraToolEquips")).get("savedData")):
        e = _d(e)
        tname = _d(e.get("Data")).get("EquippedTool", "")
        info = resolve_tool(tname) if tname else None
        extra.append({
            "name": e.get("Name"), "tool_internal": tname,
            "tool_en": info["en"] if info else "", "tool_zh": info["zh"] if info else "",
            "color": info["color"] if info else "empty",
            "unlocked": bool(_d(e.get("Data")).get("IsUnlocked", False)),
        })
    # Vesticrest yellow/blue unlocks are separate flags; Explore1 is the
    # yellow slot, Explore2 the blue slot. Derive state from the flags when
    # present, else fall back to the record's own IsUnlocked field.
    _EXTRA_SLOTS = (("Explore1", "UnlockedExtraYellowSlot", "yellow"),
                    ("Explore2", "UnlockedExtraBlueSlot", "blue"))
    _by_name = {s.get("name"): s for s in extra}
    _merged = []
    for _sname, _flag, _color in _EXTRA_SLOTS:
        _slot = _by_name.get(_sname)
        if _slot is None:
            _slot = {"name": _sname, "tool_internal": "", "tool_en": "",
                     "tool_zh": "", "color": _color, "unlocked": False}
        _fv = pd.get(_flag)
        if _fv is not None:
            _slot["unlocked"] = bool(_fv)
        elif not _slot.get("tool_internal"):
            pass  # synthesized empty slot without flag: keep locked
        _merged.append(_slot)
    for _slot in extra:
        if _slot not in _merged:
            _merged.append(_slot)
    extra = _merged

    # ---- tools catalog (owned / missing) ----
    skip_prefix = ("CREST_", "EQUIP_", "UI_", "TUT_", "LIQUID_", "PROMPT_", "USE_")
    owned_loc_keys = set()
    for internal, tdata in tools_saved.items():
        # Presence alone is not ownership: save also flags IsUnlocked.
        if not tdata.get("IsUnlocked", False):
            continue
        r = resolve_tool(internal)
        if r["loc_key"]:
            owned_loc_keys.add(norm(r["loc_key"]))
    catalog = []
    for base, (en, zh) in sorted(loc_name.items()):
        if base.startswith(skip_prefix) or base.startswith("CREST") or base in NON_TOOL_KEYS:
            continue
        owned = norm(base) in owned_loc_keys
        internal = next((k for k in tools_saved
                         if norm(resolve_tool(k)["loc_key"] or "") == norm(base)), "")
        catalog.append({
            "key": base, "en": en, "zh": zh, "color": tool_color(en),
            "owned": owned, "internal": internal,
            "amount_left": tools_saved.get(internal, {}).get("AmountLeft") if internal else None,
            "desc_en": (en_tools.get(base + "_DESC", "") or "").replace("<br>", " "),
            "desc_zh": (zh_tools.get(base + "_DESC", "") or "").replace("<br>", " "),
        })
    # skills owned (has* flags) — informational
    skill_flags = [
        ("hasThreadSphere", "SKILL_SPHERE"), ("hasNeedleThrow", "SKILL_THROW"),
        ("hasSilkSpecial", "SKILL_SILKDASH"), ("hasSilkBomb", "SKILL_SILKBOMB"),
        ("hasParry", "SKILL_PARRY"), ("hasChargeSlash", "SKILL_CHARGESLASH"),
        ("hasHarpoonDash", "SKILL_HARPOON"), ("hasDash", "SKILL_SPRINT"),
        ("hasNeedolin", "SKILL_NEEDOLIN"), ("hasSuperJump", "SKILL_ASCENT"),
    ]
    skills = []
    for flag, key in skill_flags:
        en, zh = skill_loc.get(key, ("", ""))
        skills.append({"flag": flag, "en": en, "zh": zh, "owned": bool(pd.get(flag, False))})

    # ---- journal ----
    # Save Name は旧版内部名（例 "Pilgrim 01"）。loc キー規範化で一意に拾う，
    # 表示名 EN で直接引くよりヒット率が高い。衝突時は後勝ちを避けて初回優先。
    # HasBeenSeen は「図鑑で開いた」フラグで、撃破有無とは別物。
    # 「見た」判定は HasBeenSeen OR Kills>0 にし、生フラグは別フィールドに残す。
    j_saved = {}
    for e in _l(_d(pd.get("EnemyJournalKillData")).get("list")):
        e = _d(e)
        j_saved.setdefault(norm(e.get("Name")), e)
    j_catalog = []
    for k in sorted(k for k in en_journal if k.startswith("NAME_")):
        key = k[5:]
        e = j_saved.get(norm(key))
        rec = _d((e or {}).get("Record")) if e else {}
        kills = rec.get("Kills") or 0
        j_catalog.append({
            "key": key, "en": en_journal.get(k, ""), "zh": zh_journal.get(k, ""),
            "internal": (e or {}).get("Name", "") if e else "",
            "kills": kills,
            "seen_in_journal": bool(rec.get("HasBeenSeen", False)),
            "seen": bool(rec.get("HasBeenSeen", False)) or (kills or 0) > 0,
            "in_save": e is not None,
            "desc_en": (en_journal.get("DESC_" + key, "") or "").replace("<br>", " "),
            "desc_zh": (zh_journal.get("DESC_" + key, "") or "").replace("<br>", " "),
        })

    # ---- backpack ----
    try:
        nail_level = int(pd.get("nailUpgrades") or 0)
    except (TypeError, ValueError):
        nail_level = 0
    needle_idx = nail_level + 1
    backpack = {
        "rosaries_geo": pd.get("geo"),
        "shell_shards": pd.get("ShellShards"),
        "silk": pd.get("silk"), "silk_max": pd.get("silkMax"),
        "health": pd.get("health"), "health_max": pd.get("maxHealth"),
        "needle": en_ui.get(f"INV_NAME_NAIL{needle_idx}"),
        "needle_next": en_ui.get(f"INV_NAME_NAIL{needle_idx + 1}"),
        "needle_level": nail_level,
        "needle_zh": zh_ui.get(f"INV_NAME_NAIL{needle_idx}"),
        "needle_zh_next": zh_ui.get(f"INV_NAME_NAIL{needle_idx + 1}"),
        "tool_pouch_upgrades": pd.get("ToolPouchUpgrades"),
        "tool_kit_upgrades": pd.get("ToolKitUpgrades"),
        "craftmetal_collected": bool(pd.get("CollectedToolMetal", False)),
        "craftmetal_spent": bool(pd.get("ForgeDaughterSpentToolMetal", False)),
        "heart_pieces": pd.get("heartPieces"),
        "silk_spool_parts": pd.get("silkSpoolParts"),
        "fleas_saved": sum(1 for k, v in pd.items() if k.startswith("SavedFlea_") and v is True),
        "fleas_tracked": 30,  # Egg of Flealia requires all 30; save only registers seen ones (27 here)
        "maps_owned": sum(1 for k, v in pd.items() if k.startswith("Has") and k.endswith("Map") and v is True),
        "maps_tracked": sum(1 for k in pd if k.startswith("Has") and k.endswith("Map")),
        "has_journal": bool(pd.get("hasJournal", False)),
    }

    en_quests = en_quests or {}
    zh_quests = zh_quests or {}
    quests = []
    _seen_keys = set()
    for e in _l(_d(pd.get("QuestCompletionData")).get("savedData")):
        e = _d(e)
        d = _d(e.get("Data"))
        internal = e.get("Name") or ""
        key = QUEST_ALIASES.get(internal)
        if key:
            if key in _seen_keys:
                continue
            _seen_keys.add(key)
        en_name = zh_name = ""
        if key:
            for suf in ("_NAME", "_TITLE"):
                if en_quests.get(key + suf):
                    en_name = en_quests[key + suf]
                    zh_name = zh_quests.get(key + suf, "")
                    break
        _qtype = ""
        _qdesc_en = _qdesc_zh = _qready_en = _qready_zh = _qloc_en = _qloc_zh = ""
        if key:
            if key.startswith("MQ_"):
                _mqkey = {"SEEKER": "SEEK", "INVESTIGATE": "INVESTIGATE",
                          "ASCENT": "ASCEND"}.get(key[3:], key[3:])
                _qtype = en_quests.get("MQ_TYPE_" + _mqkey, "") or "Gate"
            elif "HUNT_2" in key:
                _qtype = "Grand Hunt"
            elif "HUNT" in key:
                _qtype = "Hunt"
            elif "GATHER" in key or "MOSSBERRY" in key or "FLEAS" in key or "FIXER" in key or "PILGRIM_RAGS" in key or "BROLLY" in key or "ROCK_ROLLERS" in key or "BELL_GOOMBA" in key or "CROW" in key or "PINSMITH" in key or "FINEPIN" in key or "GOURMAND" in key or "BELL_HOUSE" in key:
                _qtype = "Gather"
            elif "DONATE" in key or "DONATION" in key:
                _qtype = "Donate"
            elif "COURIER" in key or "DELIVER" in key or "SAVE_COURIER" in key:
                _qtype = "Delivery"
            elif "JOURNAL" in key or "MELODY" in key:
                _qtype = "Learn"
            elif "SKULL" in key or "BEAST" in key or "SLAY" in key:
                _qtype = "Hunt"
            elif "SPRINT" in key:
                _qtype = "Sprint"
            elif "STEELSENTINEL" in key:
                _qtype = "Steel"
            elif "HERALD" in key:
                _qtype = "Witness"
            elif "WAYFARER" in key:
                _qtype = "Wayfarer"
            elif "BLACKTHREAD" in key or "CLAIM" in key:
                _qtype = "Claim"
            _qdesc_en = (en_quests.get(key + "_DESC_INV", "") or en_quests.get(key + "_DESC", "") or en_quests.get(key + "_INV_DESC", "") or "").replace("<br>", " ")
            _qdesc_zh = (zh_quests.get(key + "_DESC_INV", "") or zh_quests.get(key + "_DESC", "") or zh_quests.get(key + "_INV_DESC", "") or "").replace("<br>", " ")
            _qready_en = (en_quests.get(key + "_DESC_READY", "") or "").replace("<br>", " ")
            _qready_zh = (zh_quests.get(key + "_DESC_READY", "") or "").replace("<br>", " ")
            _qloc_en = en_quests.get(key + "_LOC", "")
            _qloc_zh = zh_quests.get(key + "_LOC", "")
        quests.append({
            "name": internal, "en": en_name or internal, "zh": zh_name,
            "key": key or "",
            "quest_type": _qtype,
            "desc_en": _qdesc_en, "desc_zh": _qdesc_zh,
            "ready_en": _qready_en, "ready_zh": _qready_zh,
            "loc_en": _qloc_en, "loc_zh": _qloc_zh,
            "is_completed": bool(d.get("IsCompleted")),
            "was_completed": bool(d.get("WasEverCompleted")),
            "is_accepted": bool(d.get("IsAccepted")),
            "completed_count": d.get("CompletedCount", 0),
        })

    # ---- inventory collectables (backpack grid) ----
    _COLLECTABLE_ZH = {
        "Mossberry": ("苔莓", "Mossberry"), "Rosary_Set_Frayed": ("磨损念珠串", "Frayed Rosary String"),
        "Rosary_Set_Small": ("念珠串", "Rosary String"), "Rosary_Set_Medium": ("念珠项链", "Rosary Necklace"),
        "Rosary_Set_Large": ("重型念珠项链", "Heavy Rosary Necklace"),
        "Quill": ("羽毛笔", "Quill"), "R Seal Chit": ("印章筹码", "Seal Chit"),
        "Simple Key": ("简易钥匙", "Simple Key"), "Pilgrim Rag": ("朝圣者布片", "Pilgrim Shawl"),
        "Tool Metal": ("工艺金属", "Craftmetal"), "Common Spine": ("脊髓核心", "Spine Core"),
        "Crest Socket Unlocker": ("记忆锁", "Memory Locket"),
        "Tool Pouch&Kit Inv": ("工具袋与制作包", "Tool Pouch & Crafting Kit"),
        "R Bone Record": ("骨卷轴", "Bone Scroll"), "Dresses": ("衣装", "Dresses"),
        "Rock Roller Item": ("燧石宝石", "Flintgem"), "Shell Flower": ("花心", "Pollip Heart"),
        "Crow Feather": ("布羽皮", "Ragpelt"), "Silver Bellclapper": ("银铃舌", "Silver Bell"),
        "Skull King Fragment": ("王冠碎片", "Crown Fragment"),
        "Silk Grub": ("丝蚕", "Silkeater"), "Shard Pouch": ("碎片包", "Shard Bundle"),
        "Great Shard": ("巨兽碎片", "Beast Shard"), "Cog Heart Pieces": ("齿轮心脏碎片", "Cogheart Pieces"),
        "Ward Key": ("白色钥匙", "White Key"), "Fine Pin": ("精良针", "Fine Pin"),
        "Pale_Oil": ("苍白油", "Pale Oil"),
    }
    _COLL_DESC_KEY = {
        "Mossberry": "MOSSBERRY", "Rosary_Set_Frayed": "COIN_SET_F",
        "Rosary_Set_Small": "COIN_SET_S", "Rosary_Set_Medium": "COIN_SET_M",
        "Rosary_Set_Large": "COIN_SET_L",
        "Quill": "QUILL", "Simple Key": "TOKEN_FAITH", "Pilgrim Rag": "PILGRIM_RAGS_ITEM",
        "Tool Metal": "TOOL_METAL", "Common Spine": "SPINE",
        "Crest Socket Unlocker": "CREST_SOCKET", "Tool Pouch&Kit Inv": "POUCHANDTOOLKIT",
        "R Bone Record": "R_BONE_RECORD", "Dresses": "DRESS_REG",
        "Rock Roller Item": "ROCK_ROLLER_ITEM", "Shell Flower": "SHELL_FLOWER",
        "Crow Feather": "CROW_FEATHER", "Silver Bellclapper": "BELLCLAPPER_ITEM",
        "Skull King Fragment": "SK_FRAGMENT", "Silk Grub": "SILK_GRUB",
        "Shard Pouch": "SHARD_POUCH", "Great Shard": "GREAT_SHARD",
        "Cog Heart Pieces": "COG_HEART_PIECES", "Ward Key": "WARD_KEY",
        "Fine Pin": "FINEPIN", "Pale_Oil": "PALE_OIL", "R Seal Chit": "R_SEAL_CHIT",
    }
    collectables = []
    for e in _l(_d(pd.get("Collectables")).get("savedData")):
        e = _d(e)
        _n = e.get("Name") or ""
        _d2 = _d(e.get("Data"))
        _zh, _en = _COLLECTABLE_ZH.get(_n, ("", _n.replace("_", " ")))
        _dk = _COLL_DESC_KEY.get(_n, "")
        _desc_en = (en_ui.get("INV_DESC_" + _dk, "") if _dk else "").replace("<br>", " ")
        _desc_zh = (zh_ui.get("INV_DESC_" + _dk, "") if _dk else "").replace("<br>", " ")
        try:
            _amt = int(_d2.get("Amount") or 0)
        except Exception:
            _amt = 0
        try:
            _maskv = int(_d2.get("IsSeenMask") or 0)
        except Exception:
            _maskv = 0
        collectables.append({
            "name": _n, "zh": _zh, "en": _en,
            "amount": _amt,
            "seen_mask": _maskv,
            "seen": _maskv != 0,
            "desc_en": _desc_en, "desc_zh": _desc_zh,
        })
    collectables.sort(key=lambda c: (0 if (c["amount"] or c["seen"]) else 1,
                                     c["zh"] or c["en"] or c["name"]))

    return {
        "save": save_name, "version": pd.get("version"), "date": pd.get("date"),
        "play_time_seconds": pd.get("playTime"),
        "completion_percentage": pd.get("completionPercentage"),
        "current_crest": current_id, "previous_crest": pd.get("PreviousCrestID"),
        "backpack": backpack, "collectables": collectables,
        "crests": crests, "extra_slots": extra,
        "tools": catalog, "skills": skills, "journal": j_catalog, "quests": quests,
    }


# ---------------------------------------------------------------- html
def esc(x):
    return html.escape("" if x is None else str(x), quote=True)


def _img_tag(img, cls=""):
    if img:
        return (f'<img class="{esc(cls)}" src="{esc(img)}" loading="lazy" alt="" '
                f'onerror="this.classList.add(\'ph\',\'{esc(cls)}-ph\');this.removeAttribute(\'src\')">')
    return f'<span class="ph {esc(cls)}-ph"></span>' if cls else ""


def render_html(r: dict) -> str:
    r = {**r}
    for _k in ("tools", "journal", "quests", "crests", "extra_slots"):
        r.setdefault(_k, [])
    bp = r.get("backpack", {})
    ov = r.get("_overview_imgs") or {}
    pt = r.get("play_time_seconds") or 0
    play = f"{int(pt // 3600)}h {int(pt % 3600 // 60)}m"

    # overview (tab 1): completion + key resources with icons
    crests_owned = sum(1 for c in r.get("crests", []) if c.get("owned"))
    crests_total = len(r.get("crests", [])) or 8
    tools_owned = sum(1 for t in r.get("tools", []) if t.get("owned"))
    tools_total = len(r.get("tools", []))
    j_all = r.get("journal", [])
    j_seen = sum(1 for x in j_all if x.get("seen"))
    j_pct = round(100 * j_seen / len(j_all)) if j_all else 0
    quests = r.get("quests", [])
    q_done = sum(1 for q in quests if q.get("is_completed"))

    def _v(x):
        return "—" if x is None else x

    def ov_row(key, label, value, sub=""):
        img = _img_tag(ov.get(key), "ov-row-img")
        s = f'<div class="ov-sub">{esc(sub)}</div>' if sub else ""
        return (f'<div class="ov-row">{img}<span class="ov-label">{esc(label)}</span>'
                f'<div style="text-align:right"><div class="ov-val">{esc(_v(value))}</div>{s}</div></div>')

    # --- inventory screen layout (mirrors in-game backpack) ---
    _curr_crest = next((c for c in r.get("crests", []) if c.get("is_current")), None)
    _curr_form = None
    if _curr_crest:
        _curr_form = next((f for f in _curr_crest.get("forms", []) if f.get("is_current")),
                          (_curr_crest.get("forms") or [None])[0])
    _crest_img_url = ((_curr_form or {}).get("img") if _curr_form else "") or ""
    _needle_url = ov.get("needle") or ""
    _mask_url = ov.get("mask") or ""
    _ros_url = ov.get("rosaries") or ""
    _shard_url = ov.get("shards") or ""
    try:
        _hp = int(bp.get("health") or 0)
        _hpmax = int(bp.get("health_max") or 0)
    except Exception:
        _hp = _hpmax = 0
    _silk_unit_url = ov.get("silk") or ""
    _masks_row = "".join(
        (f'<img class="inv-mask-img" src="{esc(_mask_url)}" alt="">' if _mask_url else '<span class="inv-mask ph"></span>')
        if i < _hp else
        (f'<img class="inv-mask-img off" src="{esc(_mask_url)}" alt="">' if _mask_url else '<span class="inv-mask ph off"></span>')
        for i in range(min(16, max(0, _hpmax))))
    _next_needle = bp.get("needle_zh_next") or bp.get("needle_next") or ""
    _needle_tip = f"{bp.get('needle_zh') or bp.get('needle') or ''} L{bp.get('needle_level') or 0}" + (f" · 下一级 {_next_needle}" if _next_needle else "")
    _mask_tip = f"生命 {_hp}/{_hpmax}"
    _crest_tip = f"{(_curr_crest or {}).get('zh') or (_curr_crest or {}).get('en') or r.get('current_crest') or ''} · {(_curr_form or {}).get('id', '')}"
    _left_html = (
        f'<div class="inv-left">'
        f'<div class="inv-pane-title">物品栏</div>'
        f'<div class="inv-needle-col">'
        f'<div class="inv-slot-big" title="{esc(_needle_tip)}">{_img_tag(_needle_url, "inv-needle-img")}</div>'
        f'<div class="inv-masks" title="{esc(_mask_tip)}">{_masks_row}</div>'
        f'<div class="inv-crest-wheel" title="{esc(_crest_tip)}">{_img_tag(_crest_img_url, "inv-crest-img")}'
        f'<div class="inv-crest-name">{esc((_curr_crest or {}).get("zh") or (_curr_crest or {}).get("en") or r.get("current_crest") or "")}</div></div>'
        f'<div class="inv-currencies">'
        f'<div class="inv-cur" title="念珠 Rosaries · {esc(_v(bp.get("rosaries_geo")))}">{_img_tag(_ros_url, "inv-cur-img")}<span class="inv-cur-v">{esc(_v(bp.get("rosaries_geo")))}</span></div>'
        f'<div class="inv-cur" title="贝壳碎片 Shell Shards · {esc(_v(bp.get("shell_shards")))} / {esc(_v(800 if (bp.get("tool_pouch_upgrades") or 0) >= 2 else 600))}">{_img_tag(_shard_url, "inv-cur-img")}<span class="inv-cur-v">{esc(_v(bp.get("shell_shards")))} / {esc(_v(800 if (bp.get("tool_pouch_upgrades") or 0) >= 2 else 600))}</span></div>'
        f'<div class="inv-cur" title="丝 Silk · {esc(_v(bp.get("silk")))} / {esc(_v(bp.get("silk_max")))}">{_img_tag(_silk_unit_url, "inv-cur-img")}<span class="inv-cur-v">{esc(_v(bp.get("silk")))} / {esc(_v(bp.get("silk_max")))}</span></div>'
        f'</div></div></div>')
    _mid_cells = []
    _coll_list = r.get("collectables", [])
    _first_idx = next((i for i, c in enumerate(_coll_list) if (c.get("amount") or 0) > 0 or c.get("seen")), 0 if _coll_list else -1)
    for _idx, c in enumerate(_coll_list):
        _amt = c.get("amount") or 0
        _badge = f'<span class="inv-count">{esc(_amt)}</span>' if _amt else ""
        _cls = "inv-cell" + ("" if (_amt or c.get("seen")) else " empty") + (" sel" if _idx == _first_idx else "")
        _mid_cells.append(
            f'<div class="{_cls}" data-coll="{_idx}" title="{esc(c.get("zh") or c.get("en"))}">{_img_tag(c.get("img"), "inv-cell-img")}{_badge}</div>')
    _mid_html = f'<div class="inv-mid"><div class="inv-grid">{"".join(_mid_cells)}</div></div>'
    _first = next((c for c in _coll_list if (c.get("amount") or 0) > 0 or c.get("seen")), None)
    if _first is None and _coll_list:
        _first = _coll_list[0]
    _detail_name = (_first or {}).get("zh") or (_first or {}).get("en") or ""
    _detail_en = (_first or {}).get("en") or ""
    _detail_desc = (_first or {}).get("desc_zh") or (_first or {}).get("desc_en") or ""
    if (_first or {}).get("name") == "Crest Socket Unlocker" and not _detail_desc:
        _detail_desc = "记忆锁可用于扩展纹章槽位。"
    _right_html = (
        f'<div class="inv-right"><div class="inv-detail-title" id="inv-detail-title">{esc(_detail_name)}</div>'
        f'<div class="inv-detail-en" id="inv-detail-en">{esc(_detail_en)}</div>'
        f'<div class="inv-detail-desc" id="inv-detail-desc">{esc(_detail_desc)}</div>'
        f'<div class="inv-detail-meta" id="inv-detail-meta">数量 {esc((_first or {}).get("amount", 0))}</div></div>')
    overview_html = f'<div class="inv-screen">{_left_html}{_mid_html}{_right_html}</div>'
    bar = lambda pct: f'<div class="bar"><div style="width:{min(100, max(0, pct))}%"></div></div>'
    progress_html = (
        f'<div class="prog"><div class="prog-row"><span>纹章 Crests</span><b>{crests_owned}/{crests_total}</b></div>{bar(round(100 * crests_owned / crests_total) if crests_total else 0)}'
        f'<div class="prog-row"><span>工具 Tools</span><b>{tools_owned}/{tools_total}</b></div>{bar(round(100 * tools_owned / tools_total) if tools_total else 0)}'
        f'<div class="prog-row"><span>图鉴 Journal</span><b>{j_seen}/{len(j_all)} ({j_pct}%)</b></div>{bar(j_pct)}'
        f'<div class="prog-row"><span>委托 Wishes</span><b>{q_done}/{len(quests)}</b></div>{bar(round(100 * q_done / len(quests)) if quests else 0)}'
        f'<div class="prog-row"><span>地图 Maps</span><b>{bp.get("maps_owned")}/{bp.get("maps_tracked")}</b></div>'
        f'{bar(round(100 * (bp.get("maps_owned") or 0) / (bp.get("maps_tracked") or 1)))}'
        f'</div>')

    # crest cards (8 families; evolved forms nested inside their family card)
    tool_img_by_en = {norm(t.get("en", "")): t.get("img") for t in r.get("tools", [])}

    def slot_tiles(slots):
        tiles = []
        for s in slots:
            if s["tool_internal"]:
                amt = (f'<div class="amt">剩余 {esc(s["amount_left"])}</div>'
                       if s.get("amount_left") is not None else "")
                img = s.get("img") or tool_img_by_en.get(norm(s.get("tool_en", "")))
                tiles.append(
                    f'<div class="slot slot-{esc(s["color"])}">{_img_tag(img, "slot-img")}<div class="slot-tool">{esc(s["tool_zh"] or s["tool_en"])}</div>'
                    f'<div class="slot-en">{esc(s["tool_en"] if s["tool_zh"] else s["tool_internal"])}</div>{amt}'
                    f'<div class="slot-idx">槽 {s["index"] + 1}</div></div>')
            elif s["unlocked"]:
                tiles.append(f'<div class="slot slot-empty"><div class="slot-tool dim">空槽</div>'
                             f'<div class="slot-idx">槽 {s["index"] + 1}</div></div>')
            else:
                tiles.append(f'<div class="slot slot-locked"><div class="slot-tool dim">🔒 未解锁</div>'
                             f'<div class="slot-en">Memory Locket</div>'
                             f'<div class="slot-idx">槽 {s["index"] + 1}</div></div>')
        return "".join(tiles)

    cards = []
    for c in r.get("crests", []):
        cur = ' <span class="badge cur-badge">当前</span>' if c.get("is_current") else ""
        eh = esc(c.get("zh")) + (" " if c.get("zh") else "") + esc(c.get("en"))
        form0 = (c.get("forms") or [{}])[0]
        crest_img = _img_tag(form0.get("img"), "crest-img")
        if not c.get("owned"):
            cards.append(
                f'<div class="crest missing"><div class="crest-head">{crest_img}<span class="crest-name">{eh}</span>'
                f'<span class="badge miss-badge">未获得</span></div>'
                f'<div class="crest-desc">{esc(c.get("desc_zh") or c.get("desc_en"))}</div></div>')
            continue
        form_html = ""
        for f in c.get("forms", []):
            tag = "进化" if f.get("evolved") else "初始"
            fcur = ' <span class="badge cur-badge">当前</span>' if f.get("is_current") else ""
            fimg = _img_tag(f.get("img"), "crest-img-sm")
            form_html += (f'<div class="form-tag">{fimg}{esc(f.get("id"))} · {tag}{fcur}</div>'
                          f'<div class="slots">{slot_tiles(f.get("slots", []))}</div>')
        if not form_html:
            form_html = f'<div class="slots">{slot_tiles(c.get("slots", []))}</div>'
        cards.append(
            f'<div class="crest {"current" if c.get("is_current") else ""}"><div class="crest-head">{crest_img}'
            f'<span class="crest-name">{eh}{cur}</span></div>'
            f'<div class="crest-desc">{esc(c.get("desc_zh") or c.get("desc_en"))}</div>'
            f'{form_html}</div>')

    extra_html = ""
    if r.get("extra_slots"):
        tiles = []
        for e in r["extra_slots"]:
            state = "已解锁" if e.get("unlocked") else "未解锁"
            tiles.append(
                f'<div class="tile {"owned" if e.get("unlocked") else "missing"}">'
                f'{_img_tag(e.get("img"), "tile-img")}'
                f'<div class="tile-name">{esc(e.get("tool_zh") or e.get("tool_en"))}</div>'
                f'<div class="tile-en">{esc(e.get("tool_en"))}</div>'
                f'<div class="tile-meta">{esc(e.get("name"))} · {state}</div></div>')
        vimg = _img_tag(ov.get("vesticrest"), "crest-img")
        extra_html = (f'<div class="panel"><h3>{vimg} 蜕形纹章 Vesticrest</h3>'
                      f'<div class="tiles">{"".join(tiles)}</div></div>')

    def tool_rows(color, title):
        rows = [t for t in r["tools"] if t["color"] == color]
        owned = sum(1 for t in rows if t["owned"])
        tiles = []
        for t in rows:
            desc = esc(t.get("desc_zh") or t.get("desc_en") or "")
            tip = f'{esc(t["en"])} — {desc}' if desc else esc(t["en"])
            amt = (f'<div class="amt">剩余 {esc(t["amount_left"])}</div>'
                   if t.get("amount_left") is not None else "")
            state = "✓" if t["owned"] else "—"
            tiles.append(
                f'<div class="tile {"owned" if t["owned"] else "missing"}" title="{tip}">'
                f'{_img_tag(t.get("img"), "tile-img")}'
                f'<div class="tile-name">{esc(t["zh"] or t["en"])}</div>'
                f'<div class="tile-en">{esc(t["en"])}</div>{amt}'
                f'<div class="tile-state">{state}</div></div>')
        return (f'<h3>{esc(title)} <span class="frac">{owned}/{len(rows)}</span></h3>'
                f'<div class="tiles">{"".join(tiles)}</div>')

    _white_rows = [t for t in r["tools"] if t["color"] == "white"]
    _skill_tiles = ''.join(
                      f'<div class="tile {"owned" if s.get("owned") else "missing"}">'
                      f'{_img_tag(s.get("img"), "tile-img")}'
                      f'<div class="tile-name">{esc(s.get("zh") or s.get("en"))}</div>'
                      f'<div class="tile-en">{esc(s.get("en"))}</div>'
                      f'<div class="tile-state">{"✓" if s.get("owned") else "—"}</div></div>'
                      for s in r.get("skills", []))
    if _white_rows:
        _skill_tiles = tool_rows("white", "⚪ 白色工具 (White)") + (
            ('<h3>⚪ 法术 (Skills)</h3><div class="tiles">' + _skill_tiles + '</div>') if _skill_tiles else "")
    else:
        _skill_tiles = ('<h3>⚪ 白色工具 / 法术 (White / Skills)</h3><div class="tiles">'
                        + _skill_tiles + '</div>') if _skill_tiles else ""
    tools_html = (tool_rows("red", "🔴 红色工具 (Red)") + tool_rows("blue", "🔵 蓝色工具 (Blue)")
                  + tool_rows("yellow", "🟡 黄色工具 (Yellow)") + _skill_tiles
                  + tool_rows("unknown", "颜色未分类"))
    tools_owned = sum(1 for t in r["tools"] if t["owned"])

    j = r["journal"]
    j_seen = sum(1 for x in j if x["seen"])
    j_tiles = []
    for x in j:
        desc = esc(x.get("desc_zh") or x.get("desc_en") or "")
        tip = f'{esc(x["en"])} — {desc}' if desc else esc(x["en"])
        state = "✓" if x["seen"] else "—"
        j_tiles.append(
            f'<div class="tile {"owned" if x["seen"] else "missing"}" title="{tip}">'
            f'{_img_tag(x.get("img"), "tile-img")}'
            f'<div class="tile-name">{esc(x["en"])}</div>'
            f'<div class="tile-en">{esc(x["zh"])}</div>'
            f'<div class="tile-meta">击杀 {esc(x["kills"])} · {state}</div></div>')
    j_grid = "".join(j_tiles)
    pct = round(100 * j_seen / len(j)) if j else 0

    q_tiles = []
    for _qi, q in enumerate(r.get("quests", [])):
        desc = esc(q.get("desc_zh") or q.get("desc_en") or "")
        tip = f'{esc(q.get("en") or q.get("name"))} — {desc}' if desc else esc(q.get("en") or q.get("name") or "")
        state = "✓完成" if q.get("is_completed") else ("进行中" if q.get("is_accepted") else "未接")
        en_txt = q.get("en") or q.get("name") or ""
        en_span = f'<div class="q-en">{esc(en_txt)}</div>' if en_txt and en_txt != (q.get("zh") or "") else ""
        typ = f'<div class="tile-meta">{esc(q.get("quest_type"))}</div>' if q.get("quest_type") else ""
        q_tiles.append(
            f'<div class="tile {"owned" if q.get("is_completed") else "missing"}" data-quest="{_qi}" title="{tip}">'
            f'{_img_tag(q.get("img"), "tile-img")}'
            f'<div class="tile-name">{esc(q.get("zh") or en_txt)}</div>{en_span}'
            f'{typ}<div class="tile-meta">{state} · 次数 {esc(q.get("completed_count"))}</div></div>')
    q_grid = "".join(q_tiles)
    quest_json = json.dumps(
        [{"name": q.get("name", ""), "zh": q.get("zh", ""), "en": q.get("en", ""),
          "type": q.get("quest_type", ""), "img": q.get("img") or "",
          "desc_zh": q.get("desc_zh", ""), "desc_en": q.get("desc_en", ""),
          "ready_zh": q.get("ready_zh", ""), "ready_en": q.get("ready_en", ""),
          "loc_zh": q.get("loc_zh", ""), "loc_en": q.get("loc_en", ""),
          "done": bool(q.get("is_completed")), "count": q.get("completed_count", 0)}
         for q in r.get("quests", [])],
        ensure_ascii=False).replace("</", "<\\/")

    coll_json = json.dumps(
        [{"name": c.get("name", ""), "zh": c.get("zh", ""), "en": c.get("en", ""),
          "amount": c.get("amount", 0),
          "desc_zh": c.get("desc_zh", ""), "desc_en": c.get("desc_en", "")}
         for c in r.get("collectables", [])],
        ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Silksong 存档解析 · {esc(r['save'])}</title>
<style>
:root{{--bg:#0d0b09;--panel:#1a1512;--line:#3d332a;--ink:#f0e6d4;--dim:#b3a48c;--gold:#d9a441;--silk:#e8e0cc}}
*{{box-sizing:border-box}}body{{margin:0;background:radial-gradient(1200px 600px at 50% -10%,#241c16 0%,var(--bg) 55%);color:var(--ink);font-family:"Segoe UI","Microsoft YaHei",sans-serif;line-height:1.45;font-size:13px}}
header{{padding:18px 16px 2px;text-align:center}}h1{{margin:0;font-size:22px;letter-spacing:.12em;font-weight:600}}h3{{margin:10px 0 6px;font-size:13px}}
.sub{{color:var(--dim);font-size:12px;letter-spacing:.06em}}
.sec{{padding:0 16px 6px}} .panel{{border:1px solid var(--line);border-radius:2px;padding:10px 12px;margin:10px auto;max-width:980px;background:rgba(20,16,13,.72)}}
.crests{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px;padding:6px 0}}
.crest{{background:var(--panel);border:1px solid var(--line);border-radius:2px;padding:10px}}
.crest.current{{border:2px solid var(--gold)}}
.crest.missing{{opacity:.55}} .crest-head{{display:flex;align-items:center;gap:8px}}
.crest-img{{width:36px;height:36px;object-fit:contain;flex:none}}
.crest-name{{font-weight:700;font-size:15px}} .badge{{font-size:11px;border-radius:99px;padding:1px 8px;margin-left:6px}}
.cur-badge{{background:var(--gold);color:#14110f;font-weight:700}} .miss-badge{{background:#3a332b;color:var(--dim)}}
.crest-desc{{color:var(--dim);font-size:12px;margin:4px 0 6px}}
.slots{{display:flex;flex-wrap:wrap;gap:6px}}
.slot{{width:82px;min-height:92px;border-radius:2px;border:2px solid var(--line);padding:5px;display:flex;flex-direction:column;align-items:center;text-align:center;background:#16120f}}
.slot-img{{width:40px;height:40px;object-fit:contain}}
.slot-tool{{font-weight:700;font-size:12px;line-height:1.25}} .slot-en{{color:var(--dim);font-size:10px}} .amt{{color:var(--gold);font-size:11px;font-weight:700}}
.slot-idx{{color:var(--dim);font-size:10px;margin-top:2px}} .dim{{color:var(--dim)}} .slot-empty{{border-style:dashed}}
.slot-locked{{opacity:.75}} .slot-red{{border-color:#e5533d}} .slot-blue{{border-color:#4da3ff}} .slot-yellow{{border-color:#e8c832}}
.slot-white{{border-color:#e8e8e8}} .slot-unknown{{border-color:#9a8cff}}
.ph{{display:inline-block;background:#2a251f;border-radius:2px}}
.slot-img-ph{{width:40px;height:40px}} .tile-img-ph{{width:44px;height:44px}} .crest-img-ph{{width:36px;height:36px}}
.form-tag{{font-size:11px;font-weight:700;color:var(--gold);margin:8px 0 4px}}
.form-tag .badge{{margin-left:6px}}
.legend{{padding:2px 0 6px;color:var(--dim);font-size:12px}}
.legend i{{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 3px 0 10px;border:2px solid;vertical-align:middle}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fill,minmax(108px,1fr));gap:6px}}
.tile{{background:var(--panel);border:1px solid var(--line);border-radius:2px;padding:6px;text-align:center;display:flex;flex-direction:column;align-items:center;gap:2px}}
.tile.missing{{opacity:.45}} .tile-img{{width:44px;height:44px;object-fit:contain}}
.tile-name{{font-weight:700;font-size:12px;line-height:1.25}} .tile-en{{color:var(--dim);font-size:10px}}
.tile-meta,.tile-state{{color:var(--dim);font-size:11px}} .frac{{color:var(--gold)}}
table{{border-collapse:collapse;width:100%;margin:6px 0 12px;font-size:12px}}
th,td{{border:1px solid var(--line);padding:4px 8px;text-align:left}}
th{{background:#241d17}} .q-zh{{font-weight:700}} .q-en{{color:var(--dim);font-size:11px}}
.bar{{height:6px;background:#2a211a;border-radius:99px;overflow:hidden;margin:2px 0 10px}}
.bar>div{{height:100%;background:var(--gold)}}
.tabs{{display:flex;justify-content:flex-end;gap:22px;padding:12px 22px 0;flex-wrap:wrap;max-width:1240px;margin:0 auto}}
.tab{{background:none;color:#8a7d68;border:none;padding:6px 2px;font-size:13px;letter-spacing:.14em;cursor:pointer;display:flex;flex-direction:column;align-items:center;gap:3px}}
.tab .tab-ico{{font-size:19px;line-height:1}}
.tab.active{{color:#fff;font-weight:700}}
.tab.active .tab-ico{{color:var(--gold)}}
.wrap{{max-width:1240px;margin:0 auto}}
.pane{{display:none;max-width:1240px;margin:0 auto;padding:10px 16px 20px}}
.pane.active{{display:block}}
.ov-shell{{border:1px solid #4a4038;background:#050505;border-radius:0;padding:0;overflow:hidden}}
.inv-screen{{display:grid;grid-template-columns:250px 1fr 300px;min-height:520px}}
.inv-left{{border-right:1px solid #2b231c;padding:16px 14px;display:flex;flex-direction:column}}
.inv-pane-title{{font-size:18px;letter-spacing:.2em;margin-bottom:10px}}
.inv-needle-col{{margin-top:auto}}
.inv-slot-big{{display:flex;justify-content:center;padding:8px 0}}
.inv-needle-img{{height:180px;max-width:70px;object-fit:contain}}
.inv-needle-img-ph{{width:44px;height:180px}}
.inv-masks{{display:flex;gap:6px;flex-wrap:wrap;justify-content:center;margin:10px 0}}
.inv-mask-img{{width:34px;height:34px;object-fit:contain}}
.inv-mask-img.off{{opacity:.25;filter:grayscale(1)}}
.inv-mask{{width:34px;height:34px;display:inline-block}}
.inv-crest-wheel{{display:flex;flex-direction:column;align-items:center;gap:4px;margin:8px 0}}
.inv-crest-img{{width:88px;height:88px;object-fit:contain}}
.inv-crest-img-ph{{width:88px;height:88px}}
.inv-crest-name{{color:var(--dim);font-size:12px;letter-spacing:.1em}}
.inv-currencies{{border-top:1px solid #2b231c;padding-top:10px;margin-top:6px}}
.inv-cur{{display:flex;align-items:center;gap:12px;padding:6px 2px}}
.inv-cur-img{{width:28px;height:28px;object-fit:contain}}
.inv-cur-img-ph{{width:28px;height:28px}}
.inv-cur-v{{font-size:19px}}
.inv-mid{{padding:18px 14px;border-right:1px solid #2b231c}}
.inv-grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(74px,1fr));gap:14px}}
.inv-cell{{position:relative;display:flex;flex-direction:column;align-items:center;gap:2px;padding:4px}}
.inv-cell.empty{{opacity:.28;filter:grayscale(.7)}}
.inv-cell.sel{{outline:2px solid var(--gold);outline-offset:2px}}
.inv-cell-img{{width:56px;height:56px;object-fit:contain}}
.inv-cell-img-ph{{width:56px;height:56px}}
.inv-count{{position:absolute;right:2px;bottom:0;font-size:15px;line-height:1}}
.inv-right{{padding:20px 18px}}
.inv-detail-title{{font-size:22px;text-align:center;letter-spacing:.08em}}
.inv-detail-en{{color:var(--dim);text-align:center;font-size:12px;margin-top:2px}}
.inv-detail-desc{{margin-top:16px;font-size:15px;line-height:1.7;color:#ddd2bd}}
.inv-detail-meta{{margin-top:14px;color:var(--dim);font-size:12px}}
@media (max-width:760px){{.inv-screen{{grid-template-columns:1fr}}.inv-left,.inv-mid{{border-right:none;border-bottom:1px solid #2b231c}}}}
.prog{{border:1px solid var(--line);border-radius:2px;padding:12px 14px;margin-bottom:12px;background:rgba(20,16,13,.72)}}
.prog-row{{display:flex;justify-content:space-between;font-size:13px;margin-top:4px}}
.prog-row b{{color:var(--gold)}}
.quest-scroll{{max-height:560px;overflow-y:auto;border:1px solid var(--line)}}
.quest-scroll table{{border-collapse:separate;border-spacing:0;margin:0}}
.quest-scroll thead th{{position:sticky;top:0;z-index:1;box-shadow:inset 0 -1px 0 var(--line)}}
.inv-cur{{cursor:default}} .inv-slot-big,.inv-masks,.inv-crest-wheel{{cursor:default}}
.crest-img-sm{{width:22px;height:22px;object-fit:contain;vertical-align:middle;margin-right:4px}}
.crest-img-sm-ph{{width:22px;height:22px;margin-right:4px;vertical-align:middle}}
.bg-slides{{position:fixed;inset:0;z-index:-1;overflow:hidden}}
.bg-slides img{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:center 30%;opacity:0;transition:opacity 1.6s ease}}
.bg-slides img.on{{opacity:1}}
.bg-shade{{position:fixed;inset:0;z-index:-1;background:linear-gradient(rgba(5,4,3,.85),rgba(5,4,3,.9) 55%,rgba(5,4,3,.95))}}
.quest-modal{{position:fixed;inset:0;background:rgba(0,0,0,.78);display:flex;align-items:center;justify-content:center;z-index:50}}
.quest-modal[hidden]{{display:none}}
.quest-modal-box{{position:relative;width:min(560px,92vw);max-height:86vh;overflow-y:auto;background:#0d0b09;border:1px solid #4a4038;padding:22px 24px}}
.quest-modal-close{{position:absolute;top:8px;right:10px;background:none;border:none;color:var(--dim);font-size:18px;cursor:pointer}}
.quest-modal-close:hover{{color:#fff}}
.quest-modal-head{{display:flex;gap:14px;align-items:center}}
.quest-modal-head img{{width:64px;height:64px;object-fit:contain}}
.quest-modal-title{{font-size:20px;font-weight:700}}
.quest-modal-en{{color:var(--dim);font-size:12px}}
.quest-modal-type{{color:var(--gold);font-size:12px;margin-top:2px}}
.quest-modal-sec{{margin-top:16px;color:var(--gold);font-size:12px;letter-spacing:.14em}}
.quest-modal-desc{{margin-top:6px;font-size:14px;line-height:1.7;color:#ddd2bd}}
.quest-modal-meta{{margin-top:16px;color:var(--dim);font-size:12px;border-top:1px solid #2b231c;padding-top:10px}}
[data-quest]{{cursor:pointer}}
</style></head><body>
<div class="bg-slides" id="bg-slides">
<img class="on" src="https://images.squarespace-cdn.com/content/v1/606d4bb793879d12d807d4c8/1618988252161-50HJPZWN80NSUEDGDHMT/Hornet_banner_wide-1.jpg?format=1500w" alt="" onerror="this.remove()">
<img src="https://images.squarespace-cdn.com/content/v1/606d4bb793879d12d807d4c8/1b547f53-e6f9-461e-b9df-0104e04726b5/new-bg.jpg?format=1500w" alt="" onerror="this.remove()">
<img src="https://images.squarespace-cdn.com/content/v1/606d4bb793879d12d807d4c8/a2e2e3ed-ffea-4e65-9f48-edb5cc2febb1/screen_small_01.jpg?format=1500w" alt="" onerror="this.remove()">
<img src="https://images.squarespace-cdn.com/content/v1/606d4bb793879d12d807d4c8/e76f41a7-178a-47ea-ae3b-3d5eea144783/screen_small_02.jpg?format=1500w" alt="" onerror="this.remove()">
<img src="https://images.squarespace-cdn.com/content/v1/606d4bb793879d12d807d4c8/8dffdc00-2af5-43c6-95a7-2557af733de3/screen_small_03.jpg?format=1500w" alt="" onerror="this.remove()">
</div><div class="bg-shade"></div>
<header><h1>丝之歌</h1>
<div class="sub">版本 {esc(r.get('version'))} · 日期 {esc(r.get('date'))} · 时长 {esc(play)} · 当前纹章 {esc(r.get('current_crest'))}</div></header>

<nav class="tabs">
<button class="tab active" data-tab="overview"><span class="tab-ico">✦</span>物品栏</button>
<button class="tab" data-tab="crests"><span class="tab-ico">◎</span>纹章</button>
<button class="tab" data-tab="tools"><span class="tab-ico">❖</span>工具</button>
<button class="tab" data-tab="journal"><span class="tab-ico">▤</span>图鉴</button>
<button class="tab" data-tab="quests"><span class="tab-ico">◇</span>委托</button>
</nav>

<section class="pane active" id="pane-overview">
<div class="ov-shell">{overview_html}
<div class="prog" style="margin-top:14px;margin-bottom:0;border:none;background:none;padding:0"><h3 style="margin:0 0 6px">完成度</h3>{progress_html}</div>
</div>
</section>

<section class="pane" id="pane-crests">
<div class="legend">图例:<i style="border-color:#e5533d"></i>红<i style="border-color:#4da3ff"></i>蓝<i style="border-color:#e8c832"></i>黄<i style="border-color:#e8e8e8"></i>白<i style="border-style:dashed"></i>空槽 🔒 未解锁</div>
<div class="crests">{''.join(cards)}</div>
{extra_html}
</section>
<div class="quest-modal" id="quest-modal" hidden role="dialog" aria-modal="true">
<div class="quest-modal-box">
<button type="button" class="quest-modal-close" id="quest-modal-close" title="关闭 (Esc)">✕</button>
<div class="quest-modal-head"><span id="quest-modal-img"></span><div>
<div class="quest-modal-title" id="quest-modal-title"></div>
<div class="quest-modal-en" id="quest-modal-en"></div>
<div class="quest-modal-type" id="quest-modal-type"></div></div></div>
<div class="quest-modal-sec">达成条件</div>
<div class="quest-modal-desc" id="quest-modal-desc"></div>
<div class="quest-modal-sec">交付</div>
<div class="quest-modal-desc" id="quest-modal-ready"></div>
<div class="quest-modal-sec">委托人</div>
<div class="quest-modal-desc" id="quest-modal-loc"></div>
<div class="quest-modal-meta" id="quest-modal-meta"></div>
</div></div>

<section class="pane" id="pane-tools"><div class="sec">{tools_html}</div></section>
<section class="pane" id="pane-journal"><div class="sec"><div class="tiles">{j_grid}</div></div></section>
<section class="pane" id="pane-quests"><div class="sec quest-scroll"><div class="tiles">{q_grid}</div></div></section>
<noscript><style>.pane{{display:block!important}}.tabs{{display:none}}</style></noscript>

<script>
(function initBg() {{
  var i = 0;
  setInterval(function() {{
    var imgs = document.querySelectorAll('#bg-slides img');
    if (imgs.length < 2) return;
    imgs[i % imgs.length].classList.remove('on');
    i = (i + 1) % imgs.length;
    imgs[i].classList.add('on');
  }}, 9000);
}})();
var QUESTS = {quest_json};
window.__quests = QUESTS;
(function initQuestModal() {{
  var modal = document.getElementById('quest-modal');
  if (!modal) return;
  function setText(id, v) {{ document.getElementById(id).textContent = v || ''; }}
  function openQuest(i) {{
    var q = window.__quests[i];
    if (!q) return;
    setText('quest-modal-title', q.zh || q.en || q.name);
    setText('quest-modal-en', q.en || q.name);
    setText('quest-modal-type', q.type || '');
    setText('quest-modal-desc', q.desc_zh || q.desc_en || '—');
    setText('quest-modal-ready', q.ready_zh || q.ready_en || '—');
    setText('quest-modal-loc', q.loc_zh || q.loc_en || '—');
    setText('quest-modal-meta', (q.done ? '✓已完成' : '未完成') + ' · 完成次数 ' + (q.count || 0));
    var im = document.getElementById('quest-modal-img');
    im.innerHTML = q.img ? '<img src="' + q.img + '" alt="">' : '';
    modal.hidden = false;
  }}
  document.querySelectorAll('[data-quest]').forEach(function(el) {{
    el.addEventListener('click', function() {{
      openQuest(parseInt(el.getAttribute('data-quest'), 10));
    }});
  }});
  document.getElementById('quest-modal-close').addEventListener('click', function() {{ modal.hidden = true; }});
  modal.addEventListener('click', function(e) {{ if (e.target === modal) modal.hidden = true; }});
  document.addEventListener('keydown', function(e) {{ if (e.key === 'Escape') modal.hidden = true; }});
}})();
var COLL = {coll_json};
window.__coll = COLL;
document.querySelectorAll('.tab').forEach(function(b){{
  b.addEventListener('click', function(){{
    document.querySelectorAll('.tab').forEach(function(x){{x.classList.remove('active');}});
    document.querySelectorAll('.pane').forEach(function(x){{x.classList.remove('active');}});
    b.classList.add('active');
    document.getElementById('pane-' + b.dataset.tab).classList.add('active');
  }});
}});
document.querySelectorAll('[data-coll]').forEach(function(el){{
  el.addEventListener('click', function(){{
    var c = window.__coll[parseInt(el.getAttribute('data-coll'), 10)];
    if (!c) return;
    document.querySelectorAll('.inv-cell').forEach(function(x){{x.classList.remove('sel');}});
    el.classList.add('sel');
    document.getElementById('inv-detail-title').textContent = c.zh || c.en || '';
    document.getElementById('inv-detail-en').textContent = c.en || '';
    document.getElementById('inv-detail-desc').textContent = c.desc_zh || c.desc_en || ((c.name === 'Crest Socket Unlocker') ? '记忆锁可用于扩展纹章槽位。' : '');
    document.getElementById('inv-detail-meta').textContent = '数量 ' + (c.amount || 0);
  }});
}});
</script>
</body></html>"""


def find_default_save() -> Path:
    base = Path.home() / "AppData/LocalLow/Team Cherry/Hollow Knight Silksong"
    cands = [p for p in base.glob("*/user*.dat") if re.fullmatch(r"user\d+\.dat", p.name)]
    if not cands:
        raise SystemExit(f"未找到存档，请用 --save 指定 .dat 路径 (已查 {base})")
    return min(cands, key=lambda p: int(re.search(r"\d+", p.name).group()))


def main():
    ap = argparse.ArgumentParser(description="Silksong 存档只读解析 (背包/纹章/工具/图鉴)")
    ap.add_argument("--save", type=Path, help=".dat 存档路径 (缺省自动找 user1.dat)")
    ap.add_argument("--save-dir", type=Path, help="存档目录 (相对 --save 文件名)")
    ap.add_argument("--loc-dir", type=Path, help="resources.assets_{LANG}_*.txt 转储目录")
    ap.add_argument("--game-dir", type=Path, help="Silksong 安装目录 (用 UnityPy 抽语言表)")
    ap.add_argument("--out", type=Path, default=Path("out"), help="输出目录")
    ap.add_argument("--no-images", action="store_true", help="不下载 wiki 图片 (纯文本报告)")
    ap.add_argument("--images-dir", type=Path, default=Path("images"), help="wiki 图片缓存目录")
    args = ap.parse_args()
    if args.save_dir and not args.save:
        raise SystemExit("--save-dir 必须与 --save 一起使用")

    save_path = args.save
    if args.save_dir and save_path and not save_path.is_absolute():
        save_path = args.save_dir / save_path
    if not save_path:
        save_path = find_default_save()
    if not save_path.is_file():
        raise SystemExit(f"存档不存在或不是文件: {save_path}")
    # Read-only invariant: never write into the save directory tree.
    _save_root = save_path.parent.resolve()
    if args.out.resolve().is_relative_to(_save_root):
        raise SystemExit("--out 不能位于存档目录内 (只读工具)")
    if not args.no_images and args.images_dir.resolve().is_relative_to(_save_root):
        raise SystemExit("--images-dir 不能位于存档目录内 (只读工具)")

    sheets = {}
    if args.loc_dir:
        sheets = load_loc_from_dump(args.loc_dir)
    elif args.game_dir:
        sheets = load_loc_from_game(args.game_dir)
    else:
        # auto: look for sibling loc_dump in scratchpad / cwd
        for cand in [Path("loc_dump"), Path.cwd() / "loc_dump"]:
            if cand.exists():
                sheets = load_loc_from_dump(cand)
                break
        if not sheets:
            default_game = Path(r"E:\Steam\steamapps\common\Hollow Knight Silksong")
            if default_game.exists():
                print("未指定语言表来源，自动从游戏本体抽取 (UnityPy)...", file=sys.stderr)
                sheets = load_loc_from_game(default_game)
    if not sheets:
        raise SystemExit("--loc-dir 或 --game-dir 至少给一个 (语言表来源)")
    required = {(l, s) for l in ("EN", "ZH") for s in ("Tools", "Bay", "UI", "Journal")}
    missing = sorted(required - set(sheets))
    if missing:
        raise SystemExit(f"语言表缺失: {missing} (检查 --loc-dir / --game-dir；上游 WARN 见 stderr)")

    en_tools = merged(sheets, "EN", ["Tools", "Bay"])
    zh_tools = merged(sheets, "ZH", ["Tools", "Bay"])
    en_ui, zh_ui = merged(sheets, "EN", ["UI"]), merged(sheets, "ZH", ["UI"])
    en_j, zh_j = merged(sheets, "EN", ["Journal"]), merged(sheets, "ZH", ["Journal"])
    en_qs, zh_qs = merged(sheets, "EN", ["Quests"]), merged(sheets, "ZH", ["Quests"])

    try:
        obj = decrypt_dat(save_path)
    except (ValueError, IndexError, KeyError, UnicodeDecodeError) as e:
        raise SystemExit(f"{save_path.name}: 存档损坏或格式不支持 ({e})")
    pd = obj.get("playerData") or obj.get("saveGameData", {}).get("playerData") or {}
    if not pd:
        raise SystemExit(f"{save_path.name}: 未找到 playerData (top keys={list(obj)[:5]})")

    report = build_report(pd, en_tools, zh_tools, en_ui, zh_ui, en_j, zh_j, save_path.name, en_qs, zh_qs)
    if not args.no_images:
        try:
            inject_wiki_images(report, args.images_dir)
        except Exception as ex:
            print(f"WARN wiki images skipped: {ex}", file=sys.stderr)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    (args.out / "report.html").write_text(render_html(report), encoding="utf-8")
    print(f"OK save={save_path.name} ver={report['version']} "
          f"tools={sum(1 for t in report['tools'] if t['owned'])}/{len(report['tools'])} "
          f"crests_owned={sum(1 for c in report['crests'] if c['owned'])}/{len(report['crests'])} "
          f"journal_seen={sum(1 for j in report['journal'] if j['seen'])}/{len(report['journal'])}")
    print(f"wrote {args.out / 'report.html'} and {args.out / 'report.json'}")


if __name__ == "__main__":
    main()
