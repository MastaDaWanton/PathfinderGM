"""The campaign overlay.

The World Bible export stays pristine source of truth; everything play changed lives here,
keyed by the export's durable entity ids. So the same world can host several campaigns,
and re-exporting a world never clobbers one.

A file, not a database — readable in a text editor, and no migrations to run inside a
frozen app.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from django.conf import settings

from pathfindergm import files
from rules.bestiary import instantiate
from rules.dice import Dice
from rules.engine import BloodPool, Engine, Manifestation, Scene, Ward
from rules.guards import from_dict as guard_from_dict
from rules.sheet import from_dict, load_pc, to_dict
from world.loader import load_cached

# 2: actors are saved as `people`, each with the place it stands in, and `minted` (the
# ref high-water mark) rides along. Bumped rather than left at 1 because an older build
# opening a `people` save would read `actors` as empty and hand the player a dead game
# with no sentence naming the cause; with the version refused, the sentence is there.
SAVE_VERSION = 2

# The saves kept beside each campaign, newest first: `<id>.json.1` is the turn before.
BACKUPS_KEPT = 3

# The turn log rows kept whole; older ones are slimmed to what play still reads.
# Measured 2026-11-15 on the owner's 2026-11-05 save: 94 rows for 13 turns, 75 KB, 5.7 KB
# a turn and 37% of the file, and 45 KB of it diagnostics nothing reads past the last few
# turns (beat-verify, beat-reading, truth-checks, tells-faith, speech-tags, the prose
# row's 1.7 KB of `attempts`). Every save rewrites the whole file and fsyncs it under the
# game lock, so a 1,000-turn game would be rewriting ~6 MB per save, four copies kept.
# The window is ~40 turns: every backward reader (the GM view, the last turn's tells,
# `_gone_since_narrated`, the four suggestion turns, the player's 30-row log) looks back
# one or a few turns. Rows are slimmed, never dropped, so `len(turn_log)` — which the
# roster and the home page show as turns played — does not move.
TURN_LOG_WHOLE = 300
# What an old row keeps: the Journal's history (play/history.py) reads the event rows'
# intents and outcomes with their clock and place; every other row keeps its kind.
_EVENT_KEEPS = ("kind", "clock", "at", "level", "intents", "outcomes", "error", "transcript_at")
_OTHER_KEEPS = ("kind", "clock", "at")


def _slim_turn_log(log: list) -> list:
    """`log` with every row older than the last TURN_LOG_WHOLE cut to what is read."""
    from .history import EVENT_ROWS

    cut = len(log) - TURN_LOG_WHOLE
    if cut <= 0:
        return log
    old = []
    for row in log[:cut]:
        if isinstance(row, dict):
            keeps = _EVENT_KEEPS if row.get("kind") in EVENT_ROWS else _OTHER_KEEPS
            row = {k: row[k] for k in keeps if k in row}
        old.append(row)
    return old + log[cut:]


class NewerSave(ValueError):
    """The save was written by a newer build. Not damage: refused, never restored.

    Measured the day backups arrived (2026-09-25): `test_a_save_from_an_older_build_still
    _opens` caught the first cut "restoring" a version-3 save from its version-2 backup —
    rolling the player's newer game back a turn and setting it aside, when the only right
    answer is "update the app"."""


class UnreadableSave(RuntimeError):
    """A campaign file exists and this build cannot read it.

    Raised rather than handled, because the only alternative the code had was to rename
    the save and start a new game over it — which is what it did, silently, for every
    kind of load failure. A campaign is the most valuable thing in the user's data
    directory and the least replaceable; the app may refuse to open one, and may never
    decide on the player's behalf that it is gone.
    """


def _current_prop(rec: dict) -> dict:
    """A scene record as it reads today. A grant (`Engine._mark_granted`) keeps the
    ingredient ids it put in the satchel, and `granted_line` reads those ids back off the
    satchel — which `sheet._current_materials` migrates. A grant still holding "elysium"
    beside a satchel holding "nullgrass" said the herbs were all spent (review,
    2026-10-30). A renamed id loses the name stored with it, which was the old name; the
    line looks the ingredient's own name up instead."""
    from rules.sheet import current_material_ids, material_renames

    g = rec.get("granted")
    renamed = material_renames()
    if not isinstance(g, dict) or not renamed:
        return rec
    ids = g.get("ids")
    if isinstance(ids, dict):
        names = {k: v for k, v in (g.get("names") or {}).items() if k not in renamed}
        rec["granted"] = {**g, "ids": current_material_ids(ids, renamed),
                          "names": current_material_ids(names, renamed)}
    return rec


def _grid(raw: dict | None):
    """Rebuild a map from a save, or None for the scenes that never had one.

    Squares arrive from JSON as lists and have to go back to tuples: a list is unhashable
    and every set operation in `rules.grid` would raise, which is a crash at load rather
    than a wrong answer — but only for saves that actually carry terrain, so it would ship
    perfectly happily until the first map with a wall in it.
    """
    if not raw:
        return None
    from rules.grid import Grid

    return Grid(
        width=int(raw.get("width", 20)),
        height=int(raw.get("height", 20)),
        difficult={tuple(p) for p in raw.get("difficult", [])},
        blocked={tuple(p) for p in raw.get("blocked", [])},
        obscuring={tuple(p) for p in raw.get("obscuring", [])},
        floor={tuple(int(n) for n in k.split(",")): int(v)
               for k, v in (raw.get("floor") or {}).items()},
        ceiling=raw.get("ceiling"),
        parapet={tuple(int(n) for n in k.split(",")): int(v)
                 for k, v in (raw.get("parapet") or {}).items()},
    )

def _portable_world_source(source: str | Path) -> str:
    """The form of a world path that survives a relaunch.

    A frozen onefile app extracts its bundle to a per-launch temp dir (_MEIxxxxx)
    that dies with the process. Three live saves carried world_source anchored
    there, and the home page 500'd on every launch after the one that wrote them —
    the derived-cache trap, as an absolute path. Anything under the bundle is
    stored relative to it; everything else (imported worlds in the data dir) keeps
    its absolute path, which is stable.
    """
    from pathfindergm.paths import resource_root

    p = Path(source)
    try:
        return p.relative_to(resource_root()).as_posix()
    except ValueError:
        return str(p)


def _resolve_world_source(source: str | Path) -> Path:
    """The path to actually open, healed on read like `biome` is.

    Relative means bundled — anchored to this launch's resource root. An absolute
    path that no longer exists but points through a _MEI dir is a poisoned save
    from before paths were stored portably: re-anchor its tail onto the current
    bundle rather than asking anyone to migrate a save by hand.
    """
    from pathfindergm.paths import resource_root

    p = Path(source)
    if not p.is_absolute():
        return resource_root() / p
    if not p.exists():
        parts = p.parts
        for i, part in enumerate(parts):
            if part.startswith("_MEI"):
                return resource_root().joinpath(*parts[i + 1:])
    return p


# The campaign a fresh install starts in, before anyone has been enrolled.
DEFAULT_CAMPAIGN = "slice"

# The town of Pangrella in the shipped export, by durable id. Not by name: the world is
# also called Pangrella.
PANGRELLA_TOWN = "5bbd0c40345f"


