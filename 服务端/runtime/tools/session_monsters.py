"""Monsters and bosses on the map: their movement, attacks, hit points, spawning and the boss-only rules.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits MonstersMixin."""
from __future__ import annotations

import json
import math
import random
import re
import struct
import time
from datetime import datetime
from editor_runtime_config import BALANCE_DEFAULTS
from game_data_catalog import (
    EDITOR_RUNTIME,
    EliteAffix,
    EliteAttribute,
    EquipmentAttribute,
    GAME_DATA_CATALOG,
    ItemDefinition,
    MonsterAttackDefinition,
    MonsterDefinition,
    PetSkillDefinition,
    QuestObjectiveKind,
    SkillDefinition,
    StatType,
)
from game_entities import PetPosition, SkillState
from gm_state import GM_STATE
from protocol import ClientOpcode, OriginalPacketReader, ServerOpcode, op
from server_support import (
    ArenaOpponentSnapshot,
    CAPTURED_WORLD_BOSS_DAMAGE_REWARDS,
    CAPTURED_WORLD_BOSS_KILL_REWARD,
    COMBAT_DEBUFF_TYPE_BY_EFFECT,
    CombatBuffType,
    DropState,
    KUN_CHONG_ITEM_IDS,
    MonsterControlMode,
    MonsterControlPayloadType,
    MonsterRemovalAnimation,
    NORMAL_RARE_DROP_RATE_FIELDS,
    NORMAL_RARE_DROP_RATE_LIMITS_PPM,
    PET_MONSTER_DEBUFF_EFFECTS,
    PendingMapConfirmation,
    PendingMonsterHitClaim,
    PendingPveSettlement,
    PlayerHitResult,
    QuestState,
    ShadowCloneState,
    build_original_object_buffer,
)
from typing import Any, Iterable
from world_map import FootholdState, MonsterState

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class MonstersMixin:
    def _decode_original_mob_skill_request(self, opcode: int, payload: bytes) -> str:
        """Decode MobSkillInfo.encode for the server-owned monster skill relay."""
        reader = OriginalPacketReader(payload)
        values: list[Any] = [reader.integer()]
        values.extend((reader.byte(signed=True), reader.byte(signed=True), reader.byte()))
        values.extend(reader.integer() for _ in range(4))
        for _ in range(2):
            count = max(0, min(reader.integer(), 256))
            values.append("@".join(str(reader.integer()) for _ in range(count)) or "-")
        return str(opcode) + ":" + ":".join(str(value) for value in values)

    def _is_boss_room_map(self, map_id: int) -> bool:
        """Return whether GameData exposes the target as a dedicated Boss room."""
        return map_id == self.WORLD_BOSS_MAP_ID or any(
            self._safe_int(entry.get("mapId"), 0) == map_id
            for entry in GAME_DATA_CATALOG.wang_boss_entries()
        )

    def _request_boss_map_confirmation(
        self,
        target_map_id: int,
        entry_portal_id: str | None,
        exact_position: tuple[int, int] | None = None,
        *,
        use_paper_crane: bool = False,
        target_npc_template_id: int = 0,
        auto_talk: bool = False,
    ) -> bool:
        """Open the native confirm/cancel dialog and defer the Boss-room warp."""
        if not self._is_boss_room_map(target_map_id):
            return False
        now = time.monotonic()
        if (
            self.pending_map_confirmation is not None
            and self.pending_map_confirmation.expires_at > now
        ):
            return True
        request_id = self.next_map_confirmation_id
        self.next_map_confirmation_id = (
            1 if request_id >= 0x7FFF_FFFF else request_id + 1
        )
        self.pending_map_confirmation = PendingMapConfirmation(
            request_id=request_id,
            source_map_id=self.character.map_id,
            target_map_id=target_map_id,
            entry_portal_id=entry_portal_id,
            exact_position=exact_position,
            expires_at=now + 60.0,
            use_paper_crane=use_paper_crane,
            target_npc_template_id=target_npc_template_id,
            auto_talk=auto_talk,
        )
        message = (
            "\u5373\u5c06\u8fdb\u5165Boss\u623f\u95f4\uff0c\u623f\u95f4\u5185\u5b58\u5728\u5f3a\u529b\u9996\u9886\uff0c"
            "\u6b7b\u4ea1\u53ef\u80fd\u53d7\u5230\u60e9\u7f5a\u3002\u662f\u5426\u786e\u8ba4\u8fdb\u5165\uff1f"
        )
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.PORTAL_PANEL,
                struct.pack("<i", request_id) + self._original_utf(message),
            )
        else:
            self.send_text(f"{op(ServerOpcode.PORTAL_PANEL)}:{request_id}:{message}")
        return True

    def _configure_active_pve_monsters(self) -> None:
        """Replace reused map templates with the selected floor's authored variants."""
        level = GAME_DATA_CATALOG.pve_levels().get(self.active_pve_level)
        if not isinstance(level, dict):
            return
        battle = level.get("A")
        if (
            not isinstance(battle, dict)
            or self._safe_int(battle.get("mapid"), 0) != self.character.map_id
        ):
            return
        raw_groups = battle.get("mobs")
        if not isinstance(raw_groups, dict):
            return
        replacements: dict[int, int] = {}
        for raw_range in raw_groups.values():
            values = [
                self._safe_int(value, 0)
                for value in str(raw_range or "").split(":")
                if value
            ]
            if values and values[0] > 0:
                replacements[values[0]] = values[-1]
        boss_id = self._safe_int(battle.get("bossid"), 0)
        for monster in self.monsters.values():
            target_id = replacements.get(monster.template_id, monster.template_id)
            definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
            if definition.boss and boss_id > 0:
                target_id = boss_id
            if target_id == monster.template_id:
                continue
            definition = GAME_DATA_CATALOG.get_monster_definition(target_id)
            monster.template_id = target_id
            monster.base_max_hp = definition.max_hp
            monster.base_experience = definition.experience
            monster.respawn_seconds = 0
            self._configure_monster_variant(monster, definition)

    @classmethod
    def _world_boss_timing(
        cls,
        now_epoch: float | None = None,
    ) -> tuple[bool, int, str]:
        """Return active state, seconds to transition, and the current reward round."""
        now = time.time() if now_epoch is None else float(now_epoch)
        forced = GM_STATE.active_event("world-boss", int(now))
        if forced is not None:
            return (
                True,
                max(0, int(forced["expiresAt"]) - int(now)),
                f"gm:{forced['startedAt']}",
            )
        active, transition, round_key, _, _ = cls._scheduled_occurrence(
            tuple((hour, minute, 0) for hour, minute in cls.WORLD_BOSS_SCHEDULE_TIMES),
            duration=cls.WORLD_BOSS_ACTIVE_SECONDS,
            now_epoch=now,
        )
        return active, transition, round_key

    def _world_boss_music_active(self, now_epoch: float | None = None) -> bool:
        """Return whether this line's authored Madara is alive in the live round."""
        now = time.time() if now_epoch is None else float(now_epoch)
        scheduled_active, _, _ = self._world_boss_timing(now)
        forced_active = GM_STATE.active_event("world-boss", int(now)) is not None
        if self.line_id not in self.WORLD_BOSS_CHANNELS:
            return False
        state = self.world_state if self.character.map_id == self.WORLD_BOSS_MAP_ID else None
        if self.hub is not None:
            with self.hub.lock:
                state = self.hub.world_states.get(
                    ("line", self.line_id, self.WORLD_BOSS_MAP_ID, 0),
                    state,
                )
        if state is None:
            # The first visitor creates Madara, so an active authored/GM round
            # must expose its music before the shared map state exists.
            return scheduled_active or forced_active
        scheduled_ids = state.scheduled_object_ids.get(
            "primary-world-boss",
            set(),
        )
        bosses = [
            monster
            for monster in state.monsters.values()
            if (
                monster.template_id == self.WORLD_BOSS_TEMPLATE_ID
                and (
                    monster.object_id == self.WORLD_BOSS_OBJECT_ID
                    or monster.object_id in scheduled_ids
                )
            )
        ]
        if bosses:
            return any(
                monster.hp > 0 and not monster.respawn_at
                for monster in bosses
            )
        return scheduled_active or forced_active

    def _refresh_world_boss_music_config(self, now_epoch: float | None = None) -> None:
        """Push a config delta when the scheduled Boss music changes state."""
        active = self._world_boss_music_active(now_epoch)
        previous = self.last_world_boss_music_active
        self.last_world_boss_music_active = active
        if previous is None or previous == active:
            return
        if self.entered_game and self.wire_mode == "original":
            self._send_char_config()

    def _broadcast_world_boss_music_config(self) -> None:
        """Restore normal map music immediately after the shared Boss dies."""
        targets = [self]
        if self.hub is not None:
            with self.hub.lock:
                targets = [
                    session
                    for session in self.hub.sessions_by_character.values()
                    if session.entered_game and session.line_id == self.line_id
                ]
        for session in targets:
            if session.wire_mode == "original":
                session._send_char_config()

    def _install_scheduled_monsters(
        self,
        event_key: str,
        round_key: str,
        active: bool,
        templates: tuple[int, ...],
        positions: tuple[tuple[int, int], ...],
        *,
        first_attack: int,
        publish: bool,
        reuse_authored: bool = False,
        preserve_positions: bool = False,
    ) -> None:
        state = self.world_state
        if state is None:
            return
        previous_round = state.scheduled_rounds.get(event_key)
        if previous_round == round_key:
            if not active and state.scheduled_object_ids.get(event_key):
                self._remove_scheduled_objects(event_key, publish=publish)
            return
        self._remove_scheduled_objects(event_key, publish=publish)
        state.scheduled_rounds[event_key] = round_key
        if not active:
            return
        installed: set[int] = set()
        for index, template_id in enumerate(templates):
            existing = next(
                (
                    monster
                    for monster in self.monsters.values()
                    if reuse_authored
                    and monster.template_id == template_id
                    and monster.object_id not in installed
                ),
                None,
            )
            x, y = positions[index % len(positions)]
            if preserve_positions:
                spawn_foothold = self.WORLD_BOSS_FOOTHOLD
            else:
                spawn_floor = (
                    self.current_map.foothold_below(x, y)
                    if self.current_map is not None
                    else None
                )
                spawn_foothold = (
                    spawn_floor.foothold_id if spawn_floor is not None else 0
                )
                scheduled_definition = GAME_DATA_CATALOG.get_monster_definition(
                    template_id
                )
                if spawn_floor is not None and not scheduled_definition.boss:
                    y = spawn_floor.y_at(x)
            if existing is None:
                object_id = 5_700_000 + (abs(hash(event_key)) % 10_000) * 100 + index
                while object_id in self.monsters:
                    object_id += 1
                definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
                existing = MonsterState(
                    object_id=object_id,
                    template_id=template_id,
                    x=x,
                    y=y,
                    foothold=spawn_foothold,
                    first_attack=first_attack,
                    max_hp=definition.max_hp,
                    hp=definition.max_hp,
                    experience=definition.experience,
                    spawn_x=x,
                    spawn_y=y,
                    spawn_foothold=spawn_foothold,
                    base_max_hp=definition.max_hp,
                    base_experience=definition.experience,
                    respawn_seconds=0,
                    patrol_left=x - 180,
                    patrol_right=x + 180,
                )
                self._configure_monster_variant(existing, definition)
                self.monsters[object_id] = existing
            else:
                definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
                existing.x = existing.spawn_x = x
                existing.y = existing.spawn_y = y
                existing.foothold = existing.spawn_foothold = spawn_foothold
                existing.first_attack = first_attack
                existing.respawn_seconds = 0
                existing.respawn_at = 0.0
                existing.target_character_id = 0
                existing.engaged_character_ids.clear()
                existing.skill_statuses.clear()
                self._configure_monster_variant(existing, definition)
            if self.hub is not None:
                self.hub.restore_boss_respawn(self, existing)
            installed.add(existing.object_id)
            if publish:
                if existing.hp > 0 and not existing.respawn_at:
                    self._send_visible(self._monster_spawn_payload(existing))
        state.scheduled_object_ids[event_key] = installed

    def _sync_boss_wang_events(self, now_epoch: float, *, publish: bool) -> None:
        for row in GAME_DATA_CATALOG.wang_boss_entries():
            if self._safe_int(row.get("mapId"), 0) != self.character.map_id:
                continue
            if row.get("onlyOneChannel") and self.line_id != 1:
                event_key = f"boss-wang:{row['index']}"
                if self.world_state is not None:
                    self.world_state.scheduled_object_ids[event_key] = {
                        monster.object_id
                        for monster in self.monsters.values()
                        if monster.template_id == self._safe_int(row.get("mobId"), 0)
                    }
                self._remove_scheduled_objects(event_key, publish=publish)
                continue
            clocks = tuple(row.get("times") or ())
            if not clocks:
                continue
            forced = GM_STATE.active_event(
                f"boss-wang:{row['index']}", int(now_epoch)
            )
            if forced is not None:
                active = True
                round_key = f"gm:{forced['startedAt']}"
            else:
                active, _, round_key, _, _ = self._scheduled_occurrence(
                    clocks, now_epoch=now_epoch
                )
            self._install_scheduled_monsters(
                f"boss-wang:{row['index']}",
                round_key,
                active,
                (self._safe_int(row.get("mobId"), 0),),
                ((self._safe_int(row.get("x"), 890), self._safe_int(row.get("y"), 846)),),
                first_attack=1,
                publish=publish,
                reuse_authored=True,
            )

    def _sync_primary_world_boss(self, now_epoch: float, *, publish: bool) -> None:
        if self.character.map_id != self.WORLD_BOSS_MAP_ID:
            return
        if self.line_id not in self.WORLD_BOSS_CHANNELS:
            self._remove_scheduled_objects("primary-world-boss", publish=publish)
            return
        forced = GM_STATE.active_event("world-boss", int(now_epoch))
        if forced is not None:
            active = True
            round_key = f"gm:{forced['startedAt']}"
        else:
            active, _, round_key, _, _ = self._scheduled_occurrence(
                tuple(
                    (hour, minute, 0)
                    for hour, minute in self.WORLD_BOSS_SCHEDULE_TIMES
                ),
                duration=self.WORLD_BOSS_ACTIVE_SECONDS,
                now_epoch=now_epoch,
            )
        self._install_scheduled_monsters(
            "primary-world-boss",
            round_key,
            active,
            (self.WORLD_BOSS_TEMPLATE_ID,),
            (self.WORLD_BOSS_POSITION,),
            first_attack=1,
            publish=publish,
            reuse_authored=True,
            preserve_positions=True,
        )

    def _sync_monster_activity_events(self, now_epoch: float, *, publish: bool) -> None:
        grouped: dict[int, list[dict[str, Any]]] = {}
        for event in GAME_DATA_CATALOG.scheduled_monster_events():
            grouped.setdefault(self._safe_int(event.get("groupId"), 0), []).append(event)
        for group_id, candidates in grouped.items():
            event_key = f"monster-event:{group_id}"
            resolved = [
                (
                    self._scheduled_occurrence(
                        tuple(event.get("times") or ()),
                        day=self._safe_int(event.get("day"), 0),
                        duration=self._safe_int(event.get("duration"), 0),
                        now_epoch=now_epoch,
                    ),
                    event,
                )
                for event in candidates
            ]
            timing, event = max(resolved, key=lambda value: value[0][3])
            forced = GM_STATE.active_event(event_key, int(now_epoch))
            if forced is not None:
                timing = (
                    True,
                    max(0, forced["expiresAt"] - int(now_epoch)),
                    f"gm:{forced['startedAt']}",
                    float(forced["startedAt"]),
                    float(forced["expiresAt"]),
                )
            if event.get("channel") and self.line_id != self._safe_int(event.get("channel"), 0):
                self._remove_scheduled_objects(event_key, publish=publish)
                if self.world_state is not None:
                    self.world_state.scheduled_rounds[event_key] = timing[2]
                continue
            active, _, round_key, _, _ = timing
            maps = tuple(event.get("maps") or ())
            if not maps:
                continue
            selected_maps = maps
            if len(maps) > 1 and not event.get("spawnAll"):
                selected_maps = (maps[random.Random(round_key + str(event['id'])).randrange(len(maps))],)
            if self.character.map_id not in selected_maps:
                self._remove_scheduled_objects(event_key, publish=publish)
                if self.world_state is not None:
                    self.world_state.scheduled_rounds[event_key] = round_key
                continue
            spawn = self.current_map.spawn_portal() if self.current_map is not None else None
            base_x = spawn.x if spawn is not None else self.x
            base_y = spawn.y if spawn is not None else self.y
            templates = tuple(event.get("mobs") or ())
            count = len(templates) if event.get("spawnAll") else self._safe_int(event.get("spawnCount"), 1)
            selected_templates = tuple(
                templates[index % len(templates)] for index in range(max(1, count))
            )
            positions = tuple(
                (base_x + (index - len(selected_templates) // 2) * 120, base_y)
                for index in range(len(selected_templates))
            )
            self._install_scheduled_monsters(
                event_key,
                round_key,
                active,
                selected_templates,
                positions,
                first_attack=self._safe_int(event.get("firstAttack"), 0),
                publish=publish,
            )

    def _ensure_world_boss_spawn(self, force: bool = False) -> MonsterState | None:
        """Create the scheduled shared Boss on its authored map when the round is live."""
        if (
            self.current_map is None
            or self.current_map.map_id != self.WORLD_BOSS_MAP_ID
            or self.line_id not in self.WORLD_BOSS_CHANNELS
        ):
            return None
        active, remain_seconds, _ = self._world_boss_timing()
        if not active and not force:
            return None
        x, y = self.WORLD_BOSS_POSITION
        foothold = self.WORLD_BOSS_FOOTHOLD
        existing = next(
            (
                monster
                for monster in self.monsters.values()
                if monster.template_id == self.WORLD_BOSS_TEMPLATE_ID
            ),
            None,
        )
        if existing is not None:
            if existing.foothold not in self.current_map.footholds:
                existing.x = existing.spawn_x = x
                existing.y = existing.spawn_y = y
                existing.foothold = existing.spawn_foothold = foothold
            return existing
        definition = GAME_DATA_CATALOG.get_monster_definition(
            self.WORLD_BOSS_TEMPLATE_ID
        )
        monster = MonsterState(
            object_id=self.WORLD_BOSS_OBJECT_ID,
            template_id=self.WORLD_BOSS_TEMPLATE_ID,
            x=x,
            y=y,
            foothold=foothold,
            first_attack=1,
            max_hp=definition.max_hp,
            hp=definition.max_hp,
            experience=definition.experience,
            spawn_x=x,
            spawn_y=y,
            spawn_foothold=foothold,
            base_max_hp=definition.max_hp,
            base_experience=definition.experience,
            respawn_seconds=max(1, remain_seconds),
        )
        self._configure_monster_variant(monster, definition)
        self.monsters[monster.object_id] = monster
        return monster

    def _wild_boss_frenzy_config(self) -> dict[str, Any]:
        """Return the hot-reloaded field-Boss frenzy rule with safe bounds."""
        raw = EDITOR_RUNTIME.entity(
            "balance_rules",
            "wild_boss_frenzy",
            BALANCE_DEFAULTS["wild_boss_frenzy"],
        )

        def number(field: str, fallback: float) -> float:
            try:
                value = float(raw.get(field, fallback))
            except (TypeError, ValueError, OverflowError):
                return fallback
            return value if math.isfinite(value) else fallback

        return {
            "enabled": raw.get("enabled", True) is not False,
            "probability": max(
                0,
                min(10_000, self._safe_int(raw.get("probabilityPer10000"), 500)),
            ),
            "max_hp": max(1.0, number("maxHpMultiplier", 3.0)),
            "attack": max(1.0, number("attackMultiplier", 2.5)),
            "defence": max(1.0, number("defenceMultiplier", 2.0)),
            "speed": max(1.0, number("speedMultiplier", 1.5)),
            "patrol_radius": max(60, self._safe_int(raw.get("patrolRadius"), 300)),
            "chase_distance": max(
                self.MONSTER_ATTACK_DISTANCE,
                self._safe_int(raw.get("chaseDistance"), self.BOSS_CHASE_DISTANCE),
            ),
        }

    def _is_wild_boss(self, monster: MonsterState, definition: MonsterDefinition) -> bool:
        """Exclude copies, tower/arena actors and other private instances."""
        return bool(
            definition.boss
            and self.arena_monster is not monster
            and not monster.immobile
            and self.active_copy_id is None
            and self.active_hero_copy_id is None
            and not self.active_pve_level
            and not self.copy_instance_id
            and self.character.map_id != self.TOWER_MAP_ID
        )

    def _roll_wild_boss_frenzy(
        self,
        monster: MonsterState,
        definition: MonsterDefinition,
    ) -> dict[str, Any] | None:
        """Roll the third-tier mutation only for genuine field Boss spawns."""
        if not self._is_wild_boss(monster, definition):
            return None
        config = self._wild_boss_frenzy_config()
        if (
            not config["enabled"]
            or self.random.randrange(10_000) >= config["probability"]
        ):
            return None
        return config

    @classmethod
    def _monster_visual_affixes(cls, monster: MonsterState) -> tuple[EliteAffix, ...]:
        """Append the client's native violent/skull marker for frenzied Bosses."""
        if not monster.frenzied:
            return monster.elite_affixes
        return (*monster.elite_affixes, cls.WILD_BOSS_FRENZY_MARKER)

    def _configure_monster_variant(
        self,
        monster: MonsterState,
        definition: MonsterDefinition,
    ) -> None:
        """Roll ordinary mutation or the stronger field-Boss frenzy state."""
        if monster.authored_patrol_left is None:
            monster.authored_patrol_left = monster.patrol_left
        if monster.authored_patrol_right is None:
            monster.authored_patrol_right = monster.patrol_right
        monster.patrol_left = monster.authored_patrol_left
        monster.patrol_right = monster.authored_patrol_right
        monster.elite_affixes = self._roll_elite_affixes(definition)
        frenzy = self._roll_wild_boss_frenzy(monster, definition)
        monster.frenzied = frenzy is not None
        monster.frenzy_attack_multiplier = float(frenzy["attack"]) if frenzy else 1.0
        monster.frenzy_defence_multiplier = float(frenzy["defence"]) if frenzy else 1.0
        monster.frenzy_speed_multiplier = float(frenzy["speed"]) if frenzy else 1.0
        monster.frenzy_chase_distance = int(frenzy["chase_distance"]) if frenzy else 0
        if frenzy:
            patrol_radius = int(frenzy["patrol_radius"])
            monster.patrol_left = monster.spawn_x - patrol_radius
            monster.patrol_right = monster.spawn_x + patrol_radius
        hp_multiplier = self._elite_multiplier(monster, EliteAttribute.MAX_HP)
        if frenzy:
            hp_multiplier *= float(frenzy["max_hp"])
        experience_multiplier = max(
            1,
            sum(affix.value for affix in monster.elite_affixes),
        )
        monster.max_hp = max(1, round(monster.base_max_hp * hp_multiplier))
        monster.hp = monster.max_hp
        monster.experience = max(
            1,
            round(monster.base_experience * experience_multiplier),
        )

    def _monster_stat(
        self,
        monster: MonsterState,
        base_value: int,
        attr_type: EliteAttribute,
    ) -> int:
        """Apply ordinary mutation and the field-Boss frenzy multiplier."""
        multiplier = float(self._elite_multiplier(monster, attr_type))
        if monster.frenzied:
            if attr_type == EliteAttribute.ATTACK:
                multiplier *= monster.frenzy_attack_multiplier
            elif attr_type == EliteAttribute.DEFENCE:
                multiplier *= monster.frenzy_defence_multiplier
        return max(0, round(base_value * multiplier))

    def _scheduled_boss_next_spawn_epoch(
        self,
        template_id: int,
        now_epoch: float | None = None,
    ) -> float | None:
        """Resolve the next authored round for a scheduled Boss template."""
        now = time.time() if now_epoch is None else float(now_epoch)
        candidates: list[float] = []
        if (
            template_id == self.WORLD_BOSS_TEMPLATE_ID
            and self.character.map_id == self.WORLD_BOSS_MAP_ID
        ):
            candidates.append(
                self._scheduled_occurrence(
                    tuple(
                        (hour, minute, 0)
                        for hour, minute in self.WORLD_BOSS_SCHEDULE_TIMES
                    ),
                    duration=self.WORLD_BOSS_ACTIVE_SECONDS,
                    now_epoch=now,
                )[4]
            )
        for row in GAME_DATA_CATALOG.wang_boss_entries():
            if (
                self._safe_int(row.get("mobId"), 0) != template_id
                or self._safe_int(row.get("mapId"), 0) != self.character.map_id
            ):
                continue
            clocks = tuple(row.get("times") or ())
            if clocks:
                candidates.append(
                    self._scheduled_occurrence(clocks, now_epoch=now)[4]
                )
        for event in GAME_DATA_CATALOG.scheduled_monster_events():
            event_templates = tuple(event.get("mobs", ()))
            change_template_id = self._safe_int(
                event.get("changeTemplateId"),
                0,
            )
            if change_template_id > 0:
                event_templates += (change_template_id,)
            if (
                template_id not in event_templates
                or self.character.map_id not in event.get("maps", ())
            ):
                continue
            clocks = tuple(event.get("times") or ())
            if clocks:
                candidates.append(
                    self._scheduled_occurrence(
                        clocks,
                        day=self._safe_int(event.get("day"), 0),
                        duration=self._safe_int(event.get("duration"), 0),
                        now_epoch=now,
                    )[4]
                )
        return min(candidates) if candidates else None

    def _scheduled_monster_event_for_instance(
        self,
        monster: MonsterState,
    ) -> tuple[dict[str, Any], str] | None:
        """Resolve a live scheduled event by its shared object ownership."""
        if self.world_state is None:
            return None
        for event in GAME_DATA_CATALOG.scheduled_monster_events():
            event_key = f"monster-event:{self._safe_int(event.get('groupId'), 0)}"
            if monster.object_id not in self.world_state.scheduled_object_ids.get(
                event_key,
                set(),
            ):
                continue
            event_templates = tuple(event.get("mobs", ()))
            change_template_id = self._safe_int(
                event.get("changeTemplateId"),
                0,
            )
            if change_template_id > 0:
                event_templates += (change_template_id,)
            if (
                monster.template_id in event_templates
                and self.character.map_id in event.get("maps", ())
            ):
                return event, event_key
        return None

    def _transform_scheduled_monster_phase(
        self,
        monster: MonsterState,
        event: dict[str, Any],
        event_key: str,
    ) -> bool:
        """Replace an authored first-stage event Boss without granting kill rewards."""
        initial_template_id = self._safe_int(
            event.get("changeInitialTemplateId"),
            0,
        )
        changed_template_id = self._safe_int(event.get("changeTemplateId"), 0)
        if (
            initial_template_id <= 0
            or changed_template_id <= 0
            or monster.template_id != initial_template_id
        ):
            return False
        if monster.skill_statuses:
            self._cancel_monster_statuses(monster, tuple(monster.skill_statuses))
            monster.skill_statuses.clear()
        self.pending_monster_kills.pop(monster.object_id, None)
        self.pending_monster_hits.pop(monster.object_id, None)
        self.monster_motion_signatures.pop(monster.object_id, None)
        self._send_visible(
            f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
            f"{op(MonsterRemovalAnimation.PLAY_DEATH)}"
        )
        self.monsters.pop(monster.object_id, None)

        object_id = max(
            monster.object_id + 1,
            max(self.monsters, default=5_700_000) + 1,
        )
        while object_id in self.monsters:
            object_id += 1
        definition = GAME_DATA_CATALOG.get_monster_definition(changed_template_id)
        changed_monster = MonsterState(
            object_id=object_id,
            template_id=changed_template_id,
            x=monster.x,
            y=monster.y,
            foothold=monster.foothold,
            first_attack=self._safe_int(event.get("firstAttack"), 0),
            max_hp=definition.max_hp,
            hp=definition.max_hp,
            experience=definition.experience,
            spawn_x=monster.spawn_x,
            spawn_y=monster.spawn_y,
            spawn_foothold=monster.spawn_foothold,
            base_max_hp=definition.max_hp,
            base_experience=definition.experience,
            respawn_seconds=0,
            patrol_left=monster.spawn_x - 180,
            patrol_right=monster.spawn_x + 180,
        )
        self._configure_monster_variant(changed_monster, definition)
        self.monsters[object_id] = changed_monster
        scheduled_ids = self.world_state.scheduled_object_ids.setdefault(
            event_key,
            set(),
        )
        scheduled_ids.discard(monster.object_id)
        scheduled_ids.add(object_id)
        self._send_visible(self._monster_spawn_payload(changed_monster))

        change_notice = str(event.get("changeNotice") or "").strip()
        if change_notice:
            self._broadcast_rare_event(
                change_notice,
                highlights=(definition.name,),
            )
        change_talk = str(event.get("changeTalk") or "").strip()
        if change_talk and change_talk not in change_notice:
            self._send_system_chat(change_talk)
        return True

    def _monster_respawn_delay(
        self,
        monster: MonsterState,
        definition: MonsterDefinition,
    ) -> float:
        """Prefer authored mobTime, otherwise separate normal, elite, and Boss pacing."""
        if self.war_battle_active and monster.template_id in {
            2_200_040,
            2_200_041,
            2_200_042,
            2_200_043,
        }:
            return float("inf")
        if self.active_pve_level:
            return 24 * 60 * 60
        scheduled_templates = {
            self._safe_int(row.get("mobId"), 0)
            for row in GAME_DATA_CATALOG.wang_boss_entries()
        }
        scheduled_templates.update(
            self._safe_int(template_id, 0)
            for event in GAME_DATA_CATALOG.scheduled_monster_events()
            for template_id in event.get("mobs", ())
        )
        scheduled_templates.update(
            self._safe_int(event.get("changeTemplateId"), 0)
            for event in GAME_DATA_CATALOG.scheduled_monster_events()
            if self._safe_int(event.get("changeTemplateId"), 0) > 0
        )
        scheduled_templates.add(self.WORLD_BOSS_TEMPLATE_ID)
        if monster.template_id in scheduled_templates:
            return float("inf")
        if monster.respawn_seconds > 0:
            return monster.respawn_seconds
        if definition.boss:
            return self.BOSS_MONSTER_RESPAWN_SECONDS
        if monster.elite_affixes:
            return self.ELITE_MONSTER_RESPAWN_SECONDS
        return self.NORMAL_MONSTER_RESPAWN_SECONDS

    def _send_monster_spawn(self, monster: MonsterState) -> None:
        """Spawn one original map monster using MonsterSpawnInfo.decode2 field order."""
        self.send_text(self._monster_spawn_payload(monster))

    def _monster_spawn_payload(self, monster: MonsterState) -> str:
        elite_payload = "@".join(
            f"{affix.attr_type}&{affix.value}"
            for affix in self._monster_visual_affixes(monster)
        ) or "-"
        first_attack = (
            0
            if self._is_wealth_mouse_family(monster.template_id)
            else monster.first_attack
        )
        return (
            f"{op(ServerOpcode.SPAWN_MONSTER)}:1:{monster.object_id}:0:{monster.template_id}:"
            f"{self.character.map_id}:{monster.x}:{monster.y}:0:{monster.foothold}:"
            f"{monster.foothold}:0:true:{first_attack}:"
            f"{monster.spawn_x}:{monster.spawn_y}:0:0:-:{elite_payload}:-:0:"
            f"false:{str(monster.attacked_by_mob).lower()}:"
            f"{str(bool(monster.target_x or monster.target_y)).lower()}:"
            f"{monster.target_x}:{monster.target_y}"
        )

    def _send_monster_control(self, monster: MonsterState) -> None:
        """Deprecated: monsters are controlled exclusively by the server ticker."""

    def _send_alive_monster_controls(self) -> None:
        """Compatibility no-op: controller election now selects a server ticker only."""

    def _assign_monster_control(self, monster: MonsterState) -> None:
        """Compatibility no-op retained for copy and world-boss spawn callers."""

    def _monster_control_payload(self, monster: MonsterState) -> str:
        elite_payload = "@".join(
            f"{affix.attr_type}&{affix.value}"
            for affix in self._monster_visual_affixes(monster)
        ) or "-"
        # AGGRESSIVE means "already aggroed" and bypasses the authored patrol area.
        # firstAttack remains in the payload so the Flash AI can acquire the player
        # only after they enter the monster's original area.
        control_mode = MonsterControlMode.PASSIVE
        first_attack = (
            0
            if self._is_wealth_mouse_family(monster.template_id)
            else monster.first_attack
        )
        return (
            f"{op(ServerOpcode.SPAWN_MONSTER_CONTROL)}:{op(control_mode)}:"
            f"{monster.object_id}:{op(MonsterControlPayloadType.FULL_MONSTER)}:"
            f"{monster.template_id}:{self.character.map_id}:{monster.x}:{monster.y}:0:"
            f"{monster.foothold}:{monster.foothold}:0:true:{first_attack}:"
            f"{monster.spawn_x}:{monster.spawn_y}:0:0:-:{elite_payload}:-:0:"
            f"false:{str(monster.attacked_by_mob).lower()}:"
            f"{str(bool(monster.target_x or monster.target_y)).lower()}:"
            f"{monster.target_x}:{monster.target_y}"
        )

    def _summon_xiulian_monster(self, mob_id: int, stay_still: bool) -> bool:
        if mob_id not in self.XIULIAN_ALLOWED_MOBS:
            self._send_system_chat("该怪物不能在修炼场召唤。")
            return False
        old = self.monsters.pop(self.XIULIAN_MONSTER_OBJECT_ID, None)
        if old is not None:
            self._send_visible(
                f"{op(ServerOpcode.KILL_MONSTER)}:{old.object_id}:"
                f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
            )
        # Keep the target on the same foothold and within the normal attack
        # envelope; target resolution below also tolerates small drift.
        x = self.x + 180
        monster = self._spawn_copy_monster(
            self.XIULIAN_MONSTER_OBJECT_ID,
            mob_id,
            x,
            self.y,
            self.character.foothold,
            immobile=stay_still,
        )
        if monster is None:
            return False
        monster.max_hp = 2_000_000_000
        monster.hp = monster.max_hp
        monster.base_max_hp = monster.max_hp
        monster.experience = 0
        monster.base_experience = 0
        self.xiulian_selected_mob_id = mob_id
        self.xiulian_stay_still = stay_still
        self.xiulian_has_summoned = True
        return True

    def _clear_copy_monsters(self) -> None:
        """Remove the map's placeholder monsters before an authored runtime layout."""
        for monster in tuple(self.monsters.values()):
            if monster.hp > 0 and not monster.respawn_at:
                self._send_visible(
                    f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
                    f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
                )
        self.monsters.clear()

    def _spawn_copy_monster(
        self,
        object_id: int,
        template_id: int,
        x: int,
        y: int,
        foothold: int = 0,
        *,
        immobile: bool = False,
        copy_affinity: int = -1,
    ) -> MonsterState | None:
        if template_id <= 0:
            return None
        if self.current_map is not None:
            x, y, foothold = self.current_map.ground_position(x, y, foothold)
        definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
        monster = MonsterState(
            object_id=object_id,
            template_id=template_id,
            x=x,
            y=y,
            foothold=foothold,
            first_attack=1,
            max_hp=definition.max_hp,
            hp=definition.max_hp,
            experience=definition.experience,
            spawn_x=x,
            spawn_y=y,
            spawn_foothold=foothold,
            base_max_hp=definition.max_hp,
            base_experience=definition.experience,
            respawn_seconds=24 * 60 * 60,
            immobile=immobile,
            copy_affinity=copy_affinity,
            copy_spawned_at=time.monotonic(),
        )
        self.monsters[object_id] = monster
        self._send_visible(self._monster_spawn_payload(monster))
        self._assign_monster_control(monster)
        return monster

    def _purge_dead_copy_monsters(self) -> None:
        for object_id in list(self.monsters):
            if self.monsters[object_id].hp <= 0:
                self.monsters.pop(object_id, None)

    def _spawn_copy_1_monster(self, *, is_boss: bool) -> MonsterState | None:
        """Spawn one cached first-arena actor at its intended arena lane.

        The training instructor belongs on the authored upper-centre platform.
        Common trainees remain on the lowest platform so refill combat stays
        compact and does not interrupt the combo window.
        """
        cache = self._copy1_spawn_cache_build()
        waves = cache.get("waves", ())
        if not 0 <= self.active_copy_wave_index < len(waves):
            return None
        wave = waves[self.active_copy_wave_index]
        templates = wave.get("boss" if is_boss else "common", ())
        floors = cache.get("floors", ())
        if not templates or not floors:
            return None
        cursor = self._copy1_boss_spawn_seq if is_boss else self._copy1_common_spawn_seq
        template_id = templates[cursor % len(templates)]
        if is_boss:
            floor = floors[0]
            x = (floor.left + floor.right) // 2
            y = floor.y_at(x)
            foothold_id = floor.foothold_id
        else:
            side_positions = self._copy1_spawn_positions(
                max(2, self.COPY1_MOBS_ON_MAP)
            )
            if side_positions:
                x, y, foothold_id = side_positions[
                    cursor % len(side_positions)
                ]
            else:
                floor = floors[-1]
                left = floor.left + 24
                right = floor.right - 24
                x = left if right <= left else self.random.randint(left, right)
                y = floor.y_at(x)
                foothold_id = floor.foothold_id
        monster = self._spawn_copy_monster(
            self._copy1_next_object_id(),
            template_id,
            x,
            y,
            foothold_id,
            immobile=False,
            copy_affinity=-1,
        )
        if monster is None:
            print(f"[spawn] missing monster template {template_id}", flush=True)
            return None
        monster.first_attack = 1
        if is_boss:
            self._copy1_boss_spawn_seq += 1
        else:
            self._copy1_common_spawn_seq += 1
            self.active_copy_commons_spawned += 1
        return monster

    def _spawn_next_copy1_boss(self, members: list[FakeFlashSession]) -> None:
        if (
            self.active_copy_id != 1
            or not self._copy1_boss_templates
            or self.active_copy_bosses_killed >= self.active_copy_bosses_total
            or self.current_map is None
        ):
            return
        if any(
            monster.hp > 0
            and GAME_DATA_CATALOG.get_monster_definition(monster.template_id).boss
            for monster in self.monsters.values()
        ):
            return
        floors = sorted(
            (floor for floor in self.current_map.footholds.values() if floor.x1 != floor.x2),
            key=lambda floor: floor.y_at((floor.left + floor.right) // 2),
        )
        if not floors:
            return
        floor = floors[0]
        x = (floor.left + floor.right) // 2
        template_id = self._copy1_boss_templates[
            self.active_copy_bosses_killed % len(self._copy1_boss_templates)
        ]
        object_id = 8_000 + self._copy1_boss_spawn_seq
        self._copy1_boss_spawn_seq += 1
        self._spawn_copy_monster(
            object_id,
            template_id,
            x,
            floor.y_at(x),
            floor.foothold_id,
            immobile=False,
            copy_affinity=-1,
        )
        self._sync_copy1_members(members)

    def _send_monster_hp(self, monster: MonsterState) -> None:
        """Refresh the selected monster's original percentage-based HP display."""
        percentage = self._monster_hp_percent(monster)
        self.send_text(
            f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:{percentage}"
        )

    def _sync_war_battle_monster_schedule(self) -> None:
        """Keep the four authored relic bosses hidden until Tuesday 21:40."""
        if not self.war_battle_active or self.character.map_id != 100_020_000:
            return
        current = datetime.now()
        seconds = current.hour * 3600 + current.minute * 60 + current.second
        boss_start = 21 * 3600 + 40 * 60
        boss_templates = {2_200_040, 2_200_041, 2_200_042, 2_200_043}
        for monster in self.monsters.values():
            if monster.template_id not in boss_templates:
                continue
            if seconds < boss_start:
                if monster.hp > 0:
                    monster.hp = 0
                    monster.respawn_at = time.monotonic() + (boss_start - seconds)
                    self._send_visible(
                        f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
                        f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
                    )
            elif (
                monster.hp <= 0
                and monster.respawn_at
                and math.isfinite(monster.respawn_at)
            ):
                monster.hp = monster.max_hp
                monster.respawn_at = 0.0
                self._send_monster_spawn(monster)

    def _tower_monster_candidates(self, *, boss: bool) -> list[tuple[int, MonsterDefinition]]:
        cache_name = "_tower_boss_candidates" if boss else "_tower_common_candidates"
        cached = getattr(GAME_DATA_CATALOG, cache_name, None)
        if cached is not None:
            return cached
        rows: list[tuple[int, MonsterDefinition]] = []
        for raw_id in GAME_DATA_CATALOG.raw_mobs:
            try:
                template_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
            excluded = ("守财鼠", "财富鼠", "精华鼠", "宝箱", "木桩", "训练")
            if (
                definition.boss == boss
                and definition.max_hp > 1
                and not any(label in definition.name for label in excluded)
            ):
                rows.append((template_id, definition))
        rows.sort(key=lambda row: (row[1].level, row[0]))
        setattr(GAME_DATA_CATALOG, cache_name, rows)
        return rows

    def _spawn_tower_level_monsters(self, level: int) -> None:
        """Rebuild one private tower floor from its deterministic level plan."""
        self._clear_copy_monsters()
        object_id = 8_300
        for mob_id, _, count, _ in self._tower_level_plan(level):
            for _ in range(count):
                self._spawn_copy_monster(
                    object_id,
                    mob_id,
                    520 + (object_id - 8_300) * 170,
                    980,
                    6,
                    immobile=False,
                )
                object_id += 1

    @staticmethod
    def _arena_player_monster_spawn_payload(
        snapshot: ArenaOpponentSnapshot,
        actor: MonsterState,
    ) -> str:
        skills = "@".join(
            f"{skill_id}&{skill_level}"
            for skill_id, skill_level in snapshot.skills
        ) or "-"
        equipment = "@".join(
            f"{position}&{item_id}"
            for position, item_id in snapshot.equipped_look
        ) or "-"
        shenqi = "@".join(str(item_id) for item_id in snapshot.shenqi_ids) or "-"
        return ":".join(
            str(value)
            for value in (
                op(ServerOpcode.SPAWN_MONSTER),
                "arena-player",
                actor.object_id,
                1,
                snapshot.skin_color,
                503_000_000,
                actor.x,
                actor.y,
                0,
                actor.foothold,
                actor.foothold,
                0,
                "true",
                1,
                actor.spawn_x,
                actor.spawn_y,
                snapshot.face,
                snapshot.level,
                snapshot.name,
                snapshot.attack_speed,
                snapshot.walk_speed,
                skills,
                equipment,
                snapshot.ling_face,
                snapshot.ling_color,
                shenqi,
            )
        )

    def handle_world_boss(self, read_str: str) -> None:
        """Serve the captured panel and settle earned damage/kill rewards."""
        fields = self._request_fields(read_str, ClientOpcode.WORLD_BOSS)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action not in {0, 1, 2, 3}:
            return
        self._refresh_world_boss_round()
        if action == 1 and len(fields) >= 2:
            self._claim_world_boss_damage_reward(self._safe_int(fields[1], -1))
        elif action == 2:
            self._claim_world_boss_kill_reward()
        self._send_world_boss_panel()

    def _refresh_world_boss_round(self) -> None:
        """Reset personal contribution exactly once when the authored round changes."""
        _, _, round_key = self._world_boss_timing()
        progression = self.store.state.progression
        if progression.world_boss_round_key == round_key:
            return
        with self.store.lock:
            progression.world_boss_round_key = round_key
            progression.world_boss_damage = 0
            progression.world_boss_claimed_levels = []
            progression.world_boss_kills = 0
            progression.world_boss_kill_reward_claimed = False
            self.store.save()

    def _is_primary_world_boss_instance(self, monster: MonsterState) -> bool:
        """Distinguish the scheduled Madara from training/copy targets using its model."""
        if (
            monster.template_id != self.WORLD_BOSS_TEMPLATE_ID
            or self.character.map_id != self.WORLD_BOSS_MAP_ID
            or self.line_id not in self.WORLD_BOSS_CHANNELS
            or self.active_copy_id is not None
            or self.active_hero_copy_id is not None
        ):
            return False
        scheduled_ids = (
            self.world_state.scheduled_object_ids.get("primary-world-boss", set())
            if self.world_state is not None
            else set()
        )
        return (
            monster.object_id == self.WORLD_BOSS_OBJECT_ID
            or monster.object_id in scheduled_ids
        )

    def _record_world_boss_damage(
        self,
        monster: MonsterState,
        damage: int,
    ) -> None:
        """Track public-Boss combat and persist scheduled-Boss ranking damage."""
        if damage <= 0:
            return
        if GAME_DATA_CATALOG.get_monster_definition(monster.template_id).boss:
            monster.engaged_character_ids.add(self.character.character_id)
            monster.target_character_id = self.character.character_id
            monster.returning_home = False
        self._mark_boss_combat(monster)
        if not self._is_primary_world_boss_instance(monster):
            return
        self._refresh_world_boss_round()
        with self.store.lock:
            self.store.state.progression.world_boss_damage += min(damage, monster.hp)
            self.store.save()

    def _record_world_boss_kill(self, monster: MonsterState) -> None:
        """Mark the final hitter's one-per-round kill reward."""
        if not self._is_primary_world_boss_instance(monster):
            return
        self._refresh_world_boss_round()
        with self.store.lock:
            progression = self.store.state.progression
            progression.world_boss_kills += 1
            progression.world_boss_kill_reward_claimed = False
            self.store.save()
        self._broadcast_world_boss_music_config()

    def _grant_world_boss_items(
        self,
        rewards: list[tuple[int, int]],
    ) -> bool:
        if not rewards or not self._has_inventory_capacity(rewards):
            return False
        granted = [
            self._add_inventory_item(item_id, count)
            for item_id, count in rewards
        ]
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        return True

    def _claim_world_boss_damage_reward(self, reward_index: int) -> None:
        progression = self.store.state.progression
        if (
            reward_index < 0
            or reward_index >= len(CAPTURED_WORLD_BOSS_DAMAGE_REWARDS)
            or reward_index in progression.world_boss_claimed_levels
        ):
            return
        threshold, raw_rewards = CAPTURED_WORLD_BOSS_DAMAGE_REWARDS[reward_index]
        if progression.world_boss_damage < threshold:
            return
        rewards = self._defined_rewards(raw_rewards)
        with self.store.lock:
            if not self._grant_world_boss_items(rewards):
                return
            progression.world_boss_claimed_levels.append(reward_index)
            progression.world_boss_claimed_levels.sort()
            self.store.save()

    def _claim_world_boss_kill_reward(self) -> None:
        progression = self.store.state.progression
        if (
            progression.world_boss_kills <= 0
            or progression.world_boss_kill_reward_claimed
        ):
            return
        rewards = self._defined_rewards(CAPTURED_WORLD_BOSS_KILL_REWARD)
        with self.store.lock:
            if not self._grant_world_boss_items(rewards):
                return
            progression.world_boss_kill_reward_claimed = True
            self.store.save()

    def _world_boss_rankings(self) -> dict[str, dict[str, int | str]]:
        """Return stable online rankings for the current multiplayer world."""
        sessions = [self]
        if self.hub is not None:
            with self.hub.lock:
                sessions = [
                    session
                    for session in self.hub.sessions_by_character.values()
                    if session.entered_game
                ]
                if self not in sessions:
                    sessions.append(self)
        unique = {
            session.character.character_id: session
            for session in sessions
        }
        ranked = sorted(
            unique.values(),
            key=lambda session: (
                -session.store.state.progression.world_boss_damage,
                session.character.character_id,
            ),
        )[: self.WORLD_BOSS_RANKING_LIMIT]
        return {
            str(index): {
                "rank": index + 1,
                "charId": session.character.character_id,
                "characterId": session.character.character_id,
                "name": session.character.name,
                "level": session.character.level,
                "damage": session.store.state.progression.world_boss_damage,
            }
            for index, session in enumerate(ranked)
            if session.store.state.progression.world_boss_damage > 0
        }

    def _world_boss_runtime(self) -> MonsterState | None:
        """Find this line's shared live/dead Boss object without changing maps."""
        if self.character.map_id == self.WORLD_BOSS_MAP_ID:
            boss = self._ensure_world_boss_spawn()
            if boss is not None:
                return boss
        if self.hub is None:
            return None
        with self.hub.lock:
            state = self.hub.world_states.get(
                ("line", self.line_id, self.WORLD_BOSS_MAP_ID, 0)
            )
            if state is not None:
                scheduled_ids = state.scheduled_object_ids.get(
                    "primary-world-boss",
                    set(),
                )
                boss = next(
                    (
                        monster
                        for monster in state.monsters.values()
                        if (
                            monster.template_id == self.WORLD_BOSS_TEMPLATE_ID
                            and (
                                monster.object_id == self.WORLD_BOSS_OBJECT_ID
                                or monster.object_id in scheduled_ids
                            )
                        )
                    ),
                    None,
                )
                if boss is not None:
                    return boss
            for session in self.hub.sessions_by_character.values():
                if (
                    session.entered_game
                    and session.line_id == self.line_id
                    and session.character.map_id == self.WORLD_BOSS_MAP_ID
                ):
                    return next(
                        (
                            monster
                            for monster in session.monsters.values()
                            if monster.template_id == self.WORLD_BOSS_TEMPLATE_ID
                        ),
                        None,
                    )
        return None

    def _send_world_boss_panel(self) -> None:
        """Expose opcode 2341's captured object shape with live round state."""
        self._refresh_world_boss_round()
        round_active, remain_seconds, _ = self._world_boss_timing()
        progression = self.store.state.progression
        boss = self._world_boss_runtime()
        alive = bool(
            (boss is not None and boss.hp > 0 and not boss.respawn_at)
            or (round_active and boss is None)
        )
        enabled = bool(round_active or alive)
        boss_state = (
            "当前状态：存活"
            if alive
            else "当前状态：已死亡"
            if round_active or boss is not None
            else "当前状态：未刷新"
        )
        damage_rewards = {
            str(index): {
                "index": index,
                "threshold": threshold,
                "desc": f"累计伤害{threshold:,}",
                "items": {
                    str(item_index): {"itemId": item_id, "count": count}
                    for item_index, (item_id, count) in enumerate(items)
                },
                "canGain": (
                    progression.world_boss_damage >= threshold
                    and index not in progression.world_boss_claimed_levels
                ),
                "claimed": index in progression.world_boss_claimed_levels,
            }
            for index, (threshold, items) in enumerate(CAPTURED_WORLD_BOSS_DAMAGE_REWARDS)
        }
        kill_reward = {
            "title": "击杀奖励",
            "items": {
                str(index): {"itemId": item_id, "count": count}
                for index, (item_id, count) in enumerate(CAPTURED_WORLD_BOSS_KILL_REWARD)
            },
            "canGain": (
                progression.world_boss_kills > 0
                and not progression.world_boss_kill_reward_claimed
            ),
            "claimed": progression.world_boss_kill_reward_claimed,
        }
        rankings = self._world_boss_rankings()
        my_rank = next(
            (
                str(row["rank"])
                for row in rankings.values()
                if row["characterId"] == self.character.character_id
            ),
            "未上榜",
        )
        self.send_json(
            {
                "jylx": ServerOpcode.WORLD_BOSS,
                "action": 0,
                "boss": {
                    "id": "main",
                    "mobId": self.WORLD_BOSS_TEMPLATE_ID,
                    "name": "【世界BOSS】宇智波斑",
                    "mapId": self.WORLD_BOSS_MAP_ID,
                    "bossName": GAME_DATA_CATALOG.get_monster_definition(
                        self.WORLD_BOSS_TEMPLATE_ID
                    ).name,
                    "x": self.WORLD_BOSS_POSITION[0],
                    "y": self.WORLD_BOSS_POSITION[1],
                    "foothold": self.WORLD_BOSS_FOOTHOLD,
                    "channels": len(self.WORLD_BOSS_CHANNELS),
                    "refreshTimes": [
                        f"{hour:02d}-{minute:02d}-00"
                        for hour, minute in self.WORLD_BOSS_SCHEDULE_TIMES
                    ],
                    "survivalTimeoutSeconds": self.WORLD_BOSS_ACTIVE_SECONDS,
                    "enabled": enabled,
                    "alive": alive,
                    "bossState": boss_state,
                    "remainSeconds": remain_seconds,
                },
                "damageRewards": damage_rewards,
                "killReward": kill_reward,
                "rankings": rankings,
                "rankingLimit": self.WORLD_BOSS_RANKING_LIMIT,
                "checkIntervalSeconds": self.WORLD_BOSS_CHECK_INTERVAL_SECONDS,
                "survivalTimeoutSeconds": self.WORLD_BOSS_ACTIVE_SECONDS,
                "myRank": my_rank,
                "myDamage": progression.world_boss_damage,
                "worshipCost": self.WORLD_BOSS_WORSHIP_COST,
                "remainSeconds": remain_seconds,
            }
        )

    def _handle_world_boss_placeholder(self, read_str: str) -> None:
        """Return the capture-confirmed panel without inventing offline claims or costs."""
        fields = self._request_fields(read_str, ClientOpcode.WORLD_BOSS)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action not in {0, 1, 2, 3}:
            return
        self._send_world_boss_panel()

    def _send_world_boss_panel_placeholder(self) -> None:
        """Expose opcode 2341's authentic object shape with neutral single-player state."""
        damage_rewards = {
            str(index): {
                "index": index,
                "threshold": threshold,
                "desc": f"累计伤害{threshold:,}",
                "items": {
                    str(item_index): {"itemId": item_id, "count": count}
                    for item_index, (item_id, count) in enumerate(items)
                },
                "canGain": False,
                "claimed": False,
            }
            for index, (threshold, items) in enumerate(CAPTURED_WORLD_BOSS_DAMAGE_REWARDS)
        }
        kill_reward = {
            "title": "击杀奖励",
            "items": {
                str(index): {"itemId": item_id, "count": count}
                for index, (item_id, count) in enumerate(CAPTURED_WORLD_BOSS_KILL_REWARD)
            },
            "canGain": False,
            "claimed": False,
        }
        self.send_json(
            {
                "jylx": ServerOpcode.WORLD_BOSS,
                "action": 0,
                "boss": {
                    "id": "main",
                    "mobId": 5_400_099,
                    "name": "【世界BOSS】宇智波斑",
                    "mapId": 100_010_000,
                    "x": 890,
                    "y": 846,
                    "enabled": True,
                    "alive": False,
                    "bossState": "当前状态：已死亡",
                    "remainSeconds": 0,
                },
                "damageRewards": damage_rewards,
                "killReward": kill_reward,
                "rankings": {},
                "rankingLimit": 20,
                "myRank": "未上榜",
                "myDamage": 0,
                "worshipCost": 1,
                "remainSeconds": 0,
            }
        )

    @staticmethod
    def _family_boss_week_key(now: time.struct_time | None = None) -> str:
        """Return a stable local-calendar key for the family's weekly schedule."""
        return time.strftime("%Y-%W", now or time.localtime())

    def _refresh_family_boss_week(self, now: time.struct_time | None = None) -> None:
        """Reset the original once-per-week schedule lock when a new week starts."""
        progression = self.store.state.progression
        current_key = self._family_boss_week_key(now)
        if progression.family_boss_week_key == current_key:
            return
        with self.store.lock:
            progression.family_boss_week_key = current_key
            progression.family_boss_set_count = 0
            progression.family_boss_time_indices = []
            self.store.save()

    def _send_family_boss_schedule(self, now: time.struct_time | None = None) -> None:
        """Populate the original family activity-time window through opcode 2314."""
        current = now or time.localtime()
        self._refresh_family_boss_week(current)
        progression = self.store.state.progression
        day = current.tm_wday + 1
        seconds = current.tm_hour * 3600 + current.tm_min * 60 + current.tm_sec
        selected = "@".join(str(value) for value in progression.family_boss_time_indices) or "-"
        self.send_text(
            f"{op(ServerOpcode.BANGHUI_BOSS)}:0:{day}:{seconds}:"
            f"{progression.family_boss_set_count}:{selected}"
        )

    def _set_family_boss_schedule(self, raw_indices: list[str]) -> None:
        """Persist up to two authored weekly activity slots and refresh the window."""
        self._refresh_family_boss_week()
        progression = self.store.state.progression
        if progression.family_boss_set_count > 0:
            self._send_family_boss_schedule()
            return
        selected = sorted(
            {
                value
                for raw_value in raw_indices
                if 0 <= (value := self._safe_int(raw_value, -1)) <= 6
            }
        )[:2]
        with self.store.lock:
            progression.family_boss_time_indices = selected
            progression.family_boss_set_count = 1
            self.store.save()
        self._send_family_boss_schedule()

    def _reduce_crime_for_monster(self, monster_level: int) -> None:
        """Apply the authored one-point redemption for a level-eligible monster kill."""
        rules = GAME_DATA_CATALOG.pvp_open_config().get("crime")
        if not isinstance(rules, dict) or self.character.crime <= 0:
            return
        level_interval = max(
            0, self._safe_int(rules.get("crimeDesMobLevelIntv"), 0)
        )
        if monster_level < self.character.level - level_interval:
            return
        decrease = max(0, self._safe_int(rules.get("crimeDesMobPoint"), 0))
        if decrease:
            self._change_crime(-decrease)

    def _boss_teleport_lock_exempt(self) -> bool:
        """Match the original client's copy and battlefield exemptions."""
        return bool(
            self.active_copy_id is not None
            or self.scheduled_warfield_section
            or self.war_battle_active
            or self.war_3v3_match_id > 0
            or self.muye_battle_team in (1, 2)
            or self.local_pk_opponent_id > 0
            or self.arena_opponent is not None
        )

    def _mark_boss_combat(self, monster: MonsterState) -> None:
        """Start the original 30-second public-Boss map-change lock."""
        if self._boss_teleport_lock_exempt():
            return
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        if definition.boss:
            self.last_boss_fight_at = time.monotonic()
            self.last_boss_fight_object_id = monster.object_id
            self.last_boss_fight_template_id = monster.template_id
            self.last_boss_fight_map_id = self.character.map_id

    def _reset_boss_teleport_lock(self) -> None:
        """Clear the complete source record for the public-Boss map lock."""
        self.last_boss_fight_at = 0.0
        self.last_boss_fight_object_id = 0
        self.last_boss_fight_template_id = 0
        self.last_boss_fight_map_id = 0

    def _clear_boss_teleport_locks_after_kill(
        self,
        monster: MonsterState,
    ) -> None:
        """Release every local fighter locked by the Boss that just died."""
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        if not definition.boss:
            return
        sessions = [self]
        if self.hub is not None:
            with self.hub.lock:
                sessions = list(self.hub.sessions_by_character.values())
                if self not in sessions:
                    sessions.append(self)
        for session in sessions:
            if (
                not session.entered_game
                or session.line_id != self.line_id
                or session.character.map_id != self.character.map_id
            ):
                continue
            if session.last_boss_fight_map_id not in (0, self.character.map_id):
                continue
            locked_boss_still_alive = any(
                candidate.hp > 0
                and GAME_DATA_CATALOG.get_monster_definition(
                    candidate.template_id
                ).boss
                and session.last_boss_fight_object_id
                in (0, candidate.object_id)
                and session.last_boss_fight_template_id
                in (0, candidate.template_id)
                for candidate in session.monsters.values()
            )
            if locked_boss_still_alive:
                continue
            session._reset_boss_teleport_lock()

    def _boss_teleport_lock_remaining(self, now: float | None = None) -> int:
        """Return the original integer countdown, or zero when map change is legal."""
        if not self.last_boss_fight_at or self._boss_teleport_lock_exempt():
            return 0
        current_time = time.monotonic() if now is None else now
        elapsed = current_time - self.last_boss_fight_at
        if elapsed >= self.BOSS_TELEPORT_LOCK_SECONDS:
            self._reset_boss_teleport_lock()
            return 0
        return max(1, int(self.BOSS_TELEPORT_LOCK_SECONDS - elapsed))

    def _reject_boss_locked_map_change(self) -> bool:
        """Reject every server map-change entry point while fighting a public Boss."""
        remaining = self._boss_teleport_lock_remaining()
        if remaining <= 0:
            return False
        self._send_character_notice(
            f"正在与Boss战斗中，还有{remaining}秒才能切换地图"
        )
        return True

    def _monster_world_sessions(self) -> list[FakeFlashSession]:
        """Return the live recipients that share this map instance's monsters."""
        if self.hub is None:
            return [self] if self.entered_game else []
        return self.hub.monster_world_sessions(self)

    def _monster_broadcast_sessions(self, monster: MonsterState) -> list[FakeFlashSession]:
        """Return live sessions close enough to receive one monster movement."""
        participants: list[FakeFlashSession] = []
        for participant in self._monster_world_sessions():
            if getattr(participant, "server_simulated", False):
                continue
            if self.arena_monster is monster and participant is self:
                participants.append(participant)
                continue
            if (
                abs(participant.x - monster.x) > self.MONSTER_MOVE_BROADCAST_RANGE
                or abs(participant.y - monster.y) > self.MONSTER_MOVE_BROADCAST_RANGE
            ):
                continue
            participants.append(participant)
        return participants

    def _monster_safe_walk_bounds(
        self,
        floor: FootholdState,
    ) -> tuple[int, int]:
        """Keep velocity-driven clients far enough from an unsupported edge."""
        width = max(0, floor.right - floor.left)
        margin = min(self.MONSTER_EDGE_MARGIN, width // 4)
        left = floor.left + margin
        right = floor.right - margin
        if left > right:
            left = right = (floor.left + floor.right) // 2
        return left, right

    def _clamp_monster_walk_x(self, floor: FootholdState, x: int) -> int:
        left, right = self._monster_safe_walk_bounds(floor)
        return max(left, min(right, int(x)))

    def _broadcast_server_monster_move(
        self,
        monster: MonsterState,
        destination_x: int,
        destination_y: int,
        duration_ms: int,
        now: float | None = None,
    ) -> None:
        """Publish one Nya-style absolute movement sample and advance server state."""
        current = time.monotonic() if now is None else now
        # A new command may be issued while the previous server-side tween is
        # still settling. Anchor the next fragment at the rendered position,
        # otherwise the old destination is sent as the new start and the Flash
        # client visibly snaps backwards.
        self._settle_monster_motion(monster, current, force=True)
        start_x = self._short_coordinate(monster.x)
        start_y = self._short_coordinate(monster.y)
        destination_x = self._short_coordinate(destination_x)
        destination_y = self._short_coordinate(destination_y)
        duration_ms = max(100, min(0xFFFF, int(duration_ms)))
        direction = 1 if destination_x >= start_x else -1
        velocity_x = self._short_coordinate(
            direction * self._monster_walk_velocity(monster)
        )
        # Nya's absolute ground fragments always use flag=2 and velocity_y=0.
        # The client follows the authored foothold for slope height; encoding the
        # slope delta as vertical velocity makes gravity fight the foothold solver
        # and repeatedly launches otherwise grounded monsters into the air.
        velocity_y = 0
        # Monster.status uses (MobAction << 1) | direction, not the generic
        # player walk constants. 3 is stand-left for a monster, which made the
        # client translate the model while holding its idle animation.
        movement_status = 6 if direction > 0 else 7
        motion_signature = (velocity_x, velocity_y, 3, monster.foothold)
        # TCP already preserves every velocity transition. Re-sending an
        # absolute sample during the same walk makes the client visibly snap to
        # the server's quantized position. Only publish when velocity, action,
        # direction, or foothold changes; a newly joined observer has no
        # signature and therefore still receives the current movement at once.
        participants = [
            participant
            for participant in self._monster_broadcast_sessions(monster)
            if participant.monster_motion_signatures.get(monster.object_id)
            != motion_signature
        ]
        if participants:
            monster.move_sequence = (monster.move_sequence + 1) & 0xFFFF
            payload = bytearray(
                struct.pack(
                    "<BiHBBhhB",
                    0,
                    monster.object_id,
                    monster.move_sequence,
                    0,
                    0,
                    0,
                    0,
                    1,
                )
            )
            payload.extend(
                struct.pack(
                    "<BhhhhHBHH",
                    0,
                    start_x,
                    start_y,
                    velocity_x,
                    velocity_y,
                    2,
                    movement_status,
                    0,
                    max(0, min(0xFFFF, monster.foothold)),
                )
            )
            text_payload = ":".join(
                str(value)
                for value in (
                    op(ServerOpcode.MOVE_MONSTER),
                    0,
                    monster.object_id,
                    0,
                    0,
                    start_x,
                    start_y,
                    velocity_x,
                    velocity_y,
                    2,
                    movement_status,
                    0,
                    monster.foothold,
                    monster.move_sequence,
                    0,
                    0,
                    0,
                    0,
                )
            )
            for participant in participants:
                if participant.wire_mode == "original":
                    participant.send_original_packet(
                        ServerOpcode.MOVE_MONSTER,
                        bytes(payload),
                    )
                else:
                    participant.send_text(text_payload)
                participant.monster_motion_signatures[monster.object_id] = (
                    motion_signature
                )
            monster.last_movement_broadcast_at = current
        monster.client_velocity_x = velocity_x
        monster.client_velocity_y = velocity_y
        monster.client_movement_action = 3
        monster.client_foothold = monster.foothold
        monster.motion_origin_x = start_x
        monster.motion_origin_y = start_y
        monster.motion_destination_x = destination_x
        monster.motion_destination_y = destination_y
        monster.motion_started_at = current
        monster.motion_ends_at = current + duration_ms / 1_000
        monster.facing_right = direction > 0
        monster.x = destination_x
        monster.y = destination_y

    def _broadcast_server_monster_teleport(
        self,
        monster: MonsterState,
        destination_x: int,
        destination_y: int,
        destination_foothold: int,
        now: float | None = None,
    ) -> None:
        """Use Nya's instant path transition for jump/climb path-finder joints."""
        current = time.monotonic() if now is None else now
        start_x, start_y = self._settle_monster_motion(monster, current, force=True)
        start_x = self._short_coordinate(start_x)
        start_y = self._short_coordinate(start_y)
        destination_x = self._short_coordinate(destination_x)
        destination_y = self._short_coordinate(destination_y)
        monster.move_sequence = (monster.move_sequence + 1) & 0xFFFF
        payload = bytearray(
            struct.pack(
                "<BiHBBhhB",
                0,
                monster.object_id,
                monster.move_sequence,
                0,
                0,
                start_x,
                start_y,
                    2,
                )
            )
        # MovementType.TELEPORT (14) has no duration or foothold fields. The
        # following ground fragment will publish the new authoritative foothold.
        payload.extend(
            struct.pack(
                "<BhhhhB",
                14,
                destination_x,
                destination_y,
                0,
                0,
                2,
            )
        )
        # TeleportMovement does not update grounded/foothold state in the
        # client command controller. Follow it with a normal ground fragment so
        # ladder/path transitions cannot leave a monster airborne.
        payload.extend(
            struct.pack(
                "<BhhhhHBHH",
                0,
                destination_x,
                destination_y,
                0,
                0,
                2,
                6 if monster.facing_right else 7,
                0,
                max(0, min(0xFFFF, destination_foothold)),
            )
        )
        text_payload = ":".join(
            str(value)
            for value in (
                op(ServerOpcode.MOVE_MONSTER),
                0,
                monster.object_id,
                14,
                14,
                destination_x,
                destination_y,
                0,
                0,
                2,
                6 if monster.facing_right else 7,
                0,
                destination_foothold,
                monster.move_sequence,
                0,
                0,
                destination_x,
                destination_y,
            )
        )
        text_ground_payload = ":".join(
            str(value)
            for value in (
                op(ServerOpcode.MOVE_MONSTER),
                0,
                monster.object_id,
                0,
                0,
                destination_x,
                destination_y,
                0,
                0,
                2,
                6 if monster.facing_right else 7,
                0,
                destination_foothold,
                monster.move_sequence,
                0,
                0,
                destination_x,
                destination_y,
            )
        )
        for participant in self._monster_broadcast_sessions(monster):
            if participant.wire_mode == "original":
                participant.send_original_packet(ServerOpcode.MOVE_MONSTER, bytes(payload))
            else:
                participant.send_text(text_payload)
                participant.send_text(text_ground_payload)
            participant.monster_motion_signatures[monster.object_id] = (
                0,
                0,
                1,
                destination_foothold,
            )
        monster.x = destination_x
        monster.y = destination_y
        monster.foothold = destination_foothold
        monster.motion_origin_x = destination_x
        monster.motion_origin_y = destination_y
        monster.motion_destination_x = destination_x
        monster.motion_destination_y = destination_y
        monster.motion_started_at = 0.0
        monster.motion_ends_at = 0.0
        monster.client_velocity_x = 0
        monster.client_velocity_y = 0
        monster.client_movement_action = 1
        monster.client_foothold = monster.foothold
        monster.last_movement_broadcast_at = current
        monster.movement_distance_remainder = 0.0

    def _monster_render_position(
        self,
        monster: MonsterState,
        now: float | None = None,
    ) -> tuple[int, int]:
        """Predict the continuously moving client, including delayed server ticks."""
        current = time.monotonic() if now is None else now
        if monster.motion_ends_at <= monster.motion_started_at:
            return monster.x, monster.y
        if current >= monster.motion_ends_at:
            destination_x = monster.motion_destination_x
            destination_y = monster.motion_destination_y
            if monster.client_movement_action == 3 and monster.client_velocity_x:
                # A delayed socket/runtime tick does not stop the Flash client: it
                # keeps integrating the last velocity. Catch the authoritative
                # prediction up before issuing the next action, otherwise every
                # stop/attack packet visibly pulls the monster backwards.
                elapsed = min(
                    self.MONSTER_MOVE_CATCHUP_MAX_SECONDS,
                    max(0.0, current - monster.motion_ends_at),
                )
                if elapsed >= 0.001:
                    direction = 1 if monster.client_velocity_x > 0 else -1
                    destination_x += round(
                        direction
                        * self._monster_client_walk_velocity(monster)
                        * elapsed
                    )
                    floor = (
                        self.current_map.footholds.get(monster.foothold)
                        if self.current_map is not None
                        else None
                    )
                    if floor is not None:
                        safe_left, safe_right = self._monster_safe_walk_bounds(floor)
                        # Patrol and same-platform chase destinations are authored
                        # inside the safe bounds. A Boss path transition may
                        # deliberately target the physical joint outside them;
                        # allow that explicit command to reach the adjacent edge.
                        if not safe_left <= monster.motion_destination_x <= safe_right:
                            destination_x = max(
                                floor.left,
                                min(floor.right, destination_x),
                            )
                        else:
                            destination_x = max(
                                safe_left,
                                min(safe_right, destination_x),
                            )
                        destination_y = floor.y_at(destination_x)
            return destination_x, destination_y
        if current <= monster.motion_started_at:
            return monster.motion_origin_x, monster.motion_origin_y
        ratio = (current - monster.motion_started_at) / (
            monster.motion_ends_at - monster.motion_started_at
        )
        return (
            round(
                monster.motion_origin_x
                + (monster.motion_destination_x - monster.motion_origin_x) * ratio
            ),
            round(
                monster.motion_origin_y
                + (monster.motion_destination_y - monster.motion_origin_y) * ratio
            ),
        )

    def _settle_monster_motion(
        self,
        monster: MonsterState,
        now: float | None = None,
        *,
        force: bool = False,
    ) -> tuple[int, int]:
        """Commit a finished tween, or stop an active tween at its rendered point."""
        current = time.monotonic() if now is None else now
        position = self._monster_render_position(monster, current)
        if force or (monster.motion_ends_at and current >= monster.motion_ends_at):
            monster.x, monster.y = position
            monster.motion_started_at = 0.0
            monster.motion_ends_at = 0.0
        return position

    def _begin_monster_knockback(
        self,
        monster: MonsterState,
        *,
        source_x: int,
        skill_level: int,
        normal_knockback: bool = False,
        distance_pixels: int | None = None,
        now: float | None = None,
    ) -> bool:
        """Pause server AI while the client renders an authored knockback."""
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        if (
            monster.hp <= 0
            or monster.immobile
            or definition.boss
            or self._is_wealth_mouse_family(monster.template_id)
        ):
            return False
        current = time.monotonic() if now is None else now
        monster_x, monster_y = self._settle_monster_motion(monster, current, force=True)
        self._broadcast_server_monster_stop(monster, current)
        distance = abs(monster_x - source_x)
        if normal_knockback:
            velocity_x, velocity_y = 160, 450
        elif distance < 50:
            velocity_x, velocity_y = 200, 1_200
        elif distance < 100:
            velocity_x, velocity_y = 600, 1_000
        else:
            velocity_x, velocity_y = 1_000, 800
        growth_scale = (
            1.0
            if normal_knockback
            else min(160.0, 80.0 + max(1, skill_level) * 0.62) / 120.0
        )
        velocity_x = round(velocity_x * growth_scale)
        velocity_y = round(velocity_y * growth_scale)
        flight_seconds = (
            0.45
            if distance_pixels is not None
            else (
                0.75
                if normal_knockback
                else max(0.65, min(1.60, 2.0 * velocity_y / 2_000.0))
            )
        )
        direction = 1 if distance == 0 else (1 if monster_x > source_x else -1)
        travel_distance = (
            max(0, distance_pixels)
            if distance_pixels is not None
            else round(velocity_x * flight_seconds)
        )
        destination_x = monster_x + direction * travel_distance
        floor = (
            self.current_map.footholds.get(monster.foothold)
            if self.current_map is not None
            else None
        )
        if floor is not None:
            destination_x = self._clamp_monster_walk_x(floor, destination_x)
            destination_y = round(floor.y_at(destination_x))
        else:
            destination_y = monster_y
        monster.knockback_until = current + flight_seconds
        monster.knockback_target_x = self._short_coordinate(destination_x)
        monster.knockback_target_y = self._short_coordinate(destination_y)
        monster.knockback_report_x = monster_x
        monster.knockback_report_y = monster_y
        monster.knockback_reported = False
        monster.next_move_at = monster.knockback_until + 0.25
        return True

    def _finish_monster_knockback(
        self,
        monster: MonsterState,
        now: float | None = None,
    ) -> None:
        """Commit the client-reported landing, with an authored physics fallback."""
        current = time.monotonic() if now is None else now
        destination_x = (
            monster.knockback_report_x
            if monster.knockback_reported
            else monster.knockback_target_x
        )
        floor = (
            self.current_map.footholds.get(monster.foothold)
            if self.current_map is not None
            else None
        )
        if floor is not None:
            destination_x = self._clamp_monster_walk_x(floor, destination_x)
            destination_y = round(floor.y_at(destination_x))
        else:
            destination_y = (
                monster.knockback_report_y
                if monster.knockback_reported
                else monster.knockback_target_y
            )
        monster.x = self._short_coordinate(destination_x)
        monster.y = self._short_coordinate(destination_y)
        monster.motion_origin_x = monster.x
        monster.motion_origin_y = monster.y
        monster.motion_destination_x = monster.x
        monster.motion_destination_y = monster.y
        monster.motion_started_at = 0.0
        monster.motion_ends_at = 0.0
        monster.knockback_until = 0.0
        monster.knockback_reported = False
        self._broadcast_server_monster_stop(monster, current)

    def _broadcast_server_monster_stop(
        self,
        monster: MonsterState,
        now: float | None = None,
    ) -> None:
        """Stop interpolation and repair observers that missed the idle stance."""
        idle_signature = (0, 0, 1, monster.foothold)
        recipients = [
            participant
            for participant in self._monster_broadcast_sessions(monster)
            if participant.monster_motion_signatures.get(monster.object_id)
            != idle_signature
        ]
        already_idle = (
            monster.client_velocity_x == 0
            and monster.client_velocity_y == 0
            and monster.client_movement_action == 1
            and monster.client_foothold == monster.foothold
        )
        # MonsterState is shared by everyone in an instance, while the last
        # rendered movement packet is not. A player entering/reloading after a
        # monster has stopped has no local signature yet; skipping on the
        # shared state alone leaves that client looping its last run animation.
        if already_idle and not recipients:
            return
        self._broadcast_server_monster_action(
            monster,
            1,
            now,
            participants=recipients,
        )

    def _broadcast_server_monster_action(
        self,
        monster: MonsterState,
        action: int,
        now: float | None = None,
        *,
        participants: Iterable[FakeFlashSession] | None = None,
    ) -> None:
        """Publish a stationary native monster stance at the authoritative position."""
        current = time.monotonic() if now is None else now
        self._settle_monster_motion(monster, current, force=True)
        position_x = self._short_coordinate(monster.x)
        position_y = self._short_coordinate(monster.y)
        movement_status = (max(0, min(0x7F, action)) << 1) | (
            0 if monster.facing_right else 1
        )
        monster.move_sequence = (monster.move_sequence + 1) & 0xFFFF
        payload = bytearray(
            struct.pack(
                "<BiHBBhhB",
                0,
                monster.object_id,
                monster.move_sequence,
                0,
                0,
                position_x,
                position_y,
                1,
            )
        )
        payload.extend(
            struct.pack(
                "<BhhhhHBHH",
                0,
                position_x,
                position_y,
                0,
                0,
                2,
                movement_status,
                0,
                max(0, min(0xFFFF, monster.foothold)),
            )
        )
        text_payload = ":".join(
            str(value)
            for value in (
                op(ServerOpcode.MOVE_MONSTER),
                0,
                monster.object_id,
                0,
                0,
                position_x,
                position_y,
                0,
                0,
                2,
                movement_status,
                0,
                monster.foothold,
                monster.move_sequence,
                0,
                0,
                position_x,
                position_y,
            )
        )
        recipients = (
            self._monster_broadcast_sessions(monster)
            if participants is None
            else list(participants)
        )
        for participant in recipients:
            if participant.wire_mode == "original":
                participant.send_original_packet(ServerOpcode.MOVE_MONSTER, bytes(payload))
            else:
                participant.send_text(text_payload)
            participant.monster_motion_signatures[monster.object_id] = (
                0,
                0,
                action,
                monster.foothold,
            )
        monster.client_velocity_x = 0
        monster.client_velocity_y = 0
        monster.client_movement_action = action
        monster.client_foothold = monster.foothold
        monster.last_movement_broadcast_at = current
        monster.movement_distance_remainder = 0.0

    def _monster_walk_velocity(self, monster: MonsterState) -> int:
        """Return Nya's captured velocity derived directly from authored Mob speed."""
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        slow = self._monster_status_value(monster, "slow")
        fixed_slow = self._monster_status_value(monster, "fix_slow")
        speed_factor = 0.7 if fixed_slow > 0 else max(0.0, (100.0 - slow) / 100.0)
        authored_velocity = (
            self.MONSTER_BASE_WALK_SPEED
            * self.MONSTER_WALK_SPEED_FACTOR
            * definition.speed
            * monster.frenzy_speed_multiplier
            * speed_factor
            / 100
        )
        return max(1, round(authored_velocity))

    def _monster_move_step(self, monster: MonsterState) -> int:
        """Advance by the same quantized distance the 36 FPS client renders."""
        return max(
            0,
            round(
                self._monster_client_walk_velocity(monster)
                * self.MONSTER_MOVE_INTERVAL_SECONDS
            ),
        )

    def _consume_monster_move_step(self, monster: MonsterState) -> int:
        """Preserve fractional client-rendered distance between server AI ticks."""
        client_velocity = self._monster_client_walk_velocity(monster)
        if client_velocity <= 0:
            monster.movement_distance_remainder = 0.0
            return 0
        exact_distance = (
            client_velocity * self.MONSTER_MOVE_INTERVAL_SECONDS
            + monster.movement_distance_remainder
        )
        distance = max(0, int(exact_distance))
        remainder = max(0.0, exact_distance - distance)
        monster.movement_distance_remainder = 0.0 if remainder < 1e-9 else remainder
        return distance

    def _monster_client_walk_velocity(self, monster: MonsterState) -> int:
        """Predict Flash's integer-per-frame displacement for server reconciliation."""
        velocity = abs(self._monster_walk_velocity(monster))
        frame_rate = max(1, int(self.NYA_MAIN_FRAME_RATE))
        short_frame_ms, long_frame_count = divmod(1_000, frame_rate)
        short_frame_count = frame_rate - long_frame_count
        long_frame_ms = short_frame_ms + 1
        # AbstractPhysicObject.applyVelocity floors/ceils x after every frame.
        # Reproduce that loss here instead of correcting the client at each stop.
        return (
            short_frame_count * (velocity * short_frame_ms // 1_000)
            + long_frame_count * (velocity * long_frame_ms // 1_000)
        )

    @staticmethod
    def _monster_status_value(monster: MonsterState, *effect_types: str) -> float:
        """Return the strongest live percentage for one server-owned monster status."""
        requested = set(effect_types)
        now = time.monotonic()
        return max(
            (
                float(payload.get("value") or 0)
                for effect_type, payload in monster.skill_statuses.items()
                if effect_type in requested
                and float(payload.get("expires_at") or 0) > now
            ),
            default=0.0,
        )

    def _send_monster_status(
        self,
        monster: MonsterState,
        effect_type: str,
        payload: dict[str, int | float],
    ) -> None:
        """Show one authoritative monster Debuff through the original icon protocol."""
        buff_type = COMBAT_DEBUFF_TYPE_BY_EFFECT.get(effect_type)
        if buff_type is None:
            return
        duration_ms = max(
            1,
            round((float(payload.get("expires_at") or 0) - time.monotonic()) * 1_000),
        )
        value = float(payload.get("value") or 0) / 100.0
        self._send_visible(
            f"{op(ServerOpcode.APPLY_MONSTER_STATUS)}:{monster.object_id}:"
            f"{op(buff_type)}&{format(value, '.6g')}&"
            f"{self._safe_int(payload.get('skill_id'), 0)}&"
            f"{max(1, self._safe_int(payload.get('skill_level'), 1))}&"
            f"{duration_ms}:0"
        )

    def _cancel_monster_statuses(
        self,
        monster: MonsterState,
        effect_types: Iterable[str],
    ) -> None:
        """Remove status icons and their server-side modifiers from one monster."""
        buff_types = [
            op(COMBAT_DEBUFF_TYPE_BY_EFFECT[effect_type])
            for effect_type in effect_types
            if effect_type in COMBAT_DEBUFF_TYPE_BY_EFFECT
        ]
        if buff_types:
            self._send_visible(
                f"{op(ServerOpcode.CANCEL_MONSTER_STATUS)}:{monster.object_id}:"
                f"{'@'.join(str(value) for value in buff_types)}"
            )

    def _monster_skill_resistance(
        self,
        monster: MonsterState,
        attack: SkillDefinition,
    ) -> float:
        """Resolve authored monster resistance skills exactly as Nya's client does."""
        if attack.opposite_skill_id <= 0:
            return 0.0
        monster_definition = GAME_DATA_CATALOG.get_monster_definition(
            monster.template_id
        )
        return max(
            (
                self._defence_skill_probability(
                    authored.skill_id,
                    authored.skill_level,
                )
                for authored in monster_definition.attacks
                if authored.skill_id == attack.opposite_skill_id
            ),
            default=0.0,
        )

    def _apply_monster_skill_status(
        self,
        monster: MonsterState,
        definition: SkillDefinition,
        skill_level: int,
    ) -> bool:
        """Persist a GameData Debuff on the shared monster object."""
        effect_type = definition.effect_type
        if effect_type not in COMBAT_DEBUFF_TYPE_BY_EFFECT:
            return False
        monster_definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        if effect_type == "tian_zhao" and monster_definition.boss:
            return False
        if not self._skill_status_triggered(
            definition,
            skill_level,
            monster_target=monster,
        ):
            return False
        duration_ms = max(1_000, definition.effect_duration_ms(skill_level))
        now = time.monotonic()
        payload: dict[str, int | float] = {
            "skill_id": definition.skill_id,
            "skill_level": skill_level,
            "value": definition.effect_value(skill_level),
            "value2": definition.effect_value2(skill_level),
            "caster_id": self.character.character_id,
            "expires_at": now + duration_ms / 1_000.0,
            "next_tick_at": now + 1.0,
        }
        monster.skill_statuses[effect_type] = payload
        self._send_monster_status(monster, effect_type, payload)
        return True

    @staticmethod
    def _monster_status_blocks_action(monster: MonsterState) -> bool:
        """Return whether the monster is sealed or stunned by a live status."""
        now = time.monotonic()
        return any(
            effect_type in {"stun", "yue_du", "tian_zhao"}
            and float(payload.get("expires_at") or 0) > now
            for effect_type, payload in monster.skill_statuses.items()
        )

    def _tick_monster_skill_statuses(self, now: float) -> None:
        """Expire Debuffs and settle poison/burn damage once for the shared map."""
        for monster in tuple(self.monsters.values()):
            expired = [
                effect_type
                for effect_type, payload in monster.skill_statuses.items()
                if float(payload.get("expires_at") or 0) <= now
            ]
            if expired:
                for effect_type in expired:
                    monster.skill_statuses.pop(effect_type, None)
                self._cancel_monster_statuses(monster, expired)
            if monster.hp <= 0:
                continue
            for effect_type in ("poison", "tian_zhao", "atk_buff"):
                payload = monster.skill_statuses.get(effect_type)
                if payload is None or float(payload.get("next_tick_at") or 0) > now:
                    continue
                payload["next_tick_at"] = now + 1.0
                value = max(0.0, float(payload.get("value") or 0))
                damage = self._monster_damage_amount(
                    monster,
                    max(1, round(monster.max_hp * value / 100.0)),
                )
                caster = (
                    self.hub.session_for_character(
                        self._safe_int(payload.get("caster_id"), 0)
                    )
                    if self.hub is not None
                    else self
                )
                owner = caster if caster is not None else self
                damage = owner._apply_copy_damage_rules(monster, damage)
                monster.hp -= damage
                owner._record_world_boss_damage(monster, damage)
                owner._record_xiulian_damage(monster, damage)
                self._send_visible(
                    f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster.object_id}:{damage}"
                )
                self._send_visible(
                    f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                    f"{self._monster_hp_percent(monster)}"
                )
                if monster.hp == 0:
                    owner._handle_monster_killed(monster)
                    break

    def _advance_monster_patrol_phase(
        self,
        monster: MonsterState,
        now: float,
    ) -> None:
        """Give each idle monster an independent formal-style move/rest phase."""
        if monster.patrol_phase_until <= 0:
            phase = ((monster.object_id * 1_103_515_245 + 12_345) & 0xFFFF) / 0xFFFF
            monster.patrol_moving = int(phase * 100) < self.MONSTER_PATROL_WALK_CHANCE
            bounds = (
                self.MONSTER_PATROL_MOVE_SECONDS
                if monster.patrol_moving
                else self.MONSTER_PATROL_REST_SECONDS
            )
            duration = bounds[0] + phase * (bounds[1] - bounds[0])
        else:
            monster.patrol_moving = (
                self.random.randrange(100) < self.MONSTER_PATROL_WALK_CHANCE
            )
            bounds = (
                self.MONSTER_PATROL_MOVE_SECONDS
                if monster.patrol_moving
                else self.MONSTER_PATROL_REST_SECONDS
            )
            duration = self.random.uniform(*bounds)
            if monster.patrol_moving and self.random.randrange(2):
                monster.facing_right = not monster.facing_right
        monster.patrol_phase_until = now + duration

    def _broadcast_server_monster_attack(
        self,
        monster: MonsterState,
        target: FakeFlashSession,
        now: float | None = None,
    ) -> None:
        """Animate and settle one monster attack without trusting TAKE_DAMAGE."""
        current = time.monotonic() if now is None else now
        if self._monster_status_value(monster, "lose_mp") > 0:
            self._broadcast_server_monster_stop(monster, current)
            monster.attack_animation_until = current + 0.25
            return
        monster.facing_right = target.x >= monster.x
        direction = 0 if monster.facing_right else 1
        attack = self._choose_monster_attack(monster)
        self._activate_copy_monster_buff(monster, attack.skill_id, current)
        self._broadcast_server_monster_action(monster, attack.action, current)
        body = bytearray(b"\x01")
        body.extend(
            struct.pack(
                "<iBb5i",
                monster.object_id,
                attack.action,
                direction,
                attack.skill_id,
                attack.skill_level,
                monster.x,
                monster.y,
                1,
            )
        )
        body.extend(struct.pack("<ii", target.character.character_id, 0))
        body.extend(build_original_object_buffer(None))
        # ⚠️ 2026-10-03：原来这条**只发给 binary（wire_mode=="original"）**参与者，
        #    text 模式的我们（Godot 端）**从来收不到怪出手帧** → 在线怪打人没有出手动画
        #    （探针实测：站桩被追 20 秒，194 到 29 次、241:1 到 0 次）。补一条 text 帧。
        #    字段序对齐 `后端连接._handle_monster_attack_text`：
        #    `241:1:<obj>:<action>:<direction>:<skill>:<level>:<x>:<y>:<targets>@...`（共 12 段）。
        #    direction：binary 那边是 0/1（右/左），但 text handler 直接把这一段喂给
        #    `_set_facing(±1)` → 这里翻成 ±1（0 会被 `_set_facing` 当"别动"忽略）。
        text_payload = ":".join(
            str(value)
            for value in (
                op(ServerOpcode.MOVE_MONSTER),
                1,
                monster.object_id,
                attack.action,
                1 if monster.facing_right else -1,
                attack.skill_id,
                attack.skill_level,
                round(monster.x),
                round(monster.y),
                target.character.character_id,
                0,
                0,
            )
        )
        for participant in self._monster_broadcast_sessions(monster):
            if participant.wire_mode == "original":
                participant.send_original_packet(ServerOpcode.MOVE_MONSTER, bytes(body))
            else:
                participant.send_text(text_payload)
        monster.attack_animation_until = current + attack.attack_after_ms / 1_000
        target._apply_server_monster_damage(
            monster,
            attack_action=attack.action,
            attack_skill_id=attack.skill_id,
            attack_skill_level=attack.skill_level,
        )

    def _broadcast_server_monster_attack_clone(
        self,
        monster: MonsterState,
        owner: FakeFlashSession,
        clone: ShadowCloneState,
        now: float | None = None,
    ) -> None:
        """Animate and settle a monster hit against a server-owned clone."""
        current = time.monotonic() if now is None else now
        if clone.hp <= 0 or clone.actor_id not in owner.shadow_clones:
            return
        if self._monster_status_value(monster, "lose_mp") > 0:
            self._broadcast_server_monster_stop(monster, current)
            monster.attack_animation_until = current + 0.25
            return
        monster.facing_right = clone.x >= monster.x
        direction = 0 if monster.facing_right else 1
        attack = self._choose_monster_attack(monster)
        self._activate_copy_monster_buff(monster, attack.skill_id, current)
        self._broadcast_server_monster_action(monster, attack.action, current)
        body = bytearray(b"\x01")
        body.extend(
            struct.pack(
                "<iBb5i",
                monster.object_id,
                attack.action,
                direction,
                attack.skill_id,
                attack.skill_level,
                monster.x,
                monster.y,
                1,
            )
        )
        body.extend(struct.pack("<ii", clone.actor_id, 0))
        body.extend(build_original_object_buffer(None))
        for participant in self._monster_broadcast_sessions(monster):
            if participant.wire_mode == "original":
                participant.send_original_packet(ServerOpcode.MOVE_MONSTER, bytes(body))
        monster.attack_animation_until = current + attack.attack_after_ms / 1_000
        self._apply_server_monster_damage_to_clone(
            monster,
            owner,
            clone,
            attack_action=attack.action,
            attack_skill_id=attack.skill_id,
        )

    def _apply_server_monster_damage_to_clone(
        self,
        monster: MonsterState,
        owner: FakeFlashSession,
        clone: ShadowCloneState,
        *,
        attack_action: int,
        attack_skill_id: int,
    ) -> int:
        """Use the normal monster formula against a clone's tenth-stat snapshot."""
        if clone.hp <= 0 or clone.actor_id not in owner.shadow_clones:
            return 0
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        monster_attack = self._monster_stat(
            monster,
            definition.attack,
            EliteAttribute.ATTACK,
        )
        monster_attack = round(
            monster_attack
            * (1.0 + self._monster_status_value(monster, "copy_add_atk") / 100.0)
        )
        attack_reduction = max(
            self._monster_status_value(monster, "lose_eq_atk"),
            self._monster_status_value(monster, "reduce_atk"),
        )
        monster_attack = round(
            monster_attack * max(0.0, 100.0 - attack_reduction) / 100.0
        )
        ignored_defence = self._monster_status_value(monster, "copy_ignore_def")
        effective_defence = round(
            clone.defence * max(0.0, 100.0 - ignored_defence) / 100.0
        )
        reduced_damage = round(
            monster_attack
            * self.MONSTER_DAMAGE_REDUCTION_BASE
            / (self.MONSTER_DAMAGE_REDUCTION_BASE + max(0, effective_defence))
        )
        avoided = self._roll_combat_rate(clone.evasion)
        critical = False
        if avoided:
            damage = 0
        elif definition.fixed_damage > 0:
            damage = min(definition.fixed_damage, clone.hp)
        else:
            monster_critical = self._monster_stat(
                monster,
                definition.critical,
                EliteAttribute.CRITICAL,
            )
            monster_critical = round(
                monster_critical
                * max(
                    0.0,
                    100.0 - self._monster_status_value(monster, "reduce_bsk"),
                )
                / 100.0
            )
            critical = self._roll_combat_rate(monster_critical)
            if critical:
                reduced_damage *= self.CRITICAL_DAMAGE_MULTIPLIER
            damage = min(
                max(self.MONSTER_MIN_DAMAGE, reduced_damage),
                clone.hp,
            )
        clone.hp -= damage
        owner._mark_combat()
        self._send_visible(
            f"{op(ServerOpcode.DAMAGE_PLAYER)}:{clone.actor_id}:"
            f"{attack_skill_id}:false:{damage}:{attack_action}:"
            f"{monster.object_id}:{int(critical)}:0"
        )
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{clone.actor_id}:"
            f"{clone.max_hp}:{clone.hp}"
        )
        if clone.hp <= 0:
            owner._remove_shadow_clone(clone.actor_id)
        return damage

    @staticmethod
    def _activate_copy_monster_buff(
        monster: MonsterState,
        skill_id: int,
        now: float,
    ) -> None:
        """Activate the four authored Team Seven Boss effects from skills 8201-8204."""
        effects = {
            8_201: ("copy_add_atk", 100.0, 30.0),
            8_202: ("copy_ignore_def", 100.0, 30.0),
            8_203: ("copy_damage_reflect", 100.0, 60.0),
            8_204: ("copy_damage_reduce", 100.0, 120.0),
        }
        effect = effects.get(skill_id)
        if effect is None:
            return
        effect_type, value, duration = effect
        monster.skill_statuses[effect_type] = {
            "skill_id": skill_id,
            "skill_level": 100,
            "value": value,
            "expires_at": now + duration,
        }

    def _choose_monster_attack(self, monster: MonsterState) -> MonsterAttackDefinition:
        """Choose one authored attack using its GameData skillRate weight."""
        attacks = GAME_DATA_CATALOG.get_monster_definition(monster.template_id).attacks
        total = sum(max(1, attack.probability) for attack in attacks)
        roll = self.random.randrange(total)
        for attack in attacks:
            roll -= max(1, attack.probability)
            if roll < 0:
                return attack
        return attacks[-1]

    def _apply_server_monster_damage(
        self,
        monster: MonsterState,
        *,
        attack_action: int,
        attack_skill_id: int = 0,
        attack_skill_level: int = 1,
    ) -> None:
        """Apply the same formal damage formula from a server-scheduled attack."""
        if self._is_dead() or monster.hp <= 0:
            return
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        self._mark_boss_combat(monster)
        monster_attack = self._monster_stat(
            monster, definition.attack, EliteAttribute.ATTACK
        )
        monster_attack = round(
            monster_attack
            * (
                1.0
                + self._monster_status_value(monster, "copy_add_atk") / 100.0
            )
        )
        attack_reduction = max(
            self._monster_status_value(monster, "lose_eq_atk"),
            self._monster_status_value(monster, "reduce_atk"),
        )
        monster_attack = round(
            monster_attack * max(0.0, 100.0 - attack_reduction) / 100.0
        )
        ignored_defence = self._monster_status_value(monster, "copy_ignore_def")
        effective_defence = round(
            self._current_defence() * max(0.0, 100.0 - ignored_defence) / 100.0
        )
        reduced_damage = round(
            monster_attack
            * self.MONSTER_DAMAGE_REDUCTION_BASE
            / (self.MONSTER_DAMAGE_REDUCTION_BASE + max(0, effective_defence))
        )
        damage_reduce = min(100, max(0, self._current_damage_reduce()))
        reduced_damage = round(reduced_damage * (100 - damage_reduce) / 100)
        invincible = self._is_damage_invincible()
        avoided = invincible or self._roll_combat_rate(self._current_evasion())
        critical = False
        if avoided:
            damage = 0
        elif definition.fixed_damage > 0:
            damage = min(definition.fixed_damage, self.character.hp)
        else:
            monster_critical = self._monster_stat(
                monster, definition.critical, EliteAttribute.CRITICAL
            )
            monster_critical = round(
                monster_critical
                * max(
                    0.0,
                    100.0 - self._monster_status_value(monster, "reduce_bsk"),
                )
                / 100.0
            )
            critical = self._roll_combat_rate(monster_critical)
            if critical:
                reduced_damage *= self.CRITICAL_DAMAGE_MULTIPLIER
                critical_reduction = min(
                    100,
                    max(0, self._passive_skill_effect_value("damage_reduce_for_bsk")),
                )
                reduced_damage = round(
                    reduced_damage * (100 - critical_reduction) / 100
                )
            damage = min(max(self.MONSTER_MIN_DAMAGE, reduced_damage), self.character.hp)
        reflect_payload = monster.skill_statuses.get("pet_damage_reflect")
        if (
            damage > 0
            and reflect_payload is not None
            and float(reflect_payload.get("expires_at") or 0) > time.monotonic()
            and self._safe_int(reflect_payload.get("caster_id"), 0)
            == self.character.character_id
        ):
            reflected = self._monster_damage_amount(
                monster,
                max(
                    1,
                    round(
                        damage
                        * max(0.0, float(reflect_payload.get("value") or 0))
                        / 100.0
                    ),
                ),
            )
            reflected = self._apply_copy_damage_rules(monster, reflected)
            damage = 0
            monster.hp -= reflected
            self._record_world_boss_damage(monster, reflected)
            self._record_xiulian_damage(monster, reflected, "reflect")
            self._send_visible(
                f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster.object_id}:{reflected}"
            )
            self._send_visible(
                f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                f"{self._monster_hp_percent(monster)}"
            )
            if monster.hp == 0:
                self._handle_monster_killed(monster)
        if damage > 0:
            damage = self._cap_damage_with_death_protection(damage)
        reflect_rate = min(100, max(0, self._current_damage_reflect()))
        if damage > 0 and reflect_rate > 0 and monster.hp > 0:
            reflected = self._monster_damage_amount(
                monster,
                max(1, round(damage * reflect_rate / 100.0)),
            )
            reflected = self._apply_copy_damage_rules(monster, reflected)
            monster.hp -= reflected
            self._record_world_boss_damage(monster, reflected)
            self._record_xiulian_damage(monster, reflected, "reflect")
            self._send_visible(
                f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster.object_id}:{reflected}"
            )
            self._send_visible(
                f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                f"{self._monster_hp_percent(monster)}"
            )
            if monster.hp == 0:
                self._handle_monster_killed(monster)
        self._mark_combat()
        if damage > 0:
            with self.store.lock:
                self.character.hp -= damage
            self._schedule_combat_save()
        attack_skill = GAME_DATA_CATALOG.get_skill_definition(attack_skill_id)
        status_triggered = False
        if damage > 0 and monster.hp > 0 and attack_skill is not None:
            if attack_skill.effect_type in COMBAT_DEBUFF_TYPE_BY_EFFECT:
                status_triggered = self._apply_player_skill_status(
                    attack_skill,
                    attack_skill_level,
                    source_character_id=0,
                    source_monster_id=monster.object_id,
                )
            elif attack_skill.effect_type == "suck_hp" and self._skill_status_triggered(
                attack_skill,
                attack_skill_level,
                player_target=self,
            ):
                recovered = max(
                    1,
                    round(
                        damage
                        * max(0.0, attack_skill.effect_value(attack_skill_level))
                        / 100.0
                    ),
                )
                monster.hp = min(monster.max_hp, monster.hp + recovered)
                status_triggered = True
                self._send_visible(
                    f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                    f"{self._monster_hp_percent(monster)}"
                )
        self.send_text(
            f"{op(ServerOpcode.DAMAGE_PLAYER)}:{self.character.character_id}:"
            f"{attack_skill_id}:{str(status_triggered).lower()}:{damage}:"
            f"{attack_action}:{monster.object_id}:{int(critical)}:0"
        )
        self._send_stats({StatType.HP: self.character.hp})
        if self._is_dead():
            if not self._try_izanagi_revive():
                self._send_player_dead_box()

    def _return_boss_to_spawn(
        self,
        monster: MonsterState,
        monster_x: int,
        monster_y: int,
        now: float,
    ) -> None:
        """Return a disengaged monster to its authored spawn without resuming patrol."""
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        if (
            monster.foothold == monster.spawn_foothold
            and abs(monster_x - monster.spawn_x) <= 1
            and abs(monster_y - monster.spawn_y) <= 1
        ):
            monster.x = monster.spawn_x
            monster.y = monster.spawn_y
            monster.engaged_character_ids.clear()
            monster.returning_home = False
            monster.patrol_moving = False
            self._broadcast_server_monster_stop(monster, now)
            return
        if now < monster.next_move_at:
            return

        move_step = self._consume_monster_move_step(monster)
        floor = (
            self.current_map.footholds.get(monster.foothold)
            if self.current_map is not None
            else None
        )
        spawn_floor = (
            self.current_map.footholds.get(monster.spawn_foothold)
            if self.current_map is not None
            else None
        )
        if monster.immobile or floor is None or spawn_floor is None:
            if definition.boss and not definition.can_jump:
                self._broadcast_server_monster_stop(monster, now)
                return
            self._broadcast_server_monster_teleport(
                monster,
                monster.spawn_x,
                monster.spawn_y,
                monster.spawn_foothold,
                now,
            )
            monster.patrol_moving = False
            return

        destination_x = monster_x
        destination_y = monster_y
        if floor.foothold_id != spawn_floor.foothold_id:
            path_edge = self.current_map.monster_path_next_edge(
                floor.foothold_id,
                spawn_floor.foothold_id,
            )
            if path_edge is None:
                if definition.boss and not definition.can_jump:
                    self._broadcast_server_monster_stop(monster, now)
                    return
                self._broadcast_server_monster_teleport(
                    monster,
                    monster.spawn_x,
                    monster.spawn_y,
                    monster.spawn_foothold,
                    now,
                )
                monster.patrol_moving = False
                return
            next_foothold_id, transition_kind, transition_x = path_edge
            next_floor = self.current_map.footholds[next_foothold_id]
            transition_delta = transition_x - monster_x
            if abs(transition_delta) > move_step + self.MONSTER_PATH_JOINT_TOLERANCE:
                destination_x = monster_x + max(
                    -move_step,
                    min(move_step, transition_delta),
                )
                destination_x = max(floor.left, min(floor.right, destination_x))
                destination_y = floor.y_at(destination_x)
            elif transition_kind == "ladder":
                if not definition.can_jump:
                    if definition.boss:
                        self._broadcast_server_monster_stop(monster, now)
                        return
                    self._broadcast_server_monster_teleport(
                        monster,
                        monster.spawn_x,
                        monster.spawn_y,
                        monster.spawn_foothold,
                        now,
                    )
                    return
                self._broadcast_server_monster_teleport(
                    monster,
                    transition_x,
                    next_floor.y_at(transition_x),
                    next_foothold_id,
                    now,
                )
                monster.next_move_at = now + self.MONSTER_MOVE_INTERVAL_SECONDS
                monster.patrol_moving = False
                return
            else:
                monster.foothold = next_foothold_id
                floor = next_floor
                destination_x = max(floor.left, min(floor.right, transition_x))
                destination_y = floor.y_at(destination_x)
        else:
            delta_x = monster.spawn_x - monster_x
            destination_x = (
                monster.spawn_x
                if abs(delta_x) <= move_step
                else monster_x + max(-move_step, min(move_step, delta_x))
            )
            destination_x = max(floor.left, min(floor.right, destination_x))
            destination_y = (
                monster.spawn_y
                if destination_x == monster.spawn_x
                else floor.y_at(destination_x)
            )

        monster.next_move_at = now + self.MONSTER_MOVE_INTERVAL_SECONDS
        monster.patrol_moving = False
        if (destination_x, destination_y) != (monster_x, monster_y):
            self._broadcast_server_monster_move(
                monster,
                destination_x,
                destination_y,
                round(self.MONSTER_MOVE_INTERVAL_SECONDS * 1_000),
                now,
            )
        else:
            self._broadcast_server_monster_teleport(
                monster,
                monster.spawn_x,
                monster.spawn_y,
                monster.spawn_foothold,
                now,
            )

    def _monster_chase_distance(
        self,
        definition: MonsterDefinition,
        monster: MonsterState | None = None,
    ) -> int:
        """Resolve editable chase radius while treating legacy 999 as a default sentinel."""
        if monster is not None and monster.frenzied and monster.frenzy_chase_distance > 0:
            return monster.frenzy_chase_distance
        authored = max(0, int(definition.area_chase))
        if authored and not (authored == 999 and not definition.boss):
            return authored
        return self.BOSS_CHASE_DISTANCE if definition.boss else self.MONSTER_CHASE_DISTANCE

    def _tick_monster_shadow_clone_target(
        self,
        monster: MonsterState,
        definition: MonsterDefinition,
        owner: FakeFlashSession,
        clone: ShadowCloneState,
        floor: FootholdState | None,
        monster_x: int,
        monster_y: int,
        now: float,
    ) -> bool:
        """Chase or attack an aggroed clone; return whether the target remains valid."""
        if (
            clone.hp <= 0
            or clone.actor_id not in owner.shadow_clones
            or owner._is_dead()
        ):
            return False
        chase_distance = self._monster_chase_distance(definition, monster)
        if (
            (clone.x - monster_x) ** 2 + (clone.y - monster_y) ** 2
            > chase_distance**2
        ):
            return False
        target_floor = None
        if self.current_map is not None:
            target_floor = self.current_map.foothold_below(clone.x, clone.y)
            if target_floor is None:
                target_floor = self.current_map.footholds.get(clone.foothold)
            if target_floor is not None:
                clone.foothold = target_floor.foothold_id
        if (
            floor is not None
            and target_floor is not None
            and floor.foothold_id != target_floor.foothold_id
        ):
            if not definition.can_jump:
                return False
            path_edge = (
                self.current_map.monster_path_next_edge(
                    floor.foothold_id,
                    target_floor.foothold_id,
                )
                if self.current_map is not None
                else None
            )
            if path_edge is None and not definition.boss:
                return False
            if now >= monster.next_move_at:
                destination_x = self._clamp_monster_walk_x(
                    target_floor,
                    clone.x
                    + (
                        -self.MONSTER_ATTACK_DISTANCE
                        if clone.x >= monster_x
                        else self.MONSTER_ATTACK_DISTANCE
                    ),
                )
                self._broadcast_server_monster_teleport(
                    monster,
                    destination_x,
                    target_floor.y_at(destination_x),
                    target_floor.foothold_id,
                    now,
                )
                monster.next_move_at = now + self.MONSTER_MOVE_INTERVAL_SECONDS
            return True
        if now < monster.attack_animation_until:
            return True
        if monster.attack_animation_until > 0:
            monster.attack_animation_until = 0.0
            self._broadcast_server_monster_stop(monster, now)
        delta_x = clone.x - monster_x
        delta_y = clone.y - monster_y
        if (
            abs(delta_x) <= self.MONSTER_ATTACK_DISTANCE
            and abs(delta_y) <= self.MONSTER_ATTACK_DISTANCE
        ):
            if now >= monster.next_attack_at:
                attack_slow = self._monster_status_value(
                    monster,
                    "reduce_atk_speed",
                )
                monster.next_attack_at = now + (
                    self.MONSTER_ATTACK_INTERVAL_SECONDS
                    * (1.0 + attack_slow / 100.0)
                    * self.random.uniform(0.85, 1.15)
                )
                self._broadcast_server_monster_attack_clone(
                    monster,
                    owner,
                    clone,
                    now,
                )
            else:
                self._broadcast_server_monster_stop(monster, now)
            return True
        if monster.immobile:
            self._broadcast_server_monster_stop(monster, now)
            return True
        if now < monster.next_move_at or floor is None:
            return True
        move_step = self._consume_monster_move_step(monster)
        stop_offset = (
            -self.MONSTER_ATTACK_DISTANCE
            if clone.x >= monster_x
            else self.MONSTER_ATTACK_DISTANCE
        )
        desired_x = clone.x + stop_offset
        destination_x = monster_x + max(
            -move_step,
            min(move_step, desired_x - monster_x),
        )
        destination_x = self._clamp_monster_walk_x(floor, destination_x)
        destination_y = floor.y_at(destination_x)
        monster.next_move_at = now + self.MONSTER_MOVE_INTERVAL_SECONDS
        if (destination_x, destination_y) != (monster_x, monster_y):
            self._broadcast_server_monster_move(
                monster,
                destination_x,
                destination_y,
                round(self.MONSTER_MOVE_INTERVAL_SECONDS * 1_000),
                now,
            )
        else:
            self._broadcast_server_monster_stop(monster, now)
        return True

    def _tick_server_monsters(self, now: float | None = None) -> None:
        """Patrol, chase, and attack once per shared map from server-owned state."""
        if not self.entered_game:
            return
        if self.hub is not None and not self.hub.claim_monster_control(self):
            return
        current = time.monotonic() if now is None else now
        self._tick_world_skill_effects(current)
        self._tick_monster_skill_statuses(current)
        players = [
            value
            for value in self._monster_world_sessions()
            if not value._is_dead()
        ]
        if not players:
            return
        players_by_id = {
            value.character.character_id: value for value in players
        }
        clone_targets = {
            clone.actor_id: (owner, clone)
            for owner in players
            for clone in owner.shadow_clones.values()
            if clone.hp > 0
        }

        def foothold_for(monster: MonsterState) -> FootholdState | None:
            if self.current_map is None:
                return None
            # The original WorldBoss tuple keeps its authored foothold index
            # separate from the visual spawn coordinates. Resolve the physical
            # platform for AI pathing without rewriting the client-facing tuple.
            if (
                self._is_primary_world_boss_instance(monster)
                and monster.foothold == self.WORLD_BOSS_FOOTHOLD
            ):
                authored_floor = self.current_map.foothold_below(monster.x, monster.y)
                if authored_floor is not None:
                    return authored_floor
            return self.current_map.footholds.get(monster.foothold)

        def player_is_on_floor(player: FakeFlashSession, floor: FootholdState | None) -> bool:
            if floor is None:
                return True
            return (
                floor.left - 24 <= player.x <= floor.right + 24
                and abs(player.y - floor.y_at(player.x)) <= 100
            )

        def foothold_for_player(player: FakeFlashSession) -> FootholdState | None:
            if self.current_map is None:
                return None
            floor = self.current_map.foothold_below(player.x, player.y)
            if floor is not None:
                player.character.foothold = floor.foothold_id
                return floor
            return self.current_map.footholds.get(player.character.foothold)

        for monster in tuple(self.monsters.values()):
            if self.arena_monster is monster:
                # Arena PlayerMonster movement and skill selection are driven by
                # _tick_arena so the generic GameData Boss AI cannot double-act.
                continue
            if monster.hp <= 0 or monster.respawn_at:
                continue
            definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
            copy1_trainer = (
                self.active_copy_id == 1
                and not definition.boss
                and monster.template_id in self._copy1_common_templates
            )
            current_target = players_by_id.get(monster.target_character_id)
            if (
                current_target is not None
                and current_target._has_active_skill_buff(CombatBuffType.DARKSIGHT)
                and not copy1_trainer
                and not (
                    definition.boss
                    and definition.level >= current_target.character.level
                )
            ):
                # Losing sight is immediate even while the monster is stunned,
                # being knocked back, or following a scripted copy path.
                monster.target_character_id = 0
                monster.engaged_character_ids.discard(
                    current_target.character.character_id
                )
            if monster.knockback_until > 0:
                if current < monster.knockback_until:
                    continue
                self._finish_monster_knockback(monster, current)
                continue
            if self._monster_status_blocks_action(monster):
                self._settle_monster_motion(monster, current, force=True)
                self._broadcast_server_monster_stop(monster, current)
                continue
            if self.active_copy_id in {3, 4} and (
                monster.target_x != 0 or monster.target_y != 0
            ):
                monster.target_character_id = 0
                continue
            monster_x, monster_y = self._settle_monster_motion(monster, current)
            if definition.pet_link > 0:
                monster.target_character_id = 0
                monster.patrol_moving = False
                monster.patrol_phase_until = float("inf")
                self._broadcast_server_monster_stop(monster, current)
                continue
            can_attack = not self._is_wealth_mouse_family(monster.template_id)
            chase_distance = self._monster_chase_distance(definition, monster)
            if copy1_trainer:
                chase_distance = self.COPY1_MONSTER_CHASE_DISTANCE
            if not can_attack:
                # Wealth mice keep their authored patrol but never retain aggro or
                # retaliate after player, pet, or delayed-skill damage.
                monster.target_character_id = 0
            floor = foothold_for(monster)
            in_copy_instance = (
                self.active_copy_id is not None or self.active_hero_copy_id is not None
            )
            # Every monster is server-authoritative. Repairing only bosses left
            # ordinary actors below a foothold after a delayed client movement
            # update, which then made subsequent AOE claims appear to miss.
            repair_missing_floor = True
            if floor is None and self.current_map is not None and repair_missing_floor:
                grounded_x, grounded_y, grounded_foothold = self.current_map.ground_position(
                    monster_x,
                    monster_y,
                    monster.foothold,
                )
                floor = self.current_map.footholds.get(grounded_foothold)
                if floor is not None:
                    self._broadcast_server_monster_teleport(
                        monster,
                        grounded_x,
                        grounded_y,
                        grounded_foothold,
                        current,
                    )
                    monster_x, monster_y = grounded_x, grounded_y
                    # A missing runtime foothold may be repaired for AI
                    # pathing, but never overwrite an authored Boss spawn.
                    # Respawn and disengage must still return to GameData's
                    # original x/y/fh tuple.
            if floor is None and repair_missing_floor and self.current_map is not None:
                monster.target_character_id = 0
                self._broadcast_server_monster_stop(monster, current)
                continue
            clone_target = clone_targets.get(monster.target_character_id)
            if clone_target is not None and can_attack:
                clone_owner, clone = clone_target
                if self._tick_monster_shadow_clone_target(
                    monster,
                    definition,
                    clone_owner,
                    clone,
                    floor,
                    monster_x,
                    monster_y,
                    current,
                ):
                    continue
                monster.target_character_id = 0
                monster.engaged_character_ids.discard(clone.actor_id)
            combat_y = monster_y
            if (
                self._is_primary_world_boss_instance(monster)
                and floor is not None
                and monster.foothold == self.WORLD_BOSS_FOOTHOLD
            ):
                # Its authored y is the client render origin; combat range uses
                # the platform height under the sprite's feet.
                combat_y = floor.y_at(monster_x)
            detectable_players = (
                players
                if copy1_trainer
                else [
                    player
                    for player in players
                    if not player._has_active_skill_buff(CombatBuffType.DARKSIGHT)
                    or (
                        definition.boss
                        and definition.level >= player.character.level
                    )
                ]
            )
            detectable_players_by_id = {
                player.character.character_id: player
                for player in detectable_players
            }
            target = (
                detectable_players_by_id.get(monster.target_character_id)
                if can_attack
                else None
            )
            if target is None and monster.target_character_id:
                monster.target_character_id = 0
            if definition.boss:
                monster.engaged_character_ids.intersection_update(
                    detectable_players_by_id
                )
            if target is not None:
                distance_sq = (target.x - monster_x) ** 2 + (target.y - combat_y) ** 2
                target_floor = foothold_for_player(target)
                cross_floor_path = (
                    definition.can_jump
                    and floor is not None
                    and target_floor is not None
                    and floor.foothold_id != target_floor.foothold_id
                    and self.current_map is not None
                    and self.current_map.monster_path_next_edge(
                        floor.foothold_id,
                        target_floor.foothold_id,
                    )
                    is not None
                )
                if not copy1_trainer and (
                    distance_sq > chase_distance**2
                    or (not player_is_on_floor(target, floor) and not cross_floor_path)
                ):
                    target = None
                    monster.target_character_id = 0
                    monster.returning_home = True
            if (
                target is None
                and definition.boss
                and can_attack
                and monster.engaged_character_ids
            ):
                engaged_players = [
                    player
                    for character_id in monster.engaged_character_ids
                    if (
                        player := detectable_players_by_id.get(character_id)
                    ) is not None
                    and (player.x - monster_x) ** 2 + (player.y - combat_y) ** 2
                    <= chase_distance**2
                ]
                target = min(
                    engaged_players,
                    key=lambda player: (
                        (player.x - monster_x) ** 2
                        + (player.y - combat_y) ** 2
                    ),
                    default=None,
                )
                if target is not None:
                    monster.target_character_id = target.character.character_id
                    monster.returning_home = False
            boss_returning = (
                ((definition.boss and not monster.frenzied) or monster.returning_home)
                and can_attack
                and target is None
                and (
                    monster.foothold != monster.spawn_foothold
                    or abs(monster_x - monster.spawn_x) > 1
                    or abs(monster_y - monster.spawn_y) > 1
                )
            )
            # Normal Bosses stay dormant until attacked. Frenzied field Bosses
            # are the exception: they patrol and proactively acquire nearby players.
            if (
                target is None
                and can_attack
                and (
                    copy1_trainer
                    or monster.frenzied
                    or (not definition.boss and monster.first_attack)
                )
                and not boss_returning
            ):
                floor_players = (
                    detectable_players
                    if copy1_trainer
                    else [
                        value
                        for value in detectable_players
                        if player_is_on_floor(value, floor)
                        or (
                            definition.can_jump
                            and floor is not None
                            and self.current_map is not None
                            and (
                                candidate_floor := foothold_for_player(value)
                            )
                            is not None
                            and self.current_map.monster_path_next_edge(
                                floor.foothold_id,
                                candidate_floor.foothold_id,
                            )
                            is not None
                        )
                    ]
                )
                target = min(
                    floor_players,
                    key=lambda value: (value.x - monster_x) ** 2 + (value.y - monster_y) ** 2,
                    default=None,
                )
                if target is not None:
                    distance_sq = (target.x - monster_x) ** 2 + (target.y - monster_y) ** 2
                    if copy1_trainer or distance_sq <= chase_distance**2:
                        monster.target_character_id = target.character.character_id
                        monster.returning_home = False
                    else:
                        target = None
            if current < monster.attack_animation_until:
                continue
            if monster.attack_animation_until > 0:
                monster.attack_animation_until = 0.0
                self._broadcast_server_monster_stop(monster, current)
            if target is not None:
                delta_x = target.x - monster_x
                delta_y = target.y - combat_y
                if (
                    abs(delta_x) <= self.MONSTER_ATTACK_DISTANCE
                    and abs(delta_y) <= self.MONSTER_ATTACK_DISTANCE
                ):
                    if current >= monster.next_attack_at:
                        attack_slow = self._monster_status_value(
                            monster,
                            "reduce_atk_speed",
                        )
                        monster.next_attack_at = current + (
                            self.MONSTER_ATTACK_INTERVAL_SECONDS
                            * (1.0 + attack_slow / 100.0)
                            * self.random.uniform(0.85, 1.15)
                        )
                        self._broadcast_server_monster_attack(monster, target, current)
                    else:
                        self._broadcast_server_monster_stop(monster, current)
                    continue
                if monster.immobile:
                    self._broadcast_server_monster_stop(monster, current)
                    continue
                if current < monster.next_move_at:
                    continue
                move_step = self._consume_monster_move_step(monster)
                target_floor = foothold_for_player(target)
                if (
                    (definition.can_jump or copy1_trainer)
                    and floor is not None
                    and target_floor is not None
                    and floor.foothold_id != target_floor.foothold_id
                    and self.current_map is not None
                ):
                    path_edge = self.current_map.monster_path_next_edge(
                        floor.foothold_id,
                        target_floor.foothold_id,
                    )
                    if path_edge is None:
                        if not definition.boss and not copy1_trainer:
                            target = None
                            monster.target_character_id = 0
                            monster.returning_home = True
                            self._broadcast_server_monster_stop(monster, current)
                            continue
                        destination_x = self._clamp_monster_walk_x(
                            target_floor,
                            target.x
                            + (
                                -self.MONSTER_ATTACK_DISTANCE
                                if target.x >= monster_x
                                else self.MONSTER_ATTACK_DISTANCE
                            ),
                        )
                        self._broadcast_server_monster_teleport(
                            monster,
                            destination_x,
                            target_floor.y_at(destination_x),
                            target_floor.foothold_id,
                            current,
                        )
                        monster.next_move_at = (
                            current + self.MONSTER_MOVE_INTERVAL_SECONDS
                        )
                        continue
                    next_foothold_id, transition_kind, transition_x = path_edge
                    next_floor = self.current_map.footholds[next_foothold_id]
                    transition_delta = transition_x - monster_x
                    if (
                        abs(transition_delta)
                        > move_step + self.MONSTER_PATH_JOINT_TOLERANCE
                    ):
                        destination_x = monster_x + max(
                            -move_step,
                            min(move_step, transition_delta),
                        )
                        destination_x = max(
                            floor.left,
                            min(floor.right, destination_x),
                        )
                    elif transition_kind == "ladder":
                        self._broadcast_server_monster_teleport(
                            monster,
                            transition_x,
                            next_floor.y_at(transition_x),
                            next_foothold_id,
                            current,
                        )
                        monster.next_move_at = (
                            current + self.MONSTER_MOVE_INTERVAL_SECONDS
                        )
                        continue
                    else:
                        monster.foothold = next_foothold_id
                        floor = next_floor
                        destination_x = max(
                            floor.left,
                            min(floor.right, transition_x),
                        )
                else:
                    if abs(delta_y) > 160:
                        self._broadcast_server_monster_stop(monster, current)
                        continue
                    destination_x = monster_x + max(
                        -move_step,
                        min(move_step, delta_x),
                    )
                    if floor is not None:
                        destination_x = self._clamp_monster_walk_x(
                            floor,
                            destination_x,
                        )
            else:
                if (
                    ((definition.boss and not monster.frenzied) or monster.returning_home)
                    and can_attack
                ):
                    self._return_boss_to_spawn(
                        monster,
                        monster_x,
                        monster_y,
                        current,
                    )
                    continue
                if current >= monster.patrol_phase_until:
                    self._advance_monster_patrol_phase(monster, current)
                if not monster.patrol_moving:
                    self._broadcast_server_monster_stop(monster, current)
                    continue
                if current < monster.next_move_at:
                    continue
                move_step = self._consume_monster_move_step(monster)
                left = min(monster.patrol_left, monster.patrol_right)
                right = max(monster.patrol_left, monster.patrol_right)
                if left == right:
                    left = monster.spawn_x - move_step
                    right = monster.spawn_x + move_step
                if floor is not None:
                    safe_left, safe_right = self._monster_safe_walk_bounds(floor)
                    left = max(left, safe_left)
                    right = min(right, safe_right)
                    if left > right:
                        left = right = self._clamp_monster_walk_x(
                            floor,
                            monster.spawn_x,
                        )
                if monster.facing_right and monster_x >= right:
                    monster.facing_right = False
                elif not monster.facing_right and monster_x <= left:
                    monster.facing_right = True
                destination_x = min(
                    right,
                    monster_x + move_step,
                ) if monster.facing_right else max(
                    left,
                    monster_x - move_step,
                )
            monster.next_move_at = current + self.MONSTER_MOVE_INTERVAL_SECONDS
            if destination_x != monster_x:
                destination_y = floor.y_at(destination_x) if floor is not None else monster.y
                self._broadcast_server_monster_move(
                    monster,
                    destination_x,
                    destination_y,
                    round(self.MONSTER_MOVE_INTERVAL_SECONDS * 1_000),
                    current,
                )
            else:
                self._broadcast_server_monster_stop(monster, current)

    def _apply_pet_monster_status(
        self,
        monster: MonsterState,
        skill: SkillState,
        definition: PetSkillDefinition,
    ) -> None:
        """Persist one GameData pet Debuff on the shared monster state."""
        level = max(1, skill.level)
        if self.random.random() * 100 >= definition.trigger_percent(level):
            return
        effect_type = PET_MONSTER_DEBUFF_EFFECTS.get(definition.effect_type)
        if effect_type is None:
            return
        duration_ms = max(1_000, definition.duration_ms(level))
        now = time.monotonic()
        payload: dict[str, int | float] = {
            "skill_id": skill.skill_id,
            "skill_level": level,
            "value": definition.value(level),
            "value2": 0,
            "caster_id": self.character.character_id,
            "expires_at": now + duration_ms / 1_000.0,
            "next_tick_at": now + 1.0,
        }
        monster.skill_statuses[effect_type] = payload
        self._send_monster_status(monster, effect_type, payload)

    def handle_monster_move(self, read_str: str) -> None:
        """Accept only landing samples for a server-authorized knockback window."""
        fields = self._request_fields(read_str, ClientOpcode.MOVE_LIFE)
        if len(fields) < 6:
            return
        monster = self.monsters.get(self._safe_int(fields[1], -1))
        current = time.monotonic()
        if monster is None or monster.knockback_until <= current:
            return
        reported_x = self._safe_int(fields[4], monster.x)
        reported_y = self._safe_int(fields[5], monster.y)
        if (
            abs(reported_x - monster.knockback_report_x) > 1_200
            or abs(reported_y - monster.knockback_report_y) > 1_200
        ):
            return
        monster.knockback_report_x = self._short_coordinate(reported_x)
        monster.knockback_report_y = self._short_coordinate(reported_y)
        monster.knockback_reported = True
        monster.x = monster.knockback_report_x
        monster.y = monster.knockback_report_y

    def handle_mob_skill(self, read_str: str) -> None:
        """Confirm a client-owned monster skill so its original effect can finish."""
        fields = self._request_fields(read_str, ClientOpcode.MOB_SKILL)
        if len(fields) < 10:
            return
        monster = self.monsters.get(self._safe_int(fields[0], -1))
        if monster is None or monster.hp <= 0 or self._safe_int(fields[4], 0) <= 0:
            return
        self.send_text(f"{op(ServerOpcode.MOB_SKILL)}:{':'.join(fields[:10])}")

    def _settle_announced_monster_attack(
        self,
        read_str: str,
        skill_id: int,
    ) -> bool:
        """Queue one validated PVE cast without blocking the socket reader."""
        if not self.PVE_ANNOUNCE_SETTLE_ENABLED:
            return False
        now = time.monotonic()
        matching_claims = [
            claim
            for claims in self.pending_monster_hits.values()
            for claim in claims
            if claim.skill_id == int(skill_id) and claim.expires_at > now
        ]
        if not matching_claims:
            return False
        selected_claim = max(
            matching_claims,
            key=lambda claim: (claim.created_at, claim.cast_id),
        )
        cast_id = int(selected_claim.cast_id)
        with self.combat_lock:
            if cast_id in self.pending_pve_settlement_cast_ids:
                return False
            self.pending_pve_settlement_cast_ids.add(cast_id)
            self.pending_pve_settlements.append(
                PendingPveSettlement(
                    read_str=read_str,
                    skill_id=int(skill_id),
                    created_at=now,
                    due_at=now + self.PVE_ASYNC_SETTLE_DELAY_SECONDS,
                    cast_id=cast_id,
                )
            )
        # The native impact packet can arrive before the next runtime tick. Mark
        # it as represented immediately so it remains visual-only and cannot
        # race the queued authoritative settlement.
        self._register_server_settled_pve_impact(skill_id)
        return True

    def _is_pet_mob_attack(self, read_str: str) -> bool:
        """Return whether AttackInfo identifies a pet rather than the player."""
        if not read_str.startswith(f"{op(ClientOpcode.MOB_ATTACK)}:"):
            return False
        fields = self._request_fields(read_str, ClientOpcode.MOB_ATTACK)
        return bool(fields) and self._safe_int(fields[0], 1) == 0

    def _apply_pet_mob_attack(self, read_str: str) -> None:
        """Validate and settle the pet-origin AttackInfo emitted after its hit effect."""
        fields = self._request_fields(read_str, ClientOpcode.MOB_ATTACK)
        if len(fields) < 13:
            return
        character_id = self._safe_int(fields[1], 0)
        pet_uid = self._safe_int(fields[2], 0)
        skill_id = self._safe_int(fields[9], 0)
        pet = self.store.state.pets.get(pet_uid)
        skill = pet.skills.get(skill_id) if pet is not None else None
        definition = GAME_DATA_CATALOG.get_pet_skill_definition(skill_id)
        if (
            character_id != self.character.character_id
            or pet is None
            or pet.position != op(PetPosition.ATTACKING)
            or skill is None
            or definition is None
            or definition.for_player
        ):
            print(
                f"[combat] rejected pet skill account={self.account_name or '-'} "
                f"character={self.character.character_id} pet={pet_uid} "
                f"skill={skill_id} learned={skill is not None} "
                f"defined={definition is not None}",
                flush=True,
            )
            return

        target_ids = fields[12].split("@") if fields[12] != "-" else []
        targets = [
            self.monsters[target_id]
            for target_id in dict.fromkeys(
                self._safe_int(raw_target_id, -1) for raw_target_id in target_ids
            )
            if target_id in self.monsters and self.monsters[target_id].hp > 0
        ]
        if not targets:
            return
        self._mark_combat()
        if definition.effect_type in PET_MONSTER_DEBUFF_EFFECTS:
            for target in targets:
                self._apply_pet_monster_status(target, skill, definition)
            return

        target_limit = len(targets) if definition.target_type == 2 else 1
        equipment_attack = sum(
            self._equipment_attribute_total(item, op(EquipmentAttribute.ATTACK))
            for item in pet.equipment.values()
        )
        base_damage = 25 + pet.level * 5 + equipment_attack
        damage_percent = (
            max(25, round(100 + definition.value(max(1, skill.level))))
            if definition.effect_type == "attack"
            else 100
        )
        hit_results: list[PlayerHitResult] = []
        for monster in targets[:target_limit]:
            monster.target_character_id = self.character.character_id
            monster.returning_home = False
            damage = self._monster_damage_amount(
                monster,
                max(1, round(base_damage * damage_percent / 100)),
            )
            damage = self._apply_copy_damage_rules(monster, damage)
            self._record_world_boss_damage(monster, damage)
            self._record_xiulian_damage(monster, damage)
            monster.hp -= damage
            hit_results.append(PlayerHitResult(monster, damage, False))

        self._send_mob_attack_result(read_str, hit_results)
        for result in hit_results:
            monster = result.monster
            self._send_visible(
                f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                f"{self._monster_hp_percent(monster)}"
            )
            if monster.hp == 0:
                self._handle_monster_killed(monster)

    def _remember_monster_attack_claims(self, fields: list[str]) -> None:
        """Snapshot one server-validated monster target group for delayed impact."""
        if len(fields) <= 13:
            return
        now = time.monotonic()
        skill_id = self._safe_int(fields[8], 0) if len(fields) > 8 else 0
        claimed_x = self._safe_int(fields[10], self.x) if len(fields) > 10 else self.x
        claimed_y = self._safe_int(fields[11], self.y) if len(fields) > 11 else self.y
        caster_x, caster_y = self._validated_cast_origin(
            claimed_x,
            claimed_y,
            now,
        )
        definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
        skill_state = self.store.state.skills.get(skill_id)
        # target=0 is a triggered/additional effect bound to one original
        # target.  It must never inherit the broad AOE expansion used by
        # authored target=2 skills.
        multi_target = bool(
            definition is not None
            and definition.multi_target
            and definition.target_type == 2
        )
        maximum_distance = (
            definition.effect_range(self._effective_skill_level(skill_state))
            if definition is not None and skill_state is not None
            else self.PLAYER_ATTACK_DISTANCE
        )
        # AOE targets are collected by the server from one exact cast-time
        # snapshot. Single-target attacks retain the bounded rewind margin.
        if not multi_target:
            maximum_distance += self.PLAYER_ATTACK_SYNC_TOLERANCE
        expires_at = now + self.COMBAT_CAST_WINDOW_SECONDS
        cast_id = self.next_monster_cast_id
        self.next_monster_cast_id += 1
        selected_ids = {
            self._safe_int(raw_object_id, -1)
            for raw_object_id in fields[13].split("@")
            if raw_object_id and raw_object_id != "-"
        }
        candidates = (
            self.monsters.values()
            if multi_target
            else (
                self.monsters[object_id]
                for object_id in selected_ids
                if object_id in self.monsters
            )
        )
        for monster in candidates:
            if monster is None or monster.hp <= 0 or monster.respawn_at:
                continue
            target_x, target_y = self._monster_render_position(monster, now)
            if (
                (target_x - caster_x) ** 2 + (target_y - caster_y) ** 2
                > maximum_distance**2
            ):
                continue
            object_id = monster.object_id
            claims = [
                claim
                for claim in self.pending_monster_hits.get(object_id, ())
                if claim.expires_at > now
            ]
            claims.append(
                PendingMonsterHitClaim(
                    skill_id=skill_id,
                    created_at=now,
                    expires_at=expires_at,
                    caster_x=caster_x,
                    caster_y=caster_y,
                    target_x=target_x,
                    target_y=target_y,
                    cast_id=cast_id,
                )
            )
            self.pending_monster_hits[object_id] = claims[-4:]

    def _shadow_clone_monster_damage(
        self,
        clone: ShadowCloneState,
        monster: MonsterState,
        skill_definition: SkillDefinition | None = None,
        skill_level: int = 1,
    ) -> tuple[int, bool]:
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        evasion = self._monster_stat(
            monster,
            definition.evasion,
            EliteAttribute.EVASION,
        )
        if self.random.randrange(100) >= self._player_hit_chance(
            definition,
            evasion,
            clone.dexterity,
        ):
            return 0, False
        defence = self._monster_stat(
            monster,
            definition.defence,
            EliteAttribute.DEFENCE,
        )
        mitigation = max(0, defence - clone.dexterity // 2)
        damage = max(1, clone.attack - mitigation)
        if skill_definition is not None:
            damage = max(
                1,
                round(
                    damage
                    * skill_definition.damage_percent(skill_level)
                    / 100.0
                ),
            )
        critical = self.random.randrange(self.COMBAT_RATE_SCALE) < min(
            self.COMBAT_RATE_CAP,
            max(0, clone.critical),
        )
        if critical:
            damage *= self.CRITICAL_DAMAGE_MULTIPLIER
        return self._monster_damage_amount(monster, damage), critical

    def _send_mob_attack_result(
        self,
        read_str: str,
        hit_results: list[PlayerHitResult],
        *,
        include_self: bool = True,
        skill_trigger: bool | None = None,
    ) -> None:
        """Return opcode 184 so Flash renders each skill's original hit particle."""
        if not hit_results:
            return
        attack_opcode = self._attack_impact_opcode(read_str)
        if attack_opcode is None:
            return
        fields = self._request_fields(read_str, attack_opcode)
        is_player = self._safe_int(fields[0], 1) if len(fields) > 0 else 1
        character_id = self._safe_int(fields[1], self.character.character_id) if len(fields) > 1 else self.character.character_id
        pet_uid = fields[2] if len(fields) > 2 else "0"
        character_level = self._safe_int(fields[3], self.character.level) if len(fields) > 3 else self.character.level
        if skill_trigger is None:
            skill_trigger = fields[7].lower() == "true" if len(fields) > 7 else True
        skill_level = max(1, self._safe_int(fields[8], 1)) if len(fields) > 8 else 1
        skill_id = self._attack_skill_id(read_str)
        if skill_id == 4_009:
            # GameData defines a 100% trigger for Shenluo Tianzheng. Keeping this
            # authoritative makes the client load its 0004009 effect and hit SWFs
            # even when an old native client sends a stale false trigger bit.
            skill_trigger = True
        stance = self._safe_int(fields[10], 0) if len(fields) > 10 else 0
        direction = self._safe_int(fields[11], 0) if len(fields) > 11 else 0
        encoded_hits = "@".join(
            f"{result.monster.object_id}&{str(result.monster.hp > 0).lower()}&"
            f"{result.damage}*{int(result.critical)}"
            for result in hit_results
        )
        self._send_visible(
            f"{op(ServerOpcode.MOB_ATTACK)}:{is_player}:{character_id}:{pet_uid}:"
            f"{character_level}:1:{len(hit_results)}:{str(skill_trigger).lower()}:"
            f"{skill_level}:{skill_id}:{stance}:{direction}:{encoded_hits}",
            include_self=include_self,
        )

    def _attack_monster_target_ids(self, read_str: str) -> list[int]:
        """Read only the protocol fields that actually contain monster IDs."""
        if read_str.startswith(f"{op(ClientOpcode.PLAYER_ATTACK)}:"):
            fields = self._request_fields(read_str, ClientOpcode.PLAYER_ATTACK)
            raw_targets = fields[13] if len(fields) > 13 else "-"
        else:
            attack_opcodes = (
                ClientOpcode.MOB_ATTACK,
                ClientOpcode.CLOSE_RANGE_ATTACK,
                ClientOpcode.RANGED_ATTACK,
                ClientOpcode.MAGIC_ATTACK,
            )
            attack_opcode = next(
                (
                    opcode
                    for opcode in attack_opcodes
                    if read_str.startswith(f"{op(opcode)}:")
                ),
                None,
            )
            if attack_opcode is None:
                return []
            fields = self._request_fields(read_str, attack_opcode)
            # Full AttackInfo packets keep targets at index 12. Retain the
            # one-field shorthand used by local diagnostics and regression tests.
            raw_targets = fields[12] if len(fields) > 12 else (
                fields[0] if len(fields) == 1 else "-"
            )

        target_ids: list[int] = []
        seen: set[int] = set()
        for raw_target in str(raw_targets).split("@"):
            # Ruffle text packets may retain per-target hit metadata after '&'.
            object_id = self._safe_int(
                re.split(r"[&*]", raw_target, maxsplit=1)[0],
                -1,
            )
            if object_id >= 0 and object_id not in seen:
                seen.add(object_id)
                target_ids.append(object_id)
        return target_ids

    def _clear_monster_aggro_for_character(self) -> None:
        """Detach this player from every monster in the current shared world."""
        character_id = int(self.character.character_id)
        if character_id <= 0:
            return
        now = time.monotonic()
        for monster in self.monsters.values():
            monster.engaged_character_ids.discard(character_id)
            if monster.target_character_id != character_id:
                continue
            self._settle_monster_motion(monster, now, force=True)
            monster.target_character_id = 0
            monster.returning_home = True
            monster.next_attack_at = 0.0
            monster.attack_animation_until = 0.0
            monster.next_move_at = min(monster.next_move_at, now)

    def _flush_pending_monster_kills(self, now: float | None = None) -> None:
        """Finish delayed critical deaths after the client has played the knockback."""
        current = time.monotonic() if now is None else now
        due_ids = [
            object_id
            for object_id, due_at in self.pending_monster_kills.items()
            if due_at <= current
        ]
        for object_id in due_ids:
            self.pending_monster_kills.pop(object_id, None)
            monster = self.monsters.get(object_id)
            if monster is None or monster.hp > 0:
                continue
            self._send_visible(
                f"{op(ServerOpcode.KILL_MONSTER)}:{object_id}:"
                f"{op(MonsterRemovalAnimation.PLAY_DEATH)}"
            )

    def _handle_battlefield_monster_reward(
        self,
        monster: MonsterState,
        definition: MonsterDefinition,
    ) -> None:
        """Apply activity score/rewards and create globally unique relic drops."""
        if self.hub is None:
            return
        if self.character.map_id == 501_000_000:
            phase, _, season_key = self._artifact_war_phase()
            with self.hub.lock:
                self._prepare_artifact_war_season_locked(season_key, phase)
                state = self.hub.artifact_war
                if (
                    phase == "key"
                    and monster.template_id == 2_200_006
                    and not state.holder_id
                    and not state.ground_drop_id
                ):
                    drop = self._spawn_battle_item_drop(
                        16_000_030,
                        x=monster.x,
                        y=monster.y,
                        foothold=monster.foothold,
                    )
                    state.ground_drop_id = drop.object_id
                    self.hub.persist_artifact_war()
                elif (
                    phase == "artifact"
                    and monster.template_id == 2_200_012
                    and state.holder_id == self.character.character_id
                    and state.held_item_id == 16_000_030
                ):
                    self._remove_one_battle_item(16_000_030)
                    drop = self._spawn_battle_item_drop(
                        17_200_001,
                        x=monster.x,
                        y=monster.y,
                        foothold=monster.foothold,
                    )
                    state.holder_id = 0
                    state.holder_name = ""
                    state.held_item_id = 0
                    state.ground_drop_id = drop.object_id
                    self.hub.persist_artifact_war()

        if not self.war_battle_active:
            return
        score_gain = 25 if definition.boss else 2
        exp_gain = max(100, definition.level * (200 if definition.boss else 20))
        gold_gain = max(10, definition.level * (100 if definition.boss else 5))
        essence_gain = max(1, definition.level // (2 if definition.boss else 10))
        self._add_war_battle_gain(score_gain, exp_gain, gold_gain, essence_gain)
        relic_by_boss = {
            2_200_040: 17_200_001,
            2_200_041: 17_200_002,
            2_200_042: 17_200_003,
            2_200_043: 17_200_004,
        }
        item_id = relic_by_boss.get(monster.template_id)
        if item_id is None:
            return
        with self.hub.lock:
            relic = self.hub.war_relics[item_id]
            if relic.holder_id or relic.ground_drop_id:
                return
            drop = self._spawn_battle_item_drop(
                item_id,
                x=monster.x,
                y=monster.y,
                foothold=monster.foothold,
            )
            relic.ground_drop_id = drop.object_id
            relic.channel_id = self.war_battle_channel
            self.hub.persist_war_relics()

    def _roll_monster_money_value(self, monster_level: int, boss: bool) -> int:
        """Roll the snapshot-authored level band independently from item rewards."""
        level = max(1, int(monster_level))
        if boss:
            base = level * 15_000
            minimum = max(100_000, round(base * 0.8))
            maximum = max(minimum, max(100_000, round(base * 1.2)))
            return self.random.randint(
                minimum,
                maximum,
            )
        minimum = max(10, level * 4)
        return self.random.randint(minimum, minimum * 2)

    def _handle_monster_killed(
        self,
        monster: MonsterState,
        critical: bool = False,
    ) -> None:
        """Remove one monster, grant experience, generate money/items, and advance quests."""
        if self.arena_monster is monster and self.arena_opponent is not None:
            self.arena_opponent.hp = 0
            self._send_visible(
                f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
                f"{op(MonsterRemovalAnimation.PLAY_DEATH)}"
            )
            self._finish_arena_battle(won=True)
            return
        if (
            self.active_copy_id == self.XIULIAN_COPY_ID
            and monster.object_id == self.XIULIAN_MONSTER_OBJECT_ID
        ):
            monster.hp = monster.max_hp
            monster.respawn_at = 0.0
            self._send_visible(
                f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:100"
            )
            return
        if monster.respawn_at or monster.object_id in self.pending_monster_kills:
            return
        scheduled_monster_event = self._scheduled_monster_event_for_instance(
            monster
        )
        if (
            scheduled_monster_event is not None
            and self._transform_scheduled_monster_phase(
                monster,
                scheduled_monster_event[0],
                scheduled_monster_event[1],
            )
        ):
            return
        if monster.skill_statuses:
            self._cancel_monster_statuses(monster, tuple(monster.skill_statuses))
            monster.skill_statuses.clear()
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        tower_enemy = self.character.map_id == self.TOWER_MAP_ID
        copy1_common = self.active_copy_id == 1 and not definition.boss
        if not tower_enemy:
            self._record_world_boss_kill(monster)
        self._handle_battlefield_monster_reward(monster, definition)
        if definition.boss and not tower_enemy:
            self._clear_boss_teleport_locks_after_kill(monster)
        self._reduce_crime_for_monster(definition.level)
        respawn_delay = self._monster_respawn_delay(monster, definition)
        monster.respawn_at = time.monotonic() + respawn_delay
        if self.hub is not None and not tower_enemy:
            self.hub.persist_boss_respawn(
                self,
                monster,
                respawn_delay,
                respawn_at_epoch=(
                    self._scheduled_boss_next_spawn_epoch(monster.template_id)
                    if not math.isfinite(respawn_delay)
                    else None
                ),
            )
        if any(
            monster.template_id == template_id
            for _, template_id in self.WAVE_MEMORIAL_BOSS_SPECS
        ):
            self._refresh_wave_memorial_music_config()
        monster.target_character_id = 0
        monster.engaged_character_ids.clear()
        if critical and not definition.boss and not copy1_common:
            # AbstractSkillEffect.as applies the original x/y knockback when a fatal
            # hit carries bsk=true. Delay the kill packet so die() does not zero it.
            self.pending_monster_kills[monster.object_id] = (
                time.monotonic() + self.CRITICAL_KILL_DELAY_SECONDS
            )
        else:
            self._send_visible(
                f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
                f"{op(MonsterRemovalAnimation.IMMEDIATE if copy1_common else MonsterRemovalAnimation.PLAY_DEATH)}"
            )
        self._advance_lianzhan_kill(defer_save=copy1_common)
        character_experience = self._monster_experience_reward(monster.experience)
        self._grant_experience(
            character_experience,
            apply_item_effect=False,
            defer_save=copy1_common,
        )
        pet_experience = max(1, int(character_experience * 1.5))
        for pet in self.store.state.pets.values():
            if pet.position in {
                op(PetPosition.ATTACHED),
                op(PetPosition.ATTACKING),
            }:
                self._grant_pet_experience(
                    pet,
                    pet_experience,
                    defer_save=copy1_common,
                )
        self._trigger_editor_events(
            "击杀怪物",
            {
                "monster_id": monster.template_id,
                "monster_level": definition.level,
                "is_boss": definition.boss and not tower_enemy,
            },
        )
        if (
            definition.boss
            and not tower_enemy
            and self.active_copy_id is None
            and self.active_hero_copy_id is None
        ):
            self._absorb_lunhuiyan_soul(monster.object_id, 15)
        self._grant_party_kill_credit(monster)
        self._record_hero_copy_kill(monster)
        self._record_copy_kill(monster)
        self._check_tower_clear()
        if copy1_common:
            return
        monster_event = (
            scheduled_monster_event[0]
            if scheduled_monster_event is not None
            else next(
                (
                    event
                    for event in GAME_DATA_CATALOG.scheduled_monster_events()
                    if monster.template_id in event.get("mobs", ())
                ),
                None,
            )
        )
        wang_boss = next(
            (
                row
                for row in GAME_DATA_CATALOG.wang_boss_entries()
                if self._safe_int(row.get("mobId"), 0) == monster.template_id
            ),
            None,
        )
        primary_world_boss = self._is_primary_world_boss_instance(monster)
        announce_boss_kill = definition.boss and not tower_enemy and (
            primary_world_boss
            or monster_event is not None
            or wang_boss is not None
        )
        if definition.boss and not tower_enemy:
            self._advance_activity(1)
        if announce_boss_kill:
            if primary_world_boss:
                self._broadcast_rare_event(
                    f"{self.character.name}击杀了世界Boss【{definition.name}】！",
                    highlights=(self.character.name, definition.name),
                )
            elif monster_event is not None:
                message = str(monster_event.get("killNotice") or "")
                message = (
                    message.replace("#name#", self.character.name)
                    .replace("#mob#", definition.name)
                    .replace("#line#", str(self.line_id))
                )
                self._broadcast_rare_event(
                    message or f"{self.character.name}击败了事件Boss【{definition.name}】！",
                    highlights=(
                        self.character.name,
                        definition.name,
                        f"第{self.line_id}线",
                        f"{self.line_id}线",
                    ),
                )
            elif wang_boss is not None:
                self._broadcast_rare_event(
                    f"{self.character.name}击败了世界Boss【{definition.name}】！",
                    highlights=(self.character.name, definition.name),
                )
        if monster.template_id in {2_200_001, 2_200_055}:
            self._advance_activity(8)
        override_drop_rows = self._monster_drop_override_rows(monster.template_id)
        money_value = self._roll_monster_money_value(
            definition.level,
            definition.boss,
        )
        if self._is_wealth_mouse_template(monster.template_id):
            # Fate's wealth mouse is a special reward target. Keep the five
            # separate money drops, but use the authored Fate multiplier so its
            # total payout is visibly higher than an ordinary field mouse.
            if self.active_copy_id == 2 and self.character.map_id == 403_000_000:
                money_value = max(1, definition.level * 20)
            money_drop_count = 5
        elif definition.boss:
            money_drop_count = 1
        else:
            money_drop_count = 1
        if override_drop_rows is not None:
            money_drop_count = 0
        # Only drops produced by this defeated unit reserve positions against
        # each other. Another unit may use the same row coordinates.
        drop_batch_positions: list[tuple[int, int]] = []
        if override_drop_rows is not None:
            self._spawn_monster_drop_overrides(
                monster,
                override_drop_rows,
                drop_batch_positions,
            )
        else:
            # Additive editor rows keep the ordinary table active. Item/pool
            # rows are rolled by _roll_restoration_monster_drops; money rows
            # need to be materialized separately because that helper returns
            # inventory items only.
            additive_money_rows = tuple(
                row
                for row in self._special_monster_drop_rows(monster.template_id)
                if str(row.get("kind") or "item").strip().lower()
                in {"money", "yuanbao", "coupon", "quest"}
            )
            if additive_money_rows:
                self._spawn_monster_drop_overrides(
                    monster,
                    additive_money_rows,
                    drop_batch_positions,
                )
        for index in range(money_drop_count):
            drop_x, drop_y, drop_foothold = self._next_drop_position(
                monster.x,
                monster.y,
                monster.foothold,
                batch_positions=drop_batch_positions,
            )
            money_drop = DropState(
                object_id=(
                    self.hub.allocate_drop_id(self)
                    if self.hub is not None
                    else self.next_drop_object_id
                ),
                item_id=money_value,
                x=drop_x,
                y=drop_y,
                is_money=True,
                foothold=drop_foothold,
                owner_release_at=time.monotonic()
                + self.DERIVED_DROP_OWNER_PROTECTION_SECONDS,
                lifetime_seconds=self.DERIVED_DROP_LIFETIME_SECONDS,
            )
            if self.hub is None:
                self.next_drop_object_id += 1
            self.drops[money_drop.object_id] = money_drop
            self._send_drop(money_drop)

        item_drop_ids: set[int] = set()
        item_drop_target = (
            0
            if override_drop_rows is not None
            else 15 + self.random.randrange(6)
            if definition.boss
            else 1
        )
        for item_id, aptitude, quantity, can_trade in (
            ()
            if override_drop_rows is not None
            else self._roll_restoration_monster_drops(
                monster.template_id,
                monster=monster,
            )
        ):
            item_drop_ids.add(item_id)
            drop_x, drop_y, drop_foothold = self._next_drop_position(
                monster.x,
                monster.y,
                monster.foothold,
                batch_positions=drop_batch_positions,
            )
            item_drop = DropState(
                object_id=(
                    self.hub.allocate_drop_id(self)
                    if self.hub is not None
                    else self.next_drop_object_id
                ),
                item_id=item_id,
                x=drop_x,
                y=drop_y,
                quantity=quantity,
                aptitude=aptitude,
                can_trade=can_trade,
                foothold=drop_foothold,
                owner_release_at=time.monotonic()
                + self.DATABASE_DROP_OWNER_PROTECTION_SECONDS,
                lifetime_seconds=self.DATABASE_DROP_LIFETIME_SECONDS,
            )
            if self.hub is None:
                self.next_drop_object_id += 1
            self.drops[item_drop.object_id] = item_drop
            self._send_drop(item_drop)
            probability_ppm = self._restoration_monster_drop_probability_ppm(
                monster.template_id,
                item_id,
                monster=monster,
            )
            if (
                announce_boss_kill
                and self._should_announce_reward_probability(probability_ppm)
            ):
                reward_definition = GAME_DATA_CATALOG.get_item_definition(item_id)
                reward_name = (
                    reward_definition.name
                    if reward_definition is not None
                    else "稀有物品"
                )
                self._broadcast_rare_reward(
                    definition.name,
                    reward_name,
                    quantity,
                    source_kind="boss",
                )
        elite_reward_source = self._is_elite_reward_source(monster, definition)
        attempts = 0
        while len(item_drop_ids) < item_drop_target and attempts < max(8, item_drop_target * 8):
            attempts += 1
            item_roll = self._roll_monster_item_drop(
                monster.template_id,
                definition.level,
                definition.boss,
                elite=elite_reward_source,
            )
            if item_roll is None:
                continue
            item_id, aptitude, quantity = item_roll
            if item_id in item_drop_ids:
                continue
            item_drop_ids.add(item_id)
            drop_x, drop_y, drop_foothold = self._next_drop_position(
                monster.x,
                monster.y,
                monster.foothold,
                batch_positions=drop_batch_positions,
            )
            item_drop = DropState(
                object_id=(
                    self.hub.allocate_drop_id(self)
                    if self.hub is not None
                    else self.next_drop_object_id
                ),
                item_id=item_id,
                x=drop_x,
                y=drop_y,
                quantity=quantity,
                aptitude=aptitude,
                foothold=drop_foothold,
                owner_release_at=time.monotonic()
                + self.DERIVED_DROP_OWNER_PROTECTION_SECONDS,
                lifetime_seconds=self.DERIVED_DROP_LIFETIME_SECONDS,
            )
            if self.hub is None:
                self.next_drop_object_id += 1
            self.drops[item_drop.object_id] = item_drop
            self._send_drop(item_drop)
            reward_definition = GAME_DATA_CATALOG.get_item_definition(item_id)
            probability_ppm = self._semantic_monster_drop_probability_ppm(
                definition.level,
                definition.boss,
                item_id,
            )
            if (
                announce_boss_kill
                and self._should_announce_reward_probability(probability_ppm)
            ):
                reward_name = (
                    reward_definition.name
                    if reward_definition is not None
                    else "稀有物品"
                )
                self._broadcast_rare_reward(
                    definition.name,
                    reward_name,
                    quantity,
                    source_kind="boss",
                )

        # Original quests can count kills, capture pets, or request an item from this monster.
        for quest_id, progress in tuple(self.store.state.original_quests.items()):
            if QuestState(progress.state) != QuestState.ACTIVE:
                continue
            quest_definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
            if quest_definition is None:
                continue
            for objective in quest_definition.objectives:
                if (
                    objective.map_id
                    and objective.map_id != self.character.map_id
                    and quest_id != 5019
                ):
                    continue
                if (
                    objective.kind == QuestObjectiveKind.MONSTER
                    and objective.target_id == monster.template_id
                ):
                    self._advance_original_quest(
                        quest_definition,
                        QuestObjectiveKind.MONSTER,
                        monster.template_id,
                        1,
                        self.character.map_id,
                    )
                elif (
                    objective.kind == QuestObjectiveKind.PET
                    and objective.source_monster_id == monster.template_id
                ):
                    self._advance_original_quest(
                        quest_definition,
                        QuestObjectiveKind.PET,
                        objective.target_id,
                        1,
                        self.character.map_id,
                    )
                elif (
                    objective.kind == QuestObjectiveKind.ITEM
                    and objective.source_monster_id == monster.template_id
                ):
                    current_count = sum(
                        item.quantity
                        for item in self.store.state.inventory.values()
                        if item.item_id == objective.target_id
                    )
                    pending_count = sum(
                        drop.quantity
                        for drop in self.drops.values()
                        if not drop.is_money and drop.item_id == objective.target_id
                    )
                    if current_count + pending_count < objective.count:
                        drop_x, drop_y, drop_foothold = self._next_drop_position(
                            monster.x,
                            monster.y,
                            monster.foothold,
                            batch_positions=drop_batch_positions,
                        )
                        quest_drop = DropState(
                            object_id=(
                                self.hub.allocate_drop_id(self)
                                if self.hub is not None
                                else self.next_drop_object_id
                            ),
                            item_id=objective.target_id,
                            x=drop_x,
                            y=drop_y,
                            foothold=drop_foothold,
                            owner_release_at=time.monotonic()
                            + self.DATABASE_DROP_OWNER_PROTECTION_SECONDS,
                            lifetime_seconds=self.DATABASE_DROP_LIFETIME_SECONDS,
                        )
                        if self.hub is None:
                            self.next_drop_object_id += 1
                        self.drops[quest_drop.object_id] = quest_drop
                        self._send_drop(quest_drop)

        trial_just_completed = False
        with self.store.lock:
            quest = self.store.state.quest
            if QuestState(quest.state) == QuestState.ACTIVE:
                quest.kills = min(self.QUEST_TARGET_KILLS, quest.kills + 1)
                if quest.kills >= self.QUEST_TARGET_KILLS:
                    quest.state = int(QuestState.READY_TO_COMPLETE)
            progression = self.store.state.progression
            progression.total_monster_kills += 1
            # 「限时大奖 = 累计击杀BOSS数」的计数点：只认 GameData 里 `boss=true` 的怪，
            # 世界Boss / 副本Boss / 野外Boss 同一把尺子；普通怪、试炼与木叶桩不算。
            if definition.boss:
                self.store.state.activity_boss_kills += 1
            if progression.trial_active:
                progression.trial_kills += 1
                progression.trial_best = max(progression.trial_best, progression.trial_kills)
                if progression.trial_kills >= 4:
                    progression.trial_active = False
                    trial_just_completed = True
                    self.store.state.money += 500
            self.store.save()
        self._send_npc_quest_status()
        if progression.trial_kills == 3 and progression.trial_active:
            self._send_system_chat("三波试炼完成，下一只怪物视为试炼首领。")
        elif trial_just_completed:
            self._grant_experience(500)
            self._send_stats({StatType.MONEY: self.store.state.money})
            self._send_system_chat("单人试炼通关：获得经验 500、金币 500，可回引导员处领取成就。")

        self._complete_active_pve_if_ready()

    def _roll_monster_item_drop(
        self,
        monster_template_id: int,
        monster_level: int,
        boss: bool,
        *,
        elite: bool = False,
    ) -> tuple[int, int, int] | None:
        """Roll a semantic item drop; money-only and ordinary no-drop outcomes are valid."""
        if 4_100_000 <= monster_template_id <= 4_100_012 and monster_template_id % 2 == 0:
            return None
        drop_config = GAME_DATA_CATALOG._balance_monster_drops()
        drop_multiplier = self._monster_drop_rate_multiplier(drop_config)
        if not boss:
            rare_roll = self.random.randrange(1_000_000)
            rare_kind = ""
            cumulative_rate = 0
            for candidate_kind in ("spirit", "rouquan", "card", "skill", "fragment", "food"):
                minimum, maximum = NORMAL_RARE_DROP_RATE_LIMITS_PPM[candidate_kind]
                configured_value = drop_config.get(
                    NORMAL_RARE_DROP_RATE_FIELDS[candidate_kind]
                )
                if configured_value is None:
                    continue
                configured_rate = self._safe_int(
                    configured_value,
                    self._safe_int(
                        BALANCE_DEFAULTS["monster_drops"].get(
                            NORMAL_RARE_DROP_RATE_FIELDS[candidate_kind]
                        ),
                        minimum,
                    ),
                )
                base_rate = max(minimum, min(maximum, configured_rate))
                cumulative_rate += min(1_000_000, round(base_rate * drop_multiplier))
                if rare_roll < cumulative_rate:
                    rare_kind = candidate_kind
                    break
            if rare_kind:
                monster_name = GAME_DATA_CATALOG.get_monster_definition(
                    monster_template_id
                ).name
                rare_candidates = GAME_DATA_CATALOG.normal_rare_drop_candidates(
                    rare_kind,
                    monster_name,
                    monster_level,
                )
                if elite:
                    rare_candidates = tuple(
                        item_id
                        for item_id in rare_candidates
                        if GAME_DATA_CATALOG.is_elite_drop_eligible(item_id)
                    )
                if rare_candidates:
                    offset = self.random.randrange(len(rare_candidates))
                    return rare_candidates[offset], 2, 1
        pools = GAME_DATA_CATALOG.drop_candidates_by_kind(monster_level, boss)
        if not boss:
            base_normal_rate = max(
                0,
                min(
                    1_000_000,
                    self._safe_int(
                        drop_config.get("normalItemRatePerMillion"),
                        BALANCE_DEFAULTS["monster_drops"]["normalItemRatePerMillion"],
                    ),
                ),
            )
            normal_rate = min(1_000_000, round(base_normal_rate * drop_multiplier))
            if self.random.randrange(1_000_000) >= normal_rate:
                return None
        roll = self.random.randrange(100)
        if boss:
            kind = "consumable" if roll < 35 else "equipment" if roll < 90 else "skill"
        else:
            kind = "consumable" if roll < 56 else "equipment"
        candidates = pools.get(kind, ())
        if elite:
            candidates = tuple(
                item_id
                for item_id in candidates
                if GAME_DATA_CATALOG.is_elite_drop_eligible(item_id)
            )
        if not candidates:
            return None
        offset = self.random.randrange(len(candidates))
        item_id = candidates[(monster_template_id + offset) % len(candidates)]
        aptitude = 2
        if GAME_DATA_CATALOG.is_equipment_item(item_id):
            quality_roll = self.random.randrange(100)
            if boss:
                aptitude = (
                    1
                    if quality_roll < 15
                    else 2
                    if quality_roll < 45
                    else 3
                    if quality_roll < 75
                    else 4
                )
            elif elite:
                aptitude = 1 if quality_roll < 35 else 2 if quality_roll < 75 else 3 if quality_roll < 95 else 4
            else:
                aptitude = (
                    1
                    if quality_roll < 60
                    else 2
                    if quality_roll < 85
                    else 3
                    if quality_roll < 95
                    else 4
                )
        return item_id, aptitude, 1

    def _special_monster_drop_rows(self, monster_template_id: int) -> tuple[dict[str, Any], ...]:
        """Read one hot-reloaded fixed-item or dynamic-pool special drop table."""
        config = GAME_DATA_CATALOG._balance_monster_drops()
        tables = config.get("specialDrops")
        rows = tables.get(str(monster_template_id), ()) if isinstance(tables, dict) else ()
        authored = (
            tuple(row for row in rows if isinstance(row, dict))
            if isinstance(rows, list)
            else ()
        )
        reusable = self._monster_drop_pool_rows(monster_template_id)
        return authored + (reusable or ())

    def _monster_drop_pool_rows(
        self,
        monster_template_id: int,
    ) -> tuple[dict[str, Any], ...] | None:
        """Expand every reusable editor drop pool bound to one monster."""
        bindings = EDITOR_RUNTIME.entities("drop_pool_binds")
        binding = bindings.get(str(monster_template_id))
        if not isinstance(binding, dict):
            return None
        pool_ids = binding.get("pools")
        if not isinstance(pool_ids, list):
            return ()
        pools = EDITOR_RUNTIME.entities("drop_pools")
        rows: list[dict[str, Any]] = []
        for raw_pool_id in pool_ids:
            pool = pools.get(str(raw_pool_id))
            if not isinstance(pool, dict):
                continue
            items = pool.get("items")
            if not isinstance(items, list):
                continue
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                minimum = max(1, self._safe_int(raw.get("minCount"), 1))
                maximum = max(minimum, self._safe_int(raw.get("maxCount"), minimum))
                row = dict(raw)
                row["count"] = (
                    minimum
                    if maximum == minimum
                    else self.random.randint(minimum, maximum)
                )
                row["source"] = f"drop-pool:{raw_pool_id}"
                rows.append(row)
        return tuple(rows)

    def _monster_drop_override_rows(
        self,
        monster_template_id: int,
    ) -> tuple[dict[str, Any], ...] | None:
        """Return an enabled full replacement, distinguishing it from no override."""
        config = GAME_DATA_CATALOG._balance_monster_drops()
        tables = config.get("dropOverrides")
        if not isinstance(tables, dict) or str(monster_template_id) not in tables:
            return None
        rows = tables.get(str(monster_template_id))
        if not isinstance(rows, list):
            return ()
        return tuple(row for row in rows if isinstance(row, dict))

    def _spawn_monster_drop_overrides(
        self,
        monster: MonsterState,
        rows: tuple[dict[str, Any], ...],
        drop_batch_positions: list[tuple[int, int]],
    ) -> None:
        """Spawn exact editor-authored replacement rows without global multipliers."""
        for row in rows:
            probability = max(
                0,
                min(10_000, self._safe_int(row.get("prob10000"), 0)),
            )
            if probability <= 0:
                continue
            roll = 0 if probability >= 10_000 else self.random.randrange(10_000)
            if roll >= probability:
                continue

            kind = str(row.get("kind") or "item").strip().lower()
            amount = max(1, self._safe_int(row.get("count"), 1))
            mode = str(row.get("mode") or "ground").strip().lower()
            if kind in {"yuanbao", "coupon"} or (kind == "money" and mode == "auto"):
                with self.store.lock:
                    if kind == "yuanbao":
                        self.store.state.cash_money += amount
                    elif kind == "coupon":
                        self.store.state.coupon_money += amount
                    else:
                        self.store.state.money += amount
                    self.store.save()
                if kind == "yuanbao":
                    self.handle_cash_money("")
                elif kind == "coupon":
                    self._send_stats(
                        {StatType.CASH_BIND: self.store.state.coupon_money}
                    )
                else:
                    self._send_stats({StatType.MONEY: self.store.state.money})
                continue
            if kind == "quest":
                # Active quest item drops are generated from the authoritative
                # live quest objective below. Never invent a task item here.
                continue
            drop_x, drop_y, drop_foothold = self._next_drop_position(
                monster.x,
                monster.y,
                monster.foothold,
                batch_positions=drop_batch_positions,
            )
            object_id = (
                self.hub.allocate_drop_id(self)
                if self.hub is not None
                else self.next_drop_object_id
            )
            if self.hub is None:
                self.next_drop_object_id += 1

            if kind == "money":
                drop = DropState(
                    object_id=object_id,
                    item_id=amount,
                    x=drop_x,
                    y=drop_y,
                    is_money=True,
                    foothold=drop_foothold,
                    owner_release_at=time.monotonic()
                    + self.DERIVED_DROP_OWNER_PROTECTION_SECONDS,
                    lifetime_seconds=self.DERIVED_DROP_LIFETIME_SECONDS,
                )
            else:
                pool = str(row.get("pool") or "").strip()
                if pool:
                    candidates = GAME_DATA_CATALOG.special_drop_candidates(
                        pool,
                        monster.template_id,
                    )
                    if not candidates:
                        continue
                    item_id = candidates[self.random.randrange(len(candidates))]
                else:
                    item_id = self._safe_int(row.get("itemId"), 0)
                    if (
                        GAME_DATA_CATALOG.get_item_definition(item_id) is None
                        and GAME_DATA_CATALOG.get_equipment_definition(item_id) is None
                        and GAME_DATA_CATALOG.get_pet_equipment_definition(item_id) is None
                    ):
                        continue
                drop = DropState(
                    object_id=object_id,
                    item_id=item_id,
                    x=drop_x,
                    y=drop_y,
                    quantity=max(1, self._safe_int(row.get("count"), 1)),
                    aptitude=max(1, self._safe_int(row.get("aptitude"), 2)),
                    can_trade=not bool(row.get("bind", False)),
                    foothold=drop_foothold,
                    owner_release_at=time.monotonic()
                    + self.DATABASE_DROP_OWNER_PROTECTION_SECONDS,
                    lifetime_seconds=self.DATABASE_DROP_LIFETIME_SECONDS,
                )
            self.drops[drop.object_id] = drop
            self._send_drop(drop)
            print(
                "[monster-drop-override] "
                + json.dumps(
                    {
                        "monsterId": monster.template_id,
                        "kind": kind,
                        "itemId": 0 if drop.is_money else drop.item_id,
                        "amount": drop.item_id if drop.is_money else drop.quantity,
                        "prob10000": probability,
                        "roll": roll,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                flush=True,
            )

    def _fixed_monster_item_drops(
        self,
        monster_template_id: int,
    ) -> tuple[tuple[int, int, int], ...]:
        """Return only explicitly guaranteed special drops for compatibility callers."""
        return tuple(
            (
                self._safe_int(row.get("itemId"), 0),
                max(1, self._safe_int(row.get("aptitude"), 2)),
                max(1, self._safe_int(row.get("count"), 1)),
            )
            for row in self._special_monster_drop_rows(monster_template_id)
            if self._safe_int(row.get("prob10000"), -1) >= 10_000
            and (
                GAME_DATA_CATALOG.get_item_definition(
                    self._safe_int(row.get("itemId"), 0)
                ) is not None
                or GAME_DATA_CATALOG.get_equipment_definition(
                    self._safe_int(row.get("itemId"), 0)
                ) is not None
                or GAME_DATA_CATALOG.get_pet_equipment_definition(
                    self._safe_int(row.get("itemId"), 0)
                ) is not None
            )
        )

    def _roll_restoration_monster_drops(
        self,
        monster_template_id: int,
        *,
        monster: MonsterState | None = None,
    ) -> tuple[tuple[int, int, int, bool], ...]:
        """Roll configured special sources, including weighted group guarantees."""
        drops: list[tuple[int, int, int, bool]] = []
        selection_groups: dict[str, list[dict[str, Any]]] = {}
        drop_multiplier: float | None = None
        monster_definition = GAME_DATA_CATALOG.get_monster_definition(
            monster_template_id
        )
        elite_reward_source = self._is_elite_reward_source(monster, monster_definition)
        for row in self._special_monster_drop_rows(monster_template_id):
            if (
                str(row.get("scope") or "").strip() == "primary_world_boss"
                and (monster is None or not self._is_primary_world_boss_instance(monster))
            ):
                continue
            raw_probability = row.get("prob10000")
            if raw_probability is None:
                continue
            base_probability = max(
                0,
                min(10_000, self._safe_int(raw_probability, 0)),
            )
            if base_probability <= 0:
                continue
            pool = str(row.get("pool") or "").strip()
            candidates = (
                GAME_DATA_CATALOG.special_drop_candidates(pool, monster_template_id)
                if pool
                else ()
            )
            if elite_reward_source and pool:
                candidates = tuple(
                    item_id
                    for item_id in candidates
                    if GAME_DATA_CATALOG.is_elite_drop_eligible(item_id)
                )
            configured_item_id = self._safe_int(row.get("itemId"), 0)
            if (
                not pool
                and GAME_DATA_CATALOG.get_item_definition(configured_item_id) is None
                and GAME_DATA_CATALOG.get_equipment_definition(configured_item_id) is None
                and GAME_DATA_CATALOG.get_pet_equipment_definition(configured_item_id) is None
            ):
                continue
            if (
                elite_reward_source
                and not pool
                and not GAME_DATA_CATALOG.is_elite_drop_eligible(configured_item_id)
            ):
                continue
            if pool and not candidates:
                continue
            if base_probability >= 10_000:
                probability = 10_000
            else:
                if drop_multiplier is None:
                    drop_multiplier = self._monster_drop_rate_multiplier()
                probability = min(10_000, round(base_probability * drop_multiplier))
            roll = 0 if probability >= 10_000 else self.random.randrange(10_000)
            triggered = roll < probability
            item_id = configured_item_id
            if triggered and pool:
                item_id = candidates[self.random.randrange(len(candidates))]
            selection_group = str(
                row.get("selection_group") or row.get("selectionGroup") or ""
            ).strip()
            group_entry = {
                "row": row,
                "pool": pool,
                "candidates": candidates,
                "configured_item_id": configured_item_id,
                "triggered": triggered,
            }
            if selection_group:
                selection_groups.setdefault(selection_group, []).append(group_entry)
            print(
                "[restoration-drop] "
                + json.dumps(
                    {
                        "monsterId": monster_template_id,
                        "itemId": item_id,
                        "pool": pool,
                        "baseProb10000": base_probability,
                        "prob10000": probability,
                        "roll": roll,
                        "triggered": triggered,
                        "source": str(row.get("source") or "editor"),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                flush=True,
            )
            if triggered:
                drops.append(
                    (
                        item_id,
                        max(1, self._safe_int(row.get("aptitude"), 2)),
                        max(1, self._safe_int(row.get("count"), 1)),
                        not bool(row.get("bind", False)),
                    )
                )
        for selection_group, entries in selection_groups.items():
            minimum_drops = max(
                (
                    max(
                        0,
                        self._safe_int(
                            entry["row"].get(
                                "group_min_drops",
                                entry["row"].get("groupMinDrops", 0),
                            ),
                            0,
                        ),
                    )
                    for entry in entries
                ),
                default=0,
            )
            minimum_drops = min(len(entries), minimum_drops)
            triggered_count = sum(bool(entry["triggered"]) for entry in entries)
            while triggered_count < minimum_drops:
                fallback_entries = [
                    entry
                    for entry in entries
                    if not entry["triggered"]
                    and self._safe_int(
                        entry["row"].get(
                            "fallback_weight",
                            entry["row"].get("fallbackWeight", 0),
                        ),
                        0,
                    )
                    > 0
                ]
                if not fallback_entries:
                    break
                total_weight = sum(
                    self._safe_int(
                        entry["row"].get(
                            "fallback_weight",
                            entry["row"].get("fallbackWeight", 0),
                        ),
                        0,
                    )
                    for entry in fallback_entries
                )
                ticket = self.random.randrange(total_weight)
                chosen = fallback_entries[-1]
                for entry in fallback_entries:
                    ticket -= self._safe_int(
                        entry["row"].get(
                            "fallback_weight",
                            entry["row"].get("fallbackWeight", 0),
                        ),
                        0,
                    )
                    if ticket < 0:
                        chosen = entry
                        break
                chosen["triggered"] = True
                row = chosen["row"]
                candidates = chosen["candidates"]
                item_id = chosen["configured_item_id"]
                if chosen["pool"]:
                    item_id = candidates[self.random.randrange(len(candidates))]
                quantity = max(1, self._safe_int(row.get("count"), 1))
                drops.append(
                    (
                        item_id,
                        max(1, self._safe_int(row.get("aptitude"), 2)),
                        quantity,
                        not bool(row.get("bind", False)),
                    )
                )
                triggered_count += 1
                print(
                    "[restoration-drop-fallback] "
                    + json.dumps(
                        {
                            "monsterId": monster_template_id,
                            "itemId": item_id,
                            "selectionGroup": selection_group,
                            "groupMinDrops": minimum_drops,
                            "fallbackWeight": self._safe_int(
                                row.get(
                                    "fallback_weight",
                                    row.get("fallbackWeight", 0),
                                ),
                                0,
                            ),
                            "source": str(row.get("source") or "editor"),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    flush=True,
                )
        insect_drop = self._roll_hero_copy_insect_drop(monster_template_id)
        if insect_drop is not None:
            drops.append(insect_drop)
        return tuple(drops)

    def _restoration_monster_drop_probability_ppm(
        self,
        monster_template_id: int,
        item_id: int,
        *,
        monster: MonsterState | None = None,
    ) -> int:
        """Return the combined configured chance of one special Boss reward."""
        probability_ppm = 0
        drop_multiplier: float | None = None
        for row in self._special_monster_drop_rows(monster_template_id):
            if (
                str(row.get("scope") or "").strip() == "primary_world_boss"
                and (monster is None or not self._is_primary_world_boss_instance(monster))
            ):
                continue
            base_probability = max(
                0,
                min(10_000, self._safe_int(row.get("prob10000"), 0)),
            )
            if base_probability <= 0:
                continue
            if base_probability >= 10_000:
                effective_probability = 10_000
            else:
                if drop_multiplier is None:
                    drop_multiplier = self._monster_drop_rate_multiplier()
                effective_probability = min(
                    10_000,
                    round(base_probability * drop_multiplier),
                )
            pool = str(row.get("pool") or "").strip()
            if pool:
                candidates = GAME_DATA_CATALOG.special_drop_candidates(
                    pool,
                    monster_template_id,
                )
                if not candidates:
                    continue
                occurrences = candidates.count(item_id)
                if occurrences > 0:
                    probability_ppm += round(
                        effective_probability * 100 * occurrences / len(candidates)
                    )
                continue
            if self._safe_int(row.get("itemId"), 0) == item_id:
                probability_ppm += effective_probability * 100

        if (
            self.active_hero_copy_id is not None
            and monster_template_id == self.active_hero_boss_id
            and item_id in KUN_CHONG_ITEM_IDS
        ):
            definition = GAME_DATA_CATALOG.get_monster_definition(monster_template_id)
            if definition is not None and definition.boss and definition.level >= 40:
                config = GAME_DATA_CATALOG._balance_monster_drops()
                insect_probability = max(
                    0,
                    min(
                        10_000,
                        self._safe_int(config.get("heroCopyInsectRatePer10000"), 0),
                    ),
                )
                insect_probability = min(
                    10_000,
                    round(
                        insect_probability
                        * self._monster_drop_rate_multiplier(config)
                    ),
                )
                probability_ppm += round(
                    insect_probability * 100 / max(1, len(KUN_CHONG_ITEM_IDS))
                )
        return min(1_000_000, probability_ppm)

    def _monster_drop_rate_multiplier(self, config: dict[str, Any] | None = None) -> float:
        """Apply timed double-drop events once; fixed Boss rewards bypass this path."""
        monster_event, _ = self._active_double_gain()
        if not monster_event:
            return 1.0
        resolved = config or GAME_DATA_CATALOG._balance_monster_drops()
        try:
            multiplier = float(resolved.get("doubleDropRateMultiplier", 2.0))
        except (TypeError, ValueError, OverflowError):
            multiplier = 2.0
        return max(1.0, min(10.0, multiplier))

    def _monster_experience_reward(self, amount: int) -> int:
        """Apply GameData's transform-card monster-experience percentage."""
        rate = max(0, self._equipped_attribute_bonus(EquipmentAttribute.MOB_EXP))
        rate += self._lianzhan_exp_rate()
        rate += self._bond_party_experience_rate()
        rate += self._party_experience_rate()
        monster_event, _ = self._active_double_gain()
        if monster_event:
            config = GAME_DATA_CATALOG._balance_monster_drops()
            try:
                multiplier = float(config.get("doubleExperienceMultiplier", 2.0))
            except (TypeError, ValueError, OverflowError):
                multiplier = 2.0
            event_bonus = max(0, round((min(10.0, multiplier) - 1.0) * 100))
            rate += event_bonus
            if self._has_active_vip():
                rate += event_bonus
        rate += self._active_gain_item_rate("exp")
        return max(1, round(amount * (100 + rate) / 100))

    def _refresh_monster_if_due(self) -> None:
        """Respawn due monsters at their authored location with a fresh elite roll."""
        if self.hub is not None and not self.hub.claim_monster_control(self):
            return
        now = time.monotonic()
        wave_memorial_changed = False
        for monster in self.monsters.values():
            if monster.hp > 0 or not monster.respawn_at or now < monster.respawn_at:
                continue
            definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
            monster.x = monster.spawn_x
            monster.y = monster.spawn_y
            monster.foothold = monster.spawn_foothold
            self._configure_monster_variant(monster, definition)
            monster.respawn_at = 0.0
            if self.hub is not None:
                self.hub.clear_boss_respawn(self, monster)
            monster.target_character_id = 0
            monster.engaged_character_ids.clear()
            monster.next_move_at = 0.0
            monster.next_attack_at = 0.0
            monster.client_velocity_x = 0
            monster.client_velocity_y = 0
            monster.client_movement_action = 1
            monster.client_foothold = monster.foothold
            monster.last_movement_broadcast_at = 0.0
            monster.movement_distance_remainder = 0.0
            monster.patrol_moving = False
            monster.patrol_phase_until = 0.0
            monster.attack_animation_until = 0.0
            monster.motion_started_at = 0.0
            monster.motion_ends_at = 0.0
            monster.knockback_until = 0.0
            monster.knockback_reported = False
            monster.skill_statuses.clear()
            if any(
                monster.template_id == template_id
                for _, template_id in self.WAVE_MEMORIAL_BOSS_SPECS
            ):
                wave_memorial_changed = True
            if self.entered_game:
                self._send_visible(self._monster_spawn_payload(monster))
        if wave_memorial_changed:
            self._refresh_wave_memorial_music_config()

    def _use_boss_reel(self, slot: int, definition: ItemDefinition) -> bool:
        """Summon one server-owned boss from the scroll's authored weighted pool."""
        required_map = self._safe_int(definition.parameters.get("map"), 0)
        if required_map <= 0 or self.character.map_id != required_map:
            self._send_system_chat("该封印卷轴不能在当前地图使用。")
            return True
        weighted: list[tuple[int, int]] = []
        for raw_entry in str(definition.parameters.get("boss") or "").split(","):
            raw_id, separator, raw_weight = raw_entry.partition(":")
            template_id = self._safe_int(raw_id, 0)
            weight = max(0, self._safe_int(raw_weight, 0))
            if separator and template_id > 0 and weight > 0:
                weighted.append((template_id, weight))
        if not weighted:
            self._send_system_chat("封印卷轴没有可召唤的首领数据。")
            return True
        roll = self.random.randrange(sum(weight for _, weight in weighted))
        template_id = weighted[-1][0]
        for candidate_id, weight in weighted:
            if roll < weight:
                template_id = candidate_id
                break
            roll -= weight
        monster_definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
        object_id = max(self.monsters, default=20_000) + 1
        x = self.character.x + self.random.randint(-80, 80)
        y = self.character.y
        monster = MonsterState(
            object_id=object_id,
            template_id=template_id,
            x=x,
            y=y,
            foothold=self.character.foothold,
            first_attack=1,
            max_hp=monster_definition.max_hp,
            hp=monster_definition.max_hp,
            experience=monster_definition.experience,
            spawn_x=x,
            spawn_y=y,
            spawn_foothold=self.character.foothold,
            base_max_hp=monster_definition.max_hp,
            base_experience=monster_definition.experience,
            respawn_seconds=24 * 60 * 60,
        )
        self._configure_monster_variant(monster, monster_definition)
        with self.store.lock:
            consumed, _ = self._consume_parameter_item(slot, definition)
            if consumed is None:
                return True
            self.monsters[object_id] = monster
            self.store.save()
        self._send_visible(self._monster_spawn_payload(monster))
        self._send_system_chat("八卦封印卷轴已召唤出首领。")
        return True

    def _sync_artifact_phase_monsters(self, phase: str) -> None:
        if self.character.map_id != 501_000_000:
            return
        hidden_ids = (
            self.world_state.scheduled_object_ids.setdefault(
                "artifact-phase-hidden", set()
            )
            if self.world_state is not None
            else set()
        )
        for monster in self.monsters.values():
            if monster.template_id != 2_200_012:
                continue
            if phase == "key" and monster.hp > 0:
                monster.hp = 0
                monster.respawn_at = float("inf")
                hidden_ids.add(monster.object_id)
                self._send_visible(
                    f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
                    f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
                )
            elif (
                phase == "artifact"
                and monster.object_id in hidden_ids
                and monster.hp <= 0
            ):
                monster.hp = monster.max_hp
                monster.respawn_at = 0.0
                hidden_ids.discard(monster.object_id)
                self._send_monster_spawn(monster)

    def _send_original_banghui_boss_text(self, fields: list[str]) -> bool:
        if len(fields) < 2:
            return False
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == 0 and len(fields) >= 6:
            rows = [] if fields[5] == "-" else fields[5].split("@")
            body.extend(struct.pack("<4i", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0), self._safe_int(fields[4], 0), len(rows)))
            for row in rows:
                body.extend(struct.pack("<i", self._safe_int(row, 0)))
        elif action in {1, 3} and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif action == 2 and len(fields) >= 5:
            body.extend(struct.pack("<3i", *(self._safe_int(value, 0) for value in fields[2:5])))
        else:
            return False
        self.send_original_packet(ServerOpcode.BANGHUI_BOSS, bytes(body))
        return True
