"""The player's own movement and map changes: the movement packets in and out, warping between maps, portals and walk speed.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits MovementMixin."""
from __future__ import annotations

import struct
import time
from game_data_catalog import (
    DEFAULT_MAP_ID,
    EquipmentAttribute,
    FLYING_RAIJIN_INSTANT_SKILL_ID,
    FLYING_RAIJIN_MARK_SKILL_ID,
    GAME_DATA_CATALOG,
    StatType,
)
from game_entities import InventoryItem
from protocol import (
    ClientOpcode,
    PLAYER_MOVEMENT_ACTION_MAX,
    PLAYER_MOVEMENT_ACTION_MIN,
    PLAYER_MOVEMENT_ACTION_STAND,
    ServerOpcode,
    decode_movement_list,
    movement_status,
    op,
)
from server_support import (
    CombatBuffType,
    CultivationAttribute,
    DEFAULT_X,
    DEFAULT_Y,
    InventoryType,
    PLAYER_MOVEMENT_ACTION_LADDER,
    PLAYER_MOVEMENT_ACTION_ROPE,
    PLAYER_MOVEMENT_ACTION_SIT0,
    PLAYER_MOVEMENT_ACTION_SIT1,
    PLAYER_MOVEMENT_FLAG_CLIMBING,
    PLAYER_MOVEMENT_FLAG_GROUNDED,
    PetSpeedField,
    QuestState,
)
from world_map import DEFAULT_FOOTHOLD