@dataclass
class Campaign:
    id: str
    world_source: str
    scene: Scene
    history: list[dict] = field(default_factory=list)   # the GM's own message history
    transcript: list[dict] = field(default_factory=list)  # what the player sees
    turn_log: list[dict] = field(default_factory=list)   # every roll, auditable
    # What happened in the turns the context budget has since cut. Built from the
    # engine's own outcomes, written once per turn and never rewritten, and holding
    # no numbers at all — see gm/ledger.py and docs/memory-policy.md.
    ledger: list[dict] = field(default_factory=list)
    seed: int | None = None
    # What the GM proposed last turn, so a turn that simply replays the previous
    # one can be spotted. Stored as a signature rather than the intents themselves:
    # it is only ever compared, never resolved.
    last_intent_signature: list = field(default_factory=list)
    # Which character on the roster is playing this campaign, and whether the
    # campaign has ended with them. A death ends the campaign, not the app.
    character_id: str = ""
    ended: str = ""
    # Chains the player has named and kept, so a working recipe is a thing you build once.
    # Per campaign rather than per character: a recipe is knowledge about the world's
    # ingredients, and it should outlive the herbalist who wrote it down.
    recipes: list[dict] = field(default_factory=list)
    # The two or three things the GM last offered the player. Saved so that closing the
    # app and coming back does not drop the prompts they were looking at. Replaced every
    # turn rather than accumulating — they are a live offer, not a record of one.
    suggestions: list[str] = field(default_factory=list)

    @property
    def world(self):
        return load_cached(_resolve_world_source(self.world_source))

    @property
    def location(self):
        return self.world.get(self.scene.location_id)

    @property
    def biome(self) -> str:
        """The ground underfoot: a parse of the party's place, never a stored field.

        This was a read that WROTE — it healed a stored `scene.biome` from the world —
        and the home page reached it, so rendering a list of campaigns could rewrite
        one. The place id carries its ground now and `load` stands an old save
        somewhere real; there is nothing left here to heal.
        """
        return self.scene.biome

    @property
    def story_seed(self) -> int:
        """The number the story draws from — never the dice. Read-only, and read off the
        scene rather than stored here: a second copy is a second store to drift. `seed`
        below is left alone on purpose; see `Scene.story_seed`."""
        return self.scene.story_seed

    @property
    def start_id(self) -> str:
        """Which start document opened this campaign, "" for the legacy opening. Derived
        from `scene.start`, not a stored mirror (docs/fix-interfaces.md §2.4)."""
        return str((self.scene.start or {}).get("id", "") or "")

    def engine(self) -> Engine:
        return Engine(self.scene, Dice(self.seed), world=self.world)

    # --- persistence ------------------------------------------------------------------

    def path(self) -> Path:
        d = Path(settings.CAMPAIGN_DIR)
        d.mkdir(parents=True, exist_ok=True)
        return files.child(d, self.id)

    def save(self) -> Path:
        # Version-stamped because this file lives in the user data directory and outlives
        # every reinstall — the trap that served a five-day-old stylesheet across four
        # versions of World Bible.
        self.turn_log = _slim_turn_log(self.turn_log)
        payload = {
            "save_version": SAVE_VERSION,
            "id": self.id,
            "world_source": _portable_world_source(self.world_source),
            "seed": self.seed,
            "scene": {
                "location_id": self.scene.location_id,
                # THE STORE, not the view: an actor in the next room is still an actor
                # in the campaign. Each carries `at`.
                "people": {r: to_dict(a) for r, a in self.scene.people.items()},
                "minted": self.scene.minted,
                "zones": self.scene.zones,
                # Terrain is stored as lists of squares rather than a dense array: a
                # battlefield is mostly ordinary floor, and a 40x40 map of the word
                # "normal" is 1,600 entries in every save file for no information.
                "grid": None if self.scene.grid is None else {
                    "width": self.scene.grid.width,
                    "height": self.scene.grid.height,
                    "difficult": sorted(self.scene.grid.difficult),
                    "blocked": sorted(self.scene.grid.blocked),
                    "obscuring": sorted(self.scene.grid.obscuring),
                    # The heightmap and the roof. Sparse like the terrain sets, and
                    # saved rather than re-derived: `floorplan` laid the room, but a
                    # spell can raise ground and a fight can knock a roof in, so what
                    # is on the board at the end of a round is not always what the
                    # plan said. A save that dropped these gave a flier unlimited air
                    # on reload and quietly took away everybody's higher ground.
                    "floor": {f"{x},{y}": v for (x, y), v in self.scene.grid.floor.items()},
                    "ceiling": self.scene.grid.ceiling,
                    "parapet": {f"{x},{y}": v
                                for (x, y), v in self.scene.grid.parapet.items()},
                },
                "positions": {r: list(p) for r, p in self.scene.positions.items()},
                # Saved because a fight can be put down mid-round. Losing it would hand
                # everybody a fresh attack of opportunity for reloading.
                "reacted": self.scene.reacted,
                "guards": [g.as_dict() for g in self.scene.guards],
                "pools": [b.as_dict() for b in self.scene.pools],
                # The standing hazards. Both of these had as_dict and from_dict written
                # and NEITHER was ever called by anything: a save/reload mid-fight
                # silently deleted every fog cloud, wall of stone, thorn body and bleed
                # ward in the scene, while the grid kept the squares they had claimed.
                "wards": [w.as_dict() for w in self.scene.wards],
                "manifests": [m.as_dict() for m in self.scene.manifests],
                "initiative": self.scene.initiative,
                "acted": sorted(self.scene.acted),
                "attacked": sorted(self.scene.attacked),
                "turn": self.scene.turn,
                "turn_is_next": self.scene.turn_is_next,
                "sides": self.scene.sides,
                "round": self.scene.round,
                "clock_minutes": self.scene.clock_minutes,
                "thread": dict(self.scene.thread),
                "cast": [dict(e) for e in self.scene.cast],
                "props": [dict(e) for e in self.scene.props],
                "fallen": dict(self.scene.fallen),
                "heat": dict(self.scene.heat),
                "market_taken": self.scene.market_taken,
                # Written by `spawn` and read by `begin_encounter`, which is the next
                # turn — so the one field whose entire life spans a turn boundary was
                # the one the save dropped. A restart between the ambush being set up
                # and the fight starting put every archer back at the forty-foot
                # default, however far the spawn said they were.
                "spawn_feet": self.scene.spawn_feet,
                "rewarded": dict(self.scene.rewarded),
                "guarded_finds": [dict(g) for g in self.scene.guarded_finds],
                "cards": [dict(c) for c in self.scene.cards],
                "said": dict(self.scene.said),
                # The hooks' pace and the character's goals (`rules/cards.py`), written only
                # once play has made them: a save from before them round-trips unchanged
                # (tests/test_s4_state_and_arrival.py holds the owner's saves to that).
                **({"pace": dict(self.scene.pace)} if self.scene.pace else {}),
                **({"goals": [dict(g) for g in self.scene.goals]} if self.scene.goals else {}),
                "routed_xp": [dict(r) for r in self.scene.routed_xp],
                "agreements": list(self.scene.agreements),
                "population": self.scene.population,
                # Residency's arrival mark (rules/residency.py): lost, a reload would read
                # every arrival as unanswered and send the baker home mid-conversation.
                "arrived": self.scene.arrived, "moves": self.scene.moves,
                "settled": self.scene.settled, "came_along": list(self.scene.came_along),
                "founded": [dict(f) for f in self.scene.founded],
                "schemes": [dict(s) for s in self.scene.schemes],
                # Which counters already have somebody behind them. Absent in saves
                # written before keepers, which reads as none staffed yet — so an old
                # campaign gains its smith the next time the party stands in the smithy.
                "staffed": list(self.scene.staffed),
                # And when each of them was last talked round: a 24-hour limit that
                # forgot itself on reload would be no limit at all.
                "swayed": dict(self.scene.swayed),
                # A hull does not heal and a chase does not reset: both survive a reload.
                "vessels": [dict(v) for v in self.scene.vessels],
                "sea": dict(self.scene.sea),
                # How much of an interrupted road is still to walk.
                "road": dict(self.scene.road),
                # WHICH place they are standing in, by id. The list of places is
                # derived (rules.places.spots_for is deterministic and seeded off the
                # location's own id), so there is nothing else here to save and no way
                # for a stored list to drift from the generator that made it.
                "at": self.scene.at,
                "pending_intents": self.scene.pending_intents,
                "pending_outcomes": self.scene.pending_outcomes,
                "pending_partial": self.scene.pending_partial,
                "awaiting": self.scene.awaiting,
            },
            "history": self.history,
            "transcript": self.transcript,
            "turn_log": self.turn_log,
            "ledger": self.ledger,
            "last_intent_signature": self.last_intent_signature,
            "character_id": self.character_id,
            "recipes": self.recipes,
            "suggestions": self.suggestions,
            "ended": self.ended,
        }
        # The fix pass's scene fields (docs/fix-interfaces.md §2.4), each written only
        # when it differs from what `load` reads a save without it as — so every save
        # written before them comes back out byte for byte (the G1 proof), and they sit
        # after every older key rather than among them. The story seed's "default" is
        # the one `load` derives from the campaign id, not zero: written whenever it
        # differed from zero, the first save after the update would have rewritten
        # every campaign on disk.
        from . import opening

        kept = {
            "story_seed": (self.scene.story_seed, opening._seed_from(self.id)),
            "start": (dict(self.scene.start), {}),
            "spoken_for": (list(self.scene.spoken_for), []),
            "acquainted": (list(self.scene.acquainted), []),
            "conversation_log": ([dict(e) for e in self.scene.conversation_log], []),
            "conversation_seq": (int(self.scene.conversation_seq), 0),
            # The campaign's first minute, for `since(campaign)` (pt-schemes, 2026-11-28).
            "began": (int(self.scene.began), 0),
            # The round each combatant walked in (G2, close-and-strike). Saved for the
            # reason `reacted` is: a fight put down mid-turn would otherwise hand back a
            # move action already walked.
            "move_spent": (dict(self.scene.move_spent), {}),
            # The round a drink spent the standard action (2026-11-13): saved for the
            # reason `move_spent` is.
            "standard_spent": (dict(self.scene.standard_spent), {}),
            # The round each combatant last attacked on its own turn (Furious Focus's
            # first attack, feat loop b2): saved for the reason `move_spent` is.
            "swung": (dict(self.scene.swung), {}),
            # Feat loop b7-scoped: the round's last hit (Broken Wing Gambit): the same reason.
            "last_hit": ({k: list(v) for k, v in self.scene.last_hit.items()}, {}),
            # The round a swift or immediate action spent (feat loop b2): the same reason.
            "swift_spent": (dict(self.scene.swift_spent), {}),
            # The round's walking (feat loop b5-core, the 5-foot step): the same reason.
            "walked": ({k: list(v) for k, v in self.scene.walked.items()}, {}),
            # What the player last struck with this fight (`Scene.means`, 2026-10-09):
            # saved for the reason `move_spent` is, a fight put down mid-turn.
            "means": ({k: dict(v) for k, v in self.scene.means.items()}, {}),
            # Where the party has stood (the fog-of-war place chart). Its default is what
            # `load` reads a save without it as — where the party stands now — so a
            # campaign that has not moved since the update is written exactly as before.
            "been": (self.scene.places_been(),
                     [self.scene.at] if self.scene.at else []),
            # Notes and maps written with ink and paper (2026-10-01).
            "writings": ([dict(w) for w in self.scene.writings], []),
            # Places somebody named that the town does not have yet (2026-10-03,
            # rules/heard_places.py): a conversation made them, so nothing derives them.
            "heard_places": ([dict(h) for h in self.scene.heard_places], []),
            # Towns an NPC named and nations' maps read (2026-11-19, rules/heard_towns.py,
            # rules/maps.py): the place maps' knowledge beyond the towns stood in.
            "heard_towns": ({k: dict(v) for k, v in self.scene.heard_towns.items()}, {}),
            "maps_read": (list(self.scene.maps_read), []),
            # Hex travel (2026-11-19, rules/hexes.py): the stored layout and the hexes touched.
            "hexes": (dict(self.scene.hexes), {}),
            # The trade uses spent today (2026-10-07, rules/tradecraft.py): a counter
            # talked round keeps its price, and a thing judged its look, across a save.
            "dealings": ({k: dict(v) for k, v in self.scene.dealings.items()}, {}),
            # The reader's own fixtures (2026-11-11, rules/fixtures.name_one): a barrel
            # the player put a back to keeps its square across a reload and a revisit.
            "fixtures_named": ({k: [dict(f) for f in v]
                                for k, v in self.scene.fixtures_named.items()}, {}),
            # The party's trade goods and how far each market has been pushed
            # (2026-11-14, rules/trade.py).
            "cargo": ([dict(x) for x in self.scene.cargo], []),
            "trade_pressure": ({k: dict(v) for k, v in self.scene.trade_pressure.items()},
                               {}),
            # The walk last asked about (2026-11-28): a reload between the question and
            # the answer keeps it.
            "offered": (dict(self.scene.offered), {}),
        }
        payload["scene"].update({k: v for k, (v, default) in kept.items() if v != default})
        p = self.path()
        # Serialised BEFORE anything on disk moves, so a payload that cannot be written
        # (a set where a list belongs) raises with the last save and its backups intact.
        text = json.dumps(payload, indent=1)
        # The save that was whole becomes `.json.1` (then .2, .3), and the new one lands
        # by rename, never by truncating the only copy — see pathfindergm/files.py.
        # Once per player line, not once per save (review 2026-11-11 finding 22): a turn
        # saves several times (the intents, the prose, each NPC), so rotating on every
        # save let all three backups fall inside the one turn, and a turn that went
        # wrong logically took every copy of the turn before with it. Rotated again when
        # `.1` is missing, so a new campaign's second save already has a backup.
        mark = sum(1 for b in self.transcript
                   if isinstance(b, dict) and b.get("who") == "player")
        if getattr(self, "_backed_up_at", None) != mark or not files.backups(p, keep=1):
            files.keep_backup(p, keep=BACKUPS_KEPT)
            self._backed_up_at = mark
        files.write_text(p, text)

        # Keep the roster's copy of the sheet level with the game. Nothing called
        # `roster.record`, so the roster showed every character at the hit points they
        # were created with: Kesst read 9/9 in the "who is playing" list while her save
        # had her at 3, which is exactly the number you are choosing on.
        if self.character_id:
            from . import roster

            pc = self.scene.pc()
            if pc is not None:
                roster.record(self.character_id, pc, turns_played=len(self.turn_log))
        return p

    @classmethod
    def load(cls, path: Path) -> "Campaign":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        # Older is read; only NEWER is refused. Written `!=`, this made every save-shape
        # change unshippable: bumping SAVE_VERSION would have declared all twelve of the
        # user's existing campaigns unreadable at once, and the recovery path below used
        # to answer that by renaming them and starting a new game. A save from a future
        # build is the one case that genuinely cannot be read, because this code does not
        # know what is in it.
        found = data.get("save_version")
        try:
            found_n = int(found)
        except (TypeError, ValueError):
            found_n = 0
        if found_n > SAVE_VERSION:
            raise NewerSave(
                f"{path.name}: save version {found}, and this build writes "
                f"{SAVE_VERSION}. The campaign was saved by a newer version of "
                f"Pathfinder GM — update the app to open it."
            )
        _mend_hexes(data)
        s = data["scene"]
        scene = Scene(
            location_id=s.get("location_id"),
            zones=s.get("zones", {}),
            grid=_grid(s.get("grid")),
            positions={r: tuple(p) for r, p in (s.get("positions") or {}).items()},
            reacted={k: int(v) for k, v in (s.get("reacted") or {}).items()},
            guards=[guard_from_dict(g) for g in (s.get("guards") or [])],
            pools=[BloodPool.from_dict(b) for b in (s.get("pools") or [])],
            # Constructed directly and appended, never through `Scene.place`. The grid
            # is saved with the fog's squares ALREADY in `grid.obscuring`, so place()
            # would recompute `added` as empty and `lift()` would then leave the room
            # permanently opaque with no fog in it to explain why. The ids are kept for
            # the same class of reason: `Ward.manifest_id` points at them, and re-minting
            # would silently detach every area ward — `_aimed_at` would return nobody
            # and the hazard would fire on no one, with nothing reported.
            wards=[w for w in (Ward.from_dict(x) for x in (s.get("wards") or []))
                   if w is not None],
            manifests=[Manifestation.from_dict(x)
                       for x in (s.get("manifests") or [])],
            initiative=[tuple(t) for t in s.get("initiative", [])],
            acted=set(s.get("acted", [])),
            attacked=set(s.get("attacked", [])),
            move_spent={k: int(v) for k, v in (s.get("move_spent") or {}).items()},
            standard_spent={k: int(v) for k, v in
                            (s.get("standard_spent") or {}).items()},
            swung={k: int(v) for k, v in (s.get("swung") or {}).items()},
            last_hit={k: list(v) for k, v in (s.get("last_hit") or {}).items()
                      if isinstance(v, list)},
            swift_spent={k: int(v) for k, v in (s.get("swift_spent") or {}).items()},
            walked={k: [int(v[0]), str(v[1])] for k, v in (s.get("walked") or {}).items()
                    if isinstance(v, (list, tuple)) and len(v) == 2},
            means={k: dict(v) for k, v in (s.get("means") or {}).items()
                   if isinstance(v, dict)},
            turn=s.get("turn", -1),
            turn_is_next=bool(s.get("turn_is_next", False)),
            sides={k: list(v) for k, v in (s.get("sides") or {}).items()},
            round=s.get("round", 0),
            clock_minutes=s.get("clock_minutes", 0),
            thread=dict(s.get("thread") or {}),
            cast=[dict(e) for e in (s.get("cast") or [])],
            # Absent in saves written before things had records: nothing lies anywhere.
            props=[_current_prop(dict(e)) for e in (s.get("props") or [])],
            fallen={str(k): int(v) for k, v in (s.get("fallen") or {}).items()},
            heat=dict(s.get("heat") or {}),
            # Absent in saves written before shops had shelves: an empty ledger means
            # nothing has been bought today, which is the right answer for them.
            market_taken={str(k): int(v)
                          for k, v in (s.get("market_taken") or {}).items()},
            spawn_feet={str(k): int(v)
                        for k, v in (s.get("spawn_feet") or {}).items()},
            rewarded={str(k): int(v) for k, v in (s.get("rewarded") or {}).items()},
            dealings={str(k): dict(v) for k, v in (s.get("dealings") or {}).items()
                      if isinstance(v, dict)},
            guarded_finds=[dict(g) for g in (s.get("guarded_finds") or [])],
            cards=[dict(c) for c in (s.get("cards") or [])],
            # Absent in saves written before the pools were walked: an empty record
            # means the first line of each pool is next, which is where a new campaign
            # starts too.
            pace=dict(s.get("pace") or {}),
            goals=[dict(g) for g in (s.get("goals") or []) if isinstance(g, dict)],
            said={k: v for k, v in (s.get("said") or {}).items()
                  if k not in ("routed_xp", "agreements")},
            # Their own fields since 2026-09-25; a save written before carries them in
            # `said`, and they are moved over here rather than lost.
            routed_xp=list(s.get("routed_xp") or (s.get("said") or {}).get("routed_xp")
                           or []),
            agreements=list(s.get("agreements") or (s.get("said") or {}).get("agreements")
                            or []),
            population=dict(s.get("population") or {}),
            arrived=int(s.get("arrived") or 0), began=int(s.get("began") or 0),
            moves=int(s.get("moves") or 0),
            settled=int(s.get("settled") or 0),
            came_along=list(s.get("came_along") or []),
            founded=[dict(f) for f in (s.get("founded") or [])],
            # Absent in saves from before named fixtures: the reader has named none.
            fixtures_named={str(k): [dict(f) for f in v if isinstance(f, dict)]
                            for k, v in (s.get("fixtures_named") or {}).items()
                            if isinstance(v, list)},
            heard_places=[dict(h) for h in (s.get("heard_places") or [])],
            heard_towns={str(k): dict(v) for k, v in (s.get("heard_towns") or {}).items()
                         if isinstance(v, dict)},
            maps_read=[str(n) for n in (s.get("maps_read") or [])],
            hexes=dict(s.get("hexes") or {}) if isinstance(s.get("hexes"), dict) else {},
            schemes=[dict(x) for x in (s.get("schemes") or [])],
            staffed=[str(x) for x in (s.get("staffed") or [])],
            swayed={str(k): int(v) for k, v in (s.get("swayed") or {}).items()},
            vessels=[dict(v) for v in (s.get("vessels") or [])],
            cargo=[dict(x) for x in (s.get("cargo") or []) if isinstance(x, dict)],
            trade_pressure={str(k): dict(v) for k, v in (s.get("trade_pressure") or {}).items()
                            if isinstance(v, dict)},
            offered=dict(s.get("offered") or {}),
            sea=dict(s.get("sea") or {}),
            road=dict(s.get("road") or {}),
            at=str(s.get("at") or ""),
            minted=int(s.get("minted", 0) or 0),
            pending_intents=s.get("pending_intents", []),
            pending_outcomes=s.get("pending_outcomes", []),
            pending_partial=s.get("pending_partial", {}),
            awaiting=s.get("awaiting"),
            # The fix pass's fields, each absent from every save written before it and
            # read here at the default `save` leaves out. `story_seed` is filled below,
            # once the campaign id is in hand.
            start=dict(s.get("start") or {}),
            spoken_for=[str(x) for x in (s.get("spoken_for") or [])],
            acquainted=[str(x) for x in (s.get("acquainted") or [])],
            # Whole entries, unknown keys and all: a later build's entry must survive a
            # load and save by this one.
            conversation_log=[dict(e) for e in (s.get("conversation_log") or [])],
            conversation_seq=int(s.get("conversation_seq", 0) or 0),
            # A save from before the record is seeded from where it stands: the one
            # place the campaign can prove the party has been. Guessing more (every
            # place named in the transcript) would draw places onto the player's map
            # that they only heard of.
            been=[str(x) for x in (s.get("been") or ([s["at"]] if s.get("at") else []))],
            writings=[dict(w) for w in (s.get("writings") or []) if isinstance(w, dict)],
        )
        # `people` from a version-2 save, `actors` from a version-1 one. Straight into
        # the store rather than through `add`, because `add` stamps the party's place
        # and the zone, and both were saved. An actor whose dict has NO `at` key was
        # saved before places existed and is healed below; empty is not absent.
        unplaced: list[str] = []
        for ref, a in (s.get("people") or s.get("actors") or {}).items():
            scene.people[ref] = from_dict(a, ref=ref)
            if "at" not in a:
                unplaced.append(ref)
        # The mark heals to the highest ref the save holds ANYWHERE a ref is keyed —
        # a stale `fallen` age or a cast entry can name a ref the store no longer
        # does, and minting it again is the poisoning this exists to end.
        seen = set(scene.people) | set(scene.fallen) | set(scene.spawn_feet) | {
            str(e.get("ref")) for e in scene.cast if e.get("ref")}
        highest = 0
        for r in seen:
            m = re.fullmatch(r"c(\d+)", str(r))
            if m:
                highest = max(highest, int(m.group(1)))
        scene.minted = max(scene.minted, highest)
        # An animal companion's numbers follow its druid's level: re-derived from the
        # companion table on every load (rules/animal_companion.py:sync), so a level
        # gained last session is a bigger wolf this one, and a corrected table reaches a
        # companion already in play. A no-op in every save without one.
        from rules import animal_companion

        animal_companion.sync(scene)
        # NOT here: the feats a class grants outright (`leveling.grant_class_feats`).
        # Tried 2026-10-05 and measured against the owner's own saves: Bobby, a 1st-level
        # wizard, gained Scribe Scroll on load and four saves stopped round-tripping byte
        # for byte (test_s4_state_and_arrival). A character made before then receives
        # them at the next level instead, where the same idempotent call catches up.
        campaign = cls(
            id=data["id"], world_source=data["world_source"], scene=scene,
            history=data.get("history", []), transcript=data.get("transcript", []),
            turn_log=data.get("turn_log", []), ledger=data.get("ledger", []),
            seed=data.get("seed"),
            last_intent_signature=[tuple(t) for t in
                                   data.get("last_intent_signature", [])],
            character_id=data.get("character_id", ""),
            recipes=data.get("recipes", []),
            suggestions=list(data.get("suggestions") or []),
            ended=data.get("ended", ""),
        )
        # A save from before the story seed: derived from the id, the same number
        # `opening.roll` has always fallen back to, so the campaign's story keeps one
        # seed across every load — and `save` leaves it out again while it still equals
        # this, which is what keeps an old save byte-identical.
        from . import opening

        scene.story_seed = (int(s["story_seed"]) if s.get("story_seed") is not None
                            else opening._seed_from(campaign.id))
        # A 0.4.4 hex loop first (playtest 2026-11-20 #3: two hexes each other's parent,
        # the party trapped in the ruins), before anything reads the places.
        from rules import places as places_mod

        places_mod.break_parent_loops(scene.founded)
        campaign._heal_places(str(s.get("biome") or ""), unplaced)
        campaign._retire_stale_masters()
        # A dungeon quest titled after a room the party has not reached (#21, 2026-11-21).
        try:
            engine = campaign.engine()
        except Exception:  # noqa: BLE001 — a world that will not load is reported elsewhere
            engine = None
        if engine is not None:
            from rules import dungeons

            dungeons.mend_quest_words(engine)
            dungeons.mend_traces(engine)
        # The alchemist's half of the alchemy conversion (plan §18): what an old alchemist
        # now knows, the one-time notice, and the old chain recipes dropped. Needs the
        # campaign's recipes beside the character, which is why it is here and not in
        # `from_dict`. A no-op, writing nothing, for a campaign with no old alchemy.
        from rules import alchemy_migration

        alchemy_migration.settle_campaign(campaign)
        # The leatherworker's half (leatherworking plan §20): an old satchel's raw hides
        # onto the rack with their 48 hours started at the scene's minute, which is why it
        # is here and not in `from_dict`; an old suit in the armour slot put on; the notice.
        from rules import leather_migration

        leather_migration.settle_campaign(campaign)
        return campaign

    def _retire_stale_masters(self) -> None:
        """A save from before I2 can hold a market master in a village, which I2 says has
        none (Q28): kept as a resident who lives there, never deleted
        (`keepers.retire_stale_masters`). Nothing changes in any other save, so every save
        without one still round-trips byte for byte."""
        from rules import keepers

        try:
            world = self.world
        except Exception:  # noqa: BLE001 — a world that will not load is reported elsewhere
            return
        keepers.retire_stale_masters(self.scene, world)
        # Lane F, 2026-09-30: a keeper named on sight by an older build goes back to
        # their descriptor unless the page has already used the name (F1), and everybody
        # minted with a people's face and no people gets the one the face shows (item 10).
        # Both are no-ops on a save that needs neither.
        from rules import person_words

        keepers.unname_on_sight(self.scene, world, self.transcript)
        person_words.record_peoples(self.scene, world)
        # A resident whose whole face was their Appearance phrase (owner's note 8,
        # playtest 2026-11-27) gets their people's body and their own details around it.
        from rules import names as names_mod

        names_mod.redress_residents(self.scene, world)
        # And a person an older build named with a ref ("c8", item 7) gets words back.
        person_words.heal_ref_names(self.scene)
        # Or named with the player's quoted words, or with a people's name (2026-10-03,
        # items 13 and 14). The ledger's own lines carried the phrase as a person ("you
        # told say \"just trying…\""), so they are respelled with the new words — the
        # one edit to the ledger this lane makes; what the ledger records is lane D's.
        for _ref, old, new in person_words.heal_phrase_names(self.scene, world,
                                                             self.transcript):
            for entry in self.ledger or []:
                if isinstance(entry, dict) and old in str(entry.get("text") or ""):
                    entry["text"] = str(entry["text"]).replace(old, new)
        # And the goods an older build minted from words (2026-10-03, items 1 and 3).
        _heal_minted_goods(self.scene)

    def _heal_places(self, stored_biome: str, unplaced: list[str]) -> None:
        """A save from before actors had a place, stood somewhere real.

        Healed on read rather than migrated, the same courtesy `biome` extended to
        saves written before biomes existed. Needs the world, which is why it runs
        here and not inside `load`. The rule: an unplaced scene whose stored biome was
        the settlement's own ground (or nothing) is at the settlement's first place;
        one that had walked onto other ground is at that region's first place. Then
        everyone the save did not place is stood with the party.
        """
        from rules import places as places_mod

        try:
            engine = self.engine()
            if not self.scene.at:
                known = engine.places()
                home_ground = known[0].terrain
                if stored_biome and stored_biome != home_ground and known[0].id != "here":
                    where = places_mod.region_set(
                        places_mod.location_of(known[0].id), stored_biome)[0].id
                else:
                    where = known[0].id
                engine.place_party(where)
            else:
                engine.place_party(self.scene.at)
        except Exception:
            import logging

            logging.getLogger("pathfindergm").exception(
                "placing the party on load failed; they stand 'here' until the world loads")
            # A world that will not load is reported by whoever asked for it; the
            # party is not left nowhere on the way to that sentence. Everyone the save
            # did not place is stood with the party by `place_party`, which is the
            # one door outside `Scene` that writes an actor's place.
            if not self.scene.at:
                self.scene.at = "here"
        del unplaced


