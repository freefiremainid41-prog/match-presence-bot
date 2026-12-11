"""
All-in-one Discord Match Presence Bot (Render-ready, Components V2 UI).

Runs BOTH:
  1. An aiohttp HTTP server (POST /presence, GET /control, GET /roster, GET /health)
     so every running EXE reports to one shared endpoint.
  2. A discord.py Bot that groups players sharing the same match_key / room_id
     into ONE Discord message (Components V2 container with inline Kick/Unlock
     buttons) and edits it live as teammates or opponents join.

Environment variables (set these in Render Dashboard -> Environment):
  BOT_TOKEN   Discord bot token (required)
  CHANNEL_ID  One or more channel IDs separated by commas/spaces (required)
              (also reads CHANNEL_IDS and merges both)
  GUILD_ID    One or more server IDs separated by commas/spaces for instant
              slash-command sync (optional; also reads GUILD_IDS)
  PORT        HTTP port (provided automatically by Render; defaults to 8080)
"""

import asyncio
import json
import os
import re
import time

import discord
from aiohttp import web
from discord import app_commands
from discord.http import Route

# --------------------------------------------------------------------------- #
# Configuration from environment variables
# --------------------------------------------------------------------------- #
def _parse_id_list(*raw_values: str) -> list[int]:
    out: list[int] = []
    for raw in raw_values:
        for tok in re.split(r"[,;\s]+", raw or ""):
            tok = tok.strip()
            if tok.isdigit():
                val = int(tok)
                if val > 0 and val not in out:
                    out.append(val)
    return out


BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHANNEL_IDS = _parse_id_list(
    os.environ.get("CHANNEL_ID", ""),
    os.environ.get("CHANNEL_IDS", ""),
)
CHANNEL_ID = CHANNEL_IDS[0] if CHANNEL_IDS else 0
GUILD_IDS = _parse_id_list(
    os.environ.get("GUILD_ID", ""),
    os.environ.get("GUILD_IDS", ""),
)
GUILD_ID = GUILD_IDS[0] if GUILD_IDS else 0
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))

BOT_VERSION = "2026-12-11-update-v13"
EMBED_TITLE = os.environ.get("EMBED_TITLE", "MagxHypr LIB USERS DETECTED!").strip()
ACCENT_COLOR = int(os.environ.get("ACCENT_COLOR", str(0xB81D13)))

UPDATE_CHANNEL_ID = int(os.environ.get("UPDATE_CHANNEL_ID", "0") or 0)
ENV_UPDATE_URL = os.environ.get("UPDATE_URL", "").strip()
ENV_UPDATE_VERSION = os.environ.get("UPDATE_VERSION", "").strip()
ENV_UPDATE_DRIVER = os.environ.get("UPDATE_DRIVER_URL", "").strip()

MEMBER_TTL = 25.0          # seconds before a silent player drops from live roster
MAX_MEMBER_AGE = 900.0     # 15 min: keep room state if EXE restarts mid-match
MATCH_IDLE_CLOSE = 900.0   # 15 min idle before closing an unended match entry
MIN_EDIT_INTERVAL = 1.5    # minimum seconds between Discord message edits
COALESCE_SECONDS = 2.0     # earliest the first (already complete) post may go out
MAX_COALESCE_SECONDS = 3.0 # hard cap: never hold the first post longer than this
STABLE_GAP_SECONDS = 0.6   # wait this long after the last NEW player before posting
REMATCH_GAP_SECONDS = 10.0 # same room id only starts a NEW message after this gap
IS_COMPONENTS_V2 = 1 << 15 # 32768
MAX_INLINE_BUTTONS = 10    # stay safely under Discord's 40-component V2 limit

if not BOT_TOKEN:
    raise SystemExit("[config] Missing BOT_TOKEN environment variable")
if not CHANNEL_IDS:
    raise SystemExit("[config] Missing CHANNEL_ID / CHANNEL_IDS environment variable")

# --------------------------------------------------------------------------- #
# Shared match state (single asyncio event loop)
# --------------------------------------------------------------------------- #
KICKS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kicks.json")


def _load_kicks() -> set[str]:
    try:
        with open(KICKS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return {str(x).strip() for x in data if str(x).strip()}
    except Exception:
        pass
    return set()


def _save_kicks() -> None:
    try:
        with open(KICKS_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(_kicked), f)
    except Exception:
        pass


_kicked: set[str] = _load_kicks()
_matches: dict[str, dict] = {}
_uid_room: dict[str, str] = {}

UPDATES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "updates.json")


def _load_updates() -> tuple[str, str, str, set[str]]:
    ver, url, driver, approved = (ENV_UPDATE_VERSION, ENV_UPDATE_URL,
                                  ENV_UPDATE_DRIVER, set())
    try:
        with open(UPDATES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if not ver:
                ver = str(data.get("version") or "").strip()
            if not url:
                url = str(data.get("url") or "").strip()
            if not driver:
                driver = str(data.get("driver") or "").strip()
            for x in data.get("approved") or []:
                s = str(x).strip()
                if s:
                    approved.add(s)
    except Exception:
        pass
    return ver, url, driver, approved


def _save_updates() -> None:
    try:
        with open(UPDATES_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "version": _update_version,
                    "url": _update_url,
                    "driver": _update_driver_url,
                    "approved": sorted(_update_approved),
                },
                f,
            )
    except Exception:
        pass


_update_version, _update_url, _update_driver_url, _update_approved = _load_updates()
_clients: dict[str, dict] = {}   # client_key -> {uid, name, op, ver, message_id, sig, seen}
_update_channel_ok = False

intents = discord.Intents.default()
bot = discord.Client(intents=intents, status=discord.Status.online)
tree = app_commands.CommandTree(bot)
_log_channels: dict[int, discord.abc.Messageable] = {}
_synced = False
_last_error: str = ""
_house_task: asyncio.Task | None = None


def _set_error(msg: str) -> None:
    global _last_error
    _last_error = msg