class MovementMixin:
    @staticmethod
    def _decode_original_movement_list(
        payload: bytes,
        offset: int,
        start_x: int,
        start_y: int,
    ) -> tuple[int, int]:
        """Decode the final point from MovementList.encode after a life header."""
        if offset >= len(payload):
            return start_x, start_y
        count = payload[offset]
        offset += 1
        last_x, last_y = start_x, start_y
        sizes = {0: 16, 1: 8, 2: 10, 3: 14}
        for _ in range(count):
            if offset >= len(payload):
                raise ValueError("truncated original life movement")
            movement_type = payload[offset]
            size = sizes.get(movement_type)
            if size is None or offset + size > len(payload):
                raise ValueError("unsupported original life movement")
            if movement_type in {0, 1, 2, 3}:
                last_x, last_y = struct.unpack_from("<hh", payload, offset + 1)
            offset += size
        return last_x, last_y

    def _decode_original_movement(self, payload: bytes) -> tuple[int, ...]:
        """Return the final MovementList point in handle_move's text field order."""
        fields, end = decode_movement_list(payload, self.x, self.y)
        # Preserve the client's complete MovementList for native peers. Rebuilding
        # only its final point makes remote movement visibly jump and drops the
        # intermediate animation fragments.
        self._last_original_movement_list_payload = bytes(payload[4:end])
        return fields

    def _original_warp_char_info_payload(self) -> bytes:
        """Build the minimum complete CharacterWarpInfo required before map creation."""
        character = self.character
        special_items = self._original_special_equipment_lists()
        skills = [(0, 1, 0)] + [
            (
                skill.skill_id,
                skill.level,
                skill.master_level,
            )
            for skill in sorted(self.store.state.skills.values(), key=lambda item: item.skill_id)
            if skill.skill_id != 0
        ]
        skill_payload = b"".join(struct.pack("<iii", *skill) for skill in skills[:0xFFFF])
        return b"".join(
            (
                # CharacterWarpInfo starts with channelId and channelType.
                # A hard-coded 1 made both Ruffle and native Flash overwrite a
                # successfully consumed 2/3-line ticket back to line 1.
                struct.pack("<ii", self.line_id, 0),
                self._original_character_stats_payload(),
                struct.pack("<B", 50),
                self._original_utf(character.name),
                struct.pack("<ddd", 0.0, 0.0, float(self.store.state.coupon_money)),
                struct.pack("<i", self.store.state.bag_capacity),
                self._original_item_list_payload(special_items["ShenQi"]),
                self._original_item_list_payload(special_items["HunJie"]),
                self._original_item_list_payload(special_items["LingQi"]),
                # 原版 `CharacterWarpInfo.decode` 在 lingQiItems 之后就是 renJuItems
                # （`CharacterWarpInfo.as:79-81`）；漏发这一段 = 客户端忍具槽(-24)永远空。
                self._original_item_list_payload(special_items["RenJu"]),
                struct.pack("<H", len(skills[:0xFFFF])),
                skill_payload,
                struct.pack("<HBBB", 0, self.store.state.storage_capacity, 0, 0),
                struct.pack("<i", int(time.time())),
            )
        )

    def _original_warp_to_map_payload(self) -> bytes:
        """Place the local character at its isolated-save map coordinates."""
        timestamp = int(time.time() * 1000) & 0xFFFFFFFFFFFFFFFF
        return struct.pack(
            "<iiB3H2I",
            1,
            self.character.map_id,
            128,
            max(0, min(0xFFFF, self.x)),
            max(0, min(0xFFFF, self.y)),
            max(0, min(0xFFFF, self.character.hp)),
            timestamp & 0xFFFFFFFF,
            timestamp >> 32,
        )

    def _repair_mismatched_default_position(self) -> None:
        """Replace a leaked Final Valley default with this map's own spawn."""
        if self.current_map is None or self.current_map.map_id == DEFAULT_MAP_ID:
            return
        saved_position = (
            self.character.x,
            self.character.y,
            self.character.foothold,
        )
        if saved_position != (DEFAULT_X, DEFAULT_Y, DEFAULT_FOOTHOLD):
            return
        self._place_character_at_map_spawn(self.current_map.map_id)

    def handle_portal_panel_confirmation(self, read_str: str) -> None:
        """Apply one native Boss-room dialog response exactly once."""
        fields = self._request_fields(read_str, ClientOpcode.PORTAL_PANEL)
        pending = self.pending_map_confirmation
        if len(fields) < 2 or pending is None:
            return
        request_id = self._safe_int(fields[0], -1)
        accepted = fields[1].strip().lower() in {"1", "true"}
        if request_id != pending.request_id:
            return
        self.pending_map_confirmation = None
        if (
            not accepted
            or pending.expires_at < time.monotonic()
            or self.character.map_id != pending.source_map_id
            or GAME_DATA_CATALOG.get_map(pending.target_map_id) is None
        ):
            return
        if self._reject_boss_locked_map_change():
            return
        if pending.use_paper_crane:
            paper_crane_id = 16_000_010
            if self._inventory_item_quantity(paper_crane_id) < 1:
                self._send_system_chat(
                    "\u9700\u8981\u4e00\u4e2a\u7ea2\u8272\u5343\u7eb8\u9e64\u624d\u80fd\u7acb\u5373\u4f20\u9001\u3002"
                )
                return
            with self.store.lock:
                inventory_changes = self._consume_inventory_quantity(
                    paper_crane_id,
                    1,
                )
                self.store.save()
            for item, removed in inventory_changes:
                if removed:
                    self._send_inventory_clear(item.slot, InventoryType.BAG)
                else:
                    self._send_inventory_update(item, from_drop=0)
        self._warp_to_map(
            pending.target_map_id,
            pending.entry_portal_id,
            pending.exact_position,
        )
        if pending.auto_talk and pending.target_npc_template_id > 0:
            live_npc = next(
                (
                    npc
                    for npc in self.npcs.values()
                    if npc.template_id == pending.target_npc_template_id
                ),
                None,
            )
            if live_npc is not None:
                self.active_npc_object_id = live_npc.object_id
                self._send_current_npc_dialog(live_npc)

    def _foreign_spawn_movement_state(self) -> tuple[int, int]:
        """Return the latest client-authored pose for late-visible peers."""
        if self.healing_active:
            return PLAYER_MOVEMENT_FLAG_GROUNDED, PLAYER_MOVEMENT_ACTION_SIT0
        action = int(self.player_movement_action)
        if not PLAYER_MOVEMENT_ACTION_MIN <= action <= PLAYER_MOVEMENT_ACTION_MAX:
            action = PLAYER_MOVEMENT_ACTION_STAND
        flag = int(self.player_movement_flag)
        if not 0 <= flag <= 7:
            flag = (
                PLAYER_MOVEMENT_FLAG_CLIMBING
                if action in {PLAYER_MOVEMENT_ACTION_LADDER, PLAYER_MOVEMENT_ACTION_ROPE}
                else PLAYER_MOVEMENT_FLAG_GROUNDED
            )
        return flag, action

    @staticmethod
    def _movement_status(action: int, direction: int = 0) -> int:
        return movement_status(action, direction)

    def _warp_to_map(
        self,
        map_id: int,
        entry_portal_id: str | None = None,
        exact_position: tuple[int, int] | None = None,
    ) -> None:
        """Switch maps through an authored portal or restore an exact pre-copy position."""
        target_map = GAME_DATA_CATALOG.get_map(map_id)
        if target_map is None:
            return
        if (
            self.active_hero_copy_id is not None
            and self.active_hero_map_id
            and map_id != self.active_hero_map_id
        ):
            self.active_hero_copy_id = None
            self.active_hero_map_id = 0
            self.active_hero_boss_id = 0
            self.active_hero_return_map_id = None
            self.active_hero_return_position = None
            self.active_hero_finished = False
            self.active_hero_return_at = 0.0
            self.copy_instance_id = 0
        if (
            self.active_pve_level
            and self.active_pve_map_id
            and map_id != self.active_pve_map_id
        ):
            self.active_pve_level = 0
            self.active_pve_return_map_id = None
            self.active_pve_return_position = None
            self.active_pve_finished = False
            self.active_pve_map_id = 0
            self.copy_instance_id = 0
        if self.character.level < target_map.required_level:
            self._send_system_chat(
                f"进入 {target_map.name} 需要达到 {target_map.required_level} 级。"
            )
            return
        entry = (
            target_map.portals.get(str(entry_portal_id))
            if entry_portal_id is not None
            else target_map.spawn_portal()
        )
        if entry is None:
            return
        self._clear_monster_aggro_for_character()
        self._clear_shadow_clones()
        if self.flying_raijin_mark is not None:
            self._send_flying_raijin_buff_state(
                FLYING_RAIJIN_MARK_SKILL_ID,
                active=False,
            )
        if self.flying_raijin_instant_chain_until:
            self._send_flying_raijin_buff_state(
                FLYING_RAIJIN_INSTANT_SKILL_ID,
                active=False,
            )
        self.flying_raijin_mark = None
        self.flying_raijin_instant_chain_until = 0.0
        self.pending_map_confirmation = None
        self._reset_boss_teleport_lock()
        previous_map_id = self.character.map_id
        preserve_artifact_key = bool(
            self.hub is not None
            and self.hub.artifact_war.holder_id == self.character.character_id
            and self.hub.artifact_war.phase == "intermission"
        )
        if (
            map_id != previous_map_id
            and map_id != 501_000_000
            and not preserve_artifact_key
        ):
            self._release_global_battle_items("map-change")
        if self.hub is not None and self.entered_game:
            self.hub.before_map_change(self)
        self.current_map = target_map
        self.character.map_id = map_id
        if map_id not in self.store.state.progression.visited_maps:
            self.store.state.progression.visited_maps.append(map_id)
        self.x, self.y = exact_position if exact_position is not None else (entry.x, entry.y)
        self.character.x = self.x
        self.character.y = self.y
        self.position_history = []
        self._record_position_sample()
        with self.combat_lock:
            self.pending_pvp_hits.clear()
        self.pending_monster_hits.clear()
        self.pending_pve_settlements.clear()
        self.pending_pve_settlement_cast_ids.clear()
        self.player_knockback_guard_until = 0.0
        self.player_knockback_origin = None
        # Foothold ids are map-local. Keeping the previous map's id makes Boss
        # pathfinding chase a floor that does not exist at the player's position.
        entry_floor = target_map.foothold_below(self.x, self.y)
        if entry_floor is not None:
            self.character.foothold = entry_floor.foothold_id
        if self.scheduled_warfield_section:
            raw_warfield = GAME_DATA_CATALOG.huodong_config(
                self.scheduled_warfield_section
            )
            warfield_config = (
                raw_warfield.get("0")
                if isinstance(raw_warfield.get("0"), dict)
                else {}
            )
            warfield_map_id = self._safe_int(warfield_config.get("mapid"), 0)
            if map_id != warfield_map_id:
                self._clear_scheduled_warfield_state()
        self.last_map_change_at = time.monotonic()
        self.last_arrival_portal_id = entry.portal_id if exact_position is None else None
        self._prepare_map_objects()
        if self.hub is not None and self.entered_game:
            self.hub.bind_world_state(self)
        self._sync_scheduled_events(publish=False)
        with self.store.lock:
            self.store.save()
        # For normal map entry, use the native spawnPoint contract and let the
        # client resolve the portal's authored coordinates and foothold. Mode 128
        # is reserved for explicit saved/copy return coordinates only.
        self._send_warp(entry.portal_id if exact_position is None else "128")
        self._send_authored_copy_map_notice(previous_map_id, map_id)
        if (
            previous_map_id in self.LOST_FOREST_MAP_IDS
            or map_id in self.LOST_FOREST_MAP_IDS
        ):
            self._send_stats({StatType.WALK_SPEED: self._current_walk_speed()})
            # Both Flash runtimes can restore the cached character attributes
            # after the map loader consumes the warp packet. Replay the
            # authoritative map-scoped speed once loading has settled.
            self.pending_walk_speed_refresh_at = time.monotonic() + 1.0
        self._send_current_map_objects()
        self._send_wave_memorial_corpses()
        self._send_current_map_rank()
        self._send_local_flag_spawn()
        self._send_active_pets()
        self._send_npc_quest_status()
        self._refresh_weather(force=True)
        self._schedule_weather_refresh()
        if previous_map_id != map_id and any(
            self._safe_int(entry.get("mapId"), 0) == map_id
            for entry in GAME_DATA_CATALOG.wang_boss_entries()
        ):
            self._send_native_server_message(
                "\u5df2\u8fdb\u5165Boss\u5730\u56fe\uff0c\u8bf7\u6ce8\u610f\u9996\u9886\u653b\u51fb\u548c\u6b7b\u4ea1\u60e9\u7f5a\u3002",
                16,
            )
        if self.hub is not None and self.entered_game:
            self.hub.after_map_change(self)
            party = self.hub.party_for(self.character.character_id)
            if party is not None:
                self._broadcast_party_status(party)
            self.pending_peer_snapshot_at = time.monotonic() + 1.0
        if self.entered_game:
            self._trigger_editor_events("进入地图", {"map_id": map_id})

    def handle_move_to_npc_map(self, read_str: str) -> None:
        """Honor the native cross-map NPC navigation and red-paper-crane request."""
        fields = self._request_fields(read_str, ClientOpcode.MOVETO_NPCMAP)
        if len(fields) < 5:
            return
        npc_template_id, map_id, portal_id, use_bird, auto_talk = (
            self._safe_int(value, 0) for value in fields[:5]
        )
        free_vip_card_transfer = bool(use_bird) and self._has_active_vip_card()
        if use_bird and (
            self.active_copy_id is not None
            or self.active_hero_copy_id is not None
        ):
            self._send_character_notice("副本战斗中不能使用红色千纸鹤传送。")
            return
        if self._reject_boss_locked_map_change():
            return
        target_map = GAME_DATA_CATALOG.get_map(map_id)
        if target_map is None:
            self._send_system_chat("目标地图不存在，无法传送。")
            return
        scheduled_warfield = self._scheduled_warfield_for_map(map_id)
        if scheduled_warfield is not None:
            section_name, label = scheduled_warfield
            self._enter_scheduled_warfield(section_name, label)
            return
        target_npc = next(
            (npc for npc in target_map.npcs if npc.template_id == npc_template_id),
            None,
        )
        if npc_template_id > 0 and target_npc is None:
            self._send_system_chat("目标 NPC 不在该地图，无法传送。")
            return
        entry_portal_id = (
            str(portal_id)
            if portal_id and str(portal_id) in target_map.portals
            else None
        )
        exact_position = (
            (target_npc.x, target_npc.y)
            if target_npc is not None and use_bird
            else None
        )
        if self._request_boss_map_confirmation(
            map_id,
            entry_portal_id,
            exact_position,
            use_paper_crane=bool(use_bird) and not free_vip_card_transfer,
            target_npc_template_id=npc_template_id,
            auto_talk=bool(auto_talk),
        ):
            return
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        if use_bird and not free_vip_card_transfer:
            paper_crane_id = 16_000_010
            if self._inventory_item_quantity(paper_crane_id) < 1:
                self._send_system_chat("需要一个红色千纸鹤才能立即传送。")
                return
            with self.store.lock:
                inventory_changes = self._consume_inventory_quantity(paper_crane_id, 1)
                self.store.save()
        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._warp_to_map(
            map_id,
            entry_portal_id,
            exact_position,
        )
        if auto_talk and target_npc is not None:
            live_npc = next(
                (npc for npc in self.npcs.values() if npc.template_id == npc_template_id),
                None,
            )
            if live_npc is not None:
                self.active_npc_object_id = live_npc.object_id
                self._send_current_npc_dialog(live_npc)

    def _send_warp(self, spawn_portal_id: str = "0") -> None:
        """Warp the player to the current map and selected original portal coordinates."""
        milliseconds = time.time_ns() // 1_000_000
        high = milliseconds >> 32
        low = milliseconds & 0xFFFFFFFF
        spawn_point = self._safe_int(spawn_portal_id, 0)
        self.send_text(
            f"{op(ServerOpcode.WARP_TO_MAP)}:1:{self.character.map_id}:{spawn_point}:{self.x}:{self.y}:"
            f"{self.character.hp}:{high}:{low}"
        )
        # WarpToMapInfo.characterHp is an unsigned 16-bit field in the original
        # protocol.  Late-game HP can exceed 65535, so the warp packet necessarily
        # truncates it and DataCenter.updateByWarpToMapInfo temporarily overwrites the
        # client's real HP with that clipped value.  Immediately restore the full
        # 32-bit resource pairs; otherwise auto-potion logic sees a false low-HP
        # state and repeatedly requests an item the authoritative server will not
        # consume.
        self._send_authoritative_resources()

    def handle_move(self, read_str: str) -> None:
        """Track client-authoritative movement without echoing a packet that cancels jumping."""
        if self._is_edo_controlled():
            return
        fields = self._request_fields(read_str, ClientOpcode.MOVE_PLAYER)
        if len(fields) >= 2:
            if self._has_active_skill_buff(CombatBuffType.STUN):
                return
            if (
                self._has_active_skill_buff(CombatBuffType.LOSE_JUMP)
                and len(fields) > 2
                and self._safe_int(fields[2], 0) == 2
            ):
                return
            next_x = self._safe_int(fields[0], self.x)
            next_y = self._safe_int(fields[1], self.y)
            now = time.monotonic()
            if (
                self.entered_game
                and self.last_map_change_at
                and now - self.last_map_change_at
                < self.PORTAL_TRANSITION_GUARD_SECONDS
                and (
                    abs(next_x - self.x) > self.POST_WARP_MOVE_MAX_DELTA_X
                    or abs(next_y - self.y) > self.POST_WARP_MOVE_MAX_DELTA_Y
                )
            ):
                return
            if (
                self.player_knockback_guard_until > now
                and self.player_knockback_origin is not None
            ):
                origin_x, origin_y = self.player_knockback_origin
                distance_from_landing = (next_x - self.x) ** 2 + (next_y - self.y) ** 2
                distance_from_origin = (
                    (next_x - origin_x) ** 2 + (next_y - origin_y) ** 2
                )
                # Movement samples already queued before a server-authorized
                # knockback commonly arrive after the landing packet. Ignore
                # only samples that clearly belong to that old origin; nearby
                # post-landing input remains immediately client-authoritative.
                if (
                    distance_from_origin + 80**2 < distance_from_landing
                    and distance_from_landing > 120**2
                ):
                    return
            previous_position = (self.x, self.y)
            self.x = next_x
            self.y = next_y
            if self.x != previous_position[0]:
                self.direction = 0 if self.x > previous_position[0] else 1
            self.character.x = self.x
            self.character.y = self.y
            self._record_position_sample(now)
            if self.player_knockback_guard_until and now >= self.player_knockback_guard_until:
                self.player_knockback_guard_until = 0.0
                self.player_knockback_origin = None
            if self.current_map is not None:
                current_floor = self.current_map.foothold_below(self.x, self.y)
                if current_floor is not None:
                    self.character.foothold = current_floor.foothold_id
            movement_action = self._safe_int(
                fields[2],
                PLAYER_MOVEMENT_ACTION_STAND,
            ) if len(fields) > 2 else PLAYER_MOVEMENT_ACTION_STAND
            movement_flag = self._safe_int(
                fields[5],
                PLAYER_MOVEMENT_FLAG_GROUNDED,
            ) if len(fields) > 5 else PLAYER_MOVEMENT_FLAG_GROUNDED
            self.player_movement_action = (
                movement_action
                if PLAYER_MOVEMENT_ACTION_MIN
                <= movement_action
                <= PLAYER_MOVEMENT_ACTION_MAX
                else PLAYER_MOVEMENT_ACTION_STAND
            )
            self.player_movement_flag = (
                movement_flag if 0 <= movement_flag <= 7 else PLAYER_MOVEMENT_FLAG_GROUNDED
            )
            ## 原版这条在**客户端**（`HealHandler.tick():176-182`）：`nowInHeal` 且
            ## `movementAction` 离开 SIT0/SIT1（或者挨打）⇒ 当场 `requestHealStop()`。
            ## 客户端那一侧已经照抄（`玩家.gd` 按键即停 + 每帧兜底，都会上行 86:2）；
            ## 这里留一道**服务端兜底**，判据照原版直接用**动作号**，不再看"位置变没变"：
            ## 上一版写成 `moved and not healing_partner_id` ⇒ 双修中移动**永远不断**
            ## （10-17 用户实机报的"一方走了双修不解除"一半就出在这里：客户端漏发一次
            ## 86:2，或者那一帧还没到，服务端就当他还坐着，奖励照发、对面那具一直挂着）。
            ## ⚠ 摆位那一拍坐标会变、但动作是 SIT1 ⇒ 这条不会误伤 `startHealDouble`
            ## 自己那一步（原版同样靠动作号区分）。
            if self.healing_active and self.player_movement_action not in (
                PLAYER_MOVEMENT_ACTION_SIT0,
                PLAYER_MOVEMENT_ACTION_SIT1,
            ):
                self._stop_healing(send_state=True)
            if self.hub is not None and self.entered_game:
                movement_type = self._safe_int(fields[8], 0) if len(fields) > 8 else 0
                payload = ":".join(
                    str(value)
                    for value in (
                        op(ServerOpcode.MOVE_PLAYER),
                        0,
                        self.character.character_id,
                        movement_type,
                        movement_type,
                        self.x,
                        self.y,
                        self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
                        self._safe_int(fields[4], 0) if len(fields) > 4 else 0,
                        self._safe_int(fields[5], 0) if len(fields) > 5 else 0,
                        self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                        self._safe_int(fields[6], 0) if len(fields) > 6 else 0,
                        self._safe_int(fields[7], 0) if len(fields) > 7 else 0,
                    )
                )
                original_movements = getattr(
                    self,
                    "_last_original_movement_list_payload",
                    None,
                )
                for peer in self.hub.visible_peers(self):
                    if original_movements is not None and peer.wire_mode == "original":
                        peer.send_original_packet(
                            ServerOpcode.MOVE_PLAYER,
                            struct.pack(
                                "<Bi",
                                0,
                                self.character.character_id,
                            )
                            + original_movements,
                        )
                    else:
                        peer.send_text(payload)
                if original_movements is not None:
                    del self._last_original_movement_list_payload

    def _record_position_sample(self, now: float | None = None) -> None:
        """Keep a bounded movement history for server-side PVP rewind checks."""
        current = time.monotonic() if now is None else now
        sample = (
            current,
            self.x,
            self.y,
            self.character.map_id,
            self.line_id,
            self.copy_instance_id,
        )
        if (
            not self.position_history
            or self.position_history[-1][1:] != sample[1:]
            or current - self.position_history[-1][0] >= 0.05
        ):
            self.position_history.append(sample)
        cutoff = current - self.PVP_POSITION_HISTORY_SECONDS
        self.position_history = [
            value for value in self.position_history if value[0] >= cutoff
        ][-32:]

    def _move_to_bond_partner(self, *, attack: bool) -> bool:
        """Execute 如影随形 and the teleport phase of 比翼双飞."""
        spouse = self._bond_partner_session()
        if spouse is None or not spouse.entered_game:
            self._send_character_notice("羁绊当前不在线，无法传送。")
            return False
        if spouse.copy_instance_id or self.copy_instance_id:
            self._send_character_notice("副本中无法使用羁绊传送。")
            return False
        self.line_id = spouse.line_id
        self._warp_to_map(
            spouse.character.map_id,
            exact_position=(spouse.x - 30, spouse.y),
        )
        if not attack:
            return True
        candidates = sorted(
            (
                monster
                for monster in self.monsters.values()
                if monster.hp > 0
                and monster.target_character_id == spouse.character.character_id
            ),
            key=lambda monster: (monster.x - spouse.x) ** 2 + (monster.y - spouse.y) ** 2,
        )
        if not candidates:
            return True
        monster = candidates[0]
        damage = self._monster_damage_amount(monster, max(1, self.character.mp * 2))
        monster.hp -= damage
        self._send_visible(
            f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster.object_id}:{damage}"
        )
        self._send_visible(
            f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
            f"{self._monster_hp_percent(monster)}"
        )
        if monster.hp == 0:
            self._handle_monster_killed(monster, critical=False)
        return True

    def _commit_flying_raijin_position(
        self,
        x: int,
        y: int,
        foothold: int,
        *,
        project_to_ground: bool = True,
    ) -> None:
        old_position = (self.x, self.y)
        if project_to_ground and self.current_map is not None:
            x, y, foothold = self.current_map.ground_position(x, y, foothold)
        with self.store.lock:
            self.x = self._short_coordinate(x)
            self.y = self._short_coordinate(y)
            self.character.x = self.x
            self.character.y = self.y
            self.character.foothold = foothold
            self.store.save()
        now = time.monotonic()
        self.player_knockback_origin = old_position
        self.player_knockback_guard_until = (
            now + self.PLAYER_KNOCKBACK_INPUT_GUARD_SECONDS
        )
        self._record_position_sample(now)
        # MOVE_PLAYER command 0 controls foreign Character instances. The local
        # player has a KeyController and ignores that path; command 1 is the
        # original server-forced position packet used by onMovePlayerByServer.
        self.send_text(
            f"{op(ServerOpcode.MOVE_PLAYER)}:1:{self.character.character_id}:0:0:"
            f"{self.x}:{self.y}"
        )
        if self.hub is not None:
            self.hub.broadcast_visible(
                self,
                f"{op(ServerOpcode.MOVE_PLAYER)}:0:{self.character.character_id}:0:0:"
                f"{self.x}:{self.y}:0:0:0:0:0:0",
            )

    def _unscaled_current_walk_speed(self) -> int:
        """Return movement speed from the player and the currently attached pet."""
        if self.character.map_id in self.LOST_FOREST_MAP_IDS:
            return 100
        escort = self.store.state.original_quests.get(8100)
        if escort is not None and QuestState(escort.state) in (
            QuestState.ACTIVE,
            QuestState.READY_TO_COMPLETE,
        ):
            return 100
        base_value = (
            100
            + self._equipped_attribute_bonus(EquipmentAttribute.WALK_SPEED)
            + self._growth_attribute_bonuses()[CultivationAttribute.WALK_SPEED]
            + self._attached_pet_speed_bonus(
                PetSpeedField.WALK,
                EquipmentAttribute.WALK_SPEED,
            )
        )
        if self._has_active_skill_buff(CombatBuffType.DARKSIGHT):
            dark_sight = self._active_skill_buff_value(CombatBuffType.DARKSIGHT)
            base_value = max(
                1,
                round(base_value * max(0.0, 100.0 + dark_sight) / 100.0),
            )
        slow = max(
            self._active_skill_buff_value(CombatBuffType.SLOW),
            self._active_skill_buff_value(CombatBuffType.FIX_SLOW),
        )
        base_value = max(
            1,
            round(base_value * max(0.0, 100.0 - slow) / 100.0),
        )
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._active_item_parameter("wlkspeed_rate"),
            flat_bonus=self._active_item_parameter("wlkspeed"),
        ) + self._editor_buff_bonus("移动速度")

    def _current_walk_speed(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_walk_speed())