# --- The slice's starting situation -------------------------------------------------------

def new_campaign(campaign_id: str = "slice", seed: int | None = None,
                 character=None, world_source=None, *, start_town: str | None = None,
                 start_id: str | None = None) -> Campaign:
    """One scene in whatever world is loaded, built from that world's own material.

    Nothing here is invented and nothing here is named. Where it begins is DRAWN — the
    town and the start together, from the campaign's own story seed, weighted by who the
    character is (`rules/openings.choose`) — because until 2026-09-28 it was found by a
    ranking that a templated export turned into "the alphabetically last village", and
    every Aurvantis campaign began in Vormoor with the same four people in it.

    The start is then staged before a word is written: the character's past bound to
    the world's people, the lead who speaks first standing beside them (their teacher,
    if the start wants a healer and their past has one), and the incident in motion in
    the engine — a patient really dying, a challenger really holding initiative
    (`openings.stage`). The opening is written about what that left behind.

    `start_town` and `start_id` are the new-campaign screen's choice, honoured when they
    fit; the screen does not offer them yet (owner's answer Q20: the path is built and
    labelled). A world no start document fits opens the legacy way, unchanged.
    """
    from rules import openings

    from . import opening

    # The world this campaign is in, which is not necessarily the shipped one. The setting
    # is the default, not the rule: `Campaign` has always carried `world_source` and always
    # loaded from it, and the two lines below were the only thing tying a new game to the
    # export that happens to ship in the box.
    world_source = world_source or settings.WORLD_EXPORT
    world = load_cached(world_source)
    # The story's own number — never the dice's (`Scene.story_seed`). A caller's `seed`
    # fixes both, which is what a reproducible test or audit wants.
    # Drawn through the dice's own unseeded door rather than `secrets`: the same fresh
    # entropy in play (`random.Random(None)` reads the OS), and the one door the suite
    # seeds per test (`tests/conftest.py`), so a test's start is the same on every run —
    # measured 2026-09-28, a `secrets` draw moved six tests between pass and fail from
    # one run to the next because the start was a fight in one and a queue in the other.
    story_seed = seed if seed is not None else Dice(None)._rng.randrange(2 ** 31)
    pc = character or load_pc(settings.PREGEN_PC)
    town, doc = openings.choose(world, pc, openings.rng_for(story_seed, "start"),
                                start_town=start_town, start_id=start_id)
    if town is None:
        town = opening.starting_place(world)
    scene = Scene(location_id=town.id if town else None)
    scene.story_seed = story_seed
    if doc is not None:
        # The hour first: who is at their counter, and who has gone home, is decided by
        # the clock the moment the party is placed.
        scene.clock_minutes = opening.hour_of(doc.get("when")) * 60
        scene.began = scene.clock_minutes
    # Placed, not biomed: the ground is inside the place id and a new campaign stands
    # at its town's first place. The PC first, then the party is placed, THEN the
    # company — `Scene.add` stamps whoever arrives with the party's place, and the
    # review found the other order left the opening companion standing nowhere.
    scene.add(pc, zone="near")
    # The first morning's preparation (playtest item 21.4, 2026-09-28): a wizard began
    # with fifty spells in the book and none prepared, so the first cast of the campaign
    # was refused. `ensure_prepared` fills the empty slots from the book in 1e's order
    # and leaves a list caster (Q39) empty with the sheet's warning.
    from rules import casting

    casting.ensure_prepared(pc, reason="start")
    Engine(scene, Dice(seed), world=world).place_party()
    if doc is not None:
        c = Campaign(id=campaign_id, world_source=str(world_source), scene=scene,
                     seed=seed)
        # The past before the start, because the start reads it: a tie that names the
        # healer the start wants makes that person the lead. Acquainting waits until the
        # lead is standing there.
        bound = _bind_background(c, acquaint=False)
        openings.stage(c.engine(), doc, story_seed=story_seed, bound=bound)
        pc_now = scene.pc()
        if pc_now is not None and getattr(pc_now, "background", ""):
            from rules import backgrounds

            try:
                backgrounds.acquaint(c.engine(), pc_now, bound)
            except Exception:
                import logging

                logging.getLogger(__name__).exception("acquainting the start's lead failed")
        _companion_arrives(scene)
        here = opening.situation_for(c)
        _open_the_world(c, world, here, str((scene.start.get("slots") or {}).get("lead")
                                            or ""), seed, town)
        return c
    here = opening.roll(campaign_id, seed)
    # The clock starts at the hour the opening names ("Mid-morning, in the market row"),
    # not at midnight: the hour now decides who is where and which counters are open.
    scene.clock_minutes = opening.hour_of(here.when) * 60
    scene.began = scene.clock_minutes
    # And the party stands where the row's own words are set (playtest 2026-10-03, item
    # 12): "a lit doorway with a room's noise behind it" is a tavern's or an inn's door,
    # not the market `place_party` chose. Before the watcher is added — `Scene.add` stands
    # them wherever the party is. A town with none of the row's kinds keeps the way in.
    if town is not None and here.kinds:
        spot = openings.spot_for(world, town, {"where": {"at": "place",
                                                         "kinds": list(here.kinds)}})
        if spot is not None:
            from rules import places as places_mod

            # By name, as `openings.stage` stands a document's party: the engine's own
            # id for that place, which the start's derivation does not promise.
            eng = Engine(scene, Dice(seed), world=world)
            target = places_mod.find(eng.places(), spot.name)
            if target is not None and target.id != scene.at:
                eng.place_party(target.id)
                scene.begin_here()
    # Where they stand is what their own description says, read by the same cues the
    # prose is read by: "the stranger sharing the step" and "the neighbour beside you"
    # were added `near` and laid fifteen feet off (measured 2026-09-28), which the map
    # has shown ever since arrivals got a square the moment they come in.
    from gm.judgement import zone_of_mention

    watcher = scene.add(instantiate(here.template, scene=scene, name=here.who),
                        zone=zone_of_mention(here.who, 0, len(here.who)))
    # The opening's own company is somebody the population keeps, like everyone the prose
    # introduces later. Measured live 2026-09-25: "the woman at the bread stall" stood on
    # the board with no record and no face, because only `views._finish` noted people and
    # the opening never passes through it.
    from rules import names as names_mod
    from rules import population

    rec = population.note(scene, here.who,
                          body=names_mod.appearance_for(world, scene.location_id, own=""))
    rec["ref"] = watcher.ref
    watcher.appearance = names_mod.face_of(world, scene.location_id, watcher,
                                           own=rec["life"]["face"])
    # And on the scene's ledger, as everybody the prose introduces is. Measured live the
    # same day: the prose's "old man" was booked and stood beside the opening's own "the
    # old man ahead of you", because the ledger — whose definiteness test decides that a
    # later "the old man" is somebody already here — had never been told he was.
    scene.cast.append({"who": re.sub(r"^(?:the|a|an)\s+", "", here.who, flags=re.I),
                       "turn": 0, "ref": watcher.ref})
    c = Campaign(
        id=campaign_id, world_source=str(world_source), scene=scene, seed=seed,
    )
    _companion_arrives(scene)
    _open_the_world(c, world, here, watcher.ref, seed, town)
    return c