def _norm_id(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in ("", "0", "0.0") else text


def _fmt_ist(epoch: float | None = None) -> str:
    epoch = time.time() if epoch is None else epoch
    return time.strftime("%d %b %Y, %I:%M %p IST", time.gmtime(epoch + 5 * 3600 + 1800))


def _new_entry(now: float) -> dict:
    return {
        "message_id": None,
        "messages": {},         # channel_id -> message_id
        "members": {},          # uid -> member dict
        "mode": "",
        "created_wall": time.time(),
        "created_mono": now,
        "create_after": now + COALESCE_SECONDS,
        "last_member_added": now,
        "last_edit": 0.0,
        "last_signature": None,
        "creating": False,
        "idle_since": None,
        "ended": False,
    }


def _as_int(value) -> int | None:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _packet_member(packet: dict, now: float) -> dict:
    team_index = _as_int(packet.get("team_index", packet.get("teamIndex")))
    if team_index is not None and team_index < 0:
        team_index = None

    # The EXE also reports the in-game entity list (uid / name / TeamIndex and
    # the reliable isTeammate flag). It is only used to *verify* team sides -
    # never to add strangers to the Discord message. Only clients running this
    # EXE actually POST here.
    nearby: list[dict] = []
    raw_nearby = packet.get("nearby")
    if isinstance(raw_nearby, list):
        for item in raw_nearby[:64]:
            if not isinstance(item, dict):
                continue
            # The per-entity UID offset shifts between game builds, so an
            # entity often arrives with an empty/zero UID while its *name* is
            # always valid. Keep name-only entries - they are matched to
            # reporters by name later. Dropping them here silently removed
            # the enemy relation and put everyone on TEAM 1.
            n_uid = _norm_id(item.get("uid"))
            n_name = str(item.get("name") or "").strip()
            if not n_uid and not n_name:
                continue
            n_ti = _as_int(item.get("team_index", item.get("teamIndex")))
            if n_ti is not None and n_ti < 0:
                n_ti = None
            # is_team: 1 = teammate of the reporting client, 0 = enemy, else unknown.
            is_team = _as_int(item.get("is_team", item.get("teammate", item.get("isTeam"))))
            if is_team not in (0, 1):
                is_team = -1
            nearby.append(
                {
                    "uid": n_uid,
                    "name": n_name,
                    "team_index": n_ti,
                    "is_team": is_team,
                }
            )

    return {
        "uid": _norm_id(packet.get("local_uid")),
        "name": (packet.get("local_name") or "Unknown").strip() or "Unknown",
        "operator": (packet.get("keyauth_user") or "unknown").strip() or "unknown",
        "team": bool(packet.get("team", packet.get("team1", False))),
        "team_known": bool(packet.get("team_known", False)),
        "team_index": team_index,
        "team_mode": _as_int(packet.get("team_mode")),
        "nearby": nearby,
        "mode": (packet.get("mode") or "").strip(),
        "phase": (packet.get("phase") or "").strip(),
        "in_match": bool(packet.get("in_match")),
        "kicked": False,
        "seen": now,
    }


def _nearby_key(nb: dict) -> str:
    uid = nb.get("uid") or ""
    if uid:
        return "u:" + uid
    return "n:" + (nb.get("name") or "").strip().lower()


def _merge_nearby(
    old_list: list[dict] | None, new_list: list[dict] | None
) -> list[dict]:
    """Carry team evidence forward between snapshots.

    A client's entity read can transiently fail and report ``is_team = -1``
    (or no team index) for a player it identified a second earlier. Keeping
    the last *known* value is what makes 1v1 / 2v2 splitting stable instead of
    flickering back to a single team.
    """
    merged: dict[str, dict] = {}
    for nb in old_list or []:
        key = _nearby_key(nb)
        if key in ("", "n:"):
            continue
        merged[key] = dict(nb)
    for nb in new_list or []:
        key = _nearby_key(nb)
        if key in ("", "n:"):
            continue
        cur = dict(nb)
        prev = merged.get(key)
        if prev is not None:
            if cur.get("is_team") not in (0, 1) and prev.get("is_team") in (0, 1):
                cur["is_team"] = prev["is_team"]
            if cur.get("team_index") is None and prev.get("team_index") is not None:
                cur["team_index"] = prev["team_index"]
            if not cur.get("name") and prev.get("name"):
                cur["name"] = prev["name"]
            if not cur.get("uid") and prev.get("uid"):
                cur["uid"] = prev["uid"]
        merged[key] = cur
    return list(merged.values())[:64]


def _room_key(packet: dict) -> str | None:
    """Return one canonical key per room.

    The EXE sends match_key like ``room:123`` / ``svc:456``. Older packets only
    carry room_id/match_id. Normalise both shapes to the same string so two
    clients in the same room can never land in two different messages.
    """
    match_key = str(packet.get("match_key") or "").strip()
    if match_key.startswith("match:"):
        match_key = match_key[6:]

    room = _norm_id(packet.get("room_id")) or _norm_id(packet.get("match_id"))
    svc = _norm_id(packet.get("service_room_id"))

    if match_key.startswith("room:"):
        return match_key[:180]
    if room:
        return "room:" + room
    if match_key.startswith("svc:"):
        return match_key[:180]
    if svc:
        return "svc:" + svc
    if match_key:
        return match_key[:180]
    uid = _norm_id(packet.get("local_uid"))
    return ("solo:" + uid) if uid else None


def _is_solo_key(key: str | None, uid: str) -> bool:
    uid = _norm_id(uid)
    if not key or not uid:
        return False
    return key == "solo:" + uid


def _key_rank(key: str) -> tuple[int, str]:
    """Prefer real room identifiers over service/solo fallbacks."""
    if key.startswith("room:"):
        return (0, key)
    if key.startswith("svc:"):
        return (1, key)
    if key.startswith("srv:"):
        return (2, key)
    if key.startswith("solo:"):
        return (9, key)
    return (3, key)


def _match_reporter(nb: dict) -> tuple[str | None, str | None]:
    """Resolve a nearby entity to ``(uid, room_key)`` of a known reporter.

    UID first; if that misses (version-shifted UID offset), match the in-game
    name against every tracked member. Returns ``(None, None)`` when unknown.
    """
    ou = nb.get("uid")
    if ou and ou in _uid_room:
        return ou, _uid_room[ou]
    nm = (nb.get("name") or "").strip().lower()
    if not nm or nm == "unknown":
        return None, None
    for key, entry in _matches.items():
        for muid, mm in entry["members"].items():
            if (mm.get("name") or "").strip().lower() == nm:
                return muid, key
    return None, None


def _active_members(entry: dict, now: float) -> list[dict]:
    return [
        m
        for m in entry["members"].values()
        if m["in_match"] and not m.get("kicked") and (now - m["seen"]) <= MEMBER_TTL
    ]


def _display_members(entry: dict, now: float) -> list[dict]:
    # Include currently active players plus players kicked during this match
    # so the Unlock button stays right next to them in the same message.
    return [
        m
        for m in entry["members"].values()
        if m.get("kicked") or (m["in_match"] and (now - m["seen"]) <= MEMBER_TTL)
    ]


def _sort_members(members: list[dict]) -> list[dict]:
    return sorted(
        members,
        key=lambda m: ((m.get("name") or "Unknown").lower(), m.get("uid") or ""),
    )


def _frozen(entry: dict) -> bool:
    return entry.get("frozen_members") is not None


def _freeze_view(entry: dict, now: float) -> None:
    """Snapshot the roster the moment a message is first posted.

    The Discord message is a permanent match record: dying, leaving the match
    or reopening the lobby must never edit it. All later renders (only forced
    by Kick/Unlock) use this snapshot instead of the live member list.
    """
    if _frozen(entry):
        return
    members = _sort_members(_display_members(entry, now))
    if not members:
        return
    entry["frozen_members"] = {m["uid"]: dict(m) for m in members}
    entry["frozen_mode"] = entry.get("mode") or ""
    entry["frozen_wall"] = entry.get("created_wall") or time.time()


def _view_members(entry: dict, now: float) -> list[dict]:
    frozen = entry.get("frozen_members")
    if frozen is None:
        return _sort_members(_display_members(entry, now))
    members: list[dict] = []
    for m in frozen.values():
        copy = dict(m)
        if copy.get("uid") in _kicked:
            copy["kicked"] = True
        members.append(copy)
    return _sort_members(members)


def _view_active_count(entry: dict, now: float) -> int:
    if _frozen(entry):
        return len(entry["frozen_members"])
    return len(_active_members(entry, now))


def _view_mode(entry: dict) -> str:
    if _frozen(entry):
        return entry.get("frozen_mode") or entry.get("mode") or "--"
    return entry.get("mode") or "--"


def _player_section(idx: int, m: dict, button_budget: list[int]) -> dict:
    name = m["name"] or "Unknown"
    uid = m["uid"] or "unknown"
    op = m["operator"] or "unknown"
    is_kicked = (uid in _kicked) or bool(m.get("kicked"))
    tag = " *(KICKED)*" if is_kicked else ""
    text = f"{idx}. `{name}` · UID: `{uid}` · Operator: `{op}`{tag}"

    if uid and button_budget[0] > 0:
        button_budget[0] -= 1
        accessory = (
            {
                "type": 2,
                "style": 3,  # green Unlock
                "label": "Unlock",
                "custom_id": f"unlock:{uid}",
            }
            if is_kicked
            else {
                "type": 2,
                "style": 4,  # red Kick
                "label": "Kick",
                "custom_id": f"kick:{uid}",
            }
        )
        return {
            "type": 9,  # Section with right-hand button accessory
            "components": [{"type": 10, "content": text}],
            "accessory": accessory,
        }
    return {"type": 10, "content": text}


def _nearby_target(nb: dict, nodes: dict, name_map: dict) -> str | None:
    """Map a nearby entity to an EXE member.

    The game's per-entity UID offset changes between builds, so the UID in the
    entity feed often does not match the account UID a client reports for
    itself (and is frequently empty). The in-game *name* is stable, so fall
    back to a name match.
    """
    uid = nb.get("uid")
    if uid and uid in nodes:
        return uid
    nm = (nb.get("name") or "").strip().lower()
    if nm and nm != "unknown":
        return name_map.get(nm)
    return None


def _resolve_teams(members: list[dict]) -> tuple[dict[str, int], str]:
    """Resolve every EXE user into one of two sides.

    Primary signal: the per-entity ``is_team`` flag each client reads from the
    game's AvatarData (the same flag the aimbot uses to skip teammates). From a
    given client's point of view another EXE user is either a teammate or an
    enemy; those relations are chained across every reporter (two-colouring),
    so the split is correct even on builds where ``TeamIndex`` reads 0.

    Entries are matched by UID first and by in-game name second, so a wrong /
    version-shifted UID offset never prevents the cross-client link.

    Fallback: raw ``team_index`` votes when no relationship was observed. If
    the relation pass collapses everyone onto one side but the raw indexes
    clearly show two different slots, the index split wins.

    Returns ``(colors, mode)`` where ``colors[uid]`` is 0/1 and ``mode`` is
    ``"relation"``, ``"index"`` or ``"none"``.
    """
    nodes = {m["uid"]: m for m in members if m.get("uid")}
    if not nodes:
        return {}, "none"

    name_map: dict[str, str] = {}
    for uid, mem in nodes.items():
        nm = (mem.get("name") or "").strip().lower()
        if nm and nm != "unknown":
            name_map.setdefault(nm, uid)

    # Build one relation per PAIR of EXE users. If either client sees the other
    # as an enemy, the pair is opposite teams (a wrong/missing flag on one side
    # must not cancel a correct enemy read on the other).
    pair: dict[frozenset, bool] = {}  # pair -> True if same team
    for m in members:
        uid = m.get("uid")
        if not uid:
            continue
        for nb in m.get("nearby") or []:
            other = _nearby_target(nb, nodes, name_map)
            if not other or other == uid:
                continue
            flag = nb.get("is_team", -1)
            if flag not in (0, 1):
                continue
            pkey = frozenset((uid, other))
            same = (flag == 1)
            if pkey in pair:
                # enemy (False) wins over same (True) on conflict
                if pair[pkey] and not same:
                    pair[pkey] = False
            else:
                pair[pkey] = same

    adj: dict[str, list[tuple[str, bool]]] = {uid: [] for uid in nodes}
    relation_edges = len(pair)
    # Add opposite ("enemy") edges first so colouring commits to the split.
    for pkey, same in sorted(pair.items(), key=lambda kv: kv[1]):
        a, b = tuple(pkey)
        if a not in adj or b not in adj:
            continue
        adj[a].append((b, same))
        adj[b].append((a, same))

    relation_colors: dict[str, int] = {}
    if relation_edges:
        for start in nodes:
            if start in relation_colors:
                continue
            relation_colors[start] = 0
            stack = [start]
            while stack:
                u = stack.pop()
                for v, same in adj[u]:
                    want = relation_colors[u] if same else 1 - relation_colors[u]
                    if v not in relation_colors:
                        relation_colors[v] = want
                        stack.append(v)

    # ---- Raw team_index votes (self report + every nearby observation) ----
    votes: dict[str, dict[int, int]] = {}
    for m in members:
        uid = m.get("uid")
        if not uid:
            continue
        ti = m.get("team_index")
        if ti is not None:
            votes.setdefault(uid, {})
            votes[uid][ti] = votes[uid].get(ti, 0) + 1
        for nb in m.get("nearby") or []:
            ou = _nearby_target(nb, nodes, name_map)
            oti = nb.get("team_index")
            if not ou or oti is None or oti < 0:
                continue
            votes.setdefault(ou, {})
            votes[ou][oti] = votes[ou].get(oti, 0) + 1

    resolved: dict[str, int] = {}
    for uid in nodes:
        bucket = votes.get(uid) or {}
        positives = {k: v for k, v in bucket.items() if k > 0}
        if positives:
            resolved[uid] = max(positives.items(), key=lambda kv: (kv[1], -kv[0]))[0]
        elif bucket:
            resolved[uid] = max(bucket.items(), key=lambda kv: (kv[1], -kv[0]))[0]

    index_colors: dict[str, int] | None = None
    distinct = sorted(set(resolved.values()))
    if len(distinct) == 2:
        lo, hi = distinct[0], distinct[1]
        index_colors = {uid: (0 if ti == lo else 1) for uid, ti in resolved.items()}

    if relation_colors:
        if len(set(relation_colors.values())) >= 2:
            return relation_colors, "relation"
        # Relation says one side, but raw indexes clearly show two slots.
        if index_colors is not None:
            return index_colors, "index"
        return relation_colors, "relation"

    if index_colors is not None:
        return index_colors, "index"

    # One slot only (all same value) -> single team; many slots -> no split.
    if len(distinct) == 1:
        return {uid: 0 for uid in resolved}, "index"
    return {}, "none"


def _team_groups(
    members: list[dict], colors: dict[str, int], mode: str
) -> tuple[list[tuple[str, list[dict]]], bool]:
    """Build TEAM 1 / TEAM 2 groups. Returns (groups, show_vs)."""
    if colors:
        team0 = [m for m in members if colors.get(m.get("uid") or "") == 0]
        team1 = [m for m in members if colors.get(m.get("uid") or "") == 1]
        unknown = [m for m in members if (m.get("uid") or "") not in colors]
        groups: list[tuple[str, list[dict]]] = []
        if team0:
            groups.append(("TEAM 1", team0))
        if team1:
            groups.append(("TEAM 2", team1))
        if unknown:
            groups.append(("TEAM UNKNOWN", unknown))
        if groups:
            return groups, bool(team0 and team1)

    # Fallback for packets from clients that do not send any team signal.
    team1 = [m for m in members if m.get("team_known") and m.get("team")]
    team2 = [m for m in members if m.get("team_known") and not m.get("team")]
    unknown = [m for m in members if not m.get("team_known")]
    # Exactly one unknown opposite exactly one known side = the opponent.
    if unknown and len(unknown) == 1 and (team1 or team2) and not (team1 and team2):
        if team1:
            team2 = unknown
        else:
            team1 = unknown
        unknown = []
    groups = []
    if team1:
        groups.append(("TEAM 1", team1))
    if team2:
        groups.append(("TEAM 2", team2))
    if unknown:
        groups.append(("TEAM UNKNOWN", unknown))
    if not groups:
        groups = [("PLAYERS", members)]
    return groups, bool(team1 and team2)


def _is_br_mode(mode: str) -> bool:
    m = (mode or "").strip().lower()
    return m in ("br", "br rank") or m.startswith("br ") or "battle royale" in m


def _render_text(entry: dict, now: float) -> str:
    """Plain-text view used by /debug so the exact layout is inspectable."""
    members = _view_members(entry, now)
    active_count = _view_active_count(entry, now)
    mode = _view_mode(entry)
    colors, team_mode = _resolve_teams(members)
    groups, show_vs = _team_groups(members, colors, team_mode)
    if _is_br_mode(mode):
        groups, show_vs = [("PLAYERS", members)], False

    lines = [f"Mode: {mode}", f"Detected: {active_count}"]
    for heading, group in groups:
        if not group:
            continue
        if show_vs and heading == "TEAM 2":
            lines.append("")
            lines.append("VS")
        lines.append("")
        lines.append(f"{heading} ({len(group)})")
        for idx, m in enumerate(_sort_members(group), start=1):
            lines.append(
                f"{idx}. {m['name']} · UID: {m['uid'] or 'unknown'}"
                f" · Operator: {m['operator'] or 'unknown'}"
            )
    return "\n".join(lines).strip()


def _build_v2_payload(entry: dict, now: float) -> dict:
    members = _view_members(entry, now)
    active_count = _view_active_count(entry, now)
    mode = _view_mode(entry)
    if not _frozen(entry) and not entry.get("mode"):
        mode = next((m["mode"] for m in members if m["mode"]), "--")
    colors, team_mode = _resolve_teams(members)
    groups, show_vs = _team_groups(members, colors, team_mode)
    if _is_br_mode(mode):
        groups, show_vs = [("PLAYERS", members)], False

    children: list[dict] = [
        {
            "type": 10,
            "content": (
                f"## {EMBED_TITLE}\n"
                f"**Mode:** `{mode or '--'}`\n"
                f"**Detected:** `{active_count}`"
            ),
        }
    ]

    budget = [MAX_INLINE_BUTTONS]
    for heading, group in groups:
        if not group:
            continue
        if show_vs and heading == "TEAM 2":
            children.append({"type": 10, "content": "**VS**"})
        children.append({"type": 10, "content": f"**{heading} ({len(group)})**"})
        for idx, member in enumerate(_sort_members(group), start=1):
            children.append(_player_section(idx, member, budget))

    children.append(
        {
            "type": 10,
            "content": f"-# Detected · {_fmt_ist(entry['created_wall'])}",
        }
    )

    return {
        "flags": IS_COMPONENTS_V2,
        "components": [
            {
                "type": 17,  # Container
                "accent_color": ACCENT_COLOR,
                "components": children,
            }
        ],
    }


def _signature(entry: dict, now: float) -> str:
    members = _display_members(entry, now)
    colors, _team_mode = _resolve_teams(members)
    rows = sorted(
        (
            m["uid"],
            m["name"],
            m["operator"],
            m["mode"],
            bool(m["team"]),
            bool(m.get("team_known")),
            colors.get(m.get("uid") or ""),
            m["in_match"],
            (m["uid"] in _kicked) or bool(m.get("kicked")),
        )
        for m in members
    )
    return json.dumps(rows, separators=(",", ":"))


def _roster_for(uid: str) -> list[dict]:
    key = _uid_room.get(uid)
    if not key or key not in _matches:
        return []
    now = time.monotonic()
    members = _active_members(_matches[key], now)
    if not any(m["uid"] == uid and m["in_match"] for m in members):
        return []
    colors, _team_mode = _resolve_teams(members)
    members.sort(key=lambda m: (colors.get(m["uid"], 9), m["name"].lower()))
    return [
        {
            "name": m["name"],
            "uid": m["uid"],
            "operator": m["operator"],
            "team": colors.get(m["uid"]) == 0,
            "team_known": m["uid"] in colors,
        }
        for m in members
    ]


def _prune(now: float) -> None:
    for key in list(_matches.keys()):
        entry = _matches[key]
        for uid in list(entry["members"].keys()):
            m = entry["members"][uid]
            if not m.get("kicked") and (now - m["seen"]) > MAX_MEMBER_AGE:
                entry["members"].pop(uid, None)
                if _uid_room.get(uid) == key:
                    _uid_room.pop(uid, None)
        if not _active_members(entry, now):
            if entry["idle_since"] is None:
                entry["idle_since"] = now
            elif (now - entry["idle_since"]) > MATCH_IDLE_CLOSE:
                _matches.pop(key, None)
        else:
            entry["idle_since"] = None


# --------------------------------------------------------------------------- #
# Discord Messaging & Interactions
# --------------------------------------------------------------------------- #
def _is_admin(interaction: discord.Interaction) -> bool:
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.administrator)


