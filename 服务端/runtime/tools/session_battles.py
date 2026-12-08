"""Arenas, wars, dungeon copies, towers and rankings.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits BattlesMixin."""
from __future__ import annotations

import json
import math
import random
import struct
import time
from dataclasses import asdict
from datetime import date, datetime, timedelta
from game_data_catalog import DEFAULT_MAP_ID, EDITOR_RUNTIME, EquipmentPosition, GAME_DATA_CATALOG, ItemId, SIMPLIFIED_TRANSLATION, StatType
from game_entities import InventoryItem
from gm_state import GM_STATE, MANUAL_RANK_TYPES
from protocol import ClientOpcode, ServerOpcode, op
from server_support import (
    ArenaOpponentSnapshot,
    ArtifactWarState,
    ChestState,
    DEFAULT_X,
    DEFAULT_Y,
    DropState,
    InventoryCapacityError,
    InventoryType,
    KUN_CHONG_EQUIPPED_POSITIONS,
    KUN_CHONG_ITEM_IDS,
    KUSANAGI_SHARINGAN_FACE_ID,
    KUSANAGI_SHARINGAN_REQUIRED_STAGE,
    KUSANAGI_SWORD_ITEM_ID,
    MAX_ZQ,
    MonsterRemovalAnimation,
    PendingPvpHit,
    SinglePlayerState,
    SinglePlayerStore,
    War3V3Match,
    War3V3Registration,
    _safe_item_quantity,
    build_original_object_buffer,
)
from typing import Any
from world_map import MonsterState, PortalState

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class BattlesMixin:
    def _recover_arena_location(self) -> None:
        """Move a character out of an arena left behind by a crash or disconnect."""
        if self.character.map_id != self._arena_map_id():
            return
        progression = self.store.state.progression
        return_map_id = progression.arena_return_map_id or DEFAULT_MAP_ID
        if GAME_DATA_CATALOG.get_map(return_map_id) is None:
            return_map_id = DEFAULT_MAP_ID
        self.character.map_id = return_map_id
        if progression.arena_return_map_id:
            self.character.x = progression.arena_return_x
            self.character.y = progression.arena_return_y
        else:
            target_map = GAME_DATA_CATALOG.get_map(return_map_id)
            spawn = target_map.spawn_portal() if target_map is not None else None
            if spawn is not None:
                self.character.x = spawn.x
                self.character.y = spawn.y
        progression.arena_return_map_id = 0
        progression.arena_return_x = 0
        progression.arena_return_y = 0
        self.current_map = GAME_DATA_CATALOG.get_map(return_map_id)
        with self.store.lock:
            self.store.save()

    def _pvp_mode_payload(self, character_id: int | None = None) -> str:
        """Return the current mode marker used by visible-player rendering."""
        return (
            f"{op(ServerOpcode.OPEN_PVP_ACTION)}:2:"
            f"{character_id or self.character.character_id}:{self.pvp_mode}"
        )

    def _sync_muye_gift_event(self, now_epoch: float, *, publish: bool) -> None:
        if self.character.map_id != 100_000_000 or self.world_state is None:
            return
        config = GAME_DATA_CATALOG.huodong_config("muye_de_kuizeng")
        clocks = GAME_DATA_CATALOG._event_clock_values(config.get("beginTime"))
        day = self._safe_int(config.get("day"), 7)
        forced = GM_STATE.active_event("muye-gift", int(now_epoch))
        if forced is not None:
            active = True
            base_round = f"gm:{forced['startedAt']}"
            started_at = float(forced["startedAt"])
        else:
            active, _, base_round, started_at, _ = self._scheduled_occurrence(
                clocks or ((14, 0, 0),),
                day=day,
                duration=60 * 60,
                now_epoch=now_epoch,
            )
        event_key = "muye-gift"
        if not active:
            self._remove_scheduled_objects(event_key, publish=publish)
            self.world_state.scheduled_rounds[event_key] = base_round
            return
        wave = min(5, max(0, int((now_epoch - started_at) // 600)))
        round_key = f"{base_round}:{wave}"
        if self.world_state.scheduled_rounds.get(event_key) == round_key:
            return
        self._remove_scheduled_objects(event_key, publish=publish)
        self.world_state.scheduled_rounds[event_key] = round_key
        rounds = config.get("rounds") if isinstance(config.get("rounds"), dict) else {}
        row = rounds.get(str(wave)) if isinstance(rounds, dict) else None
        items = row.get("items") if isinstance(row, dict) else None
        if not isinstance(items, dict):
            return
        spawn_items: list[int] = []
        for _, item in sorted(items.items(), key=lambda entry: self._safe_int(entry[0], 0)):
            if not isinstance(item, dict):
                continue
            item_id = self._safe_int(item.get("itemId"), 0)
            count = max(0, self._safe_int(item.get("cnt"), 0))
            if item_id <= 0 or count <= 0 or GAME_DATA_CATALOG.get_item_definition(item_id) is None:
                continue
            # GameData's cnt is the number of bubbles scattered in Konoha, not
            # one inventory stack.  Expanding it also lets different players
            # participate instead of the first player taking the entire wave.
            spawn_items.extend([item_id] * count)
        positions = self._muye_gift_spawn_positions(len(spawn_items), round_key)
        installed: set[int] = set()
        for item_id, (x, y, foothold) in zip(spawn_items, positions):
            object_id = (
                self.hub.allocate_drop_id(self)
                if self.hub is not None
                else self.next_drop_object_id
            )
            if self.hub is None:
                self.next_drop_object_id += 1
            drop = DropState(
                object_id=object_id,
                item_id=item_id,
                quantity=1,
                x=x,
                y=y,
                touch_up=True,
                owner_character_id=0,
                drop_mode=2,
                foothold=foothold,
                scheduled_event_key=event_key,
            )
            self.drops[object_id] = drop
            installed.add(object_id)
            if publish:
                self._send_drop(drop)
        self.world_state.scheduled_object_ids[event_key] = installed

    def _muye_gift_spawn_positions(
        self,
        count: int,
        round_key: str,
    ) -> list[tuple[int, int, int]]:
        """Scatter one gift wave over Konoha's walkable platforms as bubbles."""
        if count <= 0:
            return []
        floors = (
            [
                floor
                for floor in self.current_map.footholds.values()
                if floor.x1 != floor.x2 and floor.right - floor.left >= 75
            ]
            if self.current_map is not None
            else []
        )
        candidates: list[tuple[int, int, int]] = []
        for floor in floors:
            width = floor.right - floor.left
            margin = min(30, max(5, width // 8))
            start_x = floor.left + margin
            end_x = floor.right - margin
            if start_x > end_x:
                start_x = end_x = (floor.left + floor.right) // 2
            x = start_x
            while x <= end_x:
                candidates.append((x, floor.y_at(x) - 65, floor.foothold_id))
                x += 60
            if candidates and candidates[-1][0] != end_x:
                candidates.append((end_x, floor.y_at(end_x) - 65, floor.foothold_id))
        if not candidates:
            origin_x, origin_y, foothold = self.MAP_FLAG_LOCATIONS.get(
                100_000_000, (2371, 1212, 0)
            )
            candidates.append((origin_x, origin_y - 65, foothold))
        # Each wave uses a stable but different scatter. Extra layers are only
        # needed if future GameData contains more bubbles than ground slots.
        seeded = random.Random(f"muye-gift:{round_key}")
        seeded.shuffle(candidates)
        positions: list[tuple[int, int, int]] = []
        layer = 0
        while len(positions) < count:
            for x, y, foothold in candidates:
                positions.append((x, y - layer * 45, foothold))
                if len(positions) >= count:
                    break
            layer += 1
        return positions

    def _record_hero_copy_kill(self, monster: MonsterState) -> None:
        """Finish an elite-copy instance only when its authored boss dies."""
        if (
            self.active_hero_copy_id is None
            or self.active_hero_finished
            or monster.template_id != self.active_hero_boss_id
        ):
            return
        self.active_hero_finished = True
        self.active_hero_return_at = 0.0
        self._send_native_server_message(
            "精英副本通关，请拾取掉落后从传送点离开。",
            16,
        )
        self._advance_activity(6)

    def _tick_hero_copy(self, now: float) -> None:
        """Retain compatibility with old saves that still have a timed return."""
        if not self.active_hero_return_at or now < self.active_hero_return_at:
            return
        self._leave_hero_copy(send_message=False)

    def _leave_hero_copy(
        self,
        return_map_id: int | None = None,
        return_position: tuple[int, int] | None = None,
        send_message: bool = False,
    ) -> None:
        """Leave an elite copy explicitly and clear its transient instance state."""
        target_map_id = return_map_id or self.active_hero_return_map_id or DEFAULT_MAP_ID
        target_position = return_position or self.active_hero_return_position
        self.active_hero_copy_id = None
        self.active_hero_map_id = 0
        self.active_hero_boss_id = 0
        self.active_hero_return_map_id = None
        self.active_hero_return_position = None
        self.active_hero_finished = False
        self.active_hero_return_at = 0.0
        self.copy_instance_id = 0
        self._warp_to_map(target_map_id, exact_position=target_position)
        if send_message:
            self._send_system_chat("已离开精英副本。")

    def handle_copy_action(self, read_str: str) -> None:
        """Restore the original eight-copy history and single-player entry handshake."""
        fields = self._request_fields(read_str, ClientOpcode.COPY_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == 0:
            self._send_copy_history()
            return
        if action == 1 and len(fields) >= 2:
            self._request_copy_entry(
                self._copy_internal_id(self._safe_int(fields[1], -1))
            )
            return
        if action == 2 and self.pending_copy_id is not None:
            confirmed = len(fields) >= 2 and fields[1].strip().lower() in {
                "1", "true", "yes", "on"
            }
            if confirmed:
                self._enter_pending_copy()
            else:
                copy_id = self.pending_copy_id
                self.pending_copy_id = None
                self.pending_copy_enter_at = 0.0
                self.send_text(
                    f"{op(ServerOpcode.COPY_ACTION)}:6:{self._copy_client_id(copy_id)}"
                )
            return
        if action == 3 and len(fields) >= 2:
            self._claim_copy_reward(
                self._copy_internal_id(self._safe_int(fields[1], -1))
            )
            return
        if action == 4 and self.active_copy_id == 9:
            escort = self.monsters.get(6_900)
            if escort is not None and (
                abs(escort.x - escort.target_x) <= 120
                and abs(escort.y - escort.target_y) <= 120
            ):
                self._complete_active_copy()
            else:
                self._send_system_chat("鸣人尚未抵达护送终点。")

    def _apply_copy_damage_rules(self, monster: MonsterState, damage: int) -> int:
        """Apply authored special damage rules shared by visible copies."""
        now = time.monotonic()
        if self.active_copy_id == 5 and damage > 0:
            reduction = monster.skill_statuses.get("copy_damage_reduce")
            if reduction is not None and float(reduction.get("expires_at") or 0) > now:
                damage = round(damage * max(0.0, 100.0 - float(reduction.get("value") or 0)) / 100.0)
            reflect = monster.skill_statuses.get("copy_damage_reflect")
            if reflect is not None and float(reflect.get("expires_at") or 0) > now:
                reflected = min(
                    self.character.hp,
                    max(0, round(damage * float(reflect.get("value") or 0) / 100.0)),
                )
                if reflected > 0:
                    with self.store.lock:
                        self.character.hp -= reflected
                    self._schedule_combat_save(now)
                    self.send_text(
                        f"{op(ServerOpcode.DAMAGE_PLAYER)}:{self.character.character_id}:"
                        f"0:false:{reflected}:0:{monster.object_id}:0:0"
                    )
                    self._send_stats({StatType.HP: self.character.hp})
                    if self._is_dead():
                        if not self._try_izanagi_revive():
                            self._send_player_dead_box()
                damage = 0
        if (
            self.active_copy_id != 7
            or monster.copy_affinity < 0
            or monster.copy_affinity == self.active_copy_affinity
            or damage <= 0
        ):
            return damage
        if now - self.active_copy_last_affinity_notice >= 2.0:
            self.active_copy_last_affinity_notice = now
            expected = "红色" if self.active_copy_affinity == 0 else "蓝色"
            self._send_native_server_message(
                f"查克拉属性不符，请攻击{expected}普通怪物。错误目标已狂暴。",
                16,
            )
        monster.first_attack = 1
        monster.next_attack_at = 0.0
        return max(1, damage // 10)

    def _copy_visit_count(self, copy_id: int) -> int:
        """Read today's persisted entry count without expanding the save schema."""
        return max(
            0,
            self.store.state.progression.stage_progress.get(f"副本:{copy_id}", 0),
        )

    @classmethod
    def _copy_client_id(cls, copy_id: int) -> int:
        """Translate persisted one-based ids to Nya's FuBen keys (0-9)."""
        if copy_id >= 10_000:
            return copy_id
        if copy_id == cls.XIULIAN_COPY_ID:
            return cls.XIULIAN_CLIENT_COPY_ID
        return max(0, copy_id - 1)

    @classmethod
    def _copy_internal_id(cls, client_copy_id: int) -> int:
        """Translate one Nya FuBen key to the server's stable persisted id."""
        if client_copy_id >= 10_000:
            return client_copy_id
        if client_copy_id == cls.XIULIAN_CLIENT_COPY_ID:
            return cls.XIULIAN_COPY_ID
        return client_copy_id + 1 if client_copy_id >= 0 else -1

    def _refresh_copy_day(self) -> None:
        """Reset only regular-copy entry attempts when the local date changes."""
        progression = self.store.state.progression
        day_key = date.today().toordinal()
        if progression.stage_progress.get("副本日期") == day_key:
            return
        with self.store.lock:
            progression.stage_progress["副本日期"] = day_key
            for copy_id in GAME_DATA_CATALOG.visible_copy_ids():
                progression.stage_progress[f"副本:{copy_id}"] = 0
            self.store.save()

    def _copy_free_limit(self, copy_id: int) -> int:
        normal, vip, _ = GAME_DATA_CATALOG.copy_entry_config(copy_id)
        return vip if self._has_active_vip() else normal

    def _copy_repeat_requirement(self, copy_id: int) -> tuple[int, int]:
        """Return the authored repeat-entry item and exponential quantity."""
        current = self._copy_visit_count(copy_id)
        free = self._copy_free_limit(copy_id)
        if current < free:
            return 0, 0
        _, _, item_id = GAME_DATA_CATALOG.copy_entry_config(copy_id)
        return item_id, 1 << min(20, max(0, current - free))

    def _send_copy_history(self) -> None:
        """Send CopyVisitInfo rows for all original local copies."""
        self._refresh_copy_day()
        copy_ids = GAME_DATA_CATALOG.visible_copy_ids() or tuple(self.COPY_DEFINITIONS)
        rows = "@".join(
            f"{self._copy_client_id(copy_id)}&{self._copy_visit_count(copy_id)}"
            for copy_id in copy_ids
        )
        maximum = max(
            (self._copy_free_limit(copy_id) for copy_id in copy_ids),
            default=0,
        )
        self.send_text(f"{op(ServerOpcode.COPY_ACTION)}:0:{rows}:{maximum}")

    def _copy_open_now(self, copy_id: int, config: dict[str, Any]) -> bool:
        """Validate authored calendar restrictions, including Sunday's tailed-beast copy."""
        days = tuple(self._safe_int(value, -1) for value in config.get("openDays", ()))
        if copy_id == 6:
            return date.today().weekday() == 6
        if not days:
            return True
        # GameData's historical day value uses Sunday=1, Monday=2 ... Saturday=7.
        current_day = ((date.today().weekday() + 1) % 7) + 1
        return current_day in days

    def _copy_definition(self, copy_id: int) -> tuple[int, int] | None:
        """Resolve regular and item-triggered hidden copies without exposing hidden rows."""
        hidden = GAME_DATA_CATALOG.hidden_copy_config(copy_id)
        if hidden is not None:
            return (
                self._safe_int(hidden["mapId"], 0),
                self._safe_int(hidden["requiredLevel"], 1),
            )
        return GAME_DATA_CATALOG.copy_definition(copy_id) or self.COPY_DEFINITIONS.get(copy_id)

    def _enter_pending_copy(self) -> None:
        """Start one isolated party copy and move every online line member into it."""
        copy_id = self.pending_copy_id
        if copy_id is None:
            return
        self.pending_copy_id = None
        self.pending_copy_enter_at = 0.0
        instance_id = (
            self.hub.allocate_copy_instance()
            if self.hub is not None
            else copy_id
        )
        config = GAME_DATA_CATALOG.copy_config(copy_id) or {}
        members = self._copy_party_members(config)
        leader: FakeFlashSession | None = None
        for index, member in enumerate(members):
            member.pending_copy_id = None
            member.pending_copy_enter_at = 0.0
            member._enter_copy_instance(
                copy_id,
                instance_id,
                len(members),
                initialize_instance=index == 0,
            )
            leader = leader or member
        if leader is not None:
            for member in members[1:]:
                member.active_copy_wave_index = leader.active_copy_wave_index
                member.active_copy_target_kills = leader.active_copy_target_kills
                member.active_copy_kills = leader.active_copy_kills
                member.active_copy_commons_total = leader.active_copy_commons_total
                member.active_copy_commons_spawned = leader.active_copy_commons_spawned
                member.active_copy_bosses_total = leader.active_copy_bosses_total
                member.active_copy_bosses_killed = leader.active_copy_bosses_killed
                member.copy1_wave_mobs_left = leader.copy1_wave_mobs_left
                member.copy1_wave_boss_alive = leader.copy1_wave_boss_alive
                member.active_copy_boss_respawn_at = leader.active_copy_boss_respawn_at
                member._copy1_spawn_cache = leader._copy1_spawn_cache
                member._copy1_common_spawn_seq = leader._copy1_common_spawn_seq
                member._copy1_boss_spawn_seq = leader._copy1_boss_spawn_seq
                member._copy1_common_templates = leader._copy1_common_templates
                member._copy1_boss_templates = leader._copy1_boss_templates

    def _enter_copy_instance(
        self,
        copy_id: int,
        instance_id: int,
        member_count: int,
        *,
        initialize_instance: bool = True,
    ) -> None:
        definition = self._copy_definition(copy_id)
        if definition is None:
            return
        visible_copy_ids = GAME_DATA_CATALOG.visible_copy_ids()
        if (
            copy_id in visible_copy_ids
            and copy_id != self.XIULIAN_COPY_ID
            and not self._consume_copy_entry(copy_id)
        ):
            self.send_text(
                f"{op(ServerOpcode.COPY_ACTION)}:6:{self._copy_client_id(copy_id)}"
            )
            return
        map_id, _ = definition
        self.active_copy_id = copy_id
        self.copy_instance_id = instance_id
        self.active_copy_return_map_id = self.character.map_id
        self.active_copy_return_position = (self.x, self.y)
        self.active_copy_started_at = time.monotonic()
        self.active_copy_kills = 0
        self.active_copy_target_kills = 0
        self.active_copy_finished = False
        self.active_copy_failed = False
        self.active_copy_miss_count = 0
        self.active_copy_protect_hp = 500 if copy_id == 4 else 0
        self.active_copy_deadline = 0.0
        self.active_copy_exit_at = 0.0
        self.active_copy_affinity = self.random.randrange(2) if copy_id == 7 else -1
        self.active_copy_last_affinity_notice = 0.0
        self.active_copy_next_wave_at = 0.0
        self.active_copy_commons_total = 0
        self.active_copy_commons_spawned = 0
        self.active_copy_bosses_total = 0
        self.active_copy_bosses_killed = 0
        self.copy1_wave_mobs_left = 0
        self.copy1_wave_boss_alive = False
        self.active_copy_boss_respawn_at = 0.0
        self._copy1_spawn_cache = None
        self._copy1_common_spawn_seq = 0
        self._copy1_boss_spawn_seq = 0
        self._copy1_common_templates = ()
        self._copy1_boss_templates = ()
        self._copy1_refill_pending = False
        self.active_copy_waves = GAME_DATA_CATALOG.copy_wave_plan(
            copy_id,
            self.character.level,
        )
        self.active_copy_wave_index = -1
        client_copy_id = self._copy_client_id(copy_id)
        config = GAME_DATA_CATALOG.copy_config(copy_id) or {}
        copy_type = max(0, self._safe_int(config.get("type"), 1))
        pass_time = max(0, round(time.monotonic() - self.active_copy_started_at))
        min_cost_time = max(
            0,
            self.store.state.progression.stage_progress.get(f"副本最佳:{copy_id}", 0),
        )
        self.send_text(f"{op(ServerOpcode.COPY_ACTION)}:2:{client_copy_id}")
        self.send_text(
            f"{op(ServerOpcode.COPY_ACTION)}:5:{client_copy_id}:{copy_type}:{pass_time}:"
            f"{self.character.character_id}:{min_cost_time}"
        )
        self._warp_to_map(map_id)
        config = GAME_DATA_CATALOG.copy_config(copy_id)
        hidden_config = GAME_DATA_CATALOG.hidden_copy_config(copy_id)
        if config is not None:
            configured_return_map = self._safe_int(
                config.get("returnMap"), self.active_copy_return_map_id or 100_000_000
            )
            if configured_return_map != self.active_copy_return_map_id:
                return_definition = GAME_DATA_CATALOG.get_map(configured_return_map)
                return_portal = return_definition.spawn_portal() if return_definition is not None else None
                self.active_copy_return_position = (
                    (return_portal.x, return_portal.y) if return_portal is not None else None
                )
            self.active_copy_return_map_id = configured_return_map
            strings = config.get("raw", {}).get("string", {})
            begin_message = strings.get("beginCopyMessage") if isinstance(strings, dict) else ""
            if begin_message:
                self._send_copy_notice(str(begin_message))
        elif hidden_config is not None:
            configured_return_map = self._safe_int(
                hidden_config.get("returnMap"), self.active_copy_return_map_id or 100_000_000
            )
            if configured_return_map != self.active_copy_return_map_id:
                return_definition = GAME_DATA_CATALOG.get_map(configured_return_map)
                return_portal = return_definition.spawn_portal() if return_definition is not None else None
                self.active_copy_return_position = (
                    (return_portal.x, return_portal.y) if return_portal is not None else None
                )
            self.active_copy_return_map_id = configured_return_map
            strings = hidden_config.get("raw", {}).get("string", {})
            begin_message = (
                strings.get("beginCopyMessage") if isinstance(strings, dict) else ""
            )
            if begin_message:
                self._send_copy_notice(str(begin_message))
        if not initialize_instance:
            self.active_copy_target_kills = sum(
                monster.hp > 0 for monster in self.monsters.values()
            )
            if self.chests:
                self.active_copy_target_kills = len(self.chests)
            if copy_id == self.XIULIAN_COPY_ID:
                self._send_xiulian_action(0, self._xiulian_stats())
            return
        if copy_id == self.XIULIAN_COPY_ID:
            # The authored map contains ordinary mobs, but the damage-test copy
            # must start empty.  Send removals before clearing the authoritative
            # table; otherwise Flash keeps untargetable ghost mobs on screen.
            self._clear_copy_monsters()
            self.xiulian_has_summoned = False
            self.xiulian_running = False
            self._reset_xiulian_stats()
            self._send_xiulian_action(0, self._xiulian_stats())
            return
        if copy_id == 9:
            self._spawn_escort_actor()
            self.active_copy_target_kills = 0
            return
        if hidden_config is not None:
            self._configure_hidden_copy_map(hidden_config)
        elif copy_id == 2:
            self._configure_fate_copy_map()
        elif self.active_copy_waves:
            self._clear_copy_monsters()
        if copy_id == 7:
            affinity_name = "红色" if self.active_copy_affinity == 0 else "蓝色"
            self._send_native_server_message(
                f"你获得了{affinity_name}查克拉，只攻击同色普通怪物。",
                16,
            )
        self.active_copy_target_kills = sum(
            monster.hp > 0 for monster in self.monsters.values()
        )
        if self.chests:
            self.active_copy_target_kills = len(self.chests)
        if self.active_copy_target_kills <= 0 and self.active_copy_waves:
            if copy_id == 4:
                # GameData's common.spawnBeginTime is the original preparation
                # window. Do not spawn the first wave in the same tick as entry.
                config = GAME_DATA_CATALOG.copy_config(copy_id) or {}
                raw = config.get("raw", {}) if isinstance(config, dict) else {}
                spec = raw.get("spec", {}) if isinstance(raw, dict) else {}
                common = spec.get("common", {}) if isinstance(spec, dict) else {}
                delay = max(1, self._safe_int(common.get("spawnBeginTime"), 5))
                self.active_copy_next_wave_at = time.monotonic() + delay
                self._send_system_chat(f"第一波敌人将在 {delay} 秒后出现，请做好准备。")
            else:
                if copy_id == 1:
                    self._prewarm_copy1_combat_caches()
                self._spawn_next_copy_wave([self])

    def _configure_fate_copy_map(self) -> None:
        """Resolve all eight Fate platforms through their authored weighted event table."""
        config = GAME_DATA_CATALOG.copy_config(2)
        raw_mobs = config.get("raw", {}).get("mobs", {}) if config is not None else {}
        categories = [
            value
            for value in raw_mobs.values()
            if isinstance(value, dict) and self._safe_int(value.get("prob"), 0) > 0
        ] if isinstance(raw_mobs, dict) else []
        if not categories:
            return
        sources = tuple(self.monsters.values())
        self._clear_copy_monsters()
        object_id = 6_000
        for platform, source in enumerate(sources[:8]):
            roll = self.random.randrange(sum(self._safe_int(row.get("prob"), 0) for row in categories))
            selected = categories[-1]
            for row in categories:
                weight = self._safe_int(row.get("prob"), 0)
                if roll < weight:
                    selected = row
                    break
                roll -= weight
            template_id = self._closest_numeric_mapping_value(
                selected.get("mobs"), self.character.level
            )
            count = self.random.randint(
                max(1, self._safe_int(selected.get("minCount"), 1)),
                max(1, self._safe_int(selected.get("maxCount"), 1)),
            )
            for offset in range(count):
                self._spawn_copy_monster(
                    object_id,
                    template_id,
                    source.x + (offset - count // 2) * 32,
                    source.y,
                    source.foothold,
                )
                object_id += 1

    def _configure_hidden_copy_map(self, config: dict[str, Any]) -> None:
        """Build Boss, money, or chest treasure caves from FuBen_Hide."""
        self.chests.clear()
        raw = config.get("raw", {})
        copy_type = self._safe_int(config.get("type"), 100)
        if copy_type == 100:
            raw_mobs = raw.get("mobs", {}) if isinstance(raw, dict) else {}
            common_rows = raw_mobs.get("common", {}) if isinstance(raw_mobs, dict) else {}
            boss_rows = raw_mobs.get("boss", {}) if isinstance(raw_mobs, dict) else {}
            common_value = next(iter(common_rows.values()), "") if isinstance(common_rows, dict) else ""
            boss_value = next(iter(boss_rows.values()), "") if isinstance(boss_rows, dict) else ""
            common_ids = [self._safe_int(value, 0) for value in str(common_value).split(",")]
            weighted_bosses = []
            for row in str(boss_value).split(","):
                raw_id, _, raw_weight = row.partition(":")
                if self._safe_int(raw_id, 0) > 0 and self._safe_int(raw_weight, 0) > 0:
                    weighted_bosses.append((self._safe_int(raw_id, 0), self._safe_int(raw_weight, 0)))
            sources = tuple(self.monsters.values())
            self._clear_copy_monsters()
            for index, source in enumerate(sources[: max(1, min(18, len(sources) - 1))]):
                template_id = common_ids[index % len(common_ids)] if common_ids else 0
                self._spawn_copy_monster(6_000 + index, template_id, source.x, source.y, source.foothold)
            if weighted_bosses:
                roll = self.random.randrange(sum(weight for _, weight in weighted_bosses))
                boss_id = weighted_bosses[-1][0]
                for candidate, weight in weighted_bosses:
                    if roll < weight:
                        boss_id = candidate
                        break
                    roll -= weight
                source = sources[0] if sources else None
                self._spawn_copy_monster(
                    6_900,
                    boss_id,
                    source.x if source is not None else self.x + 300,
                    source.y if source is not None else self.y,
                    source.foothold if source is not None else self.character.foothold,
                )
            self._send_system_chat("击败洞窟内的首领和守卫即可完成寻宝。")
            return
        self._clear_copy_monsters()
        if copy_type == 101:
            money = raw.get("money", {}) if isinstance(raw, dict) else {}
            total = self.random.randint(
                max(1, self._safe_int(money.get("min"), 1)),
                max(1, self._safe_int(money.get("max"), 1)),
            )
            count = max(1, self._safe_int(money.get("dui"), 1))
            for index in range(count):
                value = total // count + (1 if index < total % count else 0)
                drop = DropState(
                    object_id=(self.hub.allocate_drop_id(self) if self.hub is not None else self.next_drop_object_id),
                    item_id=value,
                    x=self.x + (index % 10) * 42,
                    y=self.y - (index // 10) * 16,
                    is_money=True,
                )
                if self.hub is None:
                    self.next_drop_object_id += 1
                self.drops[drop.object_id] = drop
                self._send_drop(drop)
            self._send_system_chat(f"洞窟中共有 {count} 堆金币，拾取完毕即可完成寻宝。")
            return
        chest = raw.get("baoxiang", {}) if isinstance(raw, dict) else {}
        count = self.random.randint(
            max(1, self._safe_int(chest.get("min"), 1)),
            max(1, self._safe_int(chest.get("max"), 1)),
        )
        chest_ids = [
            self._safe_int(value, 0)
            for value in str(chest.get("ids") or "10001").split(",")
            if self._safe_int(value, 0) > 0
        ] or [10_001]
        anchors = list(self.current_map.portals.values()) if self.current_map is not None else []
        for index in range(count):
            anchor = anchors[index % len(anchors)] if anchors else None
            state = ChestState(
                object_id=7_000 + index,
                type_id=chest_ids[index % len(chest_ids)],
                x=(anchor.x if anchor is not None else self.x) + (index % 4) * 90,
                y=(anchor.y if anchor is not None else self.y),
            )
            self.chests[state.object_id] = state
            self._send_chest_spawn(state)
        self.active_copy_target_kills = count
        self._send_system_chat(f"洞窟中共有 {count} 个宝箱，需要宝箱钥匙开启。")

    def _consume_copy_entry(self, copy_id: int) -> bool:
        """Atomically consume a repeat-entry item and record today's attempt."""
        self._refresh_copy_day()
        config = GAME_DATA_CATALOG.copy_config(copy_id)
        item_id, quantity = self._copy_repeat_requirement(copy_id)
        changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            item_id, quantity = self._copy_repeat_requirement(copy_id)
            repeat_until_clear = bool(
                config is not None and self._safe_int(config.get("through"), 0) > 0
            )
            if quantity and not repeat_until_clear:
                if item_id <= 0 or self._inventory_item_quantity(item_id) < quantity:
                    return False
                changes = self._consume_inventory_quantity(item_id, quantity)
            progression = self.store.state.progression
            key = f"副本:{copy_id}"
            progression.stage_progress[key] = progression.stage_progress.get(key, 0) + 1
            self.store.save()
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        return True

    def _leave_active_copy(
        self,
        *,
        return_map_id: int | None = None,
        return_position: tuple[int, int] | None = None,
        return_foothold: int | None = None,
    ) -> None:
        """Stop the active copy effect and return to an explicit or saved position."""
        copy_id = self.active_copy_id
        target_map_id = (
            return_map_id
            if return_map_id is not None
            else self.active_copy_return_map_id or 100_000_000
        )
        target_position = (
            return_position
            if return_position is not None
            else self.active_copy_return_position
        )
        self.active_copy_id = None
        self.copy_instance_id = 0
        self.active_copy_return_map_id = None
        self.active_copy_return_position = None
        self.active_copy_started_at = 0.0
        self.active_copy_kills = 0
        self.active_copy_target_kills = 0
        self.active_copy_finished = False
        self.active_copy_waves = ()
        self.active_copy_wave_index = -1
        self.active_copy_failed = False
        self.active_copy_miss_count = 0
        self.active_copy_protect_hp = 0
        self.active_copy_deadline = 0.0
        self.active_copy_exit_at = 0.0
        self.active_copy_affinity = -1
        self.active_copy_last_objective_tick = 0.0
        self.active_copy_last_affinity_notice = 0.0
        self.active_copy_next_wave_at = 0.0
        self.active_copy_commons_total = 0
        self.active_copy_commons_spawned = 0
        self.active_copy_bosses_total = 0
        self.active_copy_bosses_killed = 0
        self.copy1_wave_mobs_left = 0
        self.copy1_wave_boss_alive = False
        self.active_copy_boss_respawn_at = 0.0
        self._copy1_spawn_cache = None
        self._copy1_common_spawn_seq = 0
        self._copy1_boss_spawn_seq = 0
        self._copy1_common_templates = ()
        self._copy1_boss_templates = ()
        self._copy1_refill_pending = False
        self.xiulian_running = False
        self.xiulian_has_summoned = False
        self.send_text(
            f"{op(ServerOpcode.COPY_ACTION)}:6:{self._copy_client_id(copy_id or 0)}"
        )
        if return_foothold is not None:
            self.character.foothold = return_foothold
        self._warp_to_map(target_map_id, exact_position=target_position)

    def _copy_wave_spawn_positions(
        self,
        count: int,
        spawn_portals: list[PortalState],
        defence_routes: list[tuple[PortalState, PortalState]],
    ) -> list[tuple[int, int, int]]:
        """Distribute a wave over real floors instead of stacking it at map edges."""
        if count <= 0 or self.current_map is None:
            return []
        if defence_routes:
            positions: list[tuple[int, int, int]] = []
            map_center = sum(
                (floor.left + floor.right) / 2
                for floor in self.current_map.footholds.values()
                if floor.x1 != floor.x2
            )
            walkable_count = sum(
                floor.x1 != floor.x2 for floor in self.current_map.footholds.values()
            )
            map_center = map_center / max(1, walkable_count)
            for index in range(count):
                portal = spawn_portals[index % len(spawn_portals)]
                lane_index = index // len(spawn_portals)
                direction = 1 if portal.x <= map_center else -1
                x = portal.x + direction * (lane_index % 12) * 24
                positions.append(self.current_map.ground_position(x, portal.y, 0))
            return positions

        floors = sorted(
            (
                floor
                for floor in self.current_map.footholds.values()
                if floor.x1 != floor.x2 and floor.right - floor.left >= 48
            ),
            key=lambda floor: (floor.y_at((floor.left + floor.right) // 2), floor.left),
        )
        if not floors:
            return [
                self.current_map.ground_position(
                    spawn_portals[index % len(spawn_portals)].x,
                    spawn_portals[index % len(spawn_portals)].y,
                    0,
                )
                for index in range(count)
            ]
        spans = [max(1, floor.right - floor.left - 48) for floor in floors]
        total_span = sum(spans)
        positions = []
        for index in range(count):
            cursor = (index + 0.5) * total_span / count
            floor = floors[-1]
            local = spans[-1] / 2
            consumed = 0.0
            for candidate, span in zip(floors, spans):
                if cursor <= consumed + span:
                    floor = candidate
                    local = cursor - consumed
                    break
                consumed += span
            x = round(floor.left + 24 + local)
            positions.append((x, floor.y_at(x), floor.foothold_id))
        return positions

    def _copy1_spawn_positions(self, count: int) -> list[tuple[int, int, int]]:
        """Place training mobs on the two outer ground lanes of the first arena."""
        if count <= 0 or self.current_map is None:
            return []
        ground = sorted(
            (
                floor
                for floor in self.current_map.footholds.values()
                if floor.x1 != floor.x2
                and floor.right - floor.left >= 48
                and floor.y_at((floor.left + floor.right) // 2) > 800
            ),
            key=lambda floor: floor.left,
        )
        if not ground:
            spawn = self.current_map.spawn_portal()
            return [
                self.current_map.ground_position(
                    spawn.x if spawn is not None else 0,
                    spawn.y if spawn is not None else 0,
                    0,
                )
                for _ in range(count)
            ]
        left_floor = ground[0]
        right_floor = ground[-1]
        lane_count = max(1, (count + 1) // 2)
        positions: list[tuple[int, int, int]] = []
        for index in range(count):
            floor = left_floor if index % 2 == 0 else right_floor
            lane = index // 2
            span = max(1, floor.right - floor.left - 48)
            cursor = (lane + 0.5) * span / lane_count
            x = round(floor.left + 24 + cursor)
            positions.append((x, floor.y_at(x), floor.foothold_id))
        return positions

    def _copy1_alive_commons(self) -> int:
        return sum(
            1
            for monster in self.monsters.values()
            if monster.hp > 0
            and not monster.respawn_at
            and not GAME_DATA_CATALOG.get_monster_definition(monster.template_id).boss
        )

    def _copy1_spawn_cache_build(self) -> dict[str, Any]:
        """Cache first-training-arena wave templates and walkable floors once per entry."""
        if self._copy1_spawn_cache is not None:
            return self._copy1_spawn_cache
        waves: list[dict[str, tuple[int, ...]]] = []
        common_templates: list[int] = []
        boss_templates: list[int] = []
        for wave in self.active_copy_waves:
            commons: list[int] = []
            bosses: list[int] = []
            for template_id in wave:
                definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
                (bosses if definition.boss else commons).append(template_id)
            waves.append({"common": tuple(commons), "boss": tuple(bosses)})
            common_templates.extend(commons)
            boss_templates.extend(bosses)
        floors = ()
        if self.current_map is not None:
            floors = tuple(
                sorted(
                    (
                        floor
                        for floor in self.current_map.footholds.values()
                        if floor.x1 != floor.x2
                        and floor.right - floor.left >= 48
                    ),
                    key=lambda floor: floor.y_at(
                        (floor.left + floor.right) // 2
                    ),
                )
            )
        self._copy1_common_templates = tuple(common_templates)
        self._copy1_boss_templates = tuple(boss_templates)
        self._copy1_spawn_cache = {
            "waves": tuple(waves),
            "floors": floors,
            "total_common": len(common_templates),
            "total_boss": len(boss_templates),
        }
        return self._copy1_spawn_cache

    def _prewarm_copy1_combat_caches(self) -> None:
        """Move first-kill GameData/editor cache construction to copy entry."""
        player_level = max(1, self.character.level)
        self._copy1_spawn_cache_build()
        for warm_level in {player_level, min(115, player_level)}:
            GAME_DATA_CATALOG.drop_candidates_by_kind(warm_level, False)
            GAME_DATA_CATALOG.drop_candidates_by_kind(warm_level, True)
        GAME_DATA_CATALOG.wang_boss_entries()
        GAME_DATA_CATALOG.scheduled_monster_events()
        GAME_DATA_CATALOG._balance_monster_drops()

    def _copy1_next_object_id(self) -> int:
        """Allocate a compact transient object id without colliding with live actors."""
        for _ in range(128):
            object_id = 7_000 + self.random.randrange(10_000)
            if object_id not in self.monsters:
                return object_id
        object_id = 17_000
        while object_id in self.monsters:
            object_id += 1
        return object_id

    def _cleanup_copy1_stragglers(self) -> None:
        """Remove dead actors and any surviving common monster left by a wave edge."""
        for object_id, monster in tuple(self.monsters.items()):
            definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
            if monster.hp <= 0:
                self.monsters.pop(object_id, None)
                continue
            if definition.boss:
                continue
            self._send_visible(
                f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
                f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
            )
            self.monsters.pop(object_id, None)

    def _start_copy1_wave(self, members: list[FakeFlashSession]) -> bool:
        """Start the next 150-common-plus-Boss arena wave without an inter-wave delay."""
        cache = self._copy1_spawn_cache_build()
        waves = cache.get("waves", ())
        next_index = self.active_copy_wave_index + 1
        if next_index >= len(waves):
            self._cleanup_copy1_stragglers()
            for member in members:
                member._complete_active_copy()
            return False
        self._cleanup_copy1_stragglers()
        self.active_copy_wave_index = next_index
        wave = waves[next_index]
        common_templates = wave.get("common", ())
        boss_templates = wave.get("boss", ())
        if next_index == 0:
            self.active_copy_kills = 0
            self.active_copy_commons_spawned = 0
            self.active_copy_bosses_killed = 0
            self._copy1_common_spawn_seq = 0
            self._copy1_boss_spawn_seq = 0
        self.active_copy_commons_total = int(cache.get("total_common", 0))
        self.active_copy_bosses_total = int(cache.get("total_boss", 0))
        self.active_copy_target_kills = (
            self.active_copy_commons_total + self.active_copy_bosses_total
        )
        self.copy1_wave_mobs_left = len(common_templates)
        self.copy1_wave_boss_alive = False
        self.active_copy_next_wave_at = 0.0
        self.active_copy_boss_respawn_at = 0.0
        if boss_templates:
            self.copy1_wave_boss_alive = self._spawn_copy_1_monster(
                is_boss=True
            ) is not None
        for _ in range(min(self.COPY1_MOBS_ON_MAP, self.copy1_wave_mobs_left)):
            if self._spawn_copy_1_monster(is_boss=False) is None:
                break
        self._sync_copy1_members(members)
        self._send_system_chat(
            f"第 {next_index + 1}/{len(waves)} 波开始，共 "
            f"{len(common_templates)} 个小怪"
            + (f" + {len(boss_templates)} 个首领。" if boss_templates else "。")
        )
        return bool(common_templates or boss_templates)

    def _advance_copy1_wave(self, members: list[FakeFlashSession]) -> None:
        """Advance immediately so the two-second combo window never breaks."""
        self._cleanup_copy1_stragglers()
        if self.active_copy_wave_index + 1 >= len(self.active_copy_waves):
            for member in members:
                member._complete_active_copy()
            return
        self._start_copy1_wave(members)

    def _sync_copy1_members(self, members: list[FakeFlashSession]) -> None:
        for member in members:
            member.active_copy_wave_index = self.active_copy_wave_index
            member.active_copy_commons_total = self.active_copy_commons_total
            member.active_copy_commons_spawned = self.active_copy_commons_spawned
            member.active_copy_bosses_total = self.active_copy_bosses_total
            member.active_copy_bosses_killed = self.active_copy_bosses_killed
            member.active_copy_target_kills = self.active_copy_target_kills
            member.active_copy_kills = self.active_copy_kills
            member.copy1_wave_mobs_left = self.copy1_wave_mobs_left
            member.copy1_wave_boss_alive = self.copy1_wave_boss_alive
            member.active_copy_boss_respawn_at = self.active_copy_boss_respawn_at
            member._copy1_spawn_cache = self._copy1_spawn_cache
            member._copy1_common_spawn_seq = self._copy1_common_spawn_seq
            member._copy1_boss_spawn_seq = self._copy1_boss_spawn_seq
            member._copy1_common_templates = self._copy1_common_templates
            member._copy1_boss_templates = self._copy1_boss_templates
            member.monsters = self.monsters

    def _spawn_next_copy_wave_presence(
        self,
        members: list[FakeFlashSession],
    ) -> None:
        if self.active_copy_id != 1 or not self._copy1_common_templates:
            return
        self._purge_dead_copy_monsters()
        alive = self._copy1_alive_commons()
        to_add = min(
            max(0, self.COPY1_PRESENCE_CAP - alive),
            max(0, self.active_copy_commons_total - self.active_copy_commons_spawned),
        )
        positions = self._copy1_spawn_positions(to_add)
        for offset, position in enumerate(positions):
            template_id = self._copy1_common_templates[
                self.active_copy_commons_spawned % len(self._copy1_common_templates)
            ]
            object_id = 6_000 + self._copy1_common_spawn_seq
            self._copy1_common_spawn_seq += 1
            self.active_copy_commons_spawned += 1
            self._spawn_copy_monster(
                object_id,
                template_id,
                position[0],
                position[1],
                position[2],
                immobile=False,
                copy_affinity=-1,
            )
        self._sync_copy1_members(members)

    def _start_copy1_lines(self, members: list[FakeFlashSession]) -> bool:
        common_templates: list[int] = []
        boss_templates: list[int] = []
        for wave in self.active_copy_waves:
            for template_id in wave:
                definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
                (boss_templates if definition.boss else common_templates).append(template_id)
        self._copy1_common_templates = tuple(common_templates)
        self._copy1_boss_templates = tuple(boss_templates)
        self.active_copy_commons_total = len(common_templates)
        self.active_copy_commons_spawned = 0
        self.active_copy_bosses_total = len(boss_templates)
        self.active_copy_bosses_killed = 0
        self._copy1_common_spawn_seq = 0
        self._copy1_boss_spawn_seq = 0
        self._copy1_refill_pending = False
        self.active_copy_wave_index = 0
        self._clear_copy_monsters()
        self._spawn_next_copy_wave_presence(members)
        self._spawn_next_copy1_boss(members)
        self._sync_copy1_members(members)
        return bool(common_templates or boss_templates)

    def _flush_copy1_refill(self) -> None:
        if not self._copy1_refill_pending or self.active_copy_id != 1:
            return
        self._copy1_refill_pending = False
        self._spawn_next_copy_wave_presence(self._active_copy_members())

    def _spawn_next_copy_wave(
        self,
        members: list[FakeFlashSession],
    ) -> bool:
        """Spawn the next GameData-authored defence wave for every instance member."""
        if self.active_copy_id == 1:
            return self._start_copy1_wave(members)
        next_index = self.active_copy_wave_index + 1
        if next_index >= len(self.active_copy_waves) or self.current_map is None:
            return False
        template_ids = self.active_copy_waves[next_index]
        defence_routes = self._copy_defence_routes(next_index)
        spawn_portals = [route[0] for route in defence_routes] or [
            portal for portal in self.current_map.portals.values() if portal.name.startswith("msp")
        ]
        if not spawn_portals:
            spawn = self.current_map.spawn_portal()
            spawn_portals = [spawn] if spawn is not None else []
        if not spawn_portals:
            return False
        spawn_positions = self._copy_wave_spawn_positions(
            len(template_ids),
            spawn_portals,
            defence_routes,
        )
        for object_id in list(self.monsters):
            if self.monsters[object_id].hp <= 0:
                self.monsters.pop(object_id, None)
        for offset, template_id in enumerate(template_ids):
            portal = spawn_portals[offset % len(spawn_portals)]
            spawn_x, spawn_y, spawn_foothold = spawn_positions[offset]
            object_id = 6_000 + next_index * 200 + offset
            definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
            monster = self._spawn_copy_monster(
                object_id,
                template_id,
                spawn_x,
                spawn_y,
                spawn_foothold,
                immobile=False,
                copy_affinity=(
                    offset % 2
                    if self.active_copy_id == 7 and not definition.boss
                    else -1
                ),
            )
            if monster is not None:
                if defence_routes:
                    # `lines.portalTo` is both the landmark and the objective:
                    # the mob walks the authored foothold chain to that portal.
                    _, target_portal = defence_routes[offset % len(defence_routes)]
                    monster.target_x = target_portal.x
                    monster.target_y = target_portal.y
        target_count = len(template_ids)
        for member in members:
            member.active_copy_wave_index = next_index
            member.active_copy_kills = 0
            member.active_copy_target_kills = target_count
            member.monsters = self.monsters
        if self.active_copy_id == 4:
            self._send_system_chat(
                f"第 {next_index + 1}/{len(self.active_copy_waves)} 波开始，"
                f"敌人 {target_count} 个。"
            )
        return True

    def _copy_defence_routes(
        self,
        wave_index: int,
    ) -> list[tuple[PortalState, PortalState]]:
        """Resolve the authored entrance/goal portal pairs for one defence wave."""
        if self.active_copy_id not in {3, 4} or self.current_map is None:
            return []
        config = GAME_DATA_CATALOG.copy_config(self.active_copy_id)
        spec = config.get("raw", {}).get("spec", {}) if config is not None else {}
        raw_lines = spec.get("lines", {}) if isinstance(spec, dict) else {}
        routes: list[tuple[PortalState, PortalState]] = []
        for raw_line in raw_lines.values() if isinstance(raw_lines, dict) else ():
            if not isinstance(raw_line, dict):
                continue
            source = self.current_map.portal_named(str(raw_line.get("portalFrom") or ""))
            target = self.current_map.portal_named(str(raw_line.get("portalTo") or ""))
            if source is not None and target is not None:
                routes.append((source, target))
        rounds = spec.get("rounds", {}) if isinstance(spec, dict) else {}
        round_row = rounds.get(f"round{wave_index}", {}) if isinstance(rounds, dict) else {}
        line_count = max(1, self._safe_int(round_row.get("lineCount"), len(routes)))
        if routes:
            offset = wave_index % len(routes)
            routes = routes[offset:] + routes[:offset]
        return routes[:line_count]

    def _copy_wave_interval(self) -> float:
        config = GAME_DATA_CATALOG.copy_config(self.active_copy_id or 0)
        spec = config.get("raw", {}).get("spec", {}) if config is not None else {}
        common = spec.get("common", {}) if isinstance(spec, dict) else {}
        return float(max(1, self._safe_int(common.get("roundBeginTime"), 1)))

    def _active_copy_members(self) -> list[FakeFlashSession]:
        """Return each live member sharing this isolated regular-copy instance."""
        if self.hub is None or self.active_copy_id is None:
            return [self]
        members = [
            member
            for member in [self, *self.hub.visible_peers(self)]
            if member.copy_instance_id == self.copy_instance_id
            and member.active_copy_id == self.active_copy_id
        ]
        return list({member.character.character_id: member for member in members}.values())

    def _record_copy_kill(self, killed_monster: MonsterState | None = None) -> None:
        """Advance the shared instance objective and settle it when all enemies die."""
        if (
            self.active_copy_id is None
            or self.active_copy_finished
            or self.active_copy_target_kills <= 0
        ):
            return
        members = self._active_copy_members()
        if self.active_copy_id == 1 and killed_monster is not None:
            definition = GAME_DATA_CATALOG.get_monster_definition(
                killed_monster.template_id
            )
            self.active_copy_kills = min(
                self.active_copy_target_kills,
                self.active_copy_kills + 1,
            )
            if definition.boss:
                self.copy1_wave_boss_alive = False
                self.active_copy_bosses_killed = min(
                    self.active_copy_bosses_total,
                    self.active_copy_bosses_killed + 1,
                )
            else:
                self.copy1_wave_mobs_left = max(
                    0,
                    self.copy1_wave_mobs_left - 1,
                )
            self._purge_dead_copy_monsters()
            if not definition.boss and self.copy1_wave_mobs_left > 0:
                while (
                    self._copy1_alive_commons() < self.COPY1_MOBS_ON_MAP
                    and self._copy1_alive_commons() < self.copy1_wave_mobs_left
                ):
                    if self._spawn_copy_1_monster(is_boss=False) is None:
                        break
            self._sync_copy1_members(members)
            if self.copy1_wave_mobs_left <= 0 and not self.copy1_wave_boss_alive:
                self._advance_copy1_wave(members)
            return
        new_count = min(
            self.active_copy_target_kills,
            self.active_copy_kills + 1,
        )
        for member in members:
            member.active_copy_kills = new_count
        if new_count >= self.active_copy_target_kills:
            has_next_wave = self.active_copy_wave_index + 1 < len(self.active_copy_waves)
            if has_next_wave and self.active_copy_id in {3, 4}:
                due_at = time.monotonic() + self._copy_wave_interval()
                for member in members:
                    member.active_copy_kills = 0
                    member.active_copy_target_kills = 0
                    member.active_copy_next_wave_at = due_at
                if self.active_copy_id == 4:
                    self._send_system_chat(
                        f"本波完成，下一波将在 {round(self._copy_wave_interval())} 秒后开始。"
                    )
                return
            if has_next_wave and self._spawn_next_copy_wave(members):
                return
            if self.active_copy_id not in {2, 8} and self._active_copy_live_enemy_count():
                return
            for member in members:
                member._complete_active_copy()

    def _complete_active_copy(self) -> None:
        """Persist completion and open the original reward window once."""
        copy_id = self.active_copy_id
        if copy_id is None or self.active_copy_finished:
            return
        if copy_id == self.XIULIAN_COPY_ID:
            return
        elapsed = max(0, round(time.monotonic() - self.active_copy_started_at))
        reward_multiplier = 1
        if copy_id == 8:
            reward_multiplier = 3 if elapsed <= 60 else 2 if elapsed <= 120 else 1
        rewards = tuple(
            (item_id, count * reward_multiplier)
            for item_id, count in GAME_DATA_CATALOG.copy_rewards(copy_id)
        )
        reward_payload = "@".join(
            f"{item_id}&{count}" for item_id, count in rewards
        ) or "-"
        with self.store.lock:
            progression = self.store.state.progression
            if copy_id < 10_000:
                progression.stage_progress[f"副本待领:{copy_id}"] = 1
                progression.stage_progress[f"副本奖励倍数:{copy_id}"] = reward_multiplier
            config = GAME_DATA_CATALOG.copy_config(copy_id)
            if config is not None and self._safe_int(config.get("through"), 0) > 0:
                progression.stage_progress[f"副本周通关:{copy_id}"] = self._current_week_key()
            best_key = f"副本最佳:{copy_id}"
            current_best = progression.stage_progress.get(best_key, 0)
            if current_best <= 0 or elapsed < current_best:
                progression.stage_progress[best_key] = elapsed
            self.store.save()
        self.active_copy_finished = True
        self.active_copy_exit_at = time.monotonic() + self.COPY_PICKUP_GRACE_SECONDS
        config = (
            GAME_DATA_CATALOG.copy_config(copy_id)
            or GAME_DATA_CATALOG.hidden_copy_config(copy_id)
            or {}
        )
        strings = config.get("raw", {}).get("string", {})
        finish_message = (
            strings.get("finishCopyMessage") if isinstance(strings, dict) else ""
        )
        if finish_message:
            self._send_copy_notice(str(finish_message))
        if copy_id >= 10_000:
            self._send_native_server_message("洞窟寻宝完成，可以从出口离开副本。", 16)
            return
        self.send_text(
            f"{op(ServerOpcode.COPY_ACTION)}:8:{self._copy_client_id(copy_id)}:{reward_payload}"
        )
        activity_slots = {1: 2, 2: 3, 4: 4, 5: 10, 7: 11, 8: 12}
        if copy_id in activity_slots:
            self._advance_activity(activity_slots[copy_id])

    def _fail_active_copy(self, message: str) -> None:
        """Stop all objectives after an authored failure without creating a reward claim."""
        if self.active_copy_id is None or self.active_copy_finished:
            return
        for member in self._active_copy_members():
            member.active_copy_failed = True
            member.active_copy_finished = True
            member.active_copy_waves = ()
            member.active_copy_next_wave_at = 0.0
            member._send_native_server_message(message, 16)
            member.send_text(
                f"{op(ServerOpcode.COPY_ACTION)}:10:"
                f"{member._copy_client_id(member.active_copy_id or 0)}"
            )

    def _claim_copy_reward(self, copy_id: int) -> None:
        """Grant one pending authored copy prize atomically and only once."""
        progression = self.store.state.progression
        pending_key = f"副本待领:{copy_id}"
        if progression.stage_progress.get(pending_key, 0) <= 0:
            self.send_text(
                f"{op(ServerOpcode.COPY_ACTION)}:9:{self._copy_client_id(copy_id)}:0"
            )
            return
        reward_multiplier = max(
            1,
            progression.stage_progress.get(f"副本奖励倍数:{copy_id}", 1),
        )
        rewards = tuple(
            (item_id, count * reward_multiplier)
            for item_id, count in GAME_DATA_CATALOG.copy_rewards(copy_id)
        )
        if not self._has_inventory_capacity(list(rewards)):
            self.send_text(
                f"{op(ServerOpcode.COPY_ACTION)}:9:{self._copy_client_id(copy_id)}:0"
            )
            return
        granted: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            for item_id, count in rewards:
                granted.append(self._add_inventory_item(item_id, count))
            progression.stage_progress[pending_key] = 0
            progression.stage_progress[f"副本奖励倍数:{copy_id}"] = 1
            self.store.save()
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.COPY_ACTION)}:9:{self._copy_client_id(copy_id)}:1"
        )

    def handle_war_panel_action(self, read_str: str) -> None:
        """Run the GameData-authored cross-server battlefield panel and entry loop."""
        fields = self._request_fields(read_str, ClientOpcode.WAR_PANEL_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == 0:
            active_count = 0
            if self.hub is not None:
                with self.hub.lock:
                    active_count = sum(
                        1
                        for session in self.hub.sessions_by_character.values()
                        if session.war_battle_active
                    )
            self.send_text(
                f"{op(ServerOpcode.WAR_PANEL_ACTION)}:0:"
                f"1&忍界战场&{active_count}:100"
            )
        elif action == 1:
            channel_id = self._safe_int(fields[1], 1) if len(fields) > 1 else 1
            self._enter_war_battle(max(1, channel_id))
        elif action == 2:
            self._send_war_battle_gain_info()
        elif action == 3:
            self._send_war_battle_gain_info()
            self._leave_war_battle()
        elif action == 4:
            self._send_war_champion_list()
        elif action == 5:
            rank = max(1, self._safe_int(fields[1], 1)) if len(fields) > 1 else 1
            candidates = sorted(
                self._persisted_competition_states(),
                key=lambda row: (
                    -row[2].progression.war_battle_kills_total,
                    -row[2].character.fame,
                    row[2].character.character_id,
                ),
            )
            if rank <= len(candidates):
                target_id = candidates[rank - 1][2].character.character_id
                self.send_text(
                    f"{op(ServerOpcode.WAR_PANEL_ACTION)}:4:{target_id}"
                )
        elif action in {6, 7}:
            self.send_text(f"{op(ServerOpcode.WAR_PANEL_ACTION)}:7:0")
        elif action == 8:
            self.send_text(f"{op(ServerOpcode.WAR_PANEL_ACTION)}:7:0")
        elif action == 9:
            self.send_text(
                f"{op(ServerOpcode.WAR_PANEL_ACTION)}:7:"
                f"{self.war_battle_kills}"
            )

    def _war_battle_duration_seconds(self) -> int:
        """Derive the authored Tuesday 21:00-22:00 window length without a fake rate."""
        open_rules = GAME_DATA_CATALOG.war_rules().get("open")
        if not isinstance(open_rules, dict):
            return 60 * 60
        try:
            begin_hour, begin_minute = (
                int(value)
                for value in str(open_rules.get("timeBegin") or "").split(":")
            )
            end_hour, end_minute = (
                int(value)
                for value in str(open_rules.get("timeEnd") or "").split(":")
            )
        except (TypeError, ValueError):
            return 60 * 60
        return max(
            60,
            (end_hour * 60 + end_minute - begin_hour * 60 - begin_minute) * 60,
        )

    def _war_battle_participants(self) -> list[FakeFlashSession]:
        if self.hub is None:
            return [self] if self.war_battle_active else []
        with self.hub.lock:
            return [
                participant
                for participant in self.hub.sessions_by_character.values()
                if (
                    participant.entered_game
                    and participant.war_battle_active
                    and participant.war_battle_channel == self.war_battle_channel
                )
            ]

    def _enter_war_battle(self, channel_id: int) -> None:
        if (
            not self.entered_game
            or self.character.level < 60
            or not self._has_stage_seven_pet()
            or self._account_family_id() <= 0
            or self.active_copy_id is not None
            or self.local_pk_opponent_id
            or self.war_3v3_match_id
            or self.muye_battle_team in (1, 2)
        ):
            self._send_dynamic_info(
                "进入忍界大战需要60级、加入家族并拥有7阶及以上宠物。"
            )
            return
        if self.war_battle_active:
            return
        rules = GAME_DATA_CATALOG.war_rules()
        open_rules = rules.get("open") if isinstance(rules.get("open"), dict) else {}
        active, remaining = self._activity_window_state(open_rules)
        if not active:
            self._send_native_server_message(
                f"跨服战场尚未开放，距离下次开启还有{remaining}秒。", 16
            )
            return
        map_rules = rules.get("map") if isinstance(rules.get("map"), dict) else {}
        target_map_id = self._safe_int(map_rules.get("targetMapId"), 100_020_000)
        if GAME_DATA_CATALOG.get_map(target_map_id) is None:
            return
        if self.hub is None:
            participants: list[FakeFlashSession] = []
        else:
            with self.hub.lock:
                participants = [
                    participant
                    for participant in self.hub.sessions_by_character.values()
                    if (
                        participant.war_battle_active
                        and participant.war_battle_channel == channel_id
                    )
                ]
        team_counts = {
            team: sum(
                1
                for participant in participants
                if participant.war_battle_team == team
            )
            for team in (0, 1)
        }
        self.war_battle_active = True
        self.war_battle_channel = channel_id
        self.war_battle_team = 0 if team_counts[0] <= team_counts[1] else 1
        self.war_battle_return_map_id = self.character.map_id
        self.war_battle_return_position = (self.x, self.y)
        self.war_battle_kills = 0
        self.war_battle_deaths = 0
        self.war_battle_score = 0
        self.war_battle_exp = 0
        self.war_battle_gold = 0
        self.war_battle_essence = 0
        self.war_battle_last_passive_gain_at = time.monotonic()
        self.war_battle_deadline = (
            time.monotonic() + max(1, remaining)
        )
        self.war_battle_protect_until = time.monotonic() + 5
        self.copy_instance_id = 8_200_000 + channel_id
        self.send_text(
            f"{op(ServerOpcode.CHANGE_CHANNEL_FRAME)}:{channel_id}:1"
        )
        self._warp_to_map(
            target_map_id,
            "2" if self.war_battle_team == 0 else "11",
        )
        self._sync_war_battle_monster_schedule()
        # onWarpCharInfo observes the channel type set above and invokes the
        # original KuaFuManager.onEnterBattle UI lifecycle.
        self._send_character_info()
        self._send_war_battle_gain_info()
        self.send_text(f"{op(ServerOpcode.WAR_PANEL_ACTION)}:2:100")

    def _send_war_battle_gain_info(self) -> None:
        self.send_text(
            f"{op(ServerOpcode.WAR_PANEL_ACTION)}:1:{self.war_battle_exp}:"
            f"{self.war_battle_score}:{self.war_battle_gold}:"
            f"{self.war_battle_essence}"
        )

    def _add_war_battle_gain(
        self,
        score: int,
        experience: int,
        gold: int,
        essence: int,
    ) -> None:
        if not self.war_battle_active:
            return
        score = max(0, int(score))
        experience = max(0, int(experience))
        gold = max(0, int(gold))
        essence = max(0, int(essence))
        self.war_battle_score += score
        self.war_battle_exp += experience
        self.war_battle_gold += gold
        self.war_battle_essence += essence
        with self.store.lock:
            self.store.state.money += gold
            self._add_zq(essence)
            self.store.save()
        if experience:
            self._grant_experience(experience, apply_item_effect=False)
        self._send_stats(
            {StatType.MONEY: self.store.state.money, StatType.ZQ: self.character.zq}
        )
        self._send_war_battle_gain_info()

    @staticmethod
    def _war_champion_row(
        account_id: int,
        state: SinglePlayerState,
        line_id: int,
        rank: int,
    ) -> str:
        character = state.character
        return "&".join(
            str(value)
            for value in (
                rank,
                character.character_id,
                account_id,
                "火影世界",
                max(1, line_id),
                character.name,
                character.level,
                state.progression.war_battle_kills_total,
                character.fame,
            )
        )

    def _send_war_champion_list(self) -> None:
        candidates = sorted(
            self._persisted_competition_states(),
            key=lambda row: (
                -row[2].progression.war_battle_kills_total,
                -row[2].character.fame,
                row[2].character.character_id,
            ),
        )
        rows = "@".join(
            self._war_champion_row(
                account_id,
                state,
                self._safe_int(summary.get("line"), 1),
                rank,
            )
            for rank, (account_id, summary, state) in enumerate(
                candidates[:32], start=1
            )
        )
        self.send_text(
            f"{op(ServerOpcode.WAR_PANEL_ACTION)}:3:{rows or '-'}"
        )

    def _record_war_battle_kill(self, victim: FakeFlashSession) -> None:
        self.war_battle_kills += 1
        victim.war_battle_deaths += 1
        with self.store.lock:
            self.store.state.progression.war_battle_kills_total += 1
            self.store.save()
        self._add_war_battle_gain(
            10,
            max(500, victim.character.level * 100),
            max(100, victim.character.level * 20),
            max(5, victim.character.level // 2),
        )
        self.send_text(
            f"{op(ServerOpcode.WAR_PANEL_ACTION)}:7:{self.war_battle_kills}"
        )
        victim._respawn_war_battle()

    def _respawn_war_battle(self) -> None:
        if self.war_battle_team not in (0, 1):
            return
        with self.store.lock:
            self.character.hp = self._current_max_hp()
            self.character.mp = self._current_max_mp()
            self.store.save()
        self._clear_revive_state()
        self.war_battle_protect_until = time.monotonic() + 5
        self._warp_to_map(
            100_020_000,
            "2" if self.war_battle_team == 0 else "11",
        )
        self._send_stats(
            {
                StatType.HP: self.character.hp,
                StatType.MP: self.character.mp,
            }
        )

    def _tick_war_battle(self) -> None:
        if self.war_battle_active:
            self._sync_war_battle_monster_schedule()
            now = time.monotonic()
            if now - self.war_battle_last_passive_gain_at >= 30:
                self.war_battle_last_passive_gain_at = now
                rate = self._war_relic_experience_rate()
                self._add_war_battle_gain(
                    max(1, rate),
                    max(100, self.character.level * 25 * max(1, rate)),
                    max(10, self.character.level * max(1, rate)),
                    max(1, rate),
                )
        if (
            self.war_battle_active
            and self.war_battle_deadline > 0
            and time.monotonic() >= self.war_battle_deadline
        ):
            self._settle_war_battle()
            self._send_war_battle_gain_info()
            self._leave_war_battle()

    def _war_relic_experience_rate(self) -> int:
        if self.hub is None:
            return 1
        family_id = self._account_family_id()
        rules = GAME_DATA_CATALOG.war_rules().get("shenqi", {})
        items = rules.get("items", {}) if isinstance(rules, dict) else {}
        rate = 1
        with self.hub.lock:
            for relic in self.hub.war_relics.values():
                if not relic.holder_id:
                    continue
                row = next(
                    (
                        value
                        for value in items.values()
                        if isinstance(value, dict)
                        and self._safe_int(value.get("itemid"), 0) == relic.item_id
                    ),
                    {},
                )
                if relic.holder_id == self.character.character_id:
                    rate = max(rate, self._safe_int(row.get("expRateLeader"), 1))
                    continue
                holder = self.hub.sessions_by_character.get(relic.holder_id)
                if (
                    holder is not None
                    and family_id > 0
                    and holder._account_family_id() == family_id
                ):
                    rate = max(rate, self._safe_int(row.get("expRateNornal"), 1))
        return rate

    def _settle_war_battle(self) -> None:
        if self.hub is None:
            return
        season = datetime.now().strftime("%Y-%m-%d")
        winner: FakeFlashSession | None = None
        with self.hub.lock:
            if self.hub.war_battle_settled_season == season:
                return
            participants = [
                value
                for value in self.hub.sessions_by_character.values()
                if value.war_battle_active
            ]
            if participants:
                winner = max(
                    participants,
                    key=lambda value: (
                        value.war_battle_score,
                        value.war_battle_kills,
                        value.character.fame,
                    ),
                )
            for relic in self.hub.war_relics.values():
                holder = self.hub.sessions_by_character.get(relic.holder_id)
                if holder is not None:
                    holder._remove_one_battle_item(relic.item_id)
                if relic.ground_drop_id:
                    for participant in participants:
                        participant.drops.pop(relic.ground_drop_id, None)
                relic.holder_id = 0
                relic.holder_name = ""
                relic.channel_id = 0
                relic.ground_drop_id = 0
            self.hub.persist_war_relics()
            self.hub.war_battle_settled_season = season
        if winner is None:
            return
        champion = GAME_DATA_CATALOG.war_rules().get("champion", {})
        item_id = self._safe_int(champion.get("gainItemId"), 15_008_004)
        quantity = max(1, self._safe_int(champion.get("gainItemCnt"), 2))
        with winner.store.lock:
            if winner._has_inventory_capacity([(item_id, quantity)]):
                item, created = winner._add_inventory_item(item_id, quantity)
            else:
                item = None
                created = False
            winner.store.state.progression.war_battle_wins += 1
            winner.store.save()
        if item is not None:
            if created:
                winner._send_inventory_add(item, from_drop=0)
            else:
                winner._send_inventory_update(item, from_drop=0)
        winner._broadcast_rare_event(
            f"{winner.character.name}获得本次跨服忍界大战冠军！",
            highlights=(winner.character.name, "跨服忍界大战"),
        )

    def _leave_war_battle(self) -> None:
        if self.war_battle_return_map_id is None:
            return
        return_map_id = self.war_battle_return_map_id
        return_position = self.war_battle_return_position
        if self.hub is not None and self.entered_game:
            self.hub.before_map_change(self)
        self.send_text(
            f"{op(ServerOpcode.EXIT_BATTLE)}:{self.line_id}:0"
        )
        self.war_battle_active = False
        self.war_battle_channel = 0
        self.war_battle_team = -1
        self.war_battle_return_map_id = None
        self.war_battle_return_position = None
        self.war_battle_kills = 0
        self.war_battle_deaths = 0
        self.war_battle_score = 0
        self.war_battle_exp = 0
        self.war_battle_gold = 0
        self.war_battle_essence = 0
        self.war_battle_deadline = 0.0
        self.war_battle_protect_until = 0.0
        self.copy_instance_id = 0
        self._warp_to_map(return_map_id, exact_position=return_position)
        # Complete Client._exitBattleIng and restore all normal-map panels.
        self._send_character_info()

    def handle_war_worldcup(self, read_str: str) -> None:
        """Implement the original opcode-2312 Chunin Exam request contract."""
        fields = self._request_fields(read_str, ClientOpcode.WAR_WORLDCUP)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == 0:
            target_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            if target_id:
                self.handle_char_info_request(
                    f"{op(ClientOpcode.CHAR_INFO_REQUEST)}:{target_id}"
                )
        elif action == 1:
            self._register_or_enter_chunin()
        elif action == 2:
            self._send_chunin_results()
        elif action == 3:
            target_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            self._support_chunin_player(target_id)
        elif action == 4:
            self._claim_chunin_prize()
        elif action == 5:
            self._leave_chunin()
        elif action == 6:
            self._enter_chunin_spectator_map()

    def _refresh_tower_period(self) -> None:
        progression = self.store.state.progression
        now = datetime.now()
        day_key = now.strftime("%Y-%m-%d")
        iso_year, iso_week, _ = now.isocalendar()
        season_key = f"{iso_year}-W{iso_week:02d}"
        changed = False
        with self.store.lock:
            if progression.tower_season_key != season_key:
                progression.tower_season_key = season_key
                progression.tower_max_level = 0
                progression.tower_records.clear()
                progression.tower_claimed_milestones.clear()
                progression.tower_active_level = 0
                progression.tower_active_started_at = 0
                progression.tower_active_spawn_at = 0
                changed = True
            if progression.tower_day_key != day_key:
                progression.tower_day_key = day_key
                progression.tower_attempts_used = 0
                progression.tower_purchased_attempts = 0
                changed = True
            if changed:
                self.store.save()

    def _tower_level_plan(self, level: int) -> list[tuple[int, str, int, bool]]:
        target_level = min(150, max(10, self.character.level, level * 2 + 8))
        common = self._tower_monster_candidates(boss=False)
        bosses = self._tower_monster_candidates(boss=True)
        common_id, common_definition = min(
            common,
            key=lambda row: (abs(row[1].level - target_level), row[0]),
        )
        plan = [(common_id, common_definition.name, min(6, 3 + level // 15), False)]
        if level % 5 == 0 and bosses:
            boss_id, boss_definition = min(
                bosses,
                key=lambda row: (abs(row[1].level - target_level), row[0]),
            )
            plan.append((boss_id, boss_definition.name, 1, True))
        return plan

    @staticmethod
    def _tower_level_rewards(level: int) -> tuple[int, int, int, list[tuple[int, int, int, int, int]]]:
        gold = 10_000 * level * level
        zq = 20 * level
        experience = 500 * level * level
        return gold, zq, experience, []

    def _tower_rank_rows(self) -> list[tuple[int, int, str, SinglePlayerState]]:
        rows: list[tuple[int, int, str, SinglePlayerState]] = []
        for _, summary in self.accounts.characters():
            character_id = int(summary.get("id", 0))
            store, _ = self._character_store_for_id(character_id)
            if store is None:
                continue
            level = store.state.progression.tower_max_level
            if level <= 0:
                continue
            rows.append(
                (level, character_id, str(summary.get("name") or "无名忍者"), store.state)
            )
        rows.sort(key=lambda row: (-row[0], int(row[3].progression.tower_records.get(str(row[0]), 2**31 - 1)), row[1]))
        return rows

    def _tower_level_payload(self, level: int) -> bytes:
        plan = self._tower_level_plan(level)
        gold, zq, experience, reward_items = self._tower_level_rewards(level)
        boss_id = next((mob_id for mob_id, _, _, is_boss in plan if is_boss), 0)
        body = bytearray(struct.pack("<i", level))
        body.extend(self._original_utf(f"通天塔第 {level} 层"))
        body.extend(self._original_utf("击败本层全部敌人即可通关，记录越快排名越高。"))
        body.extend(struct.pack("<i", self.TOWER_MAP_ID))
        body.extend(self._original_utf("通天塔"))
        body.extend(struct.pack("<ii", boss_id, len(plan)))
        for mob_id, name, count, is_boss in plan:
            body.extend(struct.pack("<i", mob_id))
            body.extend(self._original_utf(name))
            body.extend(struct.pack("<iB", count, int(is_boss)))
        body.extend(struct.pack("<did", float(gold), zq, float(experience)))
        body.extend(struct.pack("<i", len(reward_items)))
        for item_id, count, bind, aptitude, star in reward_items:
            body.extend(struct.pack("<5i", item_id, count, bind, aptitude, star))
        return bytes(body)

    def _send_tower_panel(self) -> None:
        self._refresh_tower_period()
        progression = self.store.state.progression
        challenge_level = min(self.TOWER_MAX_LEVEL, progression.tower_max_level + 1)
        ranks = self._tower_rank_rows()
        my_rank = next(
            (index + 1 for index, row in enumerate(ranks) if row[1] == self.character.character_id),
            0,
        )
        attempts_max = self.TOWER_FREE_ATTEMPTS + progression.tower_purchased_attempts
        remaining = max(0, attempts_max - progression.tower_attempts_used)
        vip_limit = 3 if self._has_active_vip() else 0
        purchase_cost = 20 * (progression.tower_purchased_attempts + 1)
        now = datetime.now()
        body = bytearray(
            struct.pack(
                "<Biiid iB iBiiiii",
                0,
                progression.tower_max_level,
                challenge_level,
                self.TOWER_MAX_LEVEL,
                float(self._next_week_reset()),
                my_rank,
                int(progression.tower_max_level >= self.TOWER_MAX_LEVEL),
                int(progression.tower_records.get(str(max(1, challenge_level - 1)), 0)),
                1,
                remaining,
                attempts_max,
                progression.tower_purchased_attempts,
                vip_limit,
                purchase_cost,
            )
        )
        start = now - timedelta(days=now.weekday())
        end = start + timedelta(days=6)
        body.extend(self._original_utf(f"{start:%m.%d}-{end:%m.%d}"))
        body.extend(self._tower_level_payload(challenge_level))
        body.extend(struct.pack("<i", len(self.TOWER_MILESTONES)))
        for required_level, (item_id, count) in self.TOWER_MILESTONES.items():
            claimed = required_level in progression.tower_claimed_milestones
            body.extend(struct.pack("<i", required_level))
            body.extend(self._original_utf(f"达到第 {required_level} 层"))
            body.extend(struct.pack("<BBdid", int(progression.tower_max_level >= required_level and not claimed), int(claimed), float(required_level * 100_000), required_level * 100, float(required_level * 10_000)))
            body.extend(struct.pack("<i5i", 1, item_id, count, 1, 2, 0))
        body.extend(struct.pack("<i", min(20, len(ranks))))
        for index, (tower_level, character_id, name, state) in enumerate(ranks[:20], 1):
            character = state.character
            looks = [item for item in state.inventory.values() if item.slot < 0]
            body.extend(struct.pack("<ii", index, character_id))
            body.extend(self._original_utf(name))
            body.extend(struct.pack("<6iH", character.level, tower_level, character.face, character.skin_color, character.ling_face, character.ling_color, len(looks)))
            for item in looks:
                body.extend(struct.pack("<ii", item.slot, item.item_id))
        self.send_original_packet(ServerOpcode.TOWER_ACTION, bytes(body))

    def _send_tower_hud_state(self) -> None:
        """Recreate the in-map continue/exit HUD from persisted tower state."""
        if self.character.map_id != self.TOWER_MAP_ID:
            return
        progression = self.store.state.progression
        if progression.tower_active_level > 0:
            level = progression.tower_active_level
            best_ms = int(progression.tower_records.get(str(level), 0))
            remaining_prepare = max(
                0,
                (
                    progression.tower_active_spawn_at
                    - int(time.time() * 1000)
                    + 999
                )
                // 1000,
            )
            self.send_original_packet(
                ServerOpcode.TOWER_ACTION,
                struct.pack("<Biii", 1, level, best_ms, remaining_prepare),
            )
            return
        level = max(0, progression.tower_max_level)
        best_ms = int(progression.tower_records.get(str(level), 0)) if level else 0
        can_continue = bool(
            level > 0
            and level < self.TOWER_MAX_LEVEL
            and progression.tower_return_map_id > 0
        )
        self.send_original_packet(
            ServerOpcode.TOWER_ACTION,
            struct.pack(
                "<BiiiBi",
                2,
                level,
                best_ms,
                best_ms,
                int(can_continue),
                level + 1 if can_continue else 0,
            ),
        )

    def _restore_tower_session_after_reconnect(self) -> None:
        """Resume a refreshed tower run or expose a safe exit from an orphaned map."""
        self._refresh_tower_period()
        progression = self.store.state.progression
        if self.character.map_id != self.TOWER_MAP_ID:
            if (
                progression.tower_active_level > 0
                or progression.tower_return_map_id > 0
            ):
                with self.store.lock:
                    progression.tower_active_level = 0
                    progression.tower_active_started_at = 0
                    progression.tower_active_spawn_at = 0
                    progression.tower_return_map_id = 0
                    progression.tower_return_x = 0
                    progression.tower_return_y = 0
                    self.store.save()
            return
        if progression.tower_return_map_id == self.TOWER_MAP_ID:
            with self.store.lock:
                progression.tower_return_map_id = 100_000_000
                progression.tower_return_x = DEFAULT_X
                progression.tower_return_y = DEFAULT_Y
                self.store.save()
        if self.hub is not None:
            self.copy_instance_id = self.hub.allocate_copy_instance()
            # Avoid seeding the private instance with the public tower-map dict
            # that was bound before reconnect state was known.
            self.monsters = {}
            self.drops = {}
            self.chests = {}
            self.world_state = None
            self.hub.bind_world_state(self)
        else:
            self.copy_instance_id = max(1, self.character.character_id)
            self.monsters.clear()
            self.drops.clear()
            self.chests.clear()
        now_ms = int(time.time() * 1000)
        if progression.tower_active_level > 0:
            if progression.tower_active_spawn_at > now_ms:
                self.monsters.clear()
            else:
                with self.store.lock:
                    # The floor itself is rebuilt, so its timer restarts as well.
                    progression.tower_active_started_at = now_ms
                    progression.tower_active_spawn_at = 0
                    self.store.save()
                self._spawn_tower_level_monsters(progression.tower_active_level)
        self.pending_tower_hud_replay_attempts = self.TOWER_HUD_REPLAY_ATTEMPTS
        self.pending_tower_hud_replay_at = time.monotonic() + 1.5

    def _tick_tower_challenge(self) -> None:
        """Spawn a continued floor only after its persisted preparation countdown."""
        progression = self.store.state.progression
        now_ms = int(time.time() * 1000)
        if (
            self.character.map_id != self.TOWER_MAP_ID
            or progression.tower_active_level <= 0
            or progression.tower_active_spawn_at <= 0
            or progression.tower_active_spawn_at > now_ms
        ):
            return
        level = progression.tower_active_level
        with self.store.lock:
            progression.tower_active_spawn_at = 0
            progression.tower_active_started_at = now_ms
            self.store.save()
        self._spawn_tower_level_monsters(level)
        self._send_native_server_message(f"通天塔第 {level} 层挑战开始！", 16)
        self._send_tower_hud_state()

    def handle_tower_action(self, read_str: str) -> None:
        fields = self._request_fields(read_str, ClientOpcode.TOWER_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action in {0, 2}:
            self._send_tower_panel()
        elif action == 1 and len(fields) > 1:
            self._start_tower_challenge(self._safe_int(fields[1], 0))
        elif action == 3 and len(fields) > 1:
            self._claim_tower_milestone(self._safe_int(fields[1], 0))
        elif action == 4:
            self._send_tower_records()
        elif action == 5:
            self._leave_tower()
        elif action == 6:
            self._buy_tower_attempt()

    def _start_tower_challenge(self, level: int) -> None:
        self._refresh_tower_period()
        progression = self.store.state.progression
        expected = min(self.TOWER_MAX_LEVEL, progression.tower_max_level + 1)
        attempts_max = self.TOWER_FREE_ATTEMPTS + progression.tower_purchased_attempts
        continuing_run = bool(
            self.character.map_id == self.TOWER_MAP_ID
            and progression.tower_return_map_id > 0
        )
        prepare_seconds = (
            self.TOWER_CONTINUE_PREPARE_SECONDS if continuing_run else 0
        )
        now_ms = int(time.time() * 1000)
        if (
            self.character.level < 10
            or level != expected
            or progression.tower_active_level > 0
            or (
                not continuing_run
                and progression.tower_attempts_used >= attempts_max
            )
        ):
            self._send_dynamic_info("当前层数、挑战次数或角色状态不符合通天塔条件。")
            if self.character.map_id == self.TOWER_MAP_ID:
                self._send_tower_hud_state()
            else:
                self._send_tower_panel()
            return
        with self.store.lock:
            if not continuing_run:
                progression.tower_return_map_id = self.character.map_id
                progression.tower_return_x = self.x
                progression.tower_return_y = self.y
                progression.tower_attempts_used += 1
            progression.tower_active_level = level
            progression.tower_active_started_at = now_ms if not prepare_seconds else 0
            progression.tower_active_spawn_at = (
                now_ms + prepare_seconds * 1000 if prepare_seconds else 0
            )
            self.store.save()
        if self.copy_instance_id <= 0 and self.hub is not None:
            self.copy_instance_id = self.hub.allocate_copy_instance()
        if self.character.map_id != self.TOWER_MAP_ID:
            self._warp_to_map(self.TOWER_MAP_ID)
        if prepare_seconds:
            self._clear_copy_monsters()
            self._send_native_server_message(
                f"已进入第 {level} 层准备阶段，{prepare_seconds} 秒后怪物出现。",
                16,
            )
        else:
            self._spawn_tower_level_monsters(level)
        best_ms = int(progression.tower_records.get(str(level), 0))
        self.send_original_packet(
            ServerOpcode.TOWER_ACTION,
            struct.pack("<Biii", 1, level, best_ms, prepare_seconds),
        )

    def _check_tower_clear(self) -> None:
        progression = self.store.state.progression
        level = progression.tower_active_level
        if level <= 0 or self.character.map_id != self.TOWER_MAP_ID:
            return
        if progression.tower_active_spawn_at > 0 or progression.tower_active_started_at <= 0:
            return
        if any(monster.hp > 0 for monster in self.monsters.values()):
            return
        elapsed_ms = max(1, int(time.time() * 1000) - progression.tower_active_started_at)
        gold, zq, experience, _ = self._tower_level_rewards(level)
        with self.store.lock:
            previous = int(progression.tower_records.get(str(level), 0))
            best_ms = elapsed_ms if previous <= 0 else min(previous, elapsed_ms)
            progression.tower_records[str(level)] = best_ms
            progression.tower_max_level = max(progression.tower_max_level, level)
            progression.tower_active_level = 0
            progression.tower_active_started_at = 0
            progression.tower_active_spawn_at = 0
            self.store.state.money += gold
            self.character.zq = min(MAX_ZQ, self.character.zq + zq)
            self.store.save()
        self._grant_experience(experience, apply_item_effect=False)
        self._send_stats({StatType.MONEY: self.store.state.money, StatType.ZQ: self.character.zq})
        next_level = min(self.TOWER_MAX_LEVEL, level + 1)
        self.send_original_packet(
            ServerOpcode.TOWER_ACTION,
            struct.pack("<BiiiBi", 2, level, elapsed_ms, best_ms, int(level < self.TOWER_MAX_LEVEL), next_level),
        )
        self._send_native_server_message(
            "本层挑战成功！请选择继续挑战下一层，或退出通天塔。",
            16,
        )

    def _claim_tower_milestone(self, required_level: int) -> None:
        progression = self.store.state.progression
        reward = self.TOWER_MILESTONES.get(required_level)
        if (
            reward is None
            or progression.tower_max_level < required_level
            or required_level in progression.tower_claimed_milestones
            or not self._has_inventory_capacity([reward])
        ):
            self._send_dynamic_info("该通天塔里程碑暂不可领取。")
            return
        with self.store.lock:
            item, created = self._add_inventory_item(reward[0], reward[1], can_trade=False)
            self.store.state.money += required_level * 100_000
            self.character.zq = min(MAX_ZQ, self.character.zq + required_level * 100)
            progression.tower_claimed_milestones.append(required_level)
            self.store.save()
        self._send_inventory_add(item, 0) if created else self._send_inventory_update(item, 0)
        self._grant_experience(required_level * 10_000, apply_item_effect=False)
        self._send_stats({StatType.MONEY: self.store.state.money, StatType.ZQ: self.character.zq})
        self._send_tower_panel()

    def _send_tower_records(self) -> None:
        progression = self.store.state.progression
        mine = sorted((int(level), milliseconds) for level, milliseconds in progression.tower_records.items())
        global_records: dict[int, tuple[int, str]] = {}
        for _, _, name, state in self._tower_rank_rows():
            for raw_level, milliseconds in state.progression.tower_records.items():
                level = int(raw_level)
                if level not in global_records or milliseconds < global_records[level][0]:
                    global_records[level] = (milliseconds, name)
        body = bytearray(struct.pack("<Bi", 4, len(mine)))
        for level, milliseconds in mine:
            body.extend(struct.pack("<ii", level, milliseconds))
            body.extend(self._original_utf(f"第 {level} 层"))
        body.extend(struct.pack("<i", len(global_records)))
        for level, (milliseconds, holder) in sorted(global_records.items()):
            body.extend(struct.pack("<ii", level, milliseconds))
            body.extend(self._original_utf(f"第 {level} 层"))
            body.extend(self._original_utf(holder))
        self.send_original_packet(ServerOpcode.TOWER_ACTION, bytes(body))

    def _buy_tower_attempt(self) -> None:
        self._refresh_tower_period()
        progression = self.store.state.progression
        cost = 20 * (progression.tower_purchased_attempts + 1)
        if not self._has_active_vip() or progression.tower_purchased_attempts >= 3 or self.store.state.cash_money < cost:
            self._send_dynamic_info("VIP购买次数已达上限或元宝不足。")
            self._send_tower_panel()
            return
        with self.store.lock:
            self.store.state.cash_money -= cost
            progression.tower_purchased_attempts += 1
            self.store.save()
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        self._send_tower_panel()

    def _leave_tower(self) -> None:
        progression = self.store.state.progression
        return_map = progression.tower_return_map_id or 100_000_000
        if return_map == self.TOWER_MAP_ID:
            return_map = 100_000_000
        position = (
            (progression.tower_return_x, progression.tower_return_y)
            if progression.tower_return_map_id > 0
            and (progression.tower_return_x or progression.tower_return_y)
            else None
        )
        with self.store.lock:
            progression.tower_active_level = 0
            progression.tower_active_started_at = 0
            progression.tower_active_spawn_at = 0
            progression.tower_return_map_id = 0
            progression.tower_return_x = 0
            progression.tower_return_y = 0
            self.store.save()
        self.copy_instance_id = 0
        self.pending_tower_hud_replay_at = 0.0
        self.pending_tower_hud_replay_attempts = 0
        self.send_original_packet(ServerOpcode.TOWER_ACTION, b"\x03")
        self._warp_to_map(return_map, exact_position=position)

    def _ranking_value_for_state(
        self,
        state: SinglePlayerState,
        value_type: str,
    ) -> int:
        """Compute an offline character's ranking value from its saved authority."""
        character = state.character
        progression = state.progression
        completed_achievement_keys = {
            str(value)
            for value in (
                list(progression.claimed_achievements)
                + list(progression.notified_achievements)
                + list(progression.rewarded_achievements)
            )
        }
        achievement_points = sum(
            definition.point
            for tab_id in GAME_DATA_CATALOG.achievement_tab_ids
            for definition in GAME_DATA_CATALOG.achievement_definitions(tab_id)
            if f"{definition.tab_id}:{definition.index}"
            in completed_achievement_keys
        )
        insect_slots = {op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS}
        insect_rating = max(
            (
                item.strength_level
                for item in state.inventory.values()
                if item.slot in insect_slots
            ),
            default=0,
        )
        values = {
            "LEVEL": character.level,
            "MONEY": state.money + state.storage_money,
            "PET_WORTH": max(
                (self._pet_rank_value(pet) for pet in state.pets.values()),
                default=0,
            ),
            "LIAN_ZHAN": progression.lianzhan_best,
            "BOSS_WEEKLY": progression.boss_weekly_kills,
            "PVE": progression.pve_progress,
            "WU_GONG": progression.wu_gong_progress
            or sum(max(0, skill.level) for skill in state.skills.values()),
            "JING_MAI": max(0, progression.stages.get("\u516b\u95e8", 0)),
            "CHENG_JIU": achievement_points,
            "CRIME": max(0, character.crime),
            "AN_QI_XIULIAN": max(0, progression.stages.get("\u624b\u91cc\u5251", 1)),
            "XIE_LUN_YAN": max(0, progression.stages.get("\u5199\u8f6e\u773c", 1)),
            "SPIRIT": max(0, character.zq),
            "ROU_QUAN": max(0, progression.stages.get("\u67d4\u62f3", 1)),
            "LUN_HUI_YAN": max(0, progression.stages.get("\u8f6e\u773c", 1)),
            "KUN_CHONG": insect_rating,
            "FLOWER": progression.flower_sent,
            "LOCAL_PK": progression.local_pk_points,
            "FB_USETIMESHORT": progression.fb_use_time_short,
            "MENGMEI_PH": progression.flower_sent,
            "REBUG_CHARA": progression.flower_sent,
            "SHUAIGE_PH": progression.flower_sent,
            "JIEYIN_SYS": max(0, progression.stages.get("\u7ed3\u5370", 1)),
        }
        return max(0, int(values.get(value_type, 0)))

    def _ranking_title_ids(self) -> tuple[int, ...]:
        """Return every authored top-ten badge currently earned by this character."""
        states: dict[int, SinglePlayerState] = {}
        for _, summary in self.accounts.characters():
            character_id = self._safe_int(summary.get("id"), 0)
            if character_id <= 0 or character_id in states:
                continue
            online = (
                self.hub.session_for_character(character_id)
                if self.hub is not None
                else None
            )
            if online is not None:
                states[character_id] = online.store.state
                continue
            save_path = self.accounts.character_path(summary)
            if save_path.is_file():
                states[character_id] = SinglePlayerStore(save_path).state
        states[self.character.character_id] = self.store.state

        titles: list[int] = []
        for definition in GAME_DATA_CATALOG.paihang_definitions():
            value_type = str(definition["valueType"])
            if not definition["iconLink"]:
                continue
            if value_type in MANUAL_RANK_TYPES:
                if self.character.character_id in GM_STATE.rankings(value_type):
                    titles.append(int(definition["menuId"]))
                continue
            candidates: list[tuple[int, int]] = []
            for character_id, state in states.items():
                character = state.character
                if value_type == "MENGMEI_PH" and character.gender != 1:
                    continue
                if value_type == "SHUAIGE_PH" and character.gender != 0:
                    continue
                value = self._ranking_value_for_state(state, value_type)
                requirement_type = str(definition["requiredType"])
                requirement_value = int(definition["requiredValue"])
                requirement_actual = (
                    character.level
                    if requirement_type == "LEVEL"
                    else self._ranking_value_for_state(state, requirement_type)
                )
                if value <= 0 or requirement_actual < requirement_value:
                    continue
                candidates.append((character_id, value))
            if value_type == "FB_USETIMESHORT":
                candidates.sort(key=lambda row: (row[1], row[0]))
            else:
                candidates.sort(key=lambda row: (-row[1], row[0]))
            if any(
                character_id == self.character.character_id
                for character_id, _ in candidates[:10]
            ):
                titles.append(int(definition["menuId"]))
        return tuple(dict.fromkeys(titles))

    def _ranking_title_payload(self) -> str:
        """Encode this session's own top-ten badges as a `1346:0` text frame.

        Split out of ``_send_ranking_title_update`` so the visibility handshake can
        replay it for a *foreign* player without sending it to that player.
        """
        titles = self._ranking_title_ids()
        return (
            f"{op(ServerOpcode.PAI_HANG)}:0:{self.character.character_id}:"
            f"{len(titles)}:{'@'.join(str(value) for value in titles) or '-'}"
        )

    def _send_ranking_title_update(self, *, visible: bool = False) -> None:
        """Apply the current top-ten badges to self and optionally nearby players."""
        payload = self._ranking_title_payload()
        if visible:
            self._send_visible(payload)
        else:
            self.send_text(payload)

    def _ranking_value(self, tab_id: int) -> int:
        """Compute every visible PaiHangBang tab from authoritative local save data."""
        progression = self.store.state.progression
        achievement_points = sum(
            definition.point for definition in self._gained_achievement_definitions()
        )
        insect_rating = max(
            (
                item.strength_level
                for item in self.store.state.inventory.values()
                if item.slot in {op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS}
            ),
            default=0,
        )
        # Menu ids are the numeric PaiHangBang keys. Value types remain the
        # authoritative semantic contract between GameData and local save data.
        values = {
            "LEVEL": self.character.level,
            "MONEY": self.store.state.money + self.store.state.storage_money,
            "PET_WORTH": max(
                (self._pet_rank_value(pet) for pet in self.store.state.pets.values()),
                default=0,
            ),
            "LIAN_ZHAN": progression.lianzhan_best,
            "BOSS_WEEKLY": progression.boss_weekly_kills,
            "PVE": progression.pve_progress,
            "WU_GONG": progression.wu_gong_progress
            or sum(max(0, skill.level) for skill in self.store.state.skills.values()),
            "JING_MAI": max(0, progression.stages.get("八门", 0)),
            "CHENG_JIU": achievement_points,
            "CRIME": max(0, self.character.crime),
            "AN_QI_XIULIAN": max(0, progression.stages.get("手里剑", 1)),
            "XIE_LUN_YAN": max(0, progression.stages.get("写轮眼", 1)),
            "SPIRIT": max(0, self.character.zq),
            "ROU_QUAN": max(0, progression.stages.get("柔拳", 1)),
            "LUN_HUI_YAN": max(0, progression.stages.get("轮眼", 1)),
            "KUN_CHONG": insect_rating,
            "FLOWER": progression.flower_sent,
            "LOCAL_PK": progression.local_pk_points,
            "FB_USETIMESHORT": progression.fb_use_time_short,
            # These three lists are identity views, not numeric competitions.
            "MENGMEI_PH": max(0, self.character.character_id),
            "REBUG_CHARA": max(0, self.character.character_id),
            "SHUAIGE_PH": max(0, self.character.character_id),
            "JIEYIN_SYS": max(0, progression.stages.get("结印", 1)),
        }
        rank_definition = next(
            (
                definition
                for definition in GAME_DATA_CATALOG.paihang_definitions()
                if definition["menuId"] == tab_id
            ),
            None,
        )
        if rank_definition is None:
            return 0
        return max(0, int(values.get(rank_definition["valueType"], 0)))

    def _refresh_arena_daily(self) -> None:
        progression = self.store.state.progression
        day_key = self._activity_day_key()
        if progression.arena_day_key == day_key:
            return
        free_count = max(
            0,
            self._safe_int(
                GAME_DATA_CATALOG.arena_common().get("freePkCount"),
                15,
            ),
        )
        with self.store.lock:
            progression.arena_day_key = day_key
            progression.arena_used_count = 0
            progression.arena_max_count = free_count
            progression.arena_cooldown_until = 0
            self.store.save()

    def _arena_map_id(self) -> int:
        common = GAME_DATA_CATALOG.arena_common()
        if isinstance(common, dict):
            return self._safe_int(common.get("mapid"), 503_000_000)
        return 503_000_000

    def _arena_combat_skills(
        self,
        state: Any,
        online: FakeFlashSession | None = None,
    ) -> tuple[tuple[int, int], ...]:
        """Snapshot learned combat ninjutsu that the arena AI may actually use."""
        skills: list[tuple[int, int]] = []
        for skill_id, skill_state in sorted(state.skills.items()):
            if (
                skill_state.level <= 0
                or not self._is_ai_combat_ninjutsu(skill_id)
                or GAME_DATA_CATALOG.get_skill_definition(skill_id) is None
            ):
                continue
            level = (
                online._effective_skill_level(skill_state)
                if online is not None
                else max(1, skill_state.level)
            )
            skills.append((skill_id, level))
        return tuple(skills)

    def _arena_persisted_appearance(
        self,
        state: SinglePlayerState,
    ) -> tuple[int, int, tuple[tuple[int, int], ...], tuple[int, ...]]:
        """Resolve an offline opponent's current visible equipment without mutating its save."""
        character = state.character
        face = character.face
        now = int(time.time())
        for item_id, expires_at in state.active_item_effects.items():
            if expires_at <= now:
                continue
            definition = GAME_DATA_CATALOG.get_item_definition(item_id)
            if definition is None or definition.use_type.lower() != "bianshen":
                continue
            effect_face = self._safe_int(definition.parameters.get("face"), 0)
            if effect_face > 0:
                face = effect_face
                break
        else:
            transform_item = state.inventory.get(op(EquipmentPosition.TRANSFORM))
            transform_definition = (
                GAME_DATA_CATALOG.get_equipment_definition(transform_item.item_id)
                if transform_item is not None
                else None
            )
            if (
                transform_definition is not None
                and transform_definition.position == EquipmentPosition.TRANSFORM
                and transform_definition.face > 0
            ):
                face = transform_definition.face
        ling_item = state.inventory.get(op(EquipmentPosition.LING_QI))
        kusanagi = state.inventory.get(op(EquipmentPosition.NINJA_TOOL_SWORD))
        sharingan_stage = max(
            0,
            int(state.progression.stages.get("写轮眼", 0)),
        )
        if (
            character.ling_face == KUSANAGI_SHARINGAN_FACE_ID
            and kusanagi is not None
            and kusanagi.item_id == KUSANAGI_SWORD_ITEM_ID
            and sharingan_stage >= KUSANAGI_SHARINGAN_REQUIRED_STAGE
        ):
            ling_face = KUSANAGI_SHARINGAN_FACE_ID
        elif character.ling_face == KUSANAGI_SHARINGAN_FACE_ID:
            ling_face = 0
        else:
            ling_face = (
                max(0, int(character.ling_face))
                if ling_item is not None
                and ling_item.item_id == op(ItemId.OPENED_TOTSUKA_BLADE)
                else 0
            )
        equipped_look = tuple(
            (item.slot, item.item_id)
            for item in sorted(state.inventory.values(), key=lambda value: value.slot)
            if item.slot < 0
            and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
        )
        shenqi_ids = tuple(
            sorted(
                {
                    int(item.item_id)
                    for item in state.inventory.values()
                    if item.slot
                    in {
                        op(EquipmentPosition.NINJA_TOOL_SWORD),
                        op(EquipmentPosition.NINJA_TOOL_MIRROR),
                    }
                    and (
                        definition := GAME_DATA_CATALOG.get_item_definition(
                            item.item_id
                        )
                    )
                    is not None
                    and definition.section == "ShenQi"
                }
            )
        )
        return face, ling_face, equipped_look, shenqi_ids

    def _arena_snapshot_for_character(
        self,
        character_id: int,
    ) -> ArenaOpponentSnapshot | None:
        if character_id <= 0 or character_id == self.character.character_id:
            return None
        online = (
            self.hub.session_for_character(character_id)
            if self.hub is not None
            else None
        )
        if online is not None:
            state = online.store.state
            character = state.character
            return ArenaOpponentSnapshot(
                character_id=character.character_id,
                name=character.name,
                job=character.job,
                gender=character.gender,
                face=online._current_character_face(),
                hair=character.hair,
                level=character.level,
                rank=state.progression.arena_rank,
                attack=online._current_attack(),
                defence=online._current_defence(),
                dexterity=max(0, character.ap_dex),
                critical=online._current_critical(),
                attack_speed=online._current_attack_speed(),
                walk_speed=online._current_walk_speed(),
                max_hp=online._current_max_hp(),
                hp=online._current_max_hp(),
                save_path=online.store.path,
                # Arena fights use an isolated character snapshot. The target's
                # live session can remain in another battle without being moved
                # or otherwise affected by this challenge.
                in_battle=False,
                skills=self._arena_combat_skills(state, online),
                skin_color=character.skin_color,
                ling_face=online._current_ling_face(),
                ling_color=character.ling_color,
                equipped_look=tuple(
                    (item.slot, item.item_id)
                    for item in sorted(
                        state.inventory.values(), key=lambda value: value.slot
                    )
                    if item.slot < 0
                    and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
                ),
                shenqi_ids=tuple(online._equipped_shenqi_ids()),
            )
        owner = self.accounts.character_owner(character_id)
        if owner is None:
            return None
        _, summary = owner
        save_path = self.accounts.character_path(summary)
        if not save_path.is_file():
            return None
        persisted_store = SinglePlayerStore(save_path)
        state = persisted_store.state
        character = state.character
        face, ling_face, equipped_look, shenqi_ids = (
            self._arena_persisted_appearance(state)
        )
        attack = max(1, max(0, character.ap_atk) // 5 * 8)
        defence = max(0, max(0, character.ap_def) // 5 * 10)
        critical = max(0, max(0, character.ap_dex) // 5 * 4)
        max_hp = max(
            1,
            character.max_hp + max(0, character.ap_phy) // 5 * 40,
        )
        return ArenaOpponentSnapshot(
            character_id=character.character_id,
            name=character.name,
            job=character.job,
            gender=character.gender,
            face=face,
            hair=character.hair,
            level=character.level,
            rank=state.progression.arena_rank,
            attack=attack,
            defence=defence,
            dexterity=max(0, character.ap_dex),
            critical=critical,
            attack_speed=160,
            walk_speed=100,
            max_hp=max_hp,
            hp=max_hp,
            save_path=save_path,
            skills=self._arena_combat_skills(state),
            skin_color=character.skin_color,
            ling_face=ling_face,
            ling_color=character.ling_color,
            equipped_look=equipped_look,
            shenqi_ids=shenqi_ids,
        )

    def _arena_snapshots(self) -> list[ArenaOpponentSnapshot]:
        required_level = self._safe_int(
            GAME_DATA_CATALOG.arena_common().get("reqLevel"),
            45,
        )
        rows: list[ArenaOpponentSnapshot] = []
        seen: set[int] = set()
        for _, summary in self.accounts.characters():
            character_id = self._safe_int(summary.get("id"), 0)
            if character_id in seen:
                continue
            seen.add(character_id)
            snapshot = self._arena_snapshot_for_character(character_id)
            if snapshot is not None and snapshot.level >= required_level:
                rows.append(snapshot)
        return sorted(rows, key=lambda value: (value.rank, value.character_id))

    @staticmethod
    def _arena_candidate_row(snapshot: ArenaOpponentSnapshot) -> str:
        return "&".join(
            str(value)
            for value in (
                snapshot.character_id,
                snapshot.rank,
                snapshot.face,
                snapshot.level,
                snapshot.name,
                int(snapshot.in_battle),
                snapshot.attack,
                snapshot.defence,
                snapshot.critical,
                snapshot.dexterity,
                snapshot.attack_speed,
                snapshot.walk_speed,
            )
        )

    def _arena_candidates(self) -> list[ArenaOpponentSnapshot]:
        own_rank = self.store.state.progression.arena_rank
        snapshots = self._arena_snapshots()
        return sorted(
            snapshots,
            key=lambda value: (
                abs(value.rank - own_rank),
                value.rank,
                value.character_id,
            ),
        )[:5]

    @staticmethod
    def _arena_report_row(report: dict[str, Any]) -> str:
        return "&".join(
            str(value)
            for value in (
                int(report.get("challenger") or 0),
                int(report.get("winnerId") or 0),
                str(report.get("winnerName") or ""),
                int(report.get("loserId") or 0),
                str(report.get("loserName") or ""),
                int(report.get("timeStamp") or 0),
                int(report.get("timeIntv") or 0),
                int(report.get("resultPkLevel") or 1000),
            )
        )

    def _send_arena_rank_reward_status(self) -> None:
        """Keep the minimap arena-prize button in sync without opening the panel."""
        self._refresh_arena_daily()
        progression = self.store.state.progression
        reward_state = (
            2
            if progression.arena_rank_reward_day_key == self._activity_day_key()
            else (
                1
                if progression.arena_rank
                in GAME_DATA_CATALOG.arena_rank_prizes()
                else 0
            )
        )
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:11:"
            f"{progression.arena_rank}:{reward_state}"
        )

    def _send_arena_panel(self) -> None:
        self._refresh_arena_daily()
        progression = self.store.state.progression
        cooldown = max(0, progression.arena_cooldown_until - int(time.time()))
        candidates = "@".join(
            self._arena_candidate_row(value) for value in self._arena_candidates()
        )
        reports = "@".join(
            self._arena_report_row(value)
            for value in reversed(progression.arena_reports[-5:])
        )
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:0:"
            f"{progression.arena_used_count}:{progression.arena_max_count}:"
            f"{cooldown}:{progression.arena_win_streak}:"
            f"{self._seconds_until_tomorrow()}:{progression.arena_rank}:"
            f"{candidates or '-'}:{reports or '-'}"
        )
        self._send_arena_rank_reward_status()

    def _send_arena_pk_info(self) -> None:
        progression = self.store.state.progression
        cooldown = max(0, progression.arena_cooldown_until - int(time.time()))
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:4:"
            f"{progression.arena_used_count}:{progression.arena_max_count}:"
            f"{cooldown}:{progression.arena_win_streak}:"
            f"{self._seconds_until_tomorrow()}"
        )

    def _send_arena_candidates(self) -> None:
        rows = "@".join(
            self._arena_candidate_row(value) for value in self._arena_candidates()
        )
        self.send_text(f"{op(ServerOpcode.PK_ACTION)}:2:{rows or '-'}")

    def _send_arena_reports(self) -> None:
        rows = "@".join(
            self._arena_report_row(value)
            for value in reversed(
                self.store.state.progression.arena_reports[-5:]
            )
        )
        self.send_text(f"{op(ServerOpcode.PK_ACTION)}:3:{rows or '-'}")

    def _send_arena_heroes(self) -> None:
        rows = [
            (
                self.store.state.progression.arena_rank,
                self.character.character_id,
                self.character.level,
                self.character.name,
                0,
            )
        ]
        rows.extend(
            (value.rank, value.character_id, value.level, value.name, 0)
            for value in self._arena_snapshots()
        )
        unique: dict[int, tuple[int, int, int, str, int]] = {}
        for row in sorted(rows, key=lambda value: (value[0], value[1])):
            unique.setdefault(row[1], row)
        payload = "@".join(
            "&".join(str(value) for value in row)
            for row in list(unique.values())[:100]
        )
        self.send_text(f"{op(ServerOpcode.PK_ACTION)}:9:{payload or '-'}")

    def _arena_clear_cost(self) -> int:
        progression = self.store.state.progression
        remaining = max(
            0,
            progression.arena_cooldown_until - int(time.time()),
        )
        per_minute = max(
            0,
            self._safe_int(
                GAME_DATA_CATALOG.arena_common().get("killCDPerMinuteNeed"),
                1,
            ),
        )
        return ((remaining + 59) // 60) * per_minute

    def _clear_arena_cooldown(self) -> bool:
        self._refresh_arena_daily()
        cost = self._arena_clear_cost()
        if cost > self.store.state.cash_money:
            self._send_arena_pk_info()
            return False
        with self.store.lock:
            self.store.state.cash_money -= cost
            self.store.state.progression.arena_cooldown_until = 0
            self.store.save()
        self.handle_cash_money("")
        self._send_arena_pk_info()
        return True

    def _buy_arena_attempt(self) -> None:
        self._refresh_arena_daily()
        progression = self.store.state.progression
        common = GAME_DATA_CATALOG.arena_common()
        free_count = max(0, self._safe_int(common.get("freePkCount"), 15))
        unit_cost = max(0, self._safe_int(common.get("addPkCountNeed"), 2))
        cost = max(1, progression.arena_max_count - free_count + 1) * unit_cost
        if not self._has_active_vip() or cost > self.store.state.cash_money:
            self._send_arena_pk_info()
            return
        with self.store.lock:
            self.store.state.cash_money -= cost
            progression.arena_max_count += 1
            self.store.save()
        self.handle_cash_money("")
        self._send_arena_pk_info()

    def _start_arena_challenge(
        self,
        target_id: int,
        battle_type: int,
        *,
        clear_cooldown: bool,
    ) -> None:
        self._refresh_arena_daily()
        progression = self.store.state.progression
        snapshot = self._arena_snapshot_for_character(target_id)
        if battle_type == 1:
            report = next(
                (
                    value
                    for value in reversed(progression.arena_reports)
                    if target_id
                    in (
                        int(value.get("winnerId") or 0),
                        int(value.get("loserId") or 0),
                    )
                ),
                None,
            )
            if report is not None:
                self.send_text(
                    f"{op(ServerOpcode.PK_ACTION)}:10:"
                    f"{self._arena_report_row(report).replace('&', ':')}"
                )
            return
        common = GAME_DATA_CATALOG.arena_common()
        required_level = self._safe_int(common.get("reqLevel"), 45)
        if clear_cooldown and not self._clear_arena_cooldown():
            return
        if (
            snapshot is None
            or snapshot.level < required_level
            or self.character.level < required_level
            or progression.arena_used_count >= progression.arena_max_count
            or progression.arena_cooldown_until > int(time.time())
            or self.arena_opponent is not None
            or self.active_copy_id is not None
            or self.active_pve_level
            or self.local_pk_opponent_id
            or self.local_pk_return_at
            or self.muye_battle_team in (1, 2)
            or self.store.state.progression.tower_active_level > 0
            or self._boss_teleport_lock_remaining() > 0
        ):
            self._send_arena_panel()
            return
        map_id = self._safe_int(common.get("mapid"), 503_000_000)
        if GAME_DATA_CATALOG.get_map(map_id) is None:
            self._send_arena_panel()
            return
        with self.store.lock:
            progression.arena_used_count += 1
            progression.arena_return_map_id = self.character.map_id
            progression.arena_return_x = self.x
            progression.arena_return_y = self.y
            self.store.save()
        self.arena_opponent = snapshot
        # The authored arena map (503000000) walks on the y=540 foothold that spans
        # x=389..1589, and the map's VR bottom is only 767.  The two positions used to
        # be hardcoded at y=862, i.e. below every foothold and outside the map, so the
        # client dropped the fighter under the world and he could not move (2026-10-24).
        # Project both onto real ground with the same helper every other spawn in this
        # server already uses (MapDefinition.ground_position; see the birth-point and
        # monster-landing callers) instead of inventing a second rule.
        arena_map = GAME_DATA_CATALOG.get_map(map_id)
        player_ground = (
            arena_map.ground_position(450, 862)
            if arena_map is not None
            else (450, 862, 0)
        )
        opponent_ground = (
            arena_map.ground_position(1450, 862)
            if arena_map is not None
            else (1450, 862, 0)
        )
        snapshot.x = opponent_ground[0]
        snapshot.y = opponent_ground[1]
        self.arena_return_map_id = self.character.map_id
        self.arena_return_position = (self.x, self.y)
        self.arena_started_at = time.monotonic() + self.ARENA_COUNTDOWN_SECONDS
        self.arena_deadline = self.arena_started_at + self.ARENA_BATTLE_SECONDS
        self.arena_next_counterattack_at = self.arena_started_at + 2
        self.arena_next_move_at = self.arena_started_at
        self.arena_skill_cursor = 0
        if self.hub is not None:
            self.copy_instance_id = self.hub.allocate_copy_instance()
        else:
            self.copy_instance_id = max(1, target_id)
        self._warp_to_map(map_id, exact_position=(player_ground[0], player_ground[1]))
        arena_object_id = self.ARENA_MONSTER_OBJECT_ID_BASE + (
            snapshot.character_id % 500_000_000
        )
        while arena_object_id in self.monsters:
            arena_object_id += 1
        arena_foothold = 0
        if self.current_map is not None:
            floor = self.current_map.foothold_below(snapshot.x, snapshot.y)
            if floor is not None:
                arena_foothold = floor.foothold_id
        self.arena_monster = MonsterState(
            object_id=arena_object_id,
            template_id=self.WORLD_BOSS_TEMPLATE_ID,
            x=snapshot.x,
            y=snapshot.y,
            foothold=arena_foothold,
            first_attack=1,
            max_hp=snapshot.max_hp,
            hp=snapshot.max_hp,
            experience=0,
            spawn_x=snapshot.x,
            spawn_y=snapshot.y,
            spawn_foothold=arena_foothold,
            base_max_hp=snapshot.max_hp,
            base_experience=0,
            respawn_seconds=float("inf"),
            patrol_left=snapshot.x - 400,
            patrol_right=snapshot.x + 400,
        )
        self.monsters[arena_object_id] = self.arena_monster
        self.send_text(
            self._arena_player_monster_spawn_payload(
                snapshot,
                self.arena_monster,
            )
        )
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:5:{self.ARENA_BATTLE_SECONDS}"
        )
        self._send_arena_pk_info()

    def _damage_arena_opponent(self, skill_id: int = 0) -> None:
        opponent = self.arena_opponent
        actor = self.arena_monster
        if (
            opponent is None
            or actor is None
            or time.monotonic() < self.arena_started_at
            or actor.hp <= 0
        ):
            return
        damage = max(
            1,
            round(
                self._current_attack()
                * self.MONSTER_DAMAGE_REDUCTION_BASE
                / (
                    self.MONSTER_DAMAGE_REDUCTION_BASE
                    + max(0, opponent.defence)
                )
            ),
        )
        damage = min(damage, actor.hp)
        actor.hp -= damage
        opponent.hp = actor.hp
        self.send_text(
            f"{op(ServerOpcode.DAMAGE_MONSTER)}:{actor.object_id}:{damage}"
        )
        self.send_text(
            f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{actor.object_id}:"
            f"{self._monster_hp_percent(actor)}"
        )
        self._mark_combat()
        if actor.hp <= 0:
            self._handle_monster_killed(actor)

    def _tick_arena(self) -> None:
        now = time.monotonic()
        if self.arena_return_at and now >= self.arena_return_at:
            return_map_id = self.arena_return_map_id or DEFAULT_MAP_ID
            return_position = self.arena_return_position
            self.arena_return_at = 0.0
            self.arena_return_map_id = None
            self.arena_return_position = None
            self.copy_instance_id = 0
            with self.store.lock:
                progression = self.store.state.progression
                progression.arena_return_map_id = 0
                progression.arena_return_x = 0
                progression.arena_return_y = 0
                self.store.save()
            self._warp_to_map(return_map_id, exact_position=return_position)
            return
        opponent = self.arena_opponent
        actor = self.arena_monster
        if opponent is None or actor is None or now < self.arena_started_at:
            return
        if now >= self.arena_deadline:
            self._finish_arena_battle(won=False)
            return
        distance_x = self.x - actor.x
        distance_y = self.y - actor.y
        distance = math.hypot(distance_x, distance_y)
        if distance > 210:
            if now < self.arena_next_move_at:
                return
            self.arena_next_move_at = now + 0.25
            step = min(
                max(35.0, max(100, opponent.walk_speed) * 0.35),
                distance - 190,
            )
            next_x = self._short_coordinate(
                actor.x + distance_x * step / max(1.0, distance)
            )
            next_y = self._short_coordinate(
                actor.y + distance_y * step / max(1.0, distance)
            )
            self._broadcast_server_monster_move(
                actor,
                next_x,
                next_y,
                250,
                now,
            )
            opponent.x = actor.x
            opponent.y = actor.y
            return
        if now < self.arena_next_counterattack_at:
            return
        attack_interval = max(
            0.65,
            2.0 * 160 / max(80, opponent.attack_speed),
        )
        self.arena_next_counterattack_at = now + attack_interval
        skill_id = 0
        skill_level = 1
        damage_percent = 100.0
        if opponent.skills:
            skill_id, skill_level = opponent.skills[
                self.arena_skill_cursor % len(opponent.skills)
            ]
            self.arena_skill_cursor += 1
            definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
            if definition is not None:
                damage_percent = max(
                    0.0,
                    definition.damage_percent(skill_level),
                )
        direction = 0 if self.x >= actor.x else 1
        actor.facing_right = direction == 0
        attack_action = 12
        if self.wire_mode == "original":
            body = bytearray(b"\x01")
            body.extend(
                struct.pack(
                    "<iBb5i",
                    actor.object_id,
                    attack_action,
                    direction,
                    skill_id,
                    skill_level,
                    actor.x,
                    actor.y,
                    1,
                )
            )
            body.extend(
                struct.pack("<ii", self.character.character_id, 0)
            )
            body.extend(build_original_object_buffer(None))
            self.send_original_packet(ServerOpcode.MOVE_MONSTER, bytes(body))
        else:
            self._broadcast_server_monster_action(actor, attack_action, now)
        damage = max(
            1,
            round(
                opponent.attack
                * damage_percent
                / 100.0
                * self.MONSTER_DAMAGE_REDUCTION_BASE
                / (
                    self.MONSTER_DAMAGE_REDUCTION_BASE
                    + max(0, self._current_defence())
                )
            ),
        )
        damage = min(damage, self.character.hp)
        with self.store.lock:
            self.character.hp -= damage
        self._schedule_combat_save()
        self.send_text(
            f"{op(ServerOpcode.DAMAGE_PLAYER)}:{self.character.character_id}:"
            f"{skill_id}:false:{damage}:{attack_action}:"
            f"{actor.object_id}:0:0"
        )
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
            f"{self._current_max_hp()}:{self.character.hp}"
        )
        self._send_stats({StatType.HP: self.character.hp})
        self._mark_combat()
        if self.character.hp <= 0:
            self._finish_arena_battle(won=False)

    def _finish_arena_battle(self, *, won: bool) -> None:
        opponent = self.arena_opponent
        if opponent is None:
            return
        arena_actor = self.arena_monster
        common = GAME_DATA_CATALOG.arena_common()
        raw_reward = common.get("prizeWin" if won else "prizeLose")
        reward = raw_reward if isinstance(raw_reward, dict) else {}
        coin = max(0, self._safe_int(reward.get("jingbi"), 0))
        yueli = max(0, self._safe_int(reward.get("yueli"), 0))
        progression = self.store.state.progression
        old_rank = progression.arena_rank
        result_rank = old_rank
        online_target = (
            self.hub.session_for_character(opponent.character_id)
            if self.hub is not None
            else None
        )
        target_store = (
            online_target.store
            if online_target is not None
            else (
                SinglePlayerStore(opponent.save_path)
                if opponent.save_path.is_file()
                else None
            )
        )
        if won and opponent.rank < old_rank:
            result_rank = opponent.rank
        battle_seconds = max(
            0,
            int(time.monotonic() - self.arena_started_at),
        )
        report = {
            "challenger": self.character.character_id,
            "winnerId": (
                self.character.character_id if won else opponent.character_id
            ),
            "winnerName": self.character.name if won else opponent.name,
            "loserId": opponent.character_id if won else self.character.character_id,
            "loserName": opponent.name if won else self.character.name,
            "timeStamp": int(time.time()),
            "timeIntv": battle_seconds,
            "resultPkLevel": result_rank,
        }
        with self.store.lock:
            progression.arena_rank = result_rank
            progression.arena_win_streak = (
                progression.arena_win_streak + 1 if won else 0
            )
            progression.arena_cooldown_until = (
                int(time.time()) + self.ARENA_COOLDOWN_SECONDS
            )
            progression.pve_points += yueli
            self.store.state.money += coin
            progression.arena_reports.append(report)
            progression.arena_reports = progression.arena_reports[-5:]
            self.character.hp = self._current_max_hp()
            self.character.mp = self._current_max_mp()
            self.store.save()
        if target_store is not None:
            with target_store.lock:
                target_progression = target_store.state.progression
                if won and opponent.rank < old_rank:
                    target_progression.arena_rank = old_rank
                target_progression.arena_reports.append(report)
                target_progression.arena_reports = target_progression.arena_reports[-5:]
                target_store.save()
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:7:{1 if won else 0}:{yueli}"
        )
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:6:{self.ARENA_RETURN_DELAY_SECONDS}"
        )
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:1:{progression.arena_rank}"
        )
        self._send_arena_pk_info()
        self._send_arena_reports()
        self._send_stats(
            {
                StatType.HP: self.character.hp,
                StatType.MP: self.character.mp,
                StatType.MONEY: self.store.state.money,
            }
        )
        if arena_actor is not None:
            if arena_actor.hp > 0:
                self.send_text(
                    f"{op(ServerOpcode.KILL_MONSTER)}:{arena_actor.object_id}:"
                    f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
                )
            self.monsters.pop(arena_actor.object_id, None)
            self.pending_monster_hits.pop(arena_actor.object_id, None)
            self.monster_motion_signatures.pop(arena_actor.object_id, None)
        else:
            self.send_text(
                f"{op(ServerOpcode.REMOVE_PLAYER_FROM_MAP)}:"
                f"{opponent.character_id}"
            )
        self.send_text(self._pvp_mode_payload())
        if online_target is not None:
            online_target.send_text(
                f"{op(ServerOpcode.PK_ACTION)}:10:"
                f"{self._arena_report_row(report).replace('&', ':')}"
            )
        self._advance_activity(7)
        self.arena_opponent = None
        self.arena_monster = None
        self.arena_started_at = 0.0
        self.arena_deadline = 0.0
        self.arena_next_counterattack_at = 0.0
        self.arena_next_move_at = 0.0
        self.arena_skill_cursor = 0
        self.arena_return_at = time.monotonic() + self.ARENA_RETURN_DELAY_SECONDS

    def _claim_arena_rank_prize(self) -> None:
        self._refresh_arena_daily()
        progression = self.store.state.progression
        day_key = self._activity_day_key()
        prize = GAME_DATA_CATALOG.arena_rank_prizes().get(
            progression.arena_rank
        )
        if (
            prize is None
            or progression.arena_rank_reward_day_key == day_key
        ):
            self.send_text(
                f"{op(ServerOpcode.PK_ACTION)}:11:"
                f"{progression.arena_rank}:"
                f"{2 if progression.arena_rank_reward_day_key == day_key else 0}"
            )
            return
        coin, yueli = prize
        with self.store.lock:
            self.store.state.money += coin
            progression.pve_points += yueli
            progression.arena_rank_reward_day_key = day_key
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:8:"
            f"{progression.arena_rank}:{yueli}"
        )
        self.send_text(
            f"{op(ServerOpcode.PK_ACTION)}:11:"
            f"{progression.arena_rank}:2"
        )
        if coin:
            self._send_stats({StatType.MONEY: self.store.state.money})

    def handle_muye_battle(self, read_str: str) -> None:
        """Run Wood Leaf Battle entry, teams, standings, exit, and honor exchange."""
        fields = self._request_fields(read_str, ClientOpcode.MUYE_BATTLE)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._enter_muye_battle()
            return
        if action == 1:
            self._send_muye_battle_panel()
            return
        if action == 2:
            self._leave_muye_battle()
            return
        if action == 3:
            item_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            quantity = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
            self._redeem_muye_battle_reward(item_id, quantity)

    def _muye_battle_participants(self) -> list[FakeFlashSession]:
        if self.hub is None:
            return [self] if self.muye_battle_team in (1, 2) else []
        return self.hub.muye_battle_sessions()

    @staticmethod
    def _muye_battle_title(combo: int) -> int:
        if combo >= 10:
            return 4
        if combo >= 8:
            return 3
        if combo >= 5:
            return 2
        if combo >= 3:
            return 1
        return 0

    @staticmethod
    def _muye_player_row(session: FakeFlashSession, separator: str = "&") -> str:
        return separator.join(
            str(value)
            for value in (
                session.character.character_id,
                session.character.name,
                session.muye_battle_points,
                session.muye_battle_team,
                session._muye_battle_title(session.muye_battle_combo),
            )
        )

    def _send_muye_battle_panel(self) -> None:
        participants = self._muye_battle_participants()
        team_counts = {
            team: sum(1 for participant in participants if participant.muye_battle_team == team)
            for team in (1, 2)
        }
        team_points = {
            team: sum(
                participant.muye_battle_points
                for participant in participants
                if participant.muye_battle_team == team
            )
            for team in (1, 2)
        }
        personal_points = (
            self.muye_battle_points
            if self.muye_battle_team in (1, 2)
            else self.character.fame
        )
        self.send_text(
            f"{op(ServerOpcode.MUYE_BATTLE)}:1:{team_counts[1]}:{team_counts[2]}:"
            f"{personal_points}:{team_points[1]}:{team_points[2]}"
        )

    def _enter_muye_battle(self) -> None:
        if self.muye_battle_team in (1, 2):
            self._send_muye_battle_roster()
            return
        raw = GAME_DATA_CATALOG.huodong_config("muye_battle")
        config = raw.get("0") if isinstance(raw.get("0"), dict) else {}
        active, remaining = self._activity_window_state(config)
        required_level = max(1, self._safe_int(config.get("reqLevel"), 45))
        required_channel = max(0, self._safe_int(config.get("channel"), 3))
        if self.character.level < required_level:
            self._send_native_server_message(
                f"进入木叶大战需要达到{required_level}级。", 16
            )
            return
        if required_channel and self.line_id != required_channel:
            self._send_native_server_message(
                f"木叶大战只在{required_channel}线开放。", 16
            )
            return
        if not active:
            self._send_native_server_message(
                f"木叶大战尚未开放，距离下次开启还有{remaining}秒。", 16
            )
            return
        if self.hub is None:
            participants: list[FakeFlashSession] = []
        else:
            participants = self.hub.muye_battle_sessions()
        team_counts = {
            team: sum(1 for participant in participants if participant.muye_battle_team == team)
            for team in (1, 2)
        }
        self.muye_battle_team = 1 if team_counts[1] <= team_counts[2] else 2
        self.muye_battle_points = 0
        self.muye_battle_kills = 0
        self.muye_battle_combo = 0
        self.muye_battle_best_combo = 0
        self.muye_battle_return_map_id = self.character.map_id
        self.muye_battle_return_position = (self.x, self.y)
        if self.hub is not None:
            with self.hub.lock:
                if self.hub.muye_battle_started_at <= 0:
                    self.hub.muye_battle_started_at = time.monotonic()
        spawn_portal = "3" if self.muye_battle_team == 1 else "0"
        self._warp_to_map(507_000_000, spawn_portal)
        participants = self._muye_battle_participants()
        enter_payload = (
            f"{op(ServerOpcode.MUYE_BATTLE)}:2:"
            f"{self._muye_player_row(self, ':')}"
        )
        for participant in participants:
            if participant is not self:
                participant.send_text(enter_payload)
        self._send_muye_battle_roster()

    def _send_muye_battle_roster(self) -> None:
        participants = sorted(
            self._muye_battle_participants(),
            key=lambda participant: (
                -participant.muye_battle_points,
                participant.character.character_id,
            ),
        )
        rows = "@".join(self._muye_player_row(participant) for participant in participants)
        self.send_text(f"{op(ServerOpcode.MUYE_BATTLE)}:3:{rows or '-'}")
        self.send_text(
            f"{op(ServerOpcode.MUYE_BATTLE)}:4:{self.muye_battle_kills}:"
            f"{self.muye_battle_points}:{self.muye_battle_combo}"
        )
        remaining = 30 * 60
        if self.hub is not None and self.hub.muye_battle_started_at > 0:
            remaining = max(
                0,
                int(
                    self.hub.muye_battle_duration
                    - (time.monotonic() - self.hub.muye_battle_started_at)
                ),
            )
        self.send_text(f"{op(ServerOpcode.MUYE_BATTLE)}:9:{remaining}")
        self._broadcast_muye_battle_top_ranker(participants)

    def _broadcast_muye_battle_top_ranker(
        self,
        participants: list[FakeFlashSession] | None = None,
    ) -> None:
        participants = participants or self._muye_battle_participants()
        top_id = (
            max(
                participants,
                key=lambda participant: (
                    participant.muye_battle_points,
                    -participant.character.character_id,
                ),
            ).character.character_id
            if participants
            else 0
        )
        payload = f"{op(ServerOpcode.MUYE_BATTLE)}:10:{top_id}"
        for participant in participants:
            participant.send_text(payload)

    def _leave_muye_battle(self, *, show_result: bool = False) -> None:
        if self.muye_battle_team not in (1, 2):
            return
        participants = self._muye_battle_participants()
        if show_result:
            ordered = sorted(
                (
                    participant
                    for participant in participants
                    if participant.muye_battle_team == self.muye_battle_team
                ),
                key=lambda participant: (
                    -participant.muye_battle_points,
                    participant.character.character_id,
                ),
            )
            rank = next(
                (
                    index
                    for index, participant in enumerate(ordered, start=1)
                    if participant is self
                ),
                1,
            )
            team_kills = {
                team: sum(
                    participant.muye_battle_kills
                    for participant in participants
                    if participant.muye_battle_team == team
                )
                for team in (1, 2)
            }
            self.send_text(
                f"{op(ServerOpcode.MUYE_BATTLE)}:7:{self.muye_battle_kills}:"
                f"{self.muye_battle_points}:{rank}:0:0:{team_kills[1]}:"
                f"{team_kills[2]}:{self.muye_battle_best_combo}:{self.character.fame}"
            )
        leaving_id = self.character.character_id
        return_map_id = self.muye_battle_return_map_id or DEFAULT_MAP_ID
        return_position = self.muye_battle_return_position
        self.muye_battle_team = 0
        self.muye_battle_points = 0
        self.muye_battle_kills = 0
        self.muye_battle_combo = 0
        self.muye_battle_best_combo = 0
        self.muye_battle_return_map_id = None
        self.muye_battle_return_position = None
        leave_payload = f"{op(ServerOpcode.MUYE_BATTLE)}:5:{leaving_id}"
        for participant in participants:
            participant.send_text(leave_payload)
        self._warp_to_map(return_map_id, exact_position=return_position)
        if self.hub is not None and not self.hub.muye_battle_sessions():
            with self.hub.lock:
                self.hub.muye_battle_started_at = 0.0

    def _redeem_muye_battle_reward(self, item_id: int, quantity: int) -> None:
        price = GAME_DATA_CATALOG.muye_battle_shop().get(item_id, 0)
        quantity = max(0, min(99, quantity))
        total_price = price * quantity
        if price <= 0 or quantity <= 0 or self.character.fame < total_price:
            self.send_text(f"{op(ServerOpcode.MUYE_BATTLE)}:8:{self.character.fame}")
            return
        rewards = [(item_id, quantity)]
        with self.store.lock:
            if not self._has_inventory_capacity(rewards):
                self.send_text(f"{op(ServerOpcode.MUYE_BATTLE)}:8:{self.character.fame}")
                return
            self.character.fame -= total_price
            item, created = self._add_inventory_item(item_id, quantity)
            self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.FAME: self.character.fame})
        self.send_text(f"{op(ServerOpcode.MUYE_BATTLE)}:8:{self.character.fame}")

    def handle_war_3v3_panel_action(self, read_str: str) -> None:
        """Run the native three-player registration and six-player match queue."""
        fields = self._request_fields(read_str, ClientOpcode.WAR_3V3_PANEL_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._announce_war_3v3_registration()
        elif action == 1:
            self._answer_war_3v3_registration(accepted=False)
        elif action == 2:
            self._answer_war_3v3_registration(accepted=True)

    @staticmethod
    def _war_3v3_player_row(
        session: FakeFlashSession,
        stat: int,
        separator: str = "&",
    ) -> str:
        return separator.join(
            str(value)
            for value in (
                session.character.character_id,
                session._current_character_face(),
                session.character.name,
                session.character.level,
                session.character.job,
                session._war_3v3_family_name(),
                stat,
            )
        )

    def _registration_for_war_3v3_player(self) -> War3V3Registration | None:
        if self.hub is None:
            return None
        character_id = self.character.character_id
        return next(
            (
                registration
                for registration in self.hub.war_3v3_registrations.values()
                if character_id in registration.member_ids
            ),
            None,
        )

    def _announce_war_3v3_registration(self) -> None:
        if self.hub is None or not self.entered_game:
            self.send_text(f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:0")
            return
        required_channel, _required_level, _target_map_id = self._ninja_3v3_rules()
        if self.line_id != required_channel:
            self.send_text(f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:0")
            self._send_native_server_message(f"该玩法仅开放于{required_channel}线")
            return
        party = self.hub.party_for(self.character.character_id)
        if (
            party is None
            or party.leader_id != self.character.character_id
            or len(party.member_ids) != 3
        ):
            self.send_text(f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:0")
            return
        sessions = self.hub.party_sessions(party)
        if (
            len(sessions) != 3
            or any(
                not member.entered_game
                or member.line_id != required_channel
                or member.character.level < required_level
                or member.war_3v3_match_id
                or member.active_copy_id is not None
                or member.muye_battle_team in (1, 2)
                or member.local_pk_opponent_id
                for member in sessions
            )
        ):
            self.send_text(f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:0")
            return
        rules = GAME_DATA_CATALOG.war_3v3_rules()
        time_rules = rules.get("time") if isinstance(rules.get("time"), dict) else {}
        waiting_seconds = max(
            1,
            self._safe_int(time_rules.get("maxWaitingTime"), 60),
        )
        member_ids = tuple(
            member.character.character_id
            for member in sessions
        )
        with self.hub.lock:
            if any(
                set(member_ids).intersection(registration.member_ids)
                for registration in self.hub.war_3v3_registrations.values()
            ):
                self.send_text(f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:0")
                return
            registration = War3V3Registration(
                party_id=party.party_id,
                inviter_id=self.character.character_id,
                member_ids=member_ids,
                responses={
                    member_id: member_id == self.character.character_id
                    for member_id in member_ids
                },
                expires_at=time.monotonic() + waiting_seconds,
            )
            self.hub.war_3v3_registrations[party.party_id] = registration
        member_rows = "@".join(
            self._war_3v3_player_row(
                member,
                1 if registration.responses[member.character.character_id] else 0,
            )
            for member in sessions
        )
        inviter_row = self._war_3v3_player_row(self, 1, ":")
        payload = (
            f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:0:{waiting_seconds}:"
            f"{inviter_row}:{member_rows}"
        )
        for member in sessions:
            member.send_text(payload)

    def _answer_war_3v3_registration(self, *, accepted: bool) -> None:
        if self.hub is None:
            return
        character_id = self.character.character_id
        match_to_start: War3V3Match | None = None
        registration_members: list[FakeFlashSession] = []
        with self.hub.lock:
            registration = self._registration_for_war_3v3_player()
            if registration is None:
                self.send_text(f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:0")
                return
            registration_members = [
                member
                for member_id in registration.member_ids
                if (
                    (member := self.hub.sessions_by_character.get(member_id))
                    is not None
                )
            ]
            if not accepted:
                self.hub.war_3v3_registrations.pop(registration.party_id, None)
                self.hub.war_3v3_queue = [
                    party_id
                    for party_id in self.hub.war_3v3_queue
                    if party_id != registration.party_id
                ]
            else:
                registration.responses[character_id] = True
                if all(registration.responses.values()):
                    if registration.party_id not in self.hub.war_3v3_queue:
                        self.hub.war_3v3_queue.append(registration.party_id)
                    if len(self.hub.war_3v3_queue) >= 2:
                        yellow_party_id = self.hub.war_3v3_queue.pop(0)
                        blue_party_id = self.hub.war_3v3_queue.pop(0)
                        yellow_registration = self.hub.war_3v3_registrations.pop(
                            yellow_party_id,
                            None,
                        )
                        blue_registration = self.hub.war_3v3_registrations.pop(
                            blue_party_id,
                            None,
                        )
                        if (
                            yellow_registration is not None
                            and blue_registration is not None
                        ):
                            rules = GAME_DATA_CATALOG.war_3v3_rules()
                            time_rules = (
                                rules.get("time")
                                if isinstance(rules.get("time"), dict)
                                else {}
                            )
                            duration = max(
                                1,
                                self._safe_int(time_rules.get("matchTime"), 720),
                            )
                            now = time.monotonic()
                            match_id = self.hub.next_war_3v3_match_id
                            self.hub.next_war_3v3_match_id += 1
                            match_to_start = War3V3Match(
                                match_id=match_id,
                                instance_id=self.hub.allocate_copy_instance(),
                                yellow_ids=yellow_registration.member_ids,
                                blue_ids=blue_registration.member_ids,
                                started_at=now,
                                deadline=now + duration,
                            )
                            self.hub.war_3v3_matches[match_id] = match_to_start
        status = 1 if accepted else 2
        for member in registration_members:
            member.send_text(
                f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:1:"
                f"{character_id}:{status}"
            )
        if not accepted:
            for member in registration_members:
                member.send_text(
                    f"{op(ServerOpcode.WAR_3V3_SOMEONE_LEAVE_MATCHING)}"
                )
            return
        registration = next(
            (
                value
                for value in self.hub.war_3v3_registrations.values()
                if character_id in value.member_ids
            ),
            None,
        )
        if registration is not None and all(registration.responses.values()):
            for member in registration_members:
                member.send_text(
                    f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:1"
                )
                member.send_text(
                    f"{op(ServerOpcode.WAR_3V3_COUNT_DOWN)}:60:0"
                )
        if match_to_start is not None:
            self._start_war_3v3_match(match_to_start)

    def _war_3v3_participants(
        self,
        match: War3V3Match,
    ) -> list[FakeFlashSession]:
        if self.hub is None:
            return []
        return [
            participant
            for participant_id in match.participant_ids
            if (
                (participant := self.hub.session_for_character(participant_id))
                is not None
            )
        ]

    def _start_war_3v3_match(self, match: War3V3Match) -> None:
        """Move two confirmed parties into the authored cross-server arena."""
        rules = GAME_DATA_CATALOG.war_3v3_rules()
        map_rules = rules.get("map") if isinstance(rules.get("map"), dict) else {}
        target_map_id = self._safe_int(map_rules.get("targetMapId"), 100_030_000)
        required_channel, _required_level, _ = self._ninja_3v3_rules()
        participants = self._war_3v3_participants(match)
        if len(participants) != 6 or any(
            participant.line_id != required_channel for participant in participants
        ):
            if self.hub is not None:
                with self.hub.lock:
                    self.hub.war_3v3_matches.pop(match.match_id, None)
            for participant in participants:
                participant.send_text(
                    f"{op(ServerOpcode.WAR_3V3_SOMEONE_LEAVE_MATCHING)}"
                )
            return
        yellow_ids = set(match.yellow_ids)
        for participant in participants:
            participant.send_text(
                f"{op(ServerOpcode.WAR_3V3_PANEL_ACTION)}:2:1"
            )
            participant.send_text(
                f"{op(ServerOpcode.WAR_3V3_COUNT_DOWN)}:60:0"
            )
            participant.war_3v3_match_id = match.match_id
            participant.war_3v3_team = (
                0
                if participant.character.character_id in yellow_ids
                else 1
            )
            participant.war_3v3_return_map_id = participant.character.map_id
            participant.war_3v3_return_position = (participant.x, participant.y)
            participant.war_3v3_kills = 0
            participant.war_3v3_deaths = 0
            participant.war_3v3_flags = 0
            participant.war_3v3_protect_until = time.monotonic() + 5
            participant.copy_instance_id = match.instance_id
            with participant.store.lock:
                participant.character.hp = participant._current_max_hp()
                participant.character.mp = participant._current_max_mp()
                participant.store.save()
            participant._warp_to_map(
                target_map_id,
                "2" if participant.war_3v3_team == 0 else "7",
            )
            participant.send_text(
                f"{op(ServerOpcode.WAR_3V3_START_INFO)}:"
                f"{participant.war_3v3_team}"
            )
            participant.send_text(
                f"{op(ServerOpcode.WAR_3V3_COUNT_DOWN)}:5:1"
            )
            participant._send_stats(
                {
                    StatType.HP: participant.character.hp,
                    StatType.MP: participant.character.mp,
                }
            )
        self._broadcast_war_3v3_scoreboard(match)

    @staticmethod
    def _war_3v3_stat_row(session: FakeFlashSession) -> str:
        return "&".join(
            str(value)
            for value in (
                session.war_3v3_team,
                session.character.character_id,
                session.character.name,
                session.war_3v3_flags,
                session.war_3v3_kills,
                session.war_3v3_deaths,
                0,
                0,
                0,
            )
        )

    def _broadcast_war_3v3_scoreboard(self, match: War3V3Match) -> None:
        participants = self._war_3v3_participants(match)
        rows = "@".join(self._war_3v3_stat_row(value) for value in participants)
        payload = (
            f"{op(ServerOpcode.WAR_3V3_STATICS_DURING)}:"
            f"{match.yellow_flags}:{match.blue_flags}:{rows or '-'}"
        )
        for participant in participants:
            participant.send_text(payload)

    def handle_war_3v3_flag_occupation(self, read_str: str) -> None:
        """Credit one authoritative flag capture and refresh all six scoreboards."""
        fields = self._request_fields(read_str, ClientOpcode.WAR_3V3_FLAG_OCCUPATION)
        object_id = self._safe_int(fields[0], 0) if fields else 0
        if (
            self.hub is None
            or object_id <= 0
            or self.war_3v3_match_id <= 0
            or self.war_3v3_team not in (0, 1)
        ):
            return
        with self.hub.lock:
            match = self.hub.war_3v3_matches.get(self.war_3v3_match_id)
            if (
                match is None
                or self.character.character_id not in match.participant_ids
                or match.occupied_flags.get(object_id) == self.war_3v3_team
            ):
                return
            match.occupied_flags[object_id] = self.war_3v3_team
            if self.war_3v3_team == 0:
                match.yellow_flags += 1
            else:
                match.blue_flags += 1
            self.war_3v3_flags += 1
        self._broadcast_war_3v3_scoreboard(match)

    def _record_war_3v3_kill(self, victim: FakeFlashSession) -> None:
        if self.hub is None or self.war_3v3_match_id <= 0:
            return
        with self.hub.lock:
            match = self.hub.war_3v3_matches.get(self.war_3v3_match_id)
            if match is None:
                return
            self.war_3v3_kills += 1
            victim.war_3v3_deaths += 1
        self._broadcast_war_3v3_scoreboard(match)
        victim._respawn_war_3v3()

    def _respawn_war_3v3(self) -> None:
        if self.war_3v3_team not in (0, 1):
            return
        with self.store.lock:
            self.character.hp = self._current_max_hp()
            self.character.mp = self._current_max_mp()
            self.store.save()
        self._clear_revive_state()
        self.war_3v3_protect_until = time.monotonic() + 5
        self._warp_to_map(
            100_030_000,
            "2" if self.war_3v3_team == 0 else "7",
        )
        self._send_stats(
            {
                StatType.HP: self.character.hp,
                StatType.MP: self.character.mp,
            }
        )

    @staticmethod
    def _war_3v3_end_row(session: FakeFlashSession) -> str:
        return "&".join(
            str(value)
            for value in (
                session.war_3v3_team,
                session.character.character_id,
                session.character.name,
                session.war_3v3_flags,
                session.war_3v3_kills,
                session.war_3v3_deaths,
                0,
                0,
                0,
                0,
                0,
                0,
            )
        )

    def _finish_war_3v3_match(
        self,
        match: War3V3Match,
        *,
        forced_result: int | None = None,
    ) -> None:
        """Settle one match without inventing absent experience/energy formulas."""
        participants = self._war_3v3_participants(match)
        if forced_result in (1, 2):
            result = forced_result
        elif match.yellow_flags != match.blue_flags:
            result = 1 if match.yellow_flags > match.blue_flags else 2
        else:
            yellow_kills = sum(
                participant.war_3v3_kills
                for participant in participants
                if participant.war_3v3_team == 0
            )
            blue_kills = sum(
                participant.war_3v3_kills
                for participant in participants
                if participant.war_3v3_team == 1
            )
            result = (
                1
                if yellow_kills > blue_kills
                else 2
                if blue_kills > yellow_kills
                else 0
            )
        rows = "@".join(self._war_3v3_end_row(value) for value in participants)
        payload = (
            f"{op(ServerOpcode.WAR_3V3_STATICS_END)}:"
            f"{match.yellow_flags}:{match.blue_flags}:{result}:{rows or '-'}"
        )
        award_rules = (
            GAME_DATA_CATALOG.war_3v3_rules().get("award")
            if isinstance(GAME_DATA_CATALOG.war_3v3_rules().get("award"), dict)
            else {}
        )
        award_item_id = self._safe_int(award_rules.get("gainItemId"), 0)
        award_quantity = max(0, self._safe_int(award_rules.get("gainItemCnt"), 0))
        for participant in participants:
            participant.send_text(payload)
            is_winner = (
                result == 1
                and participant.war_3v3_team == 0
            ) or (
                result == 2
                and participant.war_3v3_team == 1
            )
            with participant.store.lock:
                progression = participant.store.state.progression
                week_key = participant._weekly_login_key()
                if progression.war_3v3_week_key != week_key:
                    progression.war_3v3_week_key = week_key
                    progression.war_3v3_points_weekly = 0
                    progression.war_3v3_wins = 0
                progression.war_3v3_points_weekly += 30 if is_winner else 10
                if is_winner:
                    progression.war_3v3_wins += 1
                participant.store.save()
            if is_winner and award_item_id > 0 and award_quantity > 0:
                try:
                    with participant.store.lock:
                        item, created = participant._add_inventory_item(
                            award_item_id,
                            award_quantity,
                        )
                        participant.store.save()
                    if created:
                        participant._send_inventory_add(item, from_drop=0)
                    else:
                        participant._send_inventory_update(item, from_drop=0)
                except InventoryCapacityError:
                    participant._send_dynamic_info(
                        "背包空间不足，跨服竞技奖励未能发放。"
                    )
            participant.war_3v3_match_id = 0
            participant.war_3v3_protect_until = 0.0

    def _tick_war_3v3(self) -> None:
        if self.hub is None:
            return
        now = time.monotonic()
        expired_members: list[FakeFlashSession] = []
        match_to_finish: War3V3Match | None = None
        ending_match: War3V3Match | None = None
        with self.hub.lock:
            expired_party_ids = [
                party_id
                for party_id, registration in self.hub.war_3v3_registrations.items()
                if registration.expires_at <= now
            ]
            for party_id in expired_party_ids:
                registration = self.hub.war_3v3_registrations.pop(party_id)
                self.hub.war_3v3_queue = [
                    value
                    for value in self.hub.war_3v3_queue
                    if value != party_id
                ]
                expired_members.extend(
                    member
                    for member_id in registration.member_ids
                    if (
                        (member := self.hub.sessions_by_character.get(member_id))
                        is not None
                    )
                )
            if self.war_3v3_match_id:
                match = self.hub.war_3v3_matches.get(self.war_3v3_match_id)
                if match is not None:
                    remaining = max(0, int(match.deadline - now + 0.999))
                    if remaining <= 10 and not match.ending_notice_sent:
                        match.ending_notice_sent = True
                        ending_match = match
                    if now >= match.deadline:
                        match_to_finish = self.hub.war_3v3_matches.pop(
                            match.match_id,
                            None,
                        )
        for member in expired_members:
            member.send_text(
                f"{op(ServerOpcode.WAR_3V3_SOMEONE_LEAVE_MATCHING)}"
            )
        if ending_match is not None:
            for participant in self._war_3v3_participants(ending_match):
                participant.send_text(
                    f"{op(ServerOpcode.WAR_3V3_COUNT_DOWN)}:10:2"
                )
        if match_to_finish is not None:
            self._finish_war_3v3_match(match_to_finish)

    def handle_war_3v3_leave(self, read_str: str) -> None:
        """Leave the result screen or forfeit an active match and restore the old map."""
        fields = self._request_fields(read_str, ClientOpcode.WAR_3V3_LEAVE)
        if not fields or self._safe_int(fields[0], 0) != 1:
            return
        if self.hub is not None and self.war_3v3_match_id:
            with self.hub.lock:
                match = self.hub.war_3v3_matches.pop(
                    self.war_3v3_match_id,
                    None,
                )
            if match is not None:
                self._finish_war_3v3_match(
                    match,
                    forced_result=2 if self.war_3v3_team == 0 else 1,
                )
        self._leave_war_3v3()

    def _leave_war_3v3(self) -> None:
        if self.war_3v3_return_map_id is None:
            return
        return_map_id = self.war_3v3_return_map_id
        return_position = self.war_3v3_return_position
        if self.hub is not None and self.entered_game:
            self.hub.before_map_change(self)
        self.copy_instance_id = 0
        self.war_3v3_match_id = 0
        self.war_3v3_team = -1
        self.war_3v3_return_map_id = None
        self.war_3v3_return_position = None
        self.war_3v3_kills = 0
        self.war_3v3_deaths = 0
        self.war_3v3_flags = 0
        self.war_3v3_protect_until = 0.0
        self._warp_to_map(return_map_id, exact_position=return_position)

    def _restore_war_3v3_disconnect_location(self) -> None:
        """Keep a disconnected participant out of an orphaned arena on relogin."""
        if self.war_3v3_return_map_id is None:
            return
        self.character.map_id = self.war_3v3_return_map_id
        if self.war_3v3_return_position is not None:
            self.x, self.y = self.war_3v3_return_position
        self.character.x, self.character.y = self.x, self.y
        self.copy_instance_id = 0
        self.war_3v3_match_id = 0
        self.war_3v3_team = -1
        self.war_3v3_return_map_id = None
        self.war_3v3_return_position = None
        self.war_3v3_kills = 0
        self.war_3v3_deaths = 0
        self.war_3v3_flags = 0
        self.war_3v3_protect_until = 0.0

    def _pvp_target_position_at_cast(
        self,
        target: FakeFlashSession,
        caster_x: int,
        caster_y: int,
        maximum_distance: int,
        now: float | None = None,
    ) -> tuple[int, int] | None:
        """Find a recent target position that was in range when the cast began."""
        current = time.monotonic() if now is None else now
        target._record_position_sample(current)
        maximum_distance_squared = maximum_distance**2
        for sampled_at, target_x, target_y, map_id, line_id, copy_id in reversed(
            target.position_history
        ):
            if current - sampled_at > self.PVP_REWIND_WINDOW_SECONDS:
                break
            if (
                map_id == self.character.map_id
                and line_id == self.line_id
                and copy_id == self.copy_instance_id
                and (target_x - caster_x) ** 2 + (target_y - caster_y) ** 2
                <= maximum_distance_squared
            ):
                return target_x, target_y
        return None

    def _settle_due_pvp_hits(self, now: float | None = None) -> None:
        """Settle authorized PVP hits even when the victim's report is delayed or lost."""
        current = time.monotonic() if now is None else now
        due: list[tuple[int, PendingPvpHit]] = []
        with self.combat_lock:
            for attacker_id, pending_hits in self.pending_pvp_hits.items():
                for pending in pending_hits:
                    if pending.server_settle_at <= current < pending.expires_at:
                        due.append((attacker_id, pending))
        for attacker_id, pending in due[:16]:
            with self.combat_lock:
                live_hits = self.pending_pvp_hits.get(attacker_id, ())
                if pending not in live_hits:
                    continue
            direction = 1 if pending.target_x >= pending.attacker_x else -1
            self.handle_player_damage(
                f"{op(ClientOpcode.PLAYER_DAMAGE)}:{attacker_id}:0:0:"
                f"{pending.skill_id}:{pending.skill_level}:true:{direction}"
            )

    def _tick_copy_objectives(self, now: float) -> None:
        """Advance server-owned defence failures and hidden treasure completion."""
        members = self._active_copy_members()
        if members and min(
            member.character.character_id for member in members
        ) != self.character.character_id:
            return
        if (
            self.active_copy_finished
            and self.active_copy_exit_at
            and now >= self.active_copy_exit_at
        ):
            for member in members:
                member._leave_active_copy()
            return
        if (
            self.active_copy_id == 9
            and not self.active_copy_finished
            and now - self.active_copy_last_objective_tick >= 0.5
        ):
            self.active_copy_last_objective_tick = now
            escort = self.monsters.get(6_900)
            if escort is None or escort.hp <= 0:
                self._fail_active_copy("护送目标倒下，副本失败。")
                return
            current_x, current_y = self._settle_monster_motion(escort, now)
            delta_x = escort.target_x - current_x
            delta_y = escort.target_y - current_y
            if abs(delta_x) <= 80 and abs(delta_y) <= 80:
                escort.x, escort.y = escort.target_x, escort.target_y
                self._broadcast_server_monster_stop(escort, now)
                for member in members:
                    member._complete_active_copy()
                return
            distance = max(1.0, math.hypot(delta_x, delta_y))
            step = min(90.0, distance)
            destination_x = round(current_x + delta_x * step / distance)
            destination_y = round(current_y + delta_y * step / distance)
            self._broadcast_server_monster_move(
                escort,
                destination_x,
                destination_y,
                500,
                now,
            )
            return
        objective_interval = 0.2 if self.active_copy_id == 4 else 0.5
        if (
            self.active_copy_id not in {3, 4}
            or self.active_copy_finished
            or now - self.active_copy_last_objective_tick < objective_interval
        ):
            return
        self.active_copy_last_objective_tick = now
        if self.active_copy_next_wave_at:
            if now >= self.active_copy_next_wave_at:
                self.active_copy_next_wave_at = 0.0
                self._spawn_next_copy_wave(members)
            return
        escaped: MonsterState | None = None
        for monster in self.monsters.values():
            if (
                monster.hp <= 0
                or monster.target_x == 0
                or monster.attack_animation_until > now
                or monster.knockback_until > now
                or self._monster_status_blocks_action(monster)
            ):
                continue
            if self._tick_copy_objective_walk(monster, now, objective_interval):
                escaped = monster
                break
        if escaped is None:
            return
        escaped.hp = 0
        escaped.respawn_at = float("inf")
        self._send_visible(
            f"{op(ServerOpcode.KILL_MONSTER)}:{escaped.object_id}:"
            f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
        )
        if self.active_copy_id == 3:
            self.active_copy_miss_count += 1
            if self.active_copy_miss_count >= 100:
                self._fail_active_copy("已有100名敌人进入木叶村，守卫失败。")
                return
        else:
            remaining_hp = max(0, self.active_copy_protect_hp - 1)
            for member in members:
                member.active_copy_protect_hp = remaining_hp
                member._send_system_chat(
                    f"鸣人还剩余{remaining_hp}/500点血量。"
                )
            if self.active_copy_protect_hp <= 0:
                self._fail_active_copy("鸣人保护值耗尽，秽土转生副本失败。")
                return
        self._record_copy_kill()

    def _walk_copy_objective_straight(
        self,
        monster: MonsterState,
        current_x: int,
        current_y: int,
        now: float,
    ) -> bool:
        """Last-resort flight straight at the target for maps without footholds."""
        delta_x = monster.target_x - current_x
        delta_y = monster.target_y - current_y
        if abs(delta_x) <= self.COPY_OBJECTIVE_ESCAPE_DISTANCE and abs(delta_y) <= 90:
            self._broadcast_server_monster_stop(monster, now)
            return True
        distance = max(1.0, math.hypot(delta_x, delta_y))
        step = min(float(self._monster_move_step(monster)), distance)
        self._broadcast_server_monster_move(
            monster,
            round(current_x + delta_x * step / distance),
            round(current_y + delta_y * step / distance),
            500,
            now,
        )
        return False

    def _tick_copy_objective_walk(
        self,
        monster: MonsterState,
        now: float,
        interval: float,
    ) -> bool:
        """Walk one defence monster toward its authored route portal.

        Returns True once it reaches the portal; the caller turns that into the
        copy failure / protect-value loss.  Copies 3 and 4 author `lines` as
        `portalFrom -> portalTo`, and the mobs walk the authored foothold chain
        (e.g. 410000000 line0 = floor 6 -> 10 -> 11 at `mrpu`).  Nya's capture
        never teleports them across the map, and the Flash client keeps `y` on
        the foothold given by the fragment while only integrating `x` — a
        straight Euclidean line therefore renders as mid-air walking and puts
        the mob outside every player attack box.
        """
        map_definition = self.current_map
        if map_definition is None:
            settled_x, settled_y = self._settle_monster_motion(monster, now)
            return self._walk_copy_objective_straight(monster, settled_x, settled_y, now)
        current_x, current_y = self._settle_monster_motion(monster, now)
        floor = map_definition.footholds.get(monster.foothold)
        if floor is None or floor.x1 == floor.x2:
            floor = map_definition.foothold_below(current_x, current_y)
        goal_floor = map_definition.foothold_below(monster.target_x, monster.target_y)
        if floor is None or goal_floor is None:
            return self._walk_copy_objective_straight(monster, current_x, current_y, now)
        duration_ms = max(100, round(interval * 1_000))
        step = max(1, round(self._monster_client_walk_velocity(monster) * interval))
        if floor.foothold_id == goal_floor.foothold_id:
            if abs(monster.target_x - current_x) <= self.COPY_OBJECTIVE_ESCAPE_DISTANCE:
                self._broadcast_server_monster_stop(monster, now)
                return True
            destination_x = self._objective_step_x(current_x, monster.target_x, step, floor)
            self._broadcast_server_monster_move(
                monster,
                destination_x,
                floor.y_at(destination_x),
                duration_ms,
                now,
            )
            return False
        edge = map_definition.monster_path_next_edge(
            floor.foothold_id,
            goal_floor.foothold_id,
        )
        if edge is None:
            return self._walk_copy_objective_straight(monster, current_x, current_y, now)
        next_foothold_id, transition_kind, transition_x = edge
        next_floor = map_definition.footholds.get(next_foothold_id)
        if next_floor is None:
            return self._walk_copy_objective_straight(monster, current_x, current_y, now)
        if abs(transition_x - current_x) > step + self.MONSTER_PATH_JOINT_TOLERANCE:
            destination_x = self._objective_step_x(current_x, transition_x, step, floor)
            self._broadcast_server_monster_move(
                monster,
                destination_x,
                floor.y_at(destination_x),
                duration_ms,
                now,
            )
            return False
        if transition_kind == "ladder":
            self._broadcast_server_monster_teleport(
                monster,
                transition_x,
                next_floor.y_at(transition_x),
                next_foothold_id,
                now,
            )
            return False
        monster.foothold = next_foothold_id
        destination_x = max(next_floor.left, min(next_floor.right, transition_x))
        self._broadcast_server_monster_move(
            monster,
            destination_x,
            next_floor.y_at(destination_x),
            duration_ms,
            now,
        )
        return False

    def _tick_muye_battle(self) -> None:
        """Finish the shared 30-minute battle once and return every participant."""
        if (
            self.hub is None
            or self.muye_battle_team not in (1, 2)
            or self.hub.muye_battle_started_at <= 0
            or time.monotonic() - self.hub.muye_battle_started_at
            < self.hub.muye_battle_duration
        ):
            return
        with self.hub.lock:
            if self.hub.muye_battle_started_at <= 0:
                return
            self.hub.muye_battle_started_at = 0.0
            participants = self.hub.muye_battle_sessions()
        for participant in participants:
            participant._leave_muye_battle(show_result=True)

    def _send_copy_notice(self, message: str) -> None:
        """Show the original centered red copy instruction layer."""
        safe_message = message.translate(SIMPLIFIED_TRANSLATION).replace(":", "：")
        self.send_text(
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:{self.COPY_NOTICE_POSITION}:"
            f"{safe_message}:系统:0:0:-::0:0:0"
        )

    def _send_authored_copy_map_notice(
        self,
        previous_map_id: int,
        map_id: int,
    ) -> None:
        """Publish GameData's finish-map instruction on a dedicated result map."""
        if self.active_copy_id is None or previous_map_id == map_id:
            return
        config = GAME_DATA_CATALOG.copy_config(self.active_copy_id)
        if not isinstance(config, dict):
            return
        maps = tuple(row for row in config.get("maps", ()) if isinstance(row, dict))
        # A single-map copy marks its combat room as `finish`; that does not make
        # it a settlement map. Only a later authored map receives this notice.
        if len(maps) < 2:
            return
        current = next(
            (
                row
                for row in maps
                if self._safe_int(row.get("mapId"), 0) == map_id
            ),
            None,
        )
        if current is None or not bool(current.get("finish")):
            return
        strings = config.get("raw", {}).get("string", {})
        message = strings.get("finishMapMessage") if isinstance(strings, dict) else ""
        if message:
            self._send_copy_notice(str(message))

    def _send_current_map_rank(self) -> None:
        """Mirror the original per-channel current-scene ranking notice."""
        if (
            self.active_copy_id is not None
            or self.active_hero_copy_id is not None
            or self.active_pve_level > 0
            or self.copy_instance_id > 0
            or GAME_DATA_CATALOG.is_copy_map(self.character.map_id)
        ):
            return
        if self.hub is None:
            return
        peers = [
            peer
            for peer in self.hub.visible_peers(self)
            if not getattr(peer, "server_simulated", False)
        ]
        if not peers:
            return
        participants = [self, *peers]
        ranked = sorted(
            participants,
            key=lambda session: (
                -session._combat_power_score(),
                session.character.character_id,
            ),
        )
        rank = next(
            (
                index
                for index, session in enumerate(ranked, start=1)
                if session is self
            ),
            1,
        )
        self._send_comprehensive_chat(
            f"您在本线当前场景中的所有角色里排名第{rank}位!"
        )

    def handle_open_pvp_action(self, read_str: str) -> None:
        """Change and broadcast the original peace/party/family/all PVP mode."""
        fields = self._request_fields(read_str, ClientOpcode.OPEN_PVP_ACTION)
        if len(fields) < 2 or self._safe_int(fields[0], -1) != 0:
            return
        mode = max(1, min(4, self._safe_int(fields[1], 1)))
        if mode == 2 and (
            self.hub is None
            or self.hub.party_for(self.character.character_id) is None
        ):
            message = EDITOR_RUNTIME.text("no_party_pk", "当前没有队伍，无法切换为队伍模式")
            if message:
                self._send_character_notice(message)
            self.send_text(
                f"{op(ServerOpcode.OPEN_PVP_ACTION)}:2:"
                f"{self.character.character_id}:{self.pvp_mode}"
            )
            return
        if mode == 3 and self._current_family() is None:
            message = EDITOR_RUNTIME.text("no_family_pk", "当前没有家族，无法切换为家族模式")
            if message:
                self._send_character_notice(message)
            self.send_text(
                f"{op(ServerOpcode.OPEN_PVP_ACTION)}:2:"
                f"{self.character.character_id}:{self.pvp_mode}"
            )
            return
        with self.store.lock:
            self.pvp_mode = mode
            self.store.state.pvp_mode = mode
            self.store.save()
        self._send_visible(
            f"{op(ServerOpcode.OPEN_PVP_ACTION)}:2:"
            f"{self.character.character_id}:{mode}"
        )
        mode_name = {
            1: "普通模式",
            2: "组队模式",
            3: "家族模式",
            4: "全体模式",
        }[mode]
        self._send_character_notice(f"已切换为{mode_name}。")

    def _apply_pvp_damage_reflect(
        self,
        attacker: FakeFlashSession,
        received_damage: int,
    ) -> int:
        """Reflect the target's authored percentage without recursively reflecting it."""
        reflect_rate = min(100, max(0, self._current_damage_reflect()))
        if received_damage <= 0 or reflect_rate <= 0 or attacker._is_dead():
            return 0
        if attacker._is_damage_invincible():
            return 0
        reflected = attacker._cap_damage_with_death_protection(
            min(
                attacker.character.hp,
                max(1, round(received_damage * reflect_rate / 100.0)),
            )
        )
        if reflected <= 0:
            return 0
        with attacker.store.lock:
            attacker.character.hp -= reflected
        attacker._schedule_combat_save()
        attacker._send_stats({StatType.HP: attacker.character.hp})
        attacker._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{attacker.character.character_id}:"
            f"{attacker._current_max_hp()}:{attacker.character.hp}"
        )
        return reflected

    def _pvp配置(self) -> dict:
        """PK 的那几个数与那几句提示，读**客户端同一份** `数据/PVP配置.json`
        （原版 GameData `Pvp/open`，**实机那份** `as3_MainLib/…/PVPHandler.as:95-111` 读的就是它）。
        10-25 之前这里没有配置：服务端自己写死 `PVP_MIN_LEVEL = 45`、客户端压根不读，
        于是"改了数值没人知道另一侧还留着一份"。文件找不到时打一行再用同一份已知档位，
        **不静默**（融合方那份工程目录可能不同层）。"""
        类 = type(self)
        if 类._PVP配置缓存 is None:
            from pathlib import Path as _路
            根 = _路(__file__).resolve().parents[3] / "数据" / "PVP配置.json"
            if 根.exists():
                import json as _json
                类._PVP配置缓存 = _json.loads(根.read_text(encoding="utf-8"))
            else:
                print(f"[pvp] 没找到 {根} ⇒ 退回原版 Pvp/open 已知档位（pkLevel=45 / 等级差=15 / 安全图 5 张）")
                类._PVP配置缓存 = {
                    "pkLevel": 45,
                    "player2playerLevel": 15,
                    "peaceMaps": [100000000, 101010000, 101020000, 101030000, 101040000],
                    "messages": {},
                }
        return 类._PVP配置缓存

    def _pvp话(self, 键: str, 兜底: str) -> str:
        文 = (self._pvp配置().get("messages") or {}).get(键) or ""
        return str(文) if 文 else 兜底

    def _ordinary_pvp_denial_reason(self, target: FakeFlashSession) -> str:
        """打不了人时回给客户端的那一句。文案用 `Pvp/open.messages` 的**原文**
        （以前这里是我自己写的三句中文，原版根本没那几句字）。
        ⚠ 顺序按**实机那份** `PVPHandler.canAttackPlayer:313-381` 摆：
        模式闸（`:340-359`）⇒ 安全图（`:364`）⇒ 我方等级（`:368`）⇒ 对方等级（`:372`）⇒
        两道保护（`:376`，本工程服务端还没建模 ⇒ 这里缺席，见下面 TODO）；
        等级差（`moreThan25/lessThan25`）是**只有服务端才有**的那一道
        （客户端 `pkLevelScope` 读进来不用，`PVPHandler.as:110`），排在两道等级闸之后。
        之前这里把"安全图"排在等级与等级差之后 ⇒ 一个 44 号的人在木叶村打人会先收到
        「等级不足」那句而不是「本地图禁止PK」，跟原版不一致（10-25 校正）。"""
        配置 = self._pvp配置()
        门槛 = int(配置.get("pkLevel", 45))
        范围 = int(配置.get("player2playerLevel", 99))
        我级 = int(self.character.level)
        他级 = int(target.character.level)
        模式 = int(self.pvp_mode or 1)
        if 模式 == 1:
            return self._pvp话("forbidPkInPeace", "")
        if 模式 == 2 and self._same_party_as(target):
            return self._pvp话("forbidPartyPk", "")
        if 模式 == 3 and self._same_family_as(target):
            return self._pvp话("forbidFamilyPk", "")
        # TODO(#356 阵营): 原版 `:355` 还有 `case PVP_ZHENYING: isSameZhenYing`（木叶大战同阵营），
        # 大战那套在 `_can_attack_player` 里走的是另一条通道，普通图没有阵营归属 ⇒ 不建模。
        if int(self.character.map_id) in {int(v) for v in 配置.get("peaceMaps", [])}:
            return self._pvp话("forbidPkInPeaceMap", "")
        if 我级 < 门槛:
            return self._pvp话("forbidPkLevel", "")
        if 他级 < 门槛:
            return self._pvp话("forbidPkLevel", "")
        # TODO(#356 保护): 原版最后还有 `isPvpProtected || isGuajiProtected`（`:376`）。
        # 这两档在原版是 buff 帧推的（protectTime=1800 / 夜间挂机保护），
        # 本工程服务端还没发那种 buff ⇒ 这里没有依据可判，**不自造计时器**。
        if 他级 > 我级 and (他级 - 我级) > 范围:
            return self._pvp话("moreThan25", "")
        if 他级 < 我级 and (我级 - 他级) > 范围:
            return self._pvp话("lessThan25", "")
        return ""

    def _record_muye_battle_kill(self, victim: FakeFlashSession) -> None:
        """Credit one opposing-team kill and push every native battle scoreboard packet."""
        self.muye_battle_kills += 1
        self.muye_battle_points += 1
        self.muye_battle_combo += 1
        self.muye_battle_best_combo = max(
            self.muye_battle_best_combo,
            self.muye_battle_combo,
        )
        victim.muye_battle_combo = 0
        self._send_stats({StatType.FAME: self.character.fame})
        participants = self._muye_battle_participants()
        update_payload = (
            f"{op(ServerOpcode.MUYE_BATTLE)}:6:{self.character.character_id}:"
            f"{self.muye_battle_points}:{self._muye_battle_title(self.muye_battle_combo)}"
        )
        for participant in participants:
            participant.send_text(update_payload)
        self.send_text(
            f"{op(ServerOpcode.MUYE_BATTLE)}:4:{self.muye_battle_kills}:"
            f"{self.muye_battle_points}:{self.muye_battle_combo}"
        )
        victim.send_text(
            f"{op(ServerOpcode.MUYE_BATTLE)}:4:{victim.muye_battle_kills}:"
            f"{victim.muye_battle_points}:0"
        )
        if self.muye_battle_combo >= 3:
            self._broadcast_rare_event(
                f"{self.character.name}在木叶战场完成{self.muye_battle_combo}连杀！",
                highlights=(
                    self.character.name,
                    f"{self.muye_battle_combo}连杀",
                ),
            )
        self._broadcast_muye_battle_top_ranker(participants)

    def _is_pvp_death_penalty_exempt(
        self, killer: FakeFlashSession | None = None
    ) -> bool:
        """Keep battle instances and authored no-penalty maps out of world PK penalties."""
        if (
            self.war_battle_active
            or self.war_3v3_match_id > 0
            or self.muye_battle_team in (1, 2)
            or self.local_pk_opponent_id > 0
            or self.arena_opponent is not None
        ):
            return True
        if killer is None:
            return False
        raw_maps = GAME_DATA_CATALOG.pvp_open_config().get("unprotectedMaps")
        unprotected_maps = {
            self._safe_int(value, -1)
            for value in raw_maps.values()
        } if isinstance(raw_maps, dict) else set()
        return self.character.map_id in unprotected_maps

    def _roll_hero_copy_insect_drop(
        self, monster_template_id: int
    ) -> tuple[int, int, int, bool] | None:
        """Roll insects only for the final Boss of a level-40+ elite copy."""
        if (
            self.active_hero_copy_id is None
            or monster_template_id != self.active_hero_boss_id
        ):
            return None
        definition = GAME_DATA_CATALOG.get_monster_definition(monster_template_id)
        if not definition.boss or definition.level < 40:
            return None
        config = GAME_DATA_CATALOG._balance_monster_drops()
        base_probability = max(
            0,
            min(
                10_000,
                self._safe_int(config.get("heroCopyInsectRatePer10000"), 0),
            ),
        )
        if base_probability <= 0:
            return None
        probability = min(
            10_000,
            round(base_probability * self._monster_drop_rate_multiplier(config)),
        )
        roll = 0 if probability >= 10_000 else self.random.randrange(10_000)
        triggered = roll < probability
        print(
            "[hero-copy-insect-drop] "
            + json.dumps(
                {
                    "copyId": self.active_hero_copy_id,
                    "monsterId": monster_template_id,
                    "monsterLevel": definition.level,
                    "baseProb10000": base_probability,
                    "prob10000": probability,
                    "roll": roll,
                    "triggered": triggered,
                    "source": "40407-elite-copy-boss-designed-rate-v1",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            flush=True,
        )
        if not triggered:
            return None
        quality_roll = self.random.randrange(100)
        if definition.level >= 80:
            aptitude = (
                1
                if quality_roll < 25
                else 2
                if quality_roll < 60
                else 3
                if quality_roll < 90
                else 4
            )
        elif definition.level >= 60:
            aptitude = (
                1
                if quality_roll < 45
                else 2
                if quality_roll < 80
                else 3
                if quality_roll < 97
                else 4
            )
        else:
            aptitude = 1 if quality_roll < 70 else 2 if quality_roll < 95 else 3
        return self.random.choice(KUN_CHONG_ITEM_IDS), aptitude, 1, True

    def _choose_hidden_treasure_copy(self, raw_weights: Any) -> int:
        """Choose a FuBen_Hide row from GameData's ``copy:weight`` list."""
        weighted: list[tuple[int, int]] = []
        for raw_row in str(raw_weights or "").split(","):
            raw_copy_id, separator, raw_weight = raw_row.partition(":")
            if not separator:
                continue
            copy_id = self._safe_int(raw_copy_id, 0)
            weight = max(0, self._safe_int(raw_weight, 0))
            if GAME_DATA_CATALOG.hidden_copy_config(copy_id) is not None and weight > 0:
                weighted.append((copy_id, weight))
        if not weighted:
            return 0
        roll = self.random.randrange(sum(weight for _, weight in weighted))
        for copy_id, weight in weighted:
            if roll < weight:
                return copy_id
            roll -= weight
        return weighted[-1][0]

    def _enter_artifact_warfield(self) -> None:
        """Enter either the key contest or the key-holder-only artifact contest."""
        phase, remaining, season_key = self._artifact_war_phase()
        if phase == "closed":
            self._send_native_server_message("神器战场尚未开放。", 16)
            return
        if phase == "intermission":
            self._send_native_server_message(
                f"密匙之争已结束，神器之争将在{remaining}秒后开启。", 16
            )
            return
        if self.hub is None:
            return
        with self.hub.lock:
            self._prepare_artifact_war_season_locked(season_key, phase)
            state = self.hub.artifact_war
            if phase == "artifact" and state.holder_id != self.character.character_id:
                self._send_native_server_message(
                    "只有密匙持有者可进入神器之争。", 16
                )
                return
        if phase == "key":
            if not self._enter_scheduled_warfield("warfield", "神器战场"):
                return
        else:
            raw = GAME_DATA_CATALOG.huodong_config("warfield")
            config = raw.get("0") if isinstance(raw.get("0"), dict) else {}
            required_level = max(1, self._safe_int(config.get("reqLevel"), 45))
            required_channel = max(1, self._safe_int(config.get("channel"), 3))
            map_id = self._safe_int(config.get("mapid"), 501_000_000)
            if self.character.level < required_level or self.line_id != required_channel:
                self._send_native_server_message("神器之争只对3线合格玩家开放。", 16)
                return
            self.scheduled_warfield_return_map_id = self.character.map_id
            self.scheduled_warfield_return_position = (self.x, self.y)
            self.scheduled_warfield_section = "warfield"
            self.pvp_mode = 5
            self._warp_to_map(map_id)
            self.send_text(f"{op(ServerOpcode.OPEN_PVP_ACTION)}:8:{remaining}")
        self._sync_artifact_war_drop()
        self._sync_artifact_phase_monsters(phase)

    @staticmethod
    def _artifact_war_phase(now: datetime | None = None) -> tuple[str, int, str]:
        current = now or datetime.now()
        season_key = current.strftime("%Y-%m-%d")
        if current.isoweekday() not in {3, 6}:
            return "closed", 0, season_key
        seconds = current.hour * 3600 + current.minute * 60 + current.second
        if 20 * 3600 <= seconds < 20 * 3600 + 30 * 60:
            return "key", 20 * 3600 + 30 * 60 - seconds, season_key
        if 20 * 3600 + 30 * 60 <= seconds < 20 * 3600 + 40 * 60:
            return "intermission", 20 * 3600 + 40 * 60 - seconds, season_key
        if 20 * 3600 + 40 * 60 <= seconds < 21 * 3600:
            return "artifact", 21 * 3600 - seconds, season_key
        return "closed", 0, season_key

    def _prepare_artifact_war_season_locked(self, season_key: str, phase: str) -> None:
        if self.hub is None:
            return
        state = self.hub.artifact_war
        if state.season_key != season_key:
            self.hub.artifact_war = ArtifactWarState(season_key=season_key, phase=phase)
            self.hub.persist_artifact_war()
        elif state.phase != phase:
            state.phase = phase
            self.hub.persist_artifact_war()

    @staticmethod
    def _next_artifact_expiry(now: datetime | None = None) -> int:
        current = now or datetime.now()
        for offset in range(1, 8):
            candidate = current + timedelta(days=offset)
            if candidate.isoweekday() in {3, 6}:
                return int(candidate.replace(hour=19, minute=0, second=0, microsecond=0).timestamp())
        return int((current + timedelta(days=7)).timestamp())

    def _sync_artifact_war_drop(self) -> None:
        if self.hub is None or self.character.map_id != 501_000_000:
            return
        phase, _, season_key = self._artifact_war_phase()
        with self.hub.lock:
            self._prepare_artifact_war_season_locked(season_key, phase)
            state = self.hub.artifact_war
            if state.ground_drop_id and state.ground_drop_id not in self.drops:
                item_id = 17_200_001 if phase == "artifact" else 16_000_030
                drop = self._spawn_battle_item_drop(item_id)
                state.ground_drop_id = drop.object_id
                self.hub.persist_artifact_war()

    def _settle_artifact_war(self) -> None:
        if self.hub is None:
            return
        winner: FakeFlashSession | None = None
        with self.hub.lock:
            state = self.hub.artifact_war
            if state.settled:
                return
            if state.held_item_id == 17_200_001 and state.holder_id:
                state.winner_id = state.holder_id
                state.winner_name = state.holder_name
                state.ownership_expires_at = self._next_artifact_expiry()
                winner = self.hub.sessions_by_character.get(state.holder_id)
            state.settled = True
            state.phase = "closed"
            self.hub.persist_artifact_war()
        if winner is not None:
            with winner.store.lock:
                winner.store.state.progression.artifact_war_wins += 1
                winner.store.save()
            winner._broadcast_rare_event(
                f"{winner.character.name}成为神器战场最终胜者，获得草薙剑使用权！",
                highlights=(winner.character.name, "草薙剑"),
            )

    def _tick_artifact_war(self) -> None:
        phase, remaining, season_key = self._artifact_war_phase()
        if self.hub is not None:
            with self.hub.lock:
                self._prepare_artifact_war_season_locked(season_key, phase)
        if phase in {"key", "artifact"}:
            self._sync_artifact_war_drop()
            self._sync_artifact_phase_monsters(phase)
            if time.monotonic() - self.artifact_war_last_exp_at >= 30:
                self.artifact_war_last_exp_at = time.monotonic()
                self._grant_experience(
                    max(100, self.character.level * 50), apply_item_effect=False
                )
            self.send_text(f"{op(ServerOpcode.OPEN_PVP_ACTION)}:8:{remaining}")
            return
        if phase == "intermission":
            if self.scheduled_warfield_section:
                self._leave_scheduled_warfield("密匙之争")
            return
        self._settle_artifact_war()
        if self.scheduled_warfield_section:
            self._leave_scheduled_warfield("神器战场")

    def _expire_artifact_ownership(self) -> None:
        if self.hub is None:
            return
        with self.hub.lock:
            state = self.hub.artifact_war
            should_expire = (
                state.settled
                and state.winner_id == self.character.character_id
                and state.ownership_expires_at > 0
                and int(time.time()) >= state.ownership_expires_at
            )
            if not should_expire:
                return
            self._remove_one_battle_item(17_200_001)
            state.winner_id = 0
            state.winner_name = ""
            state.ownership_expires_at = 0
            self.hub.persist_artifact_war()
        self._send_native_server_message("草薙剑使用权已到期。", 16)

    def _grant_first_pvp_lunhuiyan_soul(
        self,
        victim: FakeFlashSession,
    ) -> None:
        """Grant +5 once when a level-eligible player is first killed in open-world PVP."""
        if self.character.level < 65 or victim.character.level < self.character.level:
            return
        with victim.store.lock:
            progression = victim.store.state.progression
            if progression.lunhui_pvp_soul_claimed:
                return
            progression.lunhui_pvp_soul_claimed = True
            victim.store.save()
        self._absorb_lunhuiyan_soul(victim.character.character_id, 5)

    @staticmethod
    def _copy_inventory_item(source: InventoryItem, slot: int, quantity: int) -> InventoryItem:
        """Copy one item instance while assigning a container-local slot and quantity."""
        values = asdict(source)
        values.update({
            "slot": slot,
            "quantity": _safe_item_quantity(source.item_id, quantity),
        })
        return InventoryItem(**values)

    def _send_original_war_panel_text(self, fields: list[str]) -> bool:
        """Encode the cross-server panel actions shared with the Nya client."""
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == 0 and len(fields) >= 4:
            rows = [
                row.split("&")
                for row in fields[2].split("@")
                if row and row != "-"
            ]
            body.extend(struct.pack("<i", len(rows)))
            for values in rows:
                values.extend(["0", "", "0"])
                body.extend(struct.pack("<i", self._safe_int(values[0], 0)))
                body.extend(self._original_utf(values[1]))
                body.extend(struct.pack("<i", self._safe_int(values[2], 0)))
            body.extend(struct.pack("<i", self._safe_int(fields[3], 0)))
        elif action == 1 and len(fields) >= 6:
            body.extend(
                struct.pack(
                    "<4i",
                    *(self._safe_int(value, 0) for value in fields[2:6]),
                )
            )
        elif action in {2, 5, 7} and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif action == 3 and len(fields) >= 3:
            rows = [
                row.split("&")
                for row in fields[2].split("@")
                if row and row != "-"
            ]
            body.extend(struct.pack("<i", len(rows)))
            for values in rows:
                values.extend(["0"] * max(0, 9 - len(values)))
                body.extend(
                    struct.pack(
                        "<iii",
                        self._safe_int(values[0], 0),
                        self._safe_int(values[1], 0),
                        self._safe_int(values[2], 0),
                    )
                )
                body.extend(self._original_utf(values[3]))
                body.extend(struct.pack("<i", self._safe_int(values[4], 0)))
                body.extend(self._original_utf(values[5]))
                body.extend(
                    struct.pack(
                        "<3i",
                        self._safe_int(values[6], 0),
                        self._safe_int(values[7], 0),
                        self._safe_int(values[8], 0),
                    )
                )
        elif action == 4 and len(fields) >= 3:
            target = self._character_info_session(
                self._safe_int(fields[2], -1)
            )
            if target is None:
                return False
            body.extend(target._original_character_full_info_payload())
        elif action == 6 and len(fields) >= 4:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            body.extend(self._original_utf(fields[3]))
        else:
            return False
        self.send_original_packet(ServerOpcode.WAR_PANEL_ACTION, bytes(body))
        return True

    def _send_original_war_worldcup_text(self, fields: list[str]) -> bool:
        """Encode opcode 2312 exactly as WarWorldcupProcessor decodes it."""
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == 0 and len(fields) >= 7:
            rows = [row.split("&") for row in fields[2].split("@")]
            rows.extend([["-1", "0", "", "0", "0"]] * max(0, 32 - len(rows)))
            for values in rows[:32]:
                values.extend(["0"] * max(0, 5 - len(values)))
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(values[0], -1),
                        self._safe_int(values[1], 0),
                    )
                )
                body.extend(self._original_utf(values[2]))
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(values[3], 0),
                        self._safe_int(values[4], 0),
                    )
                )
            body.extend(
                struct.pack(
                    "<4i",
                    *(self._safe_int(value, 0) for value in fields[3:7]),
                )
            )
        elif action in {1, 2}:
            pass
        elif action in {3, 4, 5} and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        else:
            return False
        self.send_original_packet(ServerOpcode.WAR_WORLDCUP, bytes(body))
        return True

    def _original_muye_player(self, values: list[str]) -> bytes:
        values = values + ["0"] * max(0, 5 - len(values))
        return b"".join(
            (
                struct.pack("<i", self._safe_int(values[0], 0)),
                self._original_utf(values[1]),
                struct.pack(
                    "<3i",
                    self._safe_int(values[2], 0),
                    self._safe_int(values[3], 0),
                    self._safe_int(values[4], 0),
                ),
            )
        )

    def _send_original_muye_battle_text(self, fields: list[str]) -> bool:
        """Encode every MuyeBattleProcessor response used by the shared battle."""
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        fixed_widths = {0: 2, 1: 5, 4: 3, 5: 1, 6: 3, 7: 9, 8: 1, 9: 1, 10: 1, 11: 1}
        if action in fixed_widths:
            width = fixed_widths[action]
            if len(fields) < width + 2:
                return False
            body.extend(
                struct.pack(
                    f"<{width}i",
                    *(self._safe_int(value, 0) for value in fields[2 : width + 2]),
                )
            )
        elif action == 2 and len(fields) >= 7:
            body.extend(self._original_muye_player(fields[2:7]))
        elif action == 3 and len(fields) >= 3:
            rows = [
                row.split("&")
                for row in fields[2].split("@")
                if row and row != "-"
            ]
            body.extend(struct.pack("<i", len(rows)))
            for values in rows:
                body.extend(self._original_muye_player(values))
        else:
            return False
        self.send_original_packet(ServerOpcode.MUYE_BATTLE, bytes(body))
        return True

    def _original_copy_player(self, values: list[str]) -> bytes:
        values = values + ["0"] * max(0, 7 - len(values))
        return b"".join(
            (
                struct.pack(
                    "<ii",
                    self._safe_int(values[0], 0),
                    self._safe_int(values[1], 0),
                ),
                self._original_utf(values[2]),
                struct.pack(
                    "<ii",
                    self._safe_int(values[3], 0),
                    self._safe_int(values[4], 0),
                ),
                self._original_utf(values[5]),
                struct.pack("<i", self._safe_int(values[6], 0)),
            )
        )

    def _original_war_stat_player(self, values: list[str], end: bool) -> bytes:
        width = 12 if end else 9
        values = values + ["0"] * max(0, width - len(values))
        numeric_tail = values[3:width]
        return b"".join(
            (
                struct.pack(
                    "<ii",
                    self._safe_int(values[0], 0),
                    self._safe_int(values[1], 0),
                ),
                self._original_utf(values[2]),
                struct.pack(
                    f"<{len(numeric_tail)}i",
                    *(self._safe_int(value, 0) for value in numeric_tail),
                ),
            )
        )

    def _send_original_war_3v3_text(self, opcode: int, fields: list[str]) -> bool:
        """Encode the shared 3v3 registration, countdown, and scoreboard packets."""
        if opcode == op(ServerOpcode.WAR_3V3_PANEL_ACTION) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 0 and len(fields) >= 11:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
                body.extend(self._original_copy_player(fields[3:10]))
                rows = [
                    row.split("&")
                    for row in fields[10].split("@")
                    if row and row != "-"
                ]
                body.extend(struct.pack("<i", len(rows)))
                for values in rows:
                    body.extend(self._original_copy_player(values))
            elif action == 1 and len(fields) >= 4:
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], 0),
                    )
                )
            elif action == 2 and len(fields) >= 3:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            else:
                return False
            self.send_original_packet(ServerOpcode.WAR_3V3_PANEL_ACTION, bytes(body))
            return True
        if opcode == op(ServerOpcode.WAR_3V3_COUNT_DOWN) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.WAR_3V3_COUNT_DOWN,
                struct.pack(
                    "<ii",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.WAR_3V3_SOMEONE_LEAVE_MATCHING):
            self.send_original_packet(ServerOpcode.WAR_3V3_SOMEONE_LEAVE_MATCHING, b"")
            return True
        if opcode == op(ServerOpcode.WAR_3V3_START_INFO) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.WAR_3V3_START_INFO,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        if opcode in {
            op(ServerOpcode.WAR_3V3_STATICS_DURING),
            op(ServerOpcode.WAR_3V3_STATICS_END),
        }:
            end = opcode == op(ServerOpcode.WAR_3V3_STATICS_END)
            minimum = 5 if end else 4
            if len(fields) < minimum:
                return False
            rows = [
                row.split("&")
                for row in fields[4 if end else 3].split("@")
                if row and row != "-"
            ]
            width = 12 if end else 9
            while len(rows) < 6:
                rows.append(["0", "0", ""] + ["0"] * (width - 3))
            header_values = fields[1:4] if end else fields[1:3]
            body = bytearray(
                struct.pack(
                    f"<{len(header_values)}i",
                    *(self._safe_int(value, 0) for value in header_values),
                )
            )
            for values in rows[:6]:
                body.extend(self._original_war_stat_player(values, end))
            self.send_original_packet(opcode, bytes(body))
            return True
        return False

    def _send_original_copy_text(self, fields: list[str]) -> bool:
        """Encode the shared copy lifecycle for Nya's CopyProcessor."""
        if len(fields) < 2:
            return False
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == 0 and len(fields) >= 4:
            rows = [] if fields[2] == "-" else fields[2].split("@")
            body.extend(struct.pack("<i", len(rows)))
            for row in rows:
                values = row.split("&")
                values.extend(["0", "0"])
                body.extend(struct.pack("<2i", self._safe_int(values[0], 0), self._safe_int(values[1], 0)))
            body.extend(struct.pack("<i", self._safe_int(fields[3], 0)))
        elif action == 1 and len(fields) >= 4:
            body.extend(struct.pack("<2i", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0)))
        elif action in {2, 6, 10} and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif action == 4 and len(fields) >= 5:
            body.extend(struct.pack("<3i", *(self._safe_int(value, 0) for value in fields[2:5])))
        elif action == 5 and len(fields) >= 7:
            body.extend(struct.pack("<5i", *(self._safe_int(value, 0) for value in fields[2:7])))
        elif action == 7 and len(fields) >= 4:
            body.extend(struct.pack("<2i", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0)))
        elif action == 8 and len(fields) >= 4:
            rows = [] if fields[3] == "-" else fields[3].split("@")
            body.extend(struct.pack("<2i", self._safe_int(fields[2], 0), len(rows)))
            for row in rows:
                values = row.split("&")
                values.extend(["0", "0"])
                body.extend(struct.pack("<2i", self._safe_int(values[0], 0), self._safe_int(values[1], 0)))
        elif action == 9 and len(fields) >= 4:
            body.extend(struct.pack("<i?", self._safe_int(fields[2], 0), bool(self._safe_int(fields[3], 0))))
        elif action == 3:
            # The mature server currently uses single-player entry (action 5).
            # Keep the multiplayer confirmation shape available for shared callers.
            if len(fields) < 11:
                return False
            body.extend(struct.pack("<2i", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0)))
            values = fields[4:11]
            body.extend(struct.pack("<2i", self._safe_int(values[0], 0), self._safe_int(values[1], 0)))
            body.extend(self._original_utf(values[2]))
            body.extend(struct.pack("<2i", self._safe_int(values[3], 1), self._safe_int(values[4], 300)))
            body.extend(self._original_utf(values[5]))
            body.extend(struct.pack("<i", self._safe_int(values[6], 0)))
            body.extend(struct.pack("<i", 0))
        else:
            return False
        self.send_original_packet(ServerOpcode.COPY_ACTION, bytes(body))
        return True