def _companion_arrives(scene) -> None:
    """The druid's animal companion, when nature bond took one (rules/animal_companion.py).

    Called at both of `new_campaign`'s returns, after the start has stood the party where
    it begins and before the world is opened: `place_party` moves only the PC, so a wolf
    added at the first placement was left at the town's gate (measured: the well against
    the north crossing), and three doors begin a campaign through here — `begin_with`, a
    roster character's first `switch_to` (the outfitting page's Begin), and `_begin`. The
    first live run put it in `begin_with` alone and the outfitting page's druid began with
    the sheet saying "it is not here".
    """
    from rules import animal_companion

    pc = scene.pc()
    if pc is not None:
        animal_companion.arrive_with(scene, pc)


def _open_the_world(c: Campaign, world, here, watcher_ref: str, seed, town) -> None:
    """The cards and the undercurrent a new campaign starts with, for either opening."""
    from . import opening

    scene = c.scene
    # The situation cards the game starts with (`rules/cards.py`): the errand the
    # player is standing in, always on; and the world's own — its author's, when
    # World Bible ships some, and the ones every export implies: the starting
    # settlement's strain, and each unwritten hook as the GM's secret card.
    from rules import cards as cards_mod

    pc = scene.pc()
    cards_mod.open_card(scene, cards_mod.from_opening(
        here, scene.at, watcher_ref, pc.name if pc is not None else ""))
    # The way to meet the errand, within reach from the first beat: "Beds are let at the
    # tavern" on the bed card, from this settlement's own places (item 25, 2026-10-03).
    # Through the one derivation directly, not `c.engine().places()`: building an Engine
    # here re-seats `scene._dice`, and measured on test_blows_declared that alone moved
    # a later roll and opened a fight. The ring outside the walls is never a bed.
    opening_card = cards_mod.find(scene, "opening")
    if opening_card is not None and cards_mod.need_of(opening_card):
        from rules import places as places_mod

        cards_mod.ground_the_errand(scene, places_mod.for_scene(
            world.get(scene.location_id) or scene.location_id, scene.at,
            founded=scene.founded))
    for card in cards_mod.from_world(world, scene.at):
        cards_mod.open_card(scene, card)
    # The campaign's opening undercurrent — the first world-state this app has ever
    # actually held. Rolled from the world's own unwritten hooks when it has them,
    # from a world-agnostic table when it does not, and planted in history as the
    # GM's private note so it rides every turn's context from turn one without a
    # single prompt-builder signature changing. The framing lives in
    # `opening.private_note` because `gm/watcher.py` rewrites this entry in place and
    # finds it by its prefix — two copies of the wrapper is how the search misses one.
    thread = opening.undercurrent(world, seed, place=town)
    if thread:
        c.history.append({"role": "user", "content": opening.private_note(thread)})