async def _sync_entry_message(key: str, entry: dict, now: float, force: bool = False) -> None:
    if not bot.is_ready():
        _set_error("bot not ready yet")
        return

    is_frozen = _frozen(entry)
    active = _view_active_count(entry, now)
    display = _view_members(entry, now)
    if not display:
        return
    if not active and not (force and display):
        return

    if is_frozen:
        entry["mode"] = entry.get("frozen_mode") or entry.get("mode") or "--"
    else:
        mode = next((m["mode"] for m in display if m["mode"]), entry.get("mode") or "")
        if mode:
            entry["mode"] = mode
        elif not entry.get("mode"):
            entry["mode"] = "--"

    sig = _signature(entry, now)
    msg_id = entry.get("message_id")
    # Permanent record: after the first post only Kick/Unlock may touch it.
    if msg_id and is_frozen and not force:
        return
    if not force:
        if msg_id and (sig == entry["last_signature"] or (now - entry["last_edit"]) < MIN_EDIT_INTERVAL):
            return
        if not msg_id:
            if entry.get("creating"):
                return
            # Post ONE already-complete message: wait for the coalesce window,
            # then require a short quiet gap after the last NEW player so a
            # second EXE user reporting a beat later is still included. A hard
            # cap guarantees it never waits more than MAX_COALESCE_SECONDS.
            if now < entry.get("create_after", 0.0):
                return
            stable = (now - entry.get("last_member_added", entry.get("created_mono", now))) >= STABLE_GAP_SECONDS
            capped = (now - entry.get("created_mono", now)) >= MAX_COALESCE_SECONDS
            if not (stable or capped):
                return

    if not msg_id:
        # Snapshot exactly what this first message will contain.
        _freeze_view(entry, now)
    payload = _build_v2_payload(entry, now)
    entry["last_edit"] = now
    entry["last_signature"] = sig

    messages: dict[int, str] = entry.setdefault("messages", {})
    if msg_id and not messages and CHANNEL_ID:
        messages[CHANNEL_ID] = msg_id

    if messages:
        errors: list[str] = []
        any_ok = False
        for cid, mid in list(messages.items()):
            try:
                await bot.http.request(
                    Route(
                        "PATCH",
                        "/channels/{channel_id}/messages/{message_id}",
                        channel_id=cid,
                        message_id=mid,
                    ),
                    json=payload,
                )
                any_ok = True
            except discord.HTTPException as ex:
                errors.append(f"{cid}: {ex}")
                print(f"[bot] edit failed for {key} ch={cid}: {ex}")
        if errors:
            if not any_ok:
                entry["last_signature"] = None
            _set_error("edit failed: " + " | ".join(errors))
        else:
            _set_error("")
            print(f"[bot] edited match {key} on {len(messages)} channel(s) ({len(display)} user(s))")
        return

    entry["creating"] = True
    try:
        new_messages: dict[int, str] = {}
        errors = []
        for cid in CHANNEL_IDS:
            try:
                created = await bot.http.request(
                    Route("POST", "/channels/{channel_id}/messages", channel_id=cid),
                    json=payload,
                )
                mid = str(created.get("id") or "")
                if mid:
                    new_messages[cid] = mid
            except discord.HTTPException as ex:
                errors.append(f"{cid}: {ex}")
                print(f"[bot] send failed for {key} ch={cid}: {ex}")

        if new_messages:
            entry["messages"] = new_messages
            entry["message_id"] = next(iter(new_messages.values()))
            _set_error(("partial send failed: " + " | ".join(errors)) if errors else "")
            print(
                f"[bot] created match {key} on {len(new_messages)}/{len(CHANNEL_IDS)} "
                f"channel(s) ({len(display)} user(s))"
            )
        else:
            # Nothing was posted - drop the snapshot so the retry can include
            # whoever has reported by then.
            entry.pop("frozen_members", None)
            entry.pop("frozen_mode", None)
            entry.pop("frozen_wall", None)
            entry["last_signature"] = None
            entry["create_after"] = now + 5.0  # retry backoff
            _set_error("send failed: " + (" | ".join(errors) or "no channels"))
    finally:
        entry["creating"] = False