def _open_with(c: Campaign, opened: tuple[str, list[str]]) -> None:
    """The opening onto the page AND into the model's history.

    It went onto the page only, and the consequence was measured on the player's own
    first turn, 2026-09-05: their save's history read private note, then "I ask what
    is going on" — no step in the sun, no market, no stranger — and the prose model,
    shown nothing of the scene it was continuing, wrote the nearest scene it had
    been shown, which was worked example eleven's door. The narrator continues what
    is in front of it; the opening has to be in front of it.
    """
    text, suggestions = opened
    # `kind: "setup"`: the opening is the narrator's own prose, and `narration.own_prose`
    # — what the prose call is shown as "what you narrated just before this" — keeps
    # only setup beats. Without the kind the first turn continued from nothing.
    beat = {"who": "gm", "text": text, "kind": "setup"}
    record = getattr(c, "_opening_record", None)
    if record:
        # Why the first screen read as it did, on the beat it describes.
        beat["opening"] = dict(record)
        c._opening_record = None
    c.transcript.append(beat)
    c.history.append({"role": "assistant", "content": text})
    # The opening's own "you could": the page shows them as it shows a turn's, so
    # the first screen already has three things to press.
    c.suggestions = list(suggestions or [])


def opening_text(campaign: Campaign, written: bool = True) -> tuple[str, list[str]]:
    """The first thing the player reads.

    The template in `play/opening.py` is the material and the floor; the prose model
    writes the screen from the place's own paragraphs and is checked against them
    (`play/opening_prose.py`), and a draft that fails its checks twice is dropped for
    the template. What was wrong with the last draft is logged, because a floor that
    is reached silently is a floor nobody notices being reached.

    `written=False` is for the game nobody asked for: `_begin` enrols the shipped
    pregen when there is no save at all, from the home page's own request, and a
    home page that waits on a cold 12B model to draw the shelf is the hung home page
    of this morning over again.
    """
    import logging

    from . import opening, opening_prose

    here = opening.situation_for(campaign)
    skeleton = opening.compose(campaign, _standing(campaign.world, campaign.scene.pc()))
    could = opening.suggestions_for(here)
    if not written:
        lead = opening.lead_of(campaign)
        if lead is not None and lead.appearance and opening_prose.face_given(
                skeleton, here.who, lead.appearance):
            lead.described = True
        return skeleton, could
    text, suggestions, wrong = opening_prose.write(campaign, here, skeleton, could)
    floor = text.strip() == skeleton.strip()
    if wrong:
        logging.getLogger(__name__).warning(
            "opening fell back to the template: %s" if floor
            else "opening shipped with soft problems: %s", "; ".join(wrong))
    # On the save as well as in the log. Measured 2026-09-18: a player's opening fell
    # to the template and the only trace was one warning line in the app log, which a
    # save file cannot carry to whoever is asked "why was this so short". Handed to
    # `_open_with` for the opening beat itself rather than written to `turn_log`: an
    # entry there is a turn played, and a start with one is no longer the abandoned
    # start `begin_with` retires (test_an_abandoned_start_is_retired_when_the_next_
    # game_begins caught the first version).
    campaign._opening_record = {"floor": floor, "chars": len(text),
                                "problems": list(wrong)}
    # The start's lead was described on first sight — the template carries the face,
    # and the written opening is checked for it and backstopped (`opening_prose`) — so
    # the face check (Lane A's `settle_descriptions`) owes nothing on turn one.
    lead = opening.lead_of(campaign)
    if lead is not None and lead.appearance and opening_prose.face_given(
            text, here.who, lead.appearance):
        lead.described = True
    return text, suggestions