async def _delete_entry_messages(entry: dict, keep_messages: dict[int, str] | None = None) -> None:
    if not bot.is_ready():
        return
    keep_ids = set((keep_messages or {}).values())
    targets = dict(entry.get("messages") or {})
    if not targets and entry.get("message_id") and CHANNEL_ID:
        targets = {CHANNEL_ID: entry["message_id"]}
    for cid, mid in targets.items():
        if not mid or mid in keep_ids:
            continue
        try:
            await bot.http.request(
                Route(
                    "DELETE",
                    "/channels/{channel_id}/messages/{message_id}",
                    channel_id=cid,
                    message_id=mid,
                )
            )
            print(f"[bot] deleted duplicate match message {mid} in ch={cid}")
        except discord.HTTPException as ex:
            print(f"[bot] delete failed for {mid} in ch={cid}: {ex}")


async def _update_match(packet: dict) -> None:
    key = _room_key(packet)
    uid = _norm_id(packet.get("local_uid"))
    if not key or not uid:
        return
    if uid in _kicked:
        return

    now = time.monotonic()
    _prune(now)
    incoming = _packet_member(packet, now)

    if incoming["mode"].lower() == "training":
        return

    prev_key = _uid_room.get(uid)
    # Leaving a match keeps the player on the same message until the room goes
    # idle, so the last rendered roster is not lost.
    if not incoming["in_match"] and prev_key:
        key = prev_key
    # A transient missing room id must not fork a second "solo" message while
    # the player is demonstrably still in the match.
    if (
        incoming["in_match"]
        and prev_key
        and _is_solo_key(key, uid)
        and not _is_solo_key(prev_key, uid)
    ):
        key = prev_key
    # A game/room-id read can change when the EXE is restarted mid-match. If
    # this player was reporting into an unfinished frozen message moments ago,
    # keep them on it instead of posting a second message for the same game.
    if incoming["in_match"] and prev_key and prev_key != key:
        prev_entry = _matches.get(prev_key)
        prev_m = (prev_entry or {}).get("members", {}).get(uid)
        if (
            prev_entry is not None
            and _frozen(prev_entry)
            and not prev_entry.get("ended")
            and prev_m is not None
            and (now - prev_m.get("seen", 0)) <= MEMBER_TTL
        ):
            key = prev_key

    # Drop the placeholder entry once a player moves from solo into a real
    # room. Real room messages are kept as history (members age out naturally).
    if (
        prev_key
        and prev_key != key
        and _is_solo_key(prev_key, uid)
        and not _is_solo_key(key, uid)
    ):
        prev = _matches.get(prev_key)
        if prev is not None:
            prev["members"].pop(uid, None)
            if not prev["members"]:
                _matches.pop(prev_key, None)

    # Cross-view merge: if this client can see another EXE user in-game, both
    # are provably in the same match. If their room ids disagreed, fold them
    # into ONE entry/message instead of posting a second message. The nearby
    # entry is matched by UID first, then by in-game name (UID offsets shift
    # between game versions).
    merge_keys: list[str] = []
    if incoming["in_match"]:
        for nb in incoming["nearby"]:
            other_uid, other_key = _match_reporter(nb)
            if not other_uid or other_uid == uid or not other_key or other_key == key:
                continue
            other = _matches.get(other_key)
            if other is None:
                continue
            # A frozen entry is a finished match record. Never fold it away
            # (that would delete or rewrite an already-sent message).
            if _frozen(other):
                continue
            other_member = other["members"].get(other_uid)
            if (
                other_member is None
                or not other_member.get("in_match")
                or (now - other_member.get("seen", now)) > MEMBER_TTL
            ):
                continue
            merge_keys.append(other_key)

    if merge_keys:
        key = min([key] + merge_keys, key=_key_rank)
    # Never fold new reports INTO a frozen message either: it cannot be
    # re-rendered, so the extra player would be silently lost.
    if _frozen(_matches.get(key) or {}):
        merge_keys = []

    entry = _matches.get(key)
    # Same room id can be reused by a rematch. Only start a fresh message when
    # the previous match really ended and stayed quiet for REMATCH_GAP_SECONDS.
    # A fast EXE restart in the middle of a game therefore keeps the same
    # single message.
    if (
        entry is not None
        and entry.get("ended")
        and incoming["in_match"]
        and not _active_members(entry, now)
        and (now - entry.get("ended_at", now)) >= REMATCH_GAP_SECONDS
    ):
        entry = _new_entry(now)
        _matches[key] = entry
    if entry is None:
        entry = _new_entry(now)
        _matches[key] = entry

    if incoming["mode"]:
        entry["mode"] = incoming["mode"]
    is_new_member = uid not in entry["members"]
    prev_member = entry["members"].get(uid)
    if prev_member is not None:
        # Never let a failed entity read erase a known same/enemy relation.
        incoming["nearby"] = _merge_nearby(prev_member.get("nearby"), incoming["nearby"])
        # A transient "Unknown" self name would break cross-client name
        # matching, so keep the last real name too.
        if incoming["name"] in ("", "Unknown") and prev_member.get("name") not in ("", "Unknown"):
            incoming["name"] = prev_member["name"]
    entry["members"][uid] = incoming
    if is_new_member:
        entry["last_member_added"] = now
    _uid_room[uid] = key
    entry["idle_since"] = None

    # Someone resumed reporting in the same room (e.g. the EXE was restarted
    # mid-game) - this is still the same match, so clear the ended marker.
    if entry.get("ended"):
        resumed = any(
            m.get("in_match") and (now - m.get("seen", 0)) <= MEMBER_TTL
            for m in entry["members"].values()
        )
        if resumed:
            entry["ended"] = False
            entry["ended_at"] = None

    for loser_key in {k for k in merge_keys if k != key}:
        loser = _matches.pop(loser_key, None)
        if loser is None:
            continue
        for member_uid, member in loser["members"].items():
            current = entry["members"].get(member_uid)
            if current is not None:
                member = dict(member)
                member["nearby"] = _merge_nearby(current.get("nearby"), member.get("nearby"))
            if current is None or member.get("seen", 0) > current.get("seen", 0):
                entry["members"][member_uid] = member
            if _uid_room.get(member_uid) == loser_key:
                _uid_room[member_uid] = key
        entry["last_member_added"] = now
        if not entry.get("mode") and loser.get("mode"):
            entry["mode"] = loser["mode"]
        if loser.get("message_id") or loser.get("messages"):
            await _delete_entry_messages(loser, keep_messages=entry.get("messages"))

    active = _active_members(entry, now)
    if not incoming["in_match"] and not active:
        if not entry.get("ended"):
            entry["ended"] = True
            entry["ended_at"] = now
        return

    # Update the surviving message immediately after folding a duplicate in.
    await _sync_entry_message(key, entry, now, force=bool(merge_keys) and bool(entry.get("message_id")))


async def _apply_kick(uid: str) -> None:
    uid = uid.strip()
    if not uid:
        return
    _kicked.add(uid)
    _save_kicks()
    now = time.monotonic()

    # Update every match entry that contains this UID so its button flips to Unlock.
    for key, entry in list(_matches.items()):
        in_live = uid in entry["members"]
        in_frozen = uid in (entry.get("frozen_members") or {})
        if in_live:
            entry["members"][uid]["kicked"] = True
            entry["members"][uid]["in_match"] = False
        if (in_live or in_frozen) and entry.get("message_id"):
            await _sync_entry_message(key, entry, now, force=True)


async def _apply_unlock(uid: str) -> None:
    uid = uid.strip()
    if not uid:
        return
    _kicked.discard(uid)
    _save_kicks()
    now = time.monotonic()

    for key, entry in list(_matches.items()):
        in_live = uid in entry["members"]
        in_frozen = uid in (entry.get("frozen_members") or {})
        if in_live:
            entry["members"][uid]["kicked"] = False
        if (in_live or in_frozen) and entry.get("message_id"):
            await _sync_entry_message(key, entry, now, force=True)


async def _ensure_channels():
    if not bot.is_ready():
        _set_error("bot not ready yet")
        return
    errors: list[str] = []
    for cid in CHANNEL_IDS:
        if cid in _log_channels:
            continue
        try:
            ch = bot.get_channel(cid) or await bot.fetch_channel(cid)
            _log_channels[cid] = ch
        except discord.DiscordException as ex:
            errors.append(f"channel {cid} inaccessible: {ex}")
            print(f"[bot] cannot access channel {cid}: {ex}")
    global _update_channel_ok
    if UPDATE_CHANNEL_ID and not _update_channel_ok:
        try:
            await (bot.get_channel(UPDATE_CHANNEL_ID) and asyncio.sleep(0) or bot.fetch_channel(UPDATE_CHANNEL_ID))
            _update_channel_ok = True
        except discord.DiscordException as ex:
            errors.append(f"update channel {UPDATE_CHANNEL_ID} inaccessible: {ex}")
            print(f"[bot] cannot access update channel {UPDATE_CHANNEL_ID}: {ex}")
    _set_error(" | ".join(errors) if errors else "")