def _standing(world, pc) -> str:
    """Who this character is in this city, in a line.

    Read from the export's own facts rather than written once and left. The opening used
    to say "flightless, in a city whose nobility is not" for everybody, which is true of
    Kesst and flatly wrong for a winged Korvu — the app shipped two more characters and
    kept telling them they could not fly.
    """
    # Somebody with a bound past is not "a long way from anyone who knows you": the
    # binding names who knows them and from what. Reported 2026-09-18 — "I chose
    # pit-fighter as my background but there is no mention of that and still nobody
    # knows me?" — on a save whose ties read "You fought where Drenn Ironvale took the
    # bets, near the market, and drew a crowd." The 09-15 fix bound the ties and the
    # turn brief reads them; the opening's template and material never did.
    known = bool(getattr(pc, "background_ties", None))
    people = world.get(pc.world_people_id) if pc.world_people_id else None
    if people is None:
        return (f"{pc.heritage or pc.race}"
                + ("" if known else ", a long way from anyone who knows you"))

    origin = people.fact("Origin", "")
    if "flightless" in origin.lower():
        return f"{people.name} — flightless, in a city whose nobility is not"
    if "wing" in people.fact("Anatomy", "").lower():
        return f"{people.name} — winged, in a city that expects you to act like it"
    # The origin's first word lowered only when it is not one of the world's names: the
    # whole line was lowered, and Borin's opening read "Nahyrin — kaelinoran wastes
    # nomads", this app respelling a place of the world's own (the template grammar the
    # owner flagged 2026-09-28).
    from .opening import _lower_common

    return (f"{people.name} — {_lower_common(origin.rstrip('.'), world)}"
            + ("" if known else ", and a stranger here"))


# --- Live store ---------------------------------------------------------------------------

# One process, one player. The live campaign is held in memory and written to its file
# after every turn, so a crash costs at most the turn in flight.
_LIVE: dict[str, Campaign] = {}