# --------------------------------------------------------------------------- #
# Client Online Update Tracking (separate UPDATE_CHANNEL_ID)
# --------------------------------------------------------------------------- #
def _client_key(uid: str, op: str) -> str:
    if uid:
        return uid
    clean_op = (op or "").strip()
    if clean_op and clean_op.lower() not in ("unknown", "-"):
        return f"op:{clean_op}"
    return ""


def _is_update_approved(uid: str, op: str) -> bool:
    if uid and uid in _update_approved:
        return True
    clean_op = (op or "").strip()
    if clean_op and f"op:{clean_op}" in _update_approved:
        return True
    return False


def _build_client_update_payload(key: str, c: dict) -> dict:
    uid = c.get("uid") or "-"
    name = c.get("name") or "Unknown"
    op = c.get("op") or "unknown"
    pc = c.get("pc") or "-"
    ver = c.get("ver") or "1.0.0"
    approved = _is_update_approved(c.get("uid") or "", op)
    already_latest = bool(_update_version and ver == _update_version)
    offline = bool(c.get("offline"))
    upd = str(c.get("upd") or "").strip()
    upd_line = f"\n**Updater:** {upd}" if (upd and not already_latest) else ""
    if not already_latest and "/untagged-" in (_update_url or ""):
        upd_line += ("\n**Updater:** target url is a DRAFT asset - publish the "
                     "release and paste the tagged link")
    if approved and already_latest:
        status = "UPDATED"
    elif approved:
        status = "UPDATE APPROVED"
    elif offline:
        status = "OFFLINE"
    else:
        status = "ONLINE"
    status_tag = f" *({status})*"
    target_info = f"`{_update_version}`" if _update_version else "`not set`"
    driver_info = "driver `set`" if _update_driver_url else "driver `not set`"

    accessory = (
        {
            "type": 2,
            "style": 4,  # red Revoke
            "label": "Revoke",
            "custom_id": f"revoke_upd:{key}",
        }
        if approved
        else {
            "type": 2,
            "style": 3,  # green Give Update
            "label": "Give Update",
            "custom_id": f"give_upd:{key}",
        }
    )

    return {
        "flags": IS_COMPONENTS_V2,
        "components": [
            {
                "type": 17,
                "accent_color": 0x2ECC71 if approved else 0x5865F2,
                "components": [
                    {
                        "type": 9,
                        "components": [
                            {
                                "type": 10,
                                "content": (
                                    f"**CLIENT ONLINE**{status_tag}\n"
                                    f"**Name:** `{name}` · **UID:** `{uid}` · **Operator:** `{op}`\n"
                                    f"**PC:** `{pc}` · **Current Ver:** `{ver}` · **Target:** {target_info} · {driver_info}"
                                    f"{upd_line}"
                                ),
                            }
                        ],
                        "accessory": accessory,
                    }
                ],
            }
        ],
    }


async def _sync_client_card(key: str, force: bool = False) -> None:
    if not UPDATE_CHANNEL_ID or not bot.is_ready():
        return
    c = _clients.get(key)
    if not c:
        return
    approved = _is_update_approved(c.get("uid") or "", c.get("op") or "")
    sig = (
        f"{c.get('uid')}|{c.get('name')}|{c.get('op')}|{c.get('pc')}|"
        f"{c.get('ver')}|{approved}|{bool(c.get('offline'))}|{_update_version}|"
        f"{c.get('upd') or ''}"
    )
    if not force and c.get("sig") == sig:
        return
    if c.get("syncing"):
        return

    c["syncing"] = True
    payload = _build_client_update_payload(key, c)
    try:
        mid = c.get("message_id")
        if mid:
            await bot.http.request(
                Route(
                    "PATCH",
                    "/channels/{channel_id}/messages/{message_id}",
                    channel_id=UPDATE_CHANNEL_ID,
                    message_id=mid,
                ),
                json=payload,
            )
        else:
            created = await bot.http.request(
                Route("POST", "/channels/{channel_id}/messages", channel_id=UPDATE_CHANNEL_ID),
                json=payload,
            )
            c["message_id"] = str(created.get("id") or "")
        c["sig"] = sig
    except discord.HTTPException as ex:
        print(f"[update] card sync failed for {key}: {ex}")
    finally:
        c["syncing"] = False


async def _track_client(uid: str, name: str, op: str, ver: str, pc: str = "",
                        upd: str = "") -> None:
    key = _client_key(uid, op)
    if not key:
        return
    # Migrate an op:<op> placeholder card once the player's UID becomes known.
    op_key = _client_key("", op)
    if uid and op_key and op_key in _clients and key not in _clients:
        old = _clients.pop(op_key)
        if op_key in _update_approved:
            _update_approved.add(uid)
            _save_updates()
        _clients[key] = old
    elif uid and op_key and op_key in _clients and key in _clients:
        # Both the op placeholder and the real uid card exist. Once the uid is
        # known the placeholder is stale, so drop it (and its message) to keep
        # the channel one-card-per-client.
        stale = _clients.pop(op_key)
        mid = str(stale.get("message_id") or "")
        if mid and UPDATE_CHANNEL_ID and bot.is_ready():
            try:
                await bot.http.request(
                    Route(
                        "DELETE",
                        "/channels/{channel_id}/messages/{message_id}",
                        channel_id=UPDATE_CHANNEL_ID,
                        message_id=mid,
                    )
                )
            except discord.HTTPException as ex:
                print(f"[update] stale op card delete failed: {ex}")

    c = _clients.setdefault(key, {})
    if uid:
        c["uid"] = uid
    if name and name != "Unknown":
        c["name"] = name
    elif not c.get("name"):
        c["name"] = name or "Unknown"
    if op and op != "unknown":
        c["op"] = op
    elif not c.get("op"):
        c["op"] = op or "unknown"
    if pc:
        c["pc"] = pc
    elif not c.get("pc"):
        c["pc"] = "-"
    if ver:
        c["ver"] = ver
    if upd:
        c["upd"] = upd
    c["seen"] = time.monotonic()
    c["offline"] = False
    await _sync_client_card(key)


async def _housekeeping() -> None:
    """Create each room's message as soon as its coalesce window ends.

    Without this, the first post would wait for the *next* presence packet
    (five seconds later) even though every client already reported in.

    Also flips a client card to OFFLINE when its heartbeat/control poll has
    been quiet for a while, so the update channel reflects who is really online.
    """
    last_client_sweep = 0.0
    while True:
        await asyncio.sleep(0.3)
        if not bot.is_ready():
            continue
        now = time.monotonic()
        _prune(now)
        for key, entry in list(_matches.items()):
            if entry.get("ended") or entry.get("message_id") or entry.get("creating"):
                continue
            if now >= entry.get("create_after", 0.0):
                try:
                    await _sync_entry_message(key, entry, now)
                except Exception as exc:  # never kill the loop
                    print(f"[bot] housekeeping failed for {key}: {exc}")

        if UPDATE_CHANNEL_ID and (now - last_client_sweep) >= 15.0:
            last_client_sweep = now
            for key, client in list(_clients.items()):
                offline = (now - float(client.get("seen") or 0.0)) > 90.0
                if bool(client.get("offline")) != offline:
                    client["offline"] = offline
                    try:
                        await _sync_client_card(key, force=True)
                    except Exception as exc:
                        print(f"[update] offline sync failed for {key}: {exc}")


@bot.event
async def on_ready():
    global _synced, _house_task
    await _ensure_channels()
    if _house_task is None or _house_task.done():
        _house_task = asyncio.create_task(_housekeeping())
    if not _synced:
        try:
            if GUILD_IDS:
                for gid in GUILD_IDS:
                    guild_obj = discord.Object(id=gid)
                    tree.copy_global_to(guild=guild_obj)
                    await tree.sync(guild=guild_obj)
            else:
                await tree.sync()
            _synced = True
            print(f"[bot] slash commands synced (guilds={GUILD_IDS or 'global'})")
        except discord.DiscordException as ex:
            print(f"[bot] slash command sync failed: {ex}")
    print(f"[bot] logged in as {bot.user} | channels={CHANNEL_IDS}")


@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type != discord.InteractionType.component:
        return
    cid = str((interaction.data or {}).get("custom_id", ""))
    if cid.startswith("kick:"):
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Only **Administrators** can kick players.", ephemeral=True
            )
            return
        uid = cid.split(":", 1)[1].strip()
        await interaction.response.defer(ephemeral=True)
        await _apply_kick(uid)
        await interaction.followup.send(
            f"**Kicked** `{uid}` — panel locked. Click **Unlock** on the match message or run `/removekick {uid}` to unlock.",
            ephemeral=True,
        )
    elif cid.startswith("unlock:"):
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Only **Administrators** can unlock players.", ephemeral=True
            )
            return
        uid = cid.split(":", 1)[1].strip()
        await interaction.response.defer(ephemeral=True)
        await _apply_unlock(uid)
        await interaction.followup.send(
            f"**Unlocked** `{uid}` — their panel will unlock within ~2s.",
            ephemeral=True,
        )
    elif cid.startswith("give_upd:"):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only **Administrators** can approve updates.", ephemeral=True)
            return
        key = cid.split(":", 1)[1].strip()
        await interaction.response.defer(ephemeral=True)
        _update_approved.add(key)
        c = _clients.get(key) or {}
        if c.get("op"):
            _update_approved.add(f"op:{c['op']}")
        if c.get("uid"):
            _update_approved.add(c["uid"])
        _save_updates()
        await _sync_client_card(key, force=True)
        # An op-only placeholder and the real uid card can both exist; refresh
        # the uid card too so the status/button match no matter which was clicked.
        if c.get("uid") and c.get("uid") != key:
            await _sync_client_card(c["uid"], force=True)
        note = "" if (_update_url and _update_version) else "\n⚠️ Set `UPDATE_VERSION` & `UPDATE_URL` (or run `/setupdate`) so the client knows what to download."
        if "/untagged-" in (_update_url or ""):
            note += "\n⚠️ `UPDATE_URL` is a **draft** asset (`untagged-...`). Publish the release and paste the tagged link."
        cver = str(c.get("ver") or "").strip()
        if _update_version and cver and cver == _update_version:
            note += (f"\n⚠️ This client already reports `{cver}` — the bot will not offer an "
                     f"update when current == target. Bump `kAppVersion`, rebuild, upload "
                     f"a new asset and set a new `UPDATE_VERSION`.")
        await interaction.followup.send(f"**Update approved** for `{key}`.{note}", ephemeral=True)
    elif cid.startswith("revoke_upd:"):
        if not _is_admin(interaction):
            await interaction.response.send_message("Only **Administrators** can revoke updates.", ephemeral=True)
            return
        key = cid.split(":", 1)[1].strip()
        await interaction.response.defer(ephemeral=True)
        _update_approved.discard(key)
        c = _clients.get(key) or {}
        if c.get("op"):
            _update_approved.discard(f"op:{c['op']}")
        _save_updates()
        await _sync_client_card(key, force=True)
        await interaction.followup.send(f"**Update revoked** for `{key}`.", ephemeral=True)