def _pointer() -> Path:
    d = Path(settings.CAMPAIGN_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d / "active.txt"


def active_id() -> str:
    """Which campaign is being played.

    One campaign per character, named for them, so switching characters is switching
    campaigns and each one keeps its own scene, transcript and world state. A character
    you come back to is where you left them rather than at the start of a new game.
    """
    try:
        name = _pointer().read_text(encoding="utf-8").strip()
    except OSError:
        name = ""
    return name or DEFAULT_CAMPAIGN


def set_active(campaign_id: str) -> None:
    files.write_text(_pointer(), campaign_id)


def switch_to(character_id: str, *, start_town: str | None = None,
              start_id: str | None = None) -> Campaign:
    """Play somebody else. Their campaign resumes where it stopped.

    `start_town` and `start_id` are the start picker's path (owner's answer Q20), honoured
    only when this call BEGINS a campaign: an enrolled character who has never played.
    A campaign already under way resumes where it stopped and ignores them. They were
    added for the build prover, whose fighter is outfitted while unplayed and then begun
    here: the draw landed on the caravan ambush on 2026-09-30 and the prover's "no fight
    yet" check failed on a premise, not on the build."""
    from . import roster

    entry = roster.load(character_id)
    if entry is None:
        raise LookupError(f"no character {character_id!r}")
    if entry.status == roster.DEAD:
        raise ValueError(f"{entry.name} is dead")

    # A character's campaign is the one their roster entry names. Assuming it was named
    # after them was very nearly true and quietly wrong: Kesst's real game lived in
    # `slice.json` from before campaigns were per-character, so switching to her opened a
    # brand new `kesst-vayr` campaign at full hit points and left the played one behind.
    # `campaign_id` is the record of which campaign is hers; the id is not.
    campaign_id = entry.campaign_id or character_id
    if campaign_id not in _LIVE and not _save_path(campaign_id).exists():
        # Enrolled but never played — begin their campaign now, without enrolling them
        # a second time. In the world they were made for: this call passed no
        # world_source, so a character parked from an imported world's forge began in
        # the shipped default when finally played. Empty still means the default, which
        # is what every entry written before the field existed carries.
        c = new_campaign(campaign_id, character=entry.actor,
                         world_source=entry.world_source or None,
                         start_town=start_town, start_id=start_id)
        c.character_id = character_id
        open_the_story(c)
        c.save()
        _LIVE[campaign_id] = c
        if not entry.campaign_id:
            entry.campaign_id = campaign_id
            roster.save(entry)
    # After the save exists, never before (review 2026-11-11): written first, a start
    # cut off during the opening's model call left active.txt naming a campaign with no
    # save, and the next launch's `current()` answered that by saving the shipped pregen
    # under this character's id — their game from then on. `begin_with` has the same
    # order. Still before `current()` below, so a save that cannot be read is reported
    # as the active campaign's, exactly as it was.
    set_active(campaign_id)
    if entry.status == roster.RETIRED:
        entry.status = roster.ALIVE
        roster.save(entry)

    c = current(campaign_id)
    # Saving on the way in is what brings the roster's copy of the sheet up to date (see
    # `Campaign.save`). Without it a character carried on being listed at the hit points
    # they were created with until they next took a turn — so the list you pick from was
    # wrong at exactly the moment you were reading it.
    c.save()
    return c


def forget_live() -> None:
    """Drop every campaign held in memory; the next request reads its save back.

    The answer to a request that failed half-way (`concurrency.OneGameAtATime`): the save
    on disk is always a consistent point, the memory copy after a crash is not."""
    _LIVE.clear()


def _save_path(campaign_id: str) -> Path:
    return Campaign(id=campaign_id, world_source="", scene=Scene()).path()


def begun(campaign_id: str | None = None) -> bool:
    """Whether `current()` would resume a game rather than begin one: it is in memory, or
    it has a save on disk."""
    campaign_id = campaign_id or active_id()
    return campaign_id in _LIVE or _save_path(campaign_id).exists()


def current(campaign_id: str | None = None) -> Campaign:
    """The campaign in play, resumed from disk if it is not already in memory.

    Reading the save back was missing, and the consequence was not merely that a restart
    forgot the game: `new_campaign` immediately called `save()`, so restarting the server
    *overwrote* the campaign with a fresh one. A session could not survive the app being
    closed, which is not a game anyone can run.

    There was a `reset=True` here that archived the save and began again in its place,
    with `_retire_outgoing` to retire its character. Its one door, `?new=1`, was removed
    2026-09-25 (a GET that ended a campaign); a new game is `begin_with`, which names the
    campaign for its character and retires abandoned starts itself. Removed as dead code
    (audit 2026-11-07), only tests still called it.
    """
    campaign_id = campaign_id or active_id()
    if campaign_id not in _LIVE:
        # `_resume` returns None only when there is genuinely no save to read; a save
        # that exists and cannot be read raises, and that raise travels rather than
        # falling through to `_begin`. `_begin` saves immediately, so the old
        # `_resume(...) or _begin(...)` turned every load failure into a new character
        # written over the campaign that failed to load.
        c = _resume(campaign_id) or _begin(campaign_id)
        _heal_background(c)
        _LIVE[campaign_id] = c
        _read_the_senses(c)
    return _LIVE[campaign_id]


def _read_the_senses(c) -> None:
    """The player's world's peoples' senses, read in the background if they have not been
    (gm/race_senses.py; owner O6, 2026-11-25): a save made before the reading gains its
    race's darkvision as soon as it lands, with nothing written onto the character."""
    pc = c.scene.pc() if c is not None else None
    world = str(getattr(pc, "race_world", "") or "") if pc is not None else ""
    if world:
        from gm import race_senses

        race_senses.in_background(world, str(getattr(pc, "race", "") or ""))


def _restore_from_backup(path: Path, why: Exception) -> Campaign | None:
    """Open the newest backup of `path` that reads, put it in place, and say so.

    Measured 2026-09-25: the save was written by truncate-then-write and had no copy,
    so a campaign cut off mid-write was an `UnreadableSave` with nothing behind it.
    """
    import logging
    import shutil

    for backup in files.backups(path, keep=BACKUPS_KEPT):
        try:
            c = Campaign.load(backup)
        except Exception:  # noqa: BLE001 - a backup that does not read is skipped for the next
            continue
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        aside = path.with_name(f"{path.name}.unreadable-{stamp}")
        try:
            path.replace(aside)
            shutil.copy2(backup, path)
        except OSError:
            return None
        logging.getLogger("pathfindergm").warning(
            "%s could not be read (%s); restored from %s, the unreadable file kept as %s",
            path.name, why, backup.name, aside.name)
        c.transcript.append({
            "who": "gm", "kind": "aside",
            "text": ("Your last save could not be read, so the game has been restored "
                     "from the one before it. The unreadable file was kept beside it as "
                     f"{aside.name}."),
        })
        return c
    return None


def _resume(campaign_id: str) -> Campaign | None:
    path = Campaign(id=campaign_id, world_source="", scene=Scene()).path()
    if not path.exists():
        return None
    try:
        return Campaign.load(path)
    except Exception as exc:
        # The last save that was whole, when there is one. The unreadable file is moved
        # aside, never deleted — the refusal below still stands for the case where no
        # backup reads either, and nothing is repaired behind the player's back: the
        # restored game opens with a line saying what happened and which turn it is.
        # Only a DAMAGED file — one that no longer parses — is restored. A save that
        # parses and fails the rules (a homebrew class edited under its character) is
        # not damage: its backups hold the same character and would fail the same way,
        # and rolling the game back a turn to find one that passed would be exactly the
        # repair behind the player's back that test_the_shelf_survives_a_bad_save
        # forbids. A newer build's save is not damage either.
        damaged = isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError))
        restored = _restore_from_backup(path, exc) if damaged else None
        if restored is not None:
            return restored
        # The save is left exactly where it is, and the failure is raised rather than
        # swallowed. This used to rename the file and return None, and `current()`
        # answers None by calling `_begin`, which immediately saves — so ANY error on
        # the load path (a new key, a validate() failure, a half-written file, a typo)
        # cost the player their campaign and replaced it with a fresh character, with
        # nothing on screen saying so. The old comment claimed "the player keeps the
        # file; the app keeps working": the first half was true of a renamed file
        # nobody could find, and the second was true of a game that was no longer
        # theirs. A campaign that cannot be read is a thing to be told about, not a
        # thing to be quietly replaced.
        raise UnreadableSave(
            f"{path.name} could not be read: {exc}. The file has been left where it "
            f"is — nothing was overwritten."
        ) from exc


def _begin(campaign_id: str, character=None) -> Campaign:
    from . import roster

    c = new_campaign(campaign_id, character=character)
    entry = roster.enrol(c.scene.pc(), campaign_id)
    c.character_id = entry.id
    open_the_story(c, written=False)
    c.save()
    return c


def _mend_hexes(data: dict) -> None:
    """A save played on an older hex scale, re-keyed onto this build's grid before the
    scene is read (`hexes.mend_save`, 2026-11-21: the board was rescaled so walking the
    hexes never beats the road), and onto its coast (the channels down to the sea,
    feat/sea-hexes). A world that will not load is left as it was, unstamped,
    to be mended by the load that can read it."""
    from rules import hexes

    hx = (data.get("scene") or {}).get("hexes")
    if not isinstance(hx, dict) or (hx.get("grid") == hexes.GRID_VERSION
                                    and hx.get("coast") == hexes.COAST_VERSION):
        return
    try:
        world = load_cached(_resolve_world_source(data.get("world_source") or ""))
    except Exception:  # noqa: BLE001 - reported by the load that needs the world
        return
    from . import atlas as atlas_mod

    hexes.mend_save(data, atlas_mod.atlas(world))


def _heal_minted_goods(scene) -> None:
    """Goods lines an older build minted from words, put right on load.

    The owner's items save (2026-10-03) carried `{"brunt of the weight": 1, "coins": 1}`
    in Kesst's pack, both written by `inject_goods` before it knew better: a figure of
    speech taken for a thing, and coin taken for an item. The fixes stop new ones; this
    clears the ones already saved, by the same two judges the planner now uses —
    `judgement._is_a_thing` for the words, `holding.is_money` for the coin. Coin is
    credited the way the engine credits coin no record vouches for (one copper piece a
    line, `Engine._give_money`), because no amount was ever recorded and law 3 forbids
    inventing one. A pouch stays: it was a real pouch, only empty."""
    from gm.judgement import _is_a_thing
    from rules import goods as goods_mod
    from rules import holding, knowledge

    for actor in list(getattr(scene, "actors", {}).values()):
        store = getattr(actor, "goods", None)
        if not isinstance(store, dict):
            continue
        for name in list(store):
            if holding.is_money(name):
                n = max(1, int(store.pop(name) or 1))
                actor.purse = goods_mod.credit(actor.purse, n)
            elif (not _is_a_thing(name) and not holding.is_container(name)
                  and knowledge.manual_named(name) is None):
                # A craft's manual is a book the rules hold, never words minted into a
                # thing. Measured 2026-10-08: three of the 33 manuals ("Fire and Water: A
                # Journeyman's Notes", "Hafts, Grips and Guards", "On the Useful Parts of
                # Beasts") read as no thing to `_is_a_thing`, so a handed-over or looted
                # copy, which lives in `goods`, was thrown away on the next load.
                store.pop(name)


def _heal_background(c) -> None:
    """Bind a past that was chosen and never filled, on the next load.

    Every campaign begun through the two doors that did not bind is on disk with a
    background on the sheet and an empty `background_ties` beside it — the character the
    bug was reported from is one of them. Fixing the doors helps the next character and
    does nothing for that one, and a player is not going to reroll because the plumbing
    was wrong.

    Only ever fills an empty list. A campaign whose ties bound normally is left alone, and
    so is a character who chose no past — `bind` is meant to happen once, and a second run
    would re-cast the people it names.

    The same shape as the other healings this loader does: the mark that "only ever rises",
    the save from before actors had a place being stood with the party. A save is a thing
    you meet as you find it.

    **It does not write.** The first version called `c.save()` so the fix would persist,
    and that made loading a campaign a thing that writes to disk — which promptly leaked
    between tests and failed `test_foraging_fills_the_satchel` on the full run while it
    passed alone. The campaign saves after every turn anyway, so the ties persist with the
    first thing the player does; a loader that saves is a surprise nobody asked for.
    """
    pc = c.scene.pc() if c is not None else None
    if pc is None or not getattr(pc, "background", ""):
        return
    if getattr(pc, "background_ties", None):
        return
    _bind_background(c)


def _after_the_opening(c) -> None:
    """The opening's own after-the-beat pass (`aftermath.after_opening`, fix-interfaces
    §2.3): the members that opt in to the "opening" door — Lane F's conversation log
    records the companion's first lines (Q48). Its rows ride on the opening beat, NOT in
    `turn_log`: an entry there is a turn played, and a start with one is no longer the
    abandoned start `begin_with` retires.

    Called at the end of `open_the_story`, not of `new_campaign` as the register first
    placed it: `after_opening` reads the opening beat, and `new_campaign` returns before
    the opening is written."""
    try:
        from .aftermath import after_opening

        rows = after_opening(c)
    except Exception as exc:                       # noqa: BLE001 — never stops a start
        rows = [{"kind": "aftermath-error", "member": "after_opening", "error": str(exc)}]
    if rows:
        for beat in reversed(c.transcript):
            if beat.get("who") == "gm":
                beat["aftermath"] = list(rows)
                break


def open_the_story(c, written: bool = True) -> None:
    """Bind the character's past, then write the opening that can use it.

    **One door, because there were three and only one of them bound.** A campaign is
    opened from `begin_with`, from the "enrolled but never played" branch of `resume`,
    and from `_begin` — and `_bind_background` was called from the first of those only.
    A character forged with a background and then played through either of the other two
    got the stranger's opening: "a long way from anyone who knows you", which is the
    template `play/opening.py` falls back to when nobody knows them.

    Reported from real play on 2026-09-15, with `background: 'pit-fighter'` on the sheet
    and `background_ties: []` beside it. The bind itself was never broken — run against
    that save it produces "You fought where Xylaraezys took the bets, near the market" —
    it simply was not reached.

    The order is load-bearing and is why this is one function rather than two calls: the
    ties have to exist BEFORE `opening_text` is evaluated, because the first paragraph is
    exactly where "you were apprenticed to somebody" has to become a name. Two statements
    at a call site can be put in the wrong order; an argument cannot be evaluated after
    the call it is an argument to.
    """
    _bind_background(c)
    _open_with(c, opening_text(c, written=written))
    _after_the_opening(c)
    # The GM's welcome under the opening, once (owner, 2026-11-06), only when the opening
    # really was written by the model. A template opening (`floor`: the written opening is
    # switched off, or the model failed) is the no-model path, and so is no welcome:
    # asking anyway made a model call, and left two keys on the scene, in every start the
    # suite makes with the written opening off (test_e_magic_attach counts the calls).
    beat = next((b for b in reversed(c.transcript) if b.get("opening")), None)
    if written and beat is not None and not beat["opening"].get("floor"):
        from . import table_talk

        table_talk.introduction(c)


def _bind_background(c, acquaint: bool = True) -> list[dict]:
    """Fill the PC's background ties from the world, once, at the start of a campaign.

    Wrapped because a background that cannot bind must never stop a game beginning: the
    people come from the world's own cast, and a settlement with nobody in it is a
    perfectly ordinary thing for a world to contain.
    """
    from rules import backgrounds

    pc = c.scene.pc()
    if pc is None or not getattr(pc, "background", ""):
        return []
    # Once per campaign object. `new_campaign` binds before it stages a start (the start
    # reads the ties), and `open_the_story` asks again on every door; a second bind would
    # re-cast the people it names.
    done = getattr(c, "_bound", None)
    if done is not None:
        return done
    bound: list[dict] = []
    try:
        engine = c.engine()
        bound = backgrounds.bind(engine, pc)
        pc.background_ties = [b["says"] for b in bound]
        # And whoever the opening put beside them stops being a stranger, if the ties
        # say this character is known here (`backgrounds.acquaint`). Nobody is added:
        # the person is the one the situation already rolled.
        if acquaint:
            backgrounds.acquaint(engine, pc, bound)
    except Exception:
        # Still never a reason to lose the start, but said: silent, a bug in the
        # binding read as a character who simply had no ties.
        import logging

        logging.getLogger(__name__).exception("binding the background's ties failed")
        pc.background_ties = []
    c._bound = bound
    return bound


def begin_with(character, world_source=None, start_town: str | None = None,
               start_id: str | None = None) -> Campaign:
    """Start a campaign for a new character.

    Named for them, so it sits alongside everyone else's rather than replacing whoever
    was in the one shared slot. Nothing is archived and nothing is lost: the character
    you were playing keeps their campaign, and you can go back to it.

    `start_town` and `start_id` are the picker's path (owner's answer Q20: built and
    labelled "not built yet" on the screen); unset, the start is drawn.
    """
    from . import roster

    # An abandoned start is not a life lived. Beginning a game and thinking better of
    # it before taking a single turn used to leave a permanent living row, and a shelf
    # of identical unplayed characters is what made a roster of seven Kessts unreadable.
    # Retired rather than deleted, which is the answer this module already gives for the
    # character a reset replaces — nothing is lost, and the record stops pretending
    # somebody is waiting to be played.
    #
    # A *started* game is the whole condition. The first cut of this swept every alive
    # character with no turns on them, which quietly retired the ones the player had
    # deliberately built and parked with "Create for the roster" — they have no
    # campaign because they are waiting for one, not because they were walked out on.
    for stale in roster.everyone():
        if stale.status == roster.ALIVE and stale.campaign_id and not stale.turns_played:
            stale.status = roster.RETIRED
            roster.save(stale)

    entry = roster.enrol(character)
    c = new_campaign(entry.id, character=character, world_source=world_source,
                     start_town=start_town, start_id=start_id)
    c.character_id = entry.id
    entry.campaign_id = entry.id
    # The *resolved* world, not the argument: `new_campaign` fills a missing source with
    # the shipped default, and the entry should record what actually happened either way
    # — a character forged from Fantasia's page was starting in Pangrella because nothing
    # anywhere wrote the choice down.
    entry.world_source = str(c.world_source or "")
    roster.save(entry)
    # Before the opening is written, because the opening reads what this produces: a
    # background is a set of slots until a world fills them, and the first paragraph is
    # where "you were apprenticed to somebody" has to become a name.
    open_the_story(c)
    c.save()
    _LIVE[entry.id] = c
    set_active(entry.id)
    return c