@tree.command(name="status", description="Show active match tracking status")
async def cmd_status(interaction: discord.Interaction):
    now = time.monotonic()
    _prune(now)
    active_count = sum(len(_active_members(v, now)) for v in _matches.values())
    embed = discord.Embed(title="Bot Status", color=discord.Color.from_rgb(184, 29, 19))
    embed.add_field(name="Active Matches", value=str(len(_matches)), inline=True)
    embed.add_field(name="Active Players", value=str(active_count), inline=True)
    embed.add_field(name="Kicked UIDs", value=str(len(_kicked)), inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="kick", description="Lock/kick a UID from the match logger (Admin only)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(uid="Target player UID")
async def cmd_kick(interaction: discord.Interaction, uid: str):
    if not _is_admin(interaction):
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    await _apply_kick(uid)
    await interaction.followup.send(
        f"**Kicked** `{uid.strip()}` — panel locked until `/removekick {uid.strip()}`.",
        ephemeral=True,
    )


@tree.command(name="removekick", description="Unlock a previously kicked UID (Admin only)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(uid="Target player UID")
async def cmd_removekick(interaction: discord.Interaction, uid: str):
    if not _is_admin(interaction):
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    clean = uid.strip()
    await interaction.response.defer(ephemeral=True)
    await _apply_unlock(clean)
    await interaction.followup.send(
        f"**Unlocked** `{clean}` — their panel will unlock within ~2s.",
        ephemeral=True,
    )


@tree.command(name="kicklist", description="List currently locked/kicked UIDs (Admin only)")
@app_commands.default_permissions(administrator=True)
async def cmd_kicklist(interaction: discord.Interaction):
    if not _is_admin(interaction):
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    if not _kicked:
        await interaction.response.send_message("No UIDs are currently locked.", ephemeral=True)
        return
    body = "\n".join(f"- `{uid}`" for uid in sorted(_kicked))
    await interaction.response.send_message(f"**Locked UIDs ({len(_kicked)}):**\n{body[:1800]}", ephemeral=True)


@tree.command(name="setupdate", description="Set target version, EXE url and optional driver url (Admin only)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    version="New version tag, e.g. 1.0.3",
    url="Direct HTTPS client .exe download URL (GitHub Release)",
    driver="Optional direct HTTPS driver .exe URL",
)
async def cmd_setupdate(interaction: discord.Interaction, version: str, url: str,
                        driver: str = ""):
    global _update_version, _update_url, _update_driver_url
    if not _is_admin(interaction):
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    clean_url = url.strip()
    if not clean_url.startswith("https://"):
        await interaction.response.send_message("URL must start with `https://`.", ephemeral=True)
        return
    clean_driver = driver.strip()
    if clean_driver and not clean_driver.startswith("https://"):
        await interaction.response.send_message(
            "Driver URL must start with `https://` (or pass `none` to clear).",
            ephemeral=True,
        )
        return

    _update_version = version.strip()
    _update_url = clean_url
    if clean_driver.lower() in ("none", "off", "-"):
        _update_driver_url = ""
    elif clean_driver:
        _update_driver_url = clean_driver
    _save_updates()
    driver_line = f"\n- Driver: `{_update_driver_url}`" if _update_driver_url else ""
    await interaction.response.send_message(
        f"**Update target set:**\n- Version: `{_update_version}`\n- URL: `{_update_url}`{driver_line}",
        ephemeral=True,
    )
    for k in list(_clients.keys()):
        await _sync_client_card(k, force=True)


@tree.command(name="giveupdate", description="Approve online update for a UID or operator name (Admin only)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(target="Player UID or Operator username")
async def cmd_giveupdate(interaction: discord.Interaction, target: str):
    if not _is_admin(interaction):
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    t = target.strip()
    _update_approved.add(t)
    if not t.isdigit():
        _update_approved.add(f"op:{t}")
    _save_updates()
    await interaction.response.send_message(f"**Update approved** for `{t}`.", ephemeral=True)
    for k in list(_clients.keys()):
        await _sync_client_card(k)


@tree.command(name="revokeupdate", description="Revoke online update approval for a UID or operator (Admin only)")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(target="Player UID or Operator username")
async def cmd_revokeupdate(interaction: discord.Interaction, target: str):
    if not _is_admin(interaction):
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    t = target.strip()
    _update_approved.discard(t)
    _update_approved.discard(f"op:{t}")
    _save_updates()
    await interaction.response.send_message(f"**Update revoked** for `{t}`.", ephemeral=True)
    for k in list(_clients.keys()):
        await _sync_client_card(k)


# --------------------------------------------------------------------------- #
# HTTP endpoints for the EXE (aiohttp.web)
# --------------------------------------------------------------------------- #
async def handle_health(_request: web.Request) -> web.Response:
    now = time.monotonic()
    _prune(now)
    matches = {k: len(_active_members(v, now)) for k, v in _matches.items()}
    channels = {str(cid): (cid in _log_channels) for cid in CHANNEL_IDS}
    return web.json_response(
        {
            "ok": True,
            "version": BOT_VERSION,
            "bot_ready": bot.is_ready(),
            "bot_user": str(bot.user) if bot.user else None,
            "guilds": len(bot.guilds),
            "channel_ok": bool(CHANNEL_IDS) and all(cid in _log_channels for cid in CHANNEL_IDS),
            "channels": channels,
            "update_channel_ok": _update_channel_ok if UPDATE_CHANNEL_ID else None,
            "update_version": _update_version or None,
            "update_url_set": bool(_update_url),
            "last_error": _last_error or None,
            "kicked": len(_kicked),
            "matches": matches,
        }
    )


async def handle_control(request: web.Request) -> web.Response:
    uid = _norm_id(request.query.get("uid"))
    name = str(request.query.get("name") or "").strip()[:32]
    op = str(request.query.get("op") or "").strip()[:32]
    ver = str(request.query.get("ver") or "").strip()[:32]
    pc = str(request.query.get("pc") or "").strip()[:64]
    upd = str(request.query.get("upd") or "").strip()[:120]
    now = time.monotonic()
    _prune(now)

    if uid or op:
        await _track_client(uid, name, op, ver, pc, upd)

    kicked = uid in _kicked if uid else False
    roster = _roster_for(uid) if uid else []

    update_info = None
    if (
        not kicked
        and _update_url
        and _update_version
        and ver != _update_version
        and _is_update_approved(uid, op)
    ):
        update_info = {"version": _update_version, "url": _update_url}
        if _update_driver_url:
            update_info["driver_url"] = _update_driver_url

    return web.json_response(
        {"uid": uid, "kicked": kicked, "roster": roster, "update": update_info}
    )


async def handle_debug(request: web.Request) -> web.Response:
    """Inspect exactly what the bot grouped and would render.

    GET /debug            -> every live room
    GET /debug?key=room:123
    """
    now = time.monotonic()
    _prune(now)
    key = str(request.query.get("key") or "").strip()
    if key.isdigit():
        key = "room:" + key
    keys = [key] if key else list(_matches.keys())
    out: dict[str, dict] = {}
    for k in keys:
        entry = _matches.get(k)
        if entry is None:
            continue
        members = _sort_members(_display_members(entry, now))
        colors, team_mode = _resolve_teams(members)
        side_name = {0: "TEAM 1", 1: "TEAM 2"}
        out[k] = {
            "mode": entry.get("mode") or "",
            "message_id": entry.get("message_id"),
            "created": _fmt_ist(entry.get("created_wall")),
            "frozen": _frozen(entry),
            "ended": bool(entry.get("ended")),
            "team_mode": team_mode,
            "active_uids": [m["uid"] for m in _active_members(entry, now)],
            "members": [
                {
                    "uid": m["uid"],
                    "name": m["name"],
                    "operator": m["operator"],
                    "reported_team_index": m.get("team_index"),
                    "resolved_side": side_name.get(colors.get(m["uid"])),
                    "team": bool(m["team"]),
                    "team_known": bool(m.get("team_known")),
                    "in_match": bool(m["in_match"]),
                    "kicked": bool(m.get("kicked")),
                    "nearby": [
                        {"uid": nb.get("uid"), "name": nb.get("name"), "is_team": nb.get("is_team")}
                        for nb in (m.get("nearby") or [])
                    ],
                    "age_s": round(now - m["seen"], 1),
                }
                for m in members
            ],
            "rendered": _render_text(entry, now),
        }
    return web.json_response(
        {"ok": True, "version": BOT_VERSION, "now": _fmt_ist(), "matches": out}
    )


async def handle_presence(request: web.Request) -> web.Response:
    try:
        packet = await request.json()
        if not isinstance(packet, dict):
            return web.Response(status=400, text="packet must be a JSON object")
    except Exception:
        return web.Response(status=400, text="bad json")

    uid = _norm_id(packet.get("local_uid"))
    try:
        await _track_client(
            uid,
            str(packet.get("local_name") or ""),
            str(packet.get("keyauth_user") or ""),
            str(packet.get("ver") or ""),
            str(packet.get("pc") or ""),
        )
    except Exception as exc:
        print(f"[http] client track error: {exc}")
    try:
        await _update_match(packet)
    except Exception as exc:
        print(f"[http] presence error: {exc}")

    roster = _roster_for(uid) if uid else []
    kicked = uid in _kicked if uid else False
    return web.json_response(
        {
            "ok": True,
            "kicked": kicked,
            "key": _room_key(packet) or "",
            "roster": roster,
        }
    )


async def start_http_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/control", handle_control)
    app.router.add_get("/roster", handle_control)
    app.router.add_get("/debug", handle_debug)
    app.router.add_post("/presence", handle_presence)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, HOST, PORT)
    await site.start()
    print(f"[http] listening on http://{HOST}:{PORT}")
    return runner


async def main() -> None:
    runner = await start_http_server()
    try:
        async with bot:
            await bot.start(BOT_TOKEN)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
