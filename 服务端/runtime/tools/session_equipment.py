"""Equipment: forging, strengthening, gems, inlays, badges, cards and cultivation.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits EquipmentMixin."""
from __future__ import annotations

import struct
import threading
import time
from dataclasses import replace
from game_data_catalog import (
    CardNodeDefinition,
    EQUIPMENT_ATTRIBUTE_BY_NAME,
    EquipmentAttribute,
    EquipmentDefinition,
    EquipmentPosition,
    GAME_DATA_CATALOG,
    ItemDefinition,
    ItemId,
    MapId,
    StatType,
)
from game_entities import InventoryItem
from protocol import ClientOpcode, ServerOpcode, op
from server_support import (
    CHARACTER_EQUIPPED_POSITIONS,
    CombatBuffType,
    CultivationAttribute,
    CultivationResponseAction,
    EDO_TENSEI_CONTROL_SECONDS,
    ForgeResult,
    InventoryType,
    InventoryUpdateFlag,
    KUN_CHONG_EQUIPPED_POSITIONS,
    KUN_CHONG_ITEM_IDS,
    LING_QI_COLORS,
    LING_QI_FACES,
    LUCKY_HELP_ITEM_ID,
    LUCKY_MAX_COUNT,
    LUCKY_STONE_NEED,
    LingQiAction,
    MaiAction,
    OriginalQuestProgress,
    PendingMaiExplosion,
    PersistedMaiExplosion,
    QuestState,
    ShopConfirmCode,
    TREASURE_EQUIPMENT_TABLES,
    War3V3Match,
    YATA_MIRROR_ITEM_IDS,
    _item_stack_limit,
    apply_nya208_transform_card_profile,
    badge_aptitude_for_item_id,
    equipment_plus_attribute_count,
)
from typing import Any

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class EquipmentMixin:
    def _start_runtime_thread(self) -> None:
        """Run world maintenance independently from the TCP reader."""
        if not self._async_outbound or self._runtime_thread is not None:
            return
        self._runtime_thread = threading.Thread(
            target=self._run_runtime_loop,
            name=f"runtime-{self.address[0]}:{self.address[1]}",
            daemon=True,
        )
        self._runtime_thread.start()

    def _original_equipped_look_payload(self) -> bytes:
        """Serialize CharacterLook's compact EquippedInfoList."""
        rows = [
            (item.slot, item.item_id)
            for item in sorted(
                self.store.state.inventory.values(),
                key=lambda value: value.slot,
            )
            if item.slot < 0 and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
        ]
        return struct.pack("<H", len(rows)) + b"".join(
            struct.pack("<ii", slot, item_id) for slot, item_id in rows
        )

    def _original_special_equipment_lists(self) -> dict[str, list[InventoryItem]]:
        """Group equipped ItemCodec families used by character bootstrap and profiles."""
        grouped = {"ShenQi": [], "HunJie": [], "LingQi": [], "RenJu": []}
        for item in sorted(
            self.store.state.inventory.values(), key=lambda value: value.slot
        ):
            section = self._inventory_item_section(item)
            if item.slot < 0 and section in grouped:
                grouped[section].append(item)
        return grouped

    def _equipped_shenqi_ids(self) -> list[int]:
        """Return equipped artifacts which select Nya's original foot aura."""
        return sorted(
            {
                int(item.item_id)
                for item in self.store.state.inventory.values()
                if item.slot
                in {
                    op(EquipmentPosition.NINJA_TOOL_SWORD),
                    op(EquipmentPosition.NINJA_TOOL_MIRROR),
                }
                and self._inventory_item_section(item) == "ShenQi"
            }
        )

    def _send_equipped_info(self) -> None:
        """Initialize ordinary CocoEquip slots before the equipment window loads."""
        equipped = sorted(
            (
                item
                for item in self.store.state.inventory.values()
                if -199 <= item.slot < 0
                and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
            ),
            key=lambda item: item.slot,
        )
        payload = "@".join(self._encode_item_payload(item) for item in equipped) or "-"
        self.send_text(f"{op(ServerOpcode.EQUIPPED_INFO)}:{payload}")

    def _special_equipped_payload(self, section_name: str) -> str:
        """Encode one CharacterWarpInfo special-equipment list by GameData family."""
        encoded = "@".join(
            self._encode_item_payload(item)
            for item in sorted(self.store.state.inventory.values(), key=lambda value: value.slot)
            if item.slot < 0
            and (definition := GAME_DATA_CATALOG.get_item_definition(item.item_id)) is not None
            and definition.section == section_name
        )
        return encoded or "-"

    def _encode_equipped_appearance(self) -> str:
        """Encode every worn item in CharacterLook.myEquipments field order."""
        equipped = sorted(
            (
                item
                for item in self.store.state.inventory.values()
                if item.slot < 0 and item.slot != op(EquipmentPosition.TRANSFORM)
            ),
            key=lambda item: item.slot,
        )
        return "@".join(f"{item.slot}&{item.item_id}" for item in equipped) or "-"

    def _send_native_server_message(self, message: str, message_type: int = 5) -> None:
        """Show gameplay guidance as the client's native yellow floating notice."""
        self._send_character_notice(message)

    def _character_info_equipment(self) -> str:
        """Encode ordinary worn character and insect items for CharacterFullInfo."""
        return "@".join(
            self._encode_item_payload(item)
            for item in sorted(self.store.state.inventory.values(), key=lambda value: value.slot)
            if item.slot < 0 and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
        ) or "-"

    def _sync_bond_ring_equipment(self, *, notify: bool = False) -> None:
        """Reconcile the account bond with the character's hidden half-ring slot."""
        account = self.accounts.account_by_id(self.account_id) if self.account_id else None
        expected = int(account.get("bondHalfRingItem", 0)) if account else 0
        ring_slot = op(EquipmentPosition.COUPLE_RING)
        current = self.store.state.inventory.get(ring_slot)
        changed = False
        removed = False
        with self.store.lock:
            if expected <= 0:
                if current is not None and self._inventory_item_section(current) == "HunJie":
                    self.store.state.inventory.pop(ring_slot, None)
                    changed = removed = True
            elif current is None:
                current = InventoryItem(
                    item_id=expected,
                    slot=ring_slot,
                    quantity=1,
                    unique_id=int(time.time_ns() % 9_000_000_000),
                    can_trade=False,
                )
                self.store.state.inventory[ring_slot] = current
                changed = True
            elif current.item_id != expected or current.can_trade:
                current.item_id = expected
                current.quantity = 1
                current.can_trade = False
                changed = True
            if changed:
                self.store.save()
        if notify and changed:
            if removed:
                self._send_inventory_clear(ring_slot, InventoryType.EQUIPPED)
            elif current is not None:
                self._refresh_inventory_item(current)

    def _ninja_3v3_start_matching(self) -> None:
        if self.hub is None or not self.entered_game:
            self._ninja_3v3_party_error("请先进入游戏")
            return
        required_channel, required_level, target_map_id = self._ninja_3v3_rules()
        party = self.hub.party_for(self.character.character_id)
        sessions = self.hub.party_sessions(party) if party else []
        if self.line_id != required_channel:
            self._ninja_3v3_party_error(f"该玩法仅开放于{required_channel}线")
            return
        if party is None or party.leader_id != self.character.character_id:
            self._ninja_3v3_party_error("只有队长可以发起匹配")
            return
        if len(party.member_ids) != 3 or len(sessions) != 3:
            self._ninja_3v3_party_error("需要3名在线队员才能匹配")
            return
        if (
            not all(
                member.entered_game
                and member.line_id == required_channel
                and member.character.level >= required_level
                and member.war_3v3_match_id <= 0
                and member.active_copy_id is None
                for member in sessions
            )
            or GAME_DATA_CATALOG.get_map(target_map_id) is None
        ):
            self._ninja_3v3_party_error("队伍成员必须在3线且达到60级")
            return
        waiting_seconds = max(
            1,
            self._safe_int(
                (GAME_DATA_CATALOG.war_3v3_rules().get("time") or {}).get(
                    "maxWaitingTime"
                ),
                60,
            ),
        )
        with self.hub.lock:
            if party.party_id in self.hub.ninja_3v3_queue:
                self._send_ninja_3v3_queue_state(1, waiting_seconds, "匹配中")
                return
            self.hub.ninja_3v3_queue[party.party_id] = time.monotonic()
            queued_party_ids = list(self.hub.ninja_3v3_queue)
            if len(queued_party_ids) < 2:
                start_match = None
            else:
                first_id, second_id = queued_party_ids[:2]
                self.hub.ninja_3v3_queue.pop(first_id, None)
                self.hub.ninja_3v3_queue.pop(second_id, None)
                first = self.hub.parties.get(first_id)
                second = self.hub.parties.get(second_id)
                first_ids = tuple(first.member_ids) if first else ()
                second_ids = tuple(second.member_ids) if second else ()
                start_match = (
                    War3V3Match(
                        match_id=self.hub.next_war_3v3_match_id,
                        instance_id=self.hub.allocate_copy_instance(),
                        yellow_ids=first_ids,
                        blue_ids=second_ids,
                        started_at=time.monotonic(),
                        deadline=time.monotonic() + max(
                            1,
                            self._safe_int(
                                (GAME_DATA_CATALOG.war_3v3_rules().get("time") or {}).get(
                                    "matchTime"
                                ),
                                720,
                            ),
                        ),
                    )
                    if len(first_ids) == 3 and len(second_ids) == 3
                    else None
                )
                if start_match is not None:
                    self.hub.next_war_3v3_match_id += 1
                    self.hub.war_3v3_matches[start_match.match_id] = start_match
        if start_match is None:
            self._ninja_3v3_send_snapshot_to_party(party)
            for member in sessions:
                member._send_ninja_3v3_queue_state(1, waiting_seconds, "匹配中")
            return
        participants = self._war_3v3_participants(start_match)
        for member in participants:
            member.send_text(f"{op(ServerOpcode.NINJA_3V3_ACTION)}:3:5")
        self._start_war_3v3_match(start_match)

    def _start_local_pk_match(self, opponent: FakeFlashSession) -> None:
        """Move one matched pair into an isolated authored duel arena."""
        if self.hub is None or opponent.hub is not self.hub:
            return
        instance_id = self.hub.allocate_copy_instance()
        common = GAME_DATA_CATALOG.local_pk_common()
        battle_seconds = max(
            1,
            self._safe_int(common.get("battleTime"), 5) * 60,
        )
        protect_seconds = max(
            0,
            self._safe_int(common.get("protectTime"), 5),
        )
        now = time.monotonic()
        for participant, rival, position in (
            (opponent, self, (350, 862)),
            (self, opponent, (1450, 862)),
        ):
            participant.local_pk_opponent_id = rival.character.character_id
            participant.local_pk_return_map_id = participant.character.map_id
            participant.local_pk_return_position = (participant.x, participant.y)
            participant.local_pk_return_at = 0.0
            participant.local_pk_deadline = now + battle_seconds
            participant.local_pk_protect_until = now + protect_seconds
            if self.hub is not None:
                self.hub.before_map_change(participant)
            participant.copy_instance_id = instance_id
            participant._warp_to_map(401_000_002, exact_position=position)
            participant.send_text(
                f"{op(ServerOpcode.LOCAL_PK_ACTION)}:4:3"
            )
            progression = participant.store.state.progression
            participant.send_text(
                f"{op(ServerOpcode.LOCAL_PK_ACTION)}:3:{protect_seconds}:"
                f"{progression.local_pk_win_streak}:"
                f"{progression.local_pk_lose_streak}"
            )

    def _apply_gift_equipment_profile(
        self,
        item: InventoryItem,
        aptitude: int,
        strength_level: int,
    ) -> None:
        """Apply authored gift quality and star metadata to ordinary equipment."""
        if item.item_id in KUN_CHONG_ITEM_IDS:
            self._apply_kun_chong_profile(item, aptitude, strength_level)
            return
        definition = (
            GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
        )
        if definition is None:
            return
        if aptitude > 0:
            item.aptitude = min(5, max(1, int(aptitude)))
        # Gift aptitude never applies to badges — tail count wins (报修 2026-10-28).
        self._apply_badge_aptitude(item)
        item.strength_level = min(19, max(0, int(strength_level)))
        item.strength_info = [True] * item.strength_level
        strength_root = GAME_DATA_CATALOG.get_equipment_system_config("strength")
        strength_row = (
            strength_root.get(f"level{item.strength_level}")
            if item.strength_level > 0 and isinstance(strength_root, dict)
            else None
        )
        ratio = (
            self._safe_int(strength_row.get("addRatio"), 0)
            if isinstance(strength_row, dict)
            else 0
        )
        item.strength_value = round(item.base_attr_value * ratio / 100)
        # 奖励装备也要带附加词条：条数只看品质（白3/绿4/蓝5/紫6）。原来这里一条都不掷，
        # 亲热天堂开出来的紫装详情框里「附加属性」整段是空的（用户 2026-10-31 报）。
        # 只走**普通人物装备**（与打造面板同一套部位）；玉链/徽章/灵器/忍具/昆虫/变身卡
        # 各有 authored 词条来源，不能被这里按品质重掷盖掉。
        character_equipment = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
        if (
            character_equipment is not None
            and self._supports_standard_equipment_forge(character_equipment)
            and badge_aptitude_for_item_id(item.item_id) == 0
        ):
            item.plus_attributes = self._generate_plus_attributes(
                item,
                character_equipment,
                equipment_plus_attribute_count(item.aptitude, self.random),
            )

    def _choose_fudai_equipment_profile(self, type_id: int) -> tuple[int, int] | None:
        """Choose one weighted aptitude/star row from Box.fudai.zhuangbei."""
        rows = GAME_DATA_CATALOG.fudai_equipment_tables.get(type_id, ())
        total_weight = sum(weight for _aptitude, _star, weight in rows)
        if total_weight <= 0:
            return None
        roll = self.random.randrange(total_weight)
        for aptitude, star, weight in rows:
            roll -= weight
            if roll < 0:
                return aptitude, star
        aptitude, star, _weight = rows[-1]
        return aptitude, star

    def _choose_treasure_equipment_profile(self, type_id: int) -> tuple[int, int] | None:
        """Choose one weighted aptitude/star row from the treasure equipment table."""
        rows = TREASURE_EQUIPMENT_TABLES.get(type_id, ())
        total_weight = sum(weight for _aptitude, _star, weight in rows)
        if total_weight <= 0:
            return None
        roll = self.random.randrange(total_weight)
        for aptitude, star, weight in rows:
            roll -= weight
            if roll < 0:
                return aptitude, star
        aptitude, star, _weight = rows[-1]
        return aptitude, star

    def _treasure_equipment_ids(self) -> tuple[int, ...]:
        """Box.info equipment the current character could actually wear."""
        level = self.character.level
        job = self.character.job
        eligible: list[int] = []
        for item_id in GAME_DATA_CATALOG.box_equipment_ids:
            # 只放角色装备（101~112）；201~204 是通灵兽装备，不属于「紫装」池。
            if not (101 <= item_id // 10_000 <= 112):
                continue
            definition = GAME_DATA_CATALOG.get_equipment_definition(item_id)
            if definition is None or definition.required_level > level:
                continue
            if definition.required_job not in (0, job):
                continue
            eligible.append(item_id)
        return tuple(eligible)

    @staticmethod
    def _card_node_key(level: int, node_id: int) -> str:
        """Return the stable save key used by one card-album node."""
        return f"{level}:{node_id}"

    def _card_node_counts(self, definition: CardNodeDefinition) -> dict[int, int]:
        """Return submitted counts clamped to the current GameData requirements."""
        saved = self.store.state.card_submissions.get(
            self._card_node_key(definition.level, definition.node_id), {}
        )
        return {
            requirement.item_id: min(
                requirement.count,
                max(0, int(saved.get(requirement.item_id, 0))),
            )
            for requirement in definition.items
        }

    def _card_node_finished(self, definition: CardNodeDefinition) -> bool:
        """Return whether every authored card quantity has been submitted."""
        counts = self._card_node_counts(definition)
        return all(
            counts[requirement.item_id] >= requirement.count
            for requirement in definition.items
        )

    def _send_card_level_info(self, level: int) -> None:
        """Send action 0 in the field order decoded by CardProcessor."""
        rows: list[str] = []
        for node_id in range(100):
            definition = GAME_DATA_CATALOG.get_card_node(level, node_id)
            if definition is None:
                continue
            rows.append(f"{node_id}&{1 if self._card_node_finished(definition) else 0}")
        self.send_text(
            f"{op(ServerOpcode.CARD_ACTION)}:0:{level}:{'@'.join(rows) or '-'}"
        )

    def _send_card_node_info(self, definition: CardNodeDefinition) -> None:
        """Send action 1 with persistent submitted counts for one node."""
        node_key = self._card_node_key(definition.level, definition.node_id)
        counts = self._card_node_counts(definition)
        rows: list[str] = []
        for requirement in definition.items:
            rows.append(f"{requirement.item_id}&{counts[requirement.item_id]}")
        self.send_text(
            f"{op(ServerOpcode.CARD_ACTION)}:1:{definition.level}:{definition.node_id}:"
            f"{1 if self._card_node_finished(definition) else 0}:"
            f"{1 if node_key in self.store.state.card_claimed_nodes else 0}:"
            f"{'@'.join(rows) or '-'}"
        )

    def handle_card_action(self, read_str: str) -> None:
        """Run the original card-album query, partial submit, and AP claim loop."""
        fields = self._request_fields(read_str, ClientOpcode.CARD_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        level = self._safe_int(fields[1], -1) if len(fields) > 1 else -1
        if action == 0:
            if level in GAME_DATA_CATALOG.card_levels:
                self._send_card_level_info(level)
            return
        node_id = self._safe_int(fields[2], -1) if len(fields) > 2 else -1
        definition = GAME_DATA_CATALOG.get_card_node(level, node_id)
        if definition is None:
            return
        if action == 1:
            self._send_card_node_info(definition)
            return
        if action == 2:
            changes: list[tuple[InventoryItem, bool]] = []
            node_key = self._card_node_key(level, node_id)
            with self.store.lock:
                submitted = self.store.state.card_submissions.setdefault(node_key, {})
                for requirement in definition.items:
                    current = min(
                        requirement.count,
                        max(0, int(submitted.get(requirement.item_id, 0))),
                    )
                    needed = requirement.count - current
                    consumed = min(
                        needed,
                        self._inventory_item_quantity(requirement.item_id),
                    )
                    if consumed <= 0:
                        continue
                    changes.extend(
                        self._consume_inventory_quantity(requirement.item_id, consumed)
                    )
                    submitted[requirement.item_id] = current + consumed
                if changes:
                    self.store.save()
            for item, removed in changes:
                if removed:
                    self._send_inventory_clear(item.slot, InventoryType.BAG)
                else:
                    self._send_inventory_update(item, from_drop=0)
            self._send_card_node_info(definition)
            return
        if action == 3:
            node_key = self._card_node_key(level, node_id)
            if (
                self._card_node_finished(definition)
                and node_key not in self.store.state.card_claimed_nodes
            ):
                with self.store.lock:
                    self.store.state.card_claimed_nodes.append(node_key)
                    self.character.remaining_ap += definition.gain_ap
                    self.store.save()
                self._send_stats({StatType.AVAILABLE_AP: self.character.remaining_ap})
            self._send_card_node_info(definition)

    def _switch_collection_transform_card(self, item_id: int, category: int) -> None:
        """Equip one stored transform card directly from the collection album."""
        catalog = set(
            GAME_DATA_CATALOG.permanent_pet_transform_card_ids
            if category == 1
            else GAME_DATA_CATALOG.permanent_transform_card_ids
        )
        if item_id not in catalog:
            return
        equipped_slot = op(EquipmentPosition.TRANSFORM)
        current = self.store.state.inventory.get(equipped_slot)
        if current is not None and current.item_id == item_id:
            # Already equipped: refresh without creating a duplicate card.
            self._send_hokage_collection_info()
            self._send_equipment_slot_update(current)
            self._send_all_stats()
            self._send_character_look()
            return
        stored = self.store.state.transform_card_storage.get(item_id)
        if stored is None:
            if item_id in self.store.state.transform_card_collection:
                self._send_system_chat("图鉴中暂无该变身卡实体，请先放入或取出。")
            else:
                self._send_system_chat("图鉴中没有这张变身卡。")
            return
        with self.store.lock:
            new_card = replace(stored, slot=equipped_slot)
            if current is not None:
                self.store.state.transform_card_storage[current.item_id] = replace(
                    current,
                    slot=0,
                    quantity=1,
                )
                del self.store.state.inventory[equipped_slot]
            self.store.state.inventory[equipped_slot] = new_card
            del self.store.state.transform_card_storage[item_id]
            self.store.save()
        self._send_inventory_clear(equipped_slot, InventoryType.EQUIPPED)
        self._send_inventory_add(new_card, from_drop=0)
        self._send_equipment_slot_update(new_card)
        self._send_all_stats()
        self._send_character_look()
        self._send_hokage_collection_info()
        self._send_system_chat(
            f"已切换变身：{self._item_display_name(item_id, '变身卡')}。"
        )

    @staticmethod
    def _escort_start_npc_id() -> int:
        definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        return definition.start_npc_id if definition is not None else 23

    def _start_mixin_escort(self) -> None:
        if self.character.level < 30:
            self._send_native_server_message("30级后才可接取护送任务。", 16)
            return
        current = self.store.state.original_quests.get(8100)
        if current is not None and QuestState(current.state) in (
            QuestState.ACTIVE,
            QuestState.READY_TO_COMPLETE,
        ):
            self._send_native_server_message("护送任务已经在进行中。", 16)
            return
        finish_count = current.finish_count if current is not None else 0
        if finish_count >= 3:
            self._send_native_server_message("今日护送次数已经用完。", 16)
            return
        color = self._mixin_pending_color()
        exp, zq = self._mixin_reward_values()
        with self.store.lock:
            progress = OriginalQuestProgress(
                state=int(QuestState.ACTIVE),
                progress={"color": color, "exp": exp, "zq": zq},
                finish_count=finish_count,
            )
            self.store.state.original_quests[8100] = progress
            self.store.save()
        self._send_original_quest_lists()
        self._send_original_quest_started_notification(8100)
        self._send_npc_quest_status()
        self._send_stats({StatType.WALK_SPEED: self._current_walk_speed()})

    def _start_edo_tensei_control(self, controller_id: int) -> None:
        """Revive at one tenth stats and hand the character to server AI for 30 seconds."""
        preferred_character_id = self.last_combat_target_character_id
        preferred_monster_id = self.last_combat_target_monster_id
        self._clear_revive_state()
        self.edo_controller_id = controller_id
        self.edo_preferred_character_id = preferred_character_id
        self.edo_preferred_monster_id = preferred_monster_id
        self.edo_controlled_until = time.monotonic() + EDO_TENSEI_CONTROL_SECONDS
        self.edo_next_action_at = time.monotonic()
        self.edo_skill_cursor = 0
        with self.store.lock:
            self.character.hp = max(1, self._current_max_hp())
            self.character.mp = max(1, self._current_max_mp())
            self.store.save()
        self._apply_timed_skill_buff(
            buff_type=CombatBuffType.SEDUCE,
            skill_id=4_007,
            skill_level=1,
            value_percent=0,
            duration_ms=round(EDO_TENSEI_CONTROL_SECONDS * 1_000),
            effect_type="edo_control",
            source_character_id=controller_id,
        )
        self._send_all_stats()
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
            f"{self._current_max_hp()}:{self.character.hp}"
        )
        self._send_edo_state_message(True)

    def _send_edo_state_message(self, active: bool) -> None:
        """Toggle the local death filter and input lock used by Edo control."""
        message = f"__EDO_STATE__|{1 if active else 0}"
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.SERVERMESSAGE,
                struct.pack("<B", 0) + self._original_utf(message),
            )
        else:
            self.send_text(f"{op(ServerOpcode.SERVERMESSAGE)}:0:{message}")

    def _fragment_crime_equipment(
        self, tier: dict[str, Any]
    ) -> InventoryItem | None:
        """Mark one recoverable ordinary equipped item as broken at the authored rate."""
        probability = max(
            0, min(100, self._safe_int(tier.get("fragmentProb"), 0))
        )
        if probability <= 0 or self.random.randrange(100) >= probability:
            return None
        candidates = [
            item
            for item in self.store.state.inventory.values()
            if -12 <= item.slot <= -1
            and item.max_endure >= 0
            and item.crash_time <= 0
            and str(item.item_id).zfill(8)[2:4] != "21"
        ]
        if not candidates:
            return None
        item = self.random.choice(candidates)
        with self.store.lock:
            item.crash_time += 1
            self.store.save()
        return item

    @staticmethod
    def _binds_when_equipped(
        item: InventoryItem,
        *,
        character_equipment: bool,
    ) -> bool:
        """Mirror ItemWindow2's green/purple bind-on-equip confirmation rule."""
        if (
            not item.can_trade
            or item.aptitude not in {3, 4}
            or item.item_id in GAME_DATA_CATALOG.never_bind_item_ids()
        ):
            return False
        if not character_equipment:
            return True
        definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
        return definition is not None and definition.position != EquipmentPosition.KUN_CHONG_BAG

    def _normalize_transform_card_collection(self) -> None:
        """Backfill lifetime transform-card collection progress from existing saves."""
        collected = set(self.store.state.transform_card_collection)
        for item in (
            *self.store.state.inventory.values(),
            *self.store.state.transform_card_storage.values(),
        ):
            definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            if (
                definition is not None
                and definition.position == EquipmentPosition.TRANSFORM
            ):
                collected.add(item.item_id)
        normalized = sorted(collected)
        if normalized != self.store.state.transform_card_collection:
            with self.store.lock:
                self.store.state.transform_card_collection = normalized
                self.store.save()

    def _normalize_transform_card_attributes(self) -> None:
        """Replace legacy fabricated rolls with captured Nya 2.0.8 card instances."""
        changed = False
        with self.store.lock:
            for item in (
                *self.store.state.inventory.values(),
                *self.store.state.transform_card_storage.values(),
            ):
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                if definition is None or definition.position != EquipmentPosition.TRANSFORM:
                    continue
                changed = apply_nya208_transform_card_profile(item) or changed
            if changed:
                self.store.save()

    def _normalize_ling_qi_attributes(self) -> None:
        """Remove the legacy template addAttr that incorrectly marked fresh swords as refined."""
        changed = False
        with self.store.lock:
            for item in self.store.state.inventory.values():
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                if (
                    definition is not None
                    and definition.type_name == "LingQi"
                    and item.plus_attributes == [[op(EquipmentAttribute.ATTACK), 600]]
                ):
                    item.plus_attributes = []
                    changed = True
            if changed:
                self.store.save()

    def _normalize_equipment_inlays(self) -> None:
        """Backfill skill-gem levels saved before skill gems carried their level as value."""
        changed = False
        with self.store.lock:
            for container in (self.store.state.inventory, self.store.state.storage):
                for item in container.values():
                    if not isinstance(item, InventoryItem):
                        continue
                    for inlay in item.inlays:
                        if len(inlay) < 5 or inlay[3] <= 0 or inlay[4] > 0:
                            continue
                        stone_config = GAME_DATA_CATALOG.get_stone_inlay(inlay[0])
                        if (
                            stone_config is not None
                            and stone_config[1] == inlay[2]
                            and stone_config[2] == inlay[3]
                            and stone_config[3] != inlay[4]
                        ):
                            inlay[4] = stone_config[3]
                            changed = True
            if changed:
                self.store.save()

    def _apply_badge_aptitude(self, item: InventoryItem) -> None:
        """Pin one badge's aptitude to its tail count (see `badge_aptitude_for_item_id`).

        The client draws name color / flow light straight from this `aptitude`
        field, so every badge write point must route through here or a 一尾
        arrives wearing the dataclass default.
        """
        expected = badge_aptitude_for_item_id(item.item_id)
        if expected and item.aptitude != expected:
            item.aptitude = expected

    def _normalize_badge_attributes(self) -> None:
        """Restore every badge's authored fixed attributes in existing saves."""
        changed = False
        with self.store.lock:
            for item in (*self.store.state.inventory.values(), *self.store.state.storage.values()):
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                if definition is None or definition.position != EquipmentPosition.BADGE:
                    continue
                expected_attributes = [
                    [int(attribute_type), int(value)]
                    for attribute_type, value in definition.additional_attributes
                ]
                expected_aptitude = badge_aptitude_for_item_id(item.item_id)
                if expected_aptitude and item.aptitude != expected_aptitude:
                    item.aptitude = expected_aptitude
                    changed = True
                if item.base_attr_type != definition.base_attr_type:
                    item.base_attr_type = definition.base_attr_type
                    changed = True
                if item.base_attr_value != definition.base_attr_value:
                    item.base_attr_value = definition.base_attr_value
                    changed = True
                if item.plus_attributes != expected_attributes:
                    item.plus_attributes = expected_attributes
                    changed = True
            if changed:
                self.store.save()

    def _normalize_special_equipment_strength(self) -> None:
        """Remove normal forge stars that crash Nya's badge tooltip."""
        changed = False
        unsupported_positions = {
            op(EquipmentPosition.BADGE),
        }
        with self.store.lock:
            for item in self.store.state.inventory.values():
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                if definition is None or op(definition.position) not in unsupported_positions:
                    continue
                if item.strength_level or item.strength_info or item.strength_value:
                    item.strength_level = 0
                    item.strength_info = []
                    item.strength_value = 0
                    changed = True
            if changed:
                self.store.save()

    def _normalize_equipment_forge_eligibility(self) -> None:
        """Remove legacy normal-forge fields from gear with dedicated upgrade systems."""
        changed = False
        fields = (
            ("born_attr_value", 0),
            ("strength_value", 0),
            ("tale_attr_type", -1),
            ("tale_attr_value", 0),
            ("special_attributes", []),
            ("special_level", 0),
            ("special_effect_type", 0),
            ("afterimage_flag", 0),
            ("forge_additive_ratio", 0),
            ("strength_level", 0),
            ("strength_info", []),
            ("carve_id", 0),
            ("carve_type", 0),
            ("carve_value", 0),
            ("stageup120_percent", 0),
            ("reforge_time", 0),
            ("zb_ling_hua", 0),
            ("myth_forge_type", 0),
            ("myth_forge_count", 0),
            ("myth_wuxing", 0),
            ("myth_skill_id", 0),
            ("myth_skill_level", 0),
            ("myth_wuxing_level", 0),
            ("myth_attributes", []),
        )
        with self.store.lock:
            for item in self.store.state.inventory.values():
                definition = (
                    GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                    or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
                )
                if (
                    definition is None
                    or self._supports_standard_equipment_forge(definition)
                    or definition.type_name == "KunChong"
                ):
                    continue
                for name, default in fields:
                    if getattr(item, name) != default:
                        setattr(item, name, list(default) if isinstance(default, list) else default)
                        changed = True
            if changed:
                self.store.save()

    def _send_special_equipment_move(
        self,
        source: int,
        destination: int,
        moved_item: InventoryItem,
        displaced_item: InventoryItem | None,
        moved_section: str,
        displaced_section: str,
    ) -> None:
        """Refresh special client lists without routing them through CocoEquip MOVE."""
        special_move = None
        if moved_section == "LingQi" or displaced_section == "LingQi":
            special_move = (
                InventoryUpdateFlag.MOVE_LING_QI,
                InventoryType.LING_QI,
            )
        elif moved_section == "RenJu" or displaced_section == "RenJu":
            special_move = (
                InventoryUpdateFlag.MOVE_REN_JU,
                InventoryType.REN_JU,
            )
        if special_move is not None:
            update_flag, inventory_type = special_move
            self.send_text(
                f"{op(ServerOpcode.MODIFY_INVENTORY_ITEM)}:"
                f"{op(update_flag)}:{self._encode_item_payload(moved_item)}:"
                f"{source}:{op(inventory_type)}:{destination}"
            )
            return
        self._send_inventory_clear(
            source,
            self._inventory_type_for_position(moved_section, source),
        )
        if displaced_item is not None:
            self._send_inventory_clear(
                destination,
                self._inventory_type_for_position(displaced_section, destination),
            )
        self._send_inventory_add(moved_item, from_drop=2)
        if displaced_item is not None:
            self._send_inventory_add(displaced_item, from_drop=2)

    def _discard_inventory_item(self, slot: int, requested_quantity: int) -> None:
        """Remove a positive quantity from one bag stack and update the client."""
        hp_before = self.character.hp
        mp_before = self.character.mp
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if item is None or slot <= 0 or requested_quantity <= 0:
                return
            quantity = min(requested_quantity, item.quantity)
            item.quantity -= quantity
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._refresh_all_original_quests()

    def _can_equip(self, item: InventoryItem, destination: int) -> bool:
        """Check the original equipment slot, level, and job before accepting a wear request."""
        definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
        is_kun_chong_slot = destination in {
            op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS
        }
        if definition is None or (
            definition.position == EquipmentPosition.KUN_CHONG_BAG
            and not is_kun_chong_slot
        ) or (
            definition.position != EquipmentPosition.KUN_CHONG_BAG
            and destination != op(definition.position)
        ):
            return False
        if self.character.level < definition.required_level:
            self._send_system_chat(f"需要达到 {definition.required_level} 级才能装备。")
            return False
        if definition.required_job not in (0, self.character.job):
            self._send_system_chat("当前职业不能装备这个物品。")
            return False
        if item.crash_time > 0:
            self._send_character_notice("装备已经粉碎，请先进行破碎修复")
            return False
        if item.max_endure >= 0 and item.endure <= 0:
            self._send_character_notice("装备耐久为零，请先修理")
            return False
        return True

    def _equipped_attribute_bonus(self, attribute_type: EquipmentAttribute) -> int:
        """Sum one forged attribute from every persisted character equipment slot."""
        equipped_positions = {op(position) for position in CHARACTER_EQUIPPED_POSITIONS}
        equipped = [
            item for item in self.store.state.inventory.values()
            if item.slot in equipped_positions
            and item.crash_time <= 0
            and (item.max_endure < 0 or item.endure > 0)
        ]
        total = sum(self._equipment_attribute_total(item, op(attribute_type)) for item in equipped)
        name = {EquipmentAttribute.MAX_MP: "maxmp", EquipmentAttribute.EVASION: "avd"}.get(attribute_type)
        if name is None:
            return total
        standard = [item for item in equipped if -12 <= item.slot <= -1]
        definitions = [GAME_DATA_CATALOG.get_equipment_definition(item.item_id) for item in standard]
        if len(definitions) != 12 or any(definition is None for definition in definitions):
            return total
        if len({definition.stage for definition in definitions}) != 1:
            return total
        effects = GAME_DATA_CATALOG.get_equipment_system_config("taozhuang").get("dengjie", {})
        rate = sum(float(effect.get("valueProb", 0)) for effect in effects.values() if effect.get("type") == name)
        return total + int(total * rate / 100)

    @staticmethod
    def _equipment_attribute_total(item: InventoryItem, attribute_type: int) -> int:
        """Mirror each client equipment family's authored and instance attributes."""
        definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
        if definition is not None and definition.type_name in {
            "ShenQi", "LingQi", "HunJie", "RenJu"
        }:
            total = sum(
                value
                for candidate_type, value in definition.template_attributes
                if candidate_type == attribute_type
            )
            if definition.type_name in {"LingQi", "RenJu"}:
                total += sum(
                    values[1]
                    for values in item.plus_attributes
                    if len(values) >= 2 and values[0] == attribute_type
                )
                total += sum(
                    value
                    for candidate_type, value in definition.special_attributes
                    if candidate_type == attribute_type
                )
            total += sum(
                values[1]
                for values in item.special_attributes
                if len(values) >= 2 and values[0] == attribute_type
            )
            return total
        total = 0
        if item.base_attr_type == attribute_type:
            total += item.base_attr_value + item.born_attr_value + item.strength_value
        for values in item.plus_attributes:
            if len(values) < 2 or values[0] != attribute_type:
                continue
            plus_value = values[1]
            additive_ratio = max(0, item.forge_additive_ratio)
            # Flash MToolTipZhuangBei uses Math.ceil for the hundred-refine suffix.
            total += plus_value + (plus_value * additive_ratio + 99) // 100
        total += sum(
            values[4]
            for values in item.inlays
            if len(values) >= 5 and values[2] == attribute_type
        )
        if item.tale_attr_type == attribute_type:
            total += item.tale_attr_value
        if item.carve_id > 0 and item.carve_type == attribute_type:
            total += item.carve_value
        total += sum(
            values[1]
            for values in item.special_attributes
            if len(values) >= 2 and values[0] == attribute_type
        )
        return total

    def _equipped_myth_attribute_rate(self, attribute_type: EquipmentAttribute) -> int:
        """Sum equipped myth attributes, which the client displays as percentages."""
        equipped_positions = {op(position) for position in CHARACTER_EQUIPPED_POSITIONS}
        return sum(
            values[1]
            for item in self.store.state.inventory.values()
            if item.slot in equipped_positions
            and item.crash_time <= 0
            and (item.max_endure < 0 or item.endure > 0)
            for values in item.myth_attributes
            if len(values) >= 2 and values[0] == op(attribute_type)
        )

    def _apply_equipped_myth_rate(
        self,
        value: int,
        attribute_type: EquipmentAttribute,
    ) -> int:
        rate = self._equipped_myth_attribute_rate(attribute_type)
        return max(1, round(value * max(0, 100 + rate) / 100))

    def _equipped_yata_mirror(self) -> InventoryItem | None:
        item = self.store.state.inventory.get(op(EquipmentPosition.REN_JU))
        if (
            item is None
            or item.item_id not in YATA_MIRROR_ITEM_IDS
            or item.crash_time > 0
            or (item.max_endure >= 0 and item.endure <= 0)
        ):
            return None
        return item

    def _mai_attribute_bonuses(self) -> dict[str, int]:
        """Keep every opened Eight Gates attribute at its highest reached milestone."""
        result: dict[str, int] = {}
        for key, opened_count in self.store.state.progression.stage_progress.items():
            if not key.startswith("八门:") or opened_count <= 0:
                continue
            _, raw_list_id, raw_mai_id = key.split(":", 2)
            mai_root = GAME_DATA_CATALOG.get_mai_list(self._safe_int(raw_list_id, 0)).get("mai")
            mai = mai_root.get(raw_mai_id) if isinstance(mai_root, dict) else None
            points = mai.get("pts") if isinstance(mai, dict) else None
            if not isinstance(points, dict):
                continue
            ordered_points = self._mai_client_ordered_points(points)
            opened = ordered_points[:min(opened_count, len(ordered_points))]
            if not opened:
                continue
            gate_attributes: dict[str, int] = {}
            for _, point in opened:
                attribute_name = str(point.get("attr") or "")
                if not attribute_name:
                    continue
                gate_attributes[attribute_name] = max(
                    gate_attributes.get(attribute_name, 0),
                    self._safe_int(point.get("value"), 0),
                )
            for attribute_name, value in gate_attributes.items():
                result[attribute_name] = result.get(attribute_name, 0) + value
            if len(opened) == len(ordered_points):
                gate_attribute = str(mai.get("attr") or "")
                result[gate_attribute] = result.get(gate_attribute, 0) + self._safe_int(
                    mai.get("value"), 0
                )
        skill_bonus = self._mai_skill_level_bonus()
        if skill_bonus:
            result[CultivationAttribute.JOB_SKILL_LEVEL.value] = skill_bonus
            result[CultivationAttribute.WORLD_SKILL_LEVEL.value] = skill_bonus
        return result

    def _mai_skill_level_bonus(self) -> int:
        """Return the highest authored full-stage bonus: inner +1, soul +3, seal +5."""
        bonus = 0
        for list_id, stage_bonus in self.MAI_FULL_STAGE_SKILL_BONUSES.items():
            total = self._mai_total_point_count(list_id)
            if total and self._mai_exploded_point_count(list_id) >= total:
                bonus = max(bonus, stage_bonus)
        return bonus

    def _equipped_skill_gem_bonus(self, skill_id: int) -> int:
        """Sum equipped jade-chain magatama levels for one skill."""
        total = 0
        for item in self.store.state.inventory.values():
            if (
                item.slot >= 0
                or item.item_id // 10_000 != 120
                or item.crash_time > 0
                or (item.max_endure >= 0 and item.endure <= 0)
            ):
                continue
            for inlay in item.inlays:
                if len(inlay) >= 5 and inlay[3] == skill_id:
                    total += max(0, inlay[4])
        return total

    def _skill_gem_bonus_rows(self) -> list[tuple[int, int]]:
        """Return per-skill jade-chain magatama bonuses for SKILL_CHANGE_TMP."""
        bonuses: dict[int, int] = {}
        for item in self.store.state.inventory.values():
            if (
                item.slot >= 0
                or item.item_id // 10_000 != 120
                or item.crash_time > 0
                or (item.max_endure >= 0 and item.endure <= 0)
            ):
                continue
            for inlay in item.inlays:
                if len(inlay) >= 5 and inlay[3] > 0:
                    bonuses[inlay[3]] = bonuses.get(inlay[3], 0) + max(0, inlay[4])
        return sorted(bonuses.items())

    def _send_skill_gem_bonuses(self) -> None:
        """Push temporary skill-level bonuses through the original SKILL_CHANGE_TMP packet."""
        rows = self._skill_gem_bonus_rows()
        if self.wire_mode != "original":
            # The Godot port never speaks the native binary lane (see
            # 脚本/单例/后端连接.gd:1-26), so a binary 1813 would be dropped.
            # Emit the same whole-table contract as text:
            # `1813:<count>[:<skill_id>:<bonus>...]`; an empty table is `1813:0`.
            body = ":".join(f"{skill_id}:{bonus}" for skill_id, bonus in rows)
            self.send_text(
                f"{op(ServerOpcode.SKILL_CHANGE_TMP)}:{len(rows)}"
                + (f":{body}" if body else "")
            )
            return
        body = bytearray(struct.pack("<i", len(rows)))
        for skill_id, bonus in rows:
            # The client's SKILL_CHANGE_TMP handler reads only id and level per
            # row; a third int would shift every following skill id.
            body.extend(struct.pack("<ii", skill_id, bonus))
        self.send_original_packet(ServerOpcode.SKILL_CHANGE_TMP, bytes(body))

    def _refresh_skill_gem_levels(self, skill_ids: set[int] | None = None) -> None:
        """Refresh temporary gem bonuses, then replay base skill levels."""
        self._send_skill_gem_bonuses()
        if skill_ids is None:
            skills = list(self.store.state.skills.values())
        else:
            skills = [
                skill
                for skill_id in skill_ids
                if (skill := self.store.state.skills.get(skill_id)) is not None
            ]
        for skill in sorted(skills, key=lambda item: item.skill_id):
            self._send_skill_update(skill)

    @staticmethod
    def _skill_gem_ids(item: InventoryItem | None) -> set[int]:
        return (
            {
                inlay[3]
                for inlay in item.inlays
                if len(inlay) >= 5 and inlay[3] > 0
            }
            if item is not None
            else set()
        )

    def _clamp_resources_after_equipment_change(self) -> None:
        """Clamp current HP and MP after locally calculated maximums decrease."""
        updates: dict[StatType, int] = {}
        with self.store.lock:
            maximum_hp = self._current_max_hp()
            maximum_mp = self._current_max_mp()
            if self.character.hp > maximum_hp:
                self.character.hp = maximum_hp
                updates[StatType.HP] = self.character.hp
            if self.character.mp > maximum_mp:
                self.character.mp = maximum_mp
                updates[StatType.MP] = self.character.mp
            if updates:
                self.store.save()
        if updates:
            self._send_stats(updates)

    def _use_cultivation_blessing(
        self,
        slot: int,
        definition: ItemDefinition,
        state_key: str,
        config_name: str,
        server_opcode: ServerOpcode,
    ) -> bool:
        stage = self._cultivation_stage(state_key, 8)
        if stage >= 8:
            self._send_system_chat(f"{state_key}已达到最高阶。")
            return True
        next_config = GAME_DATA_CATALOG.get_cultivation_stage(config_name, stage + 1)
        stage_up = (
            next_config.get("stageUp")
            if isinstance(next_config.get("stageUp"), dict)
            else {}
        )
        maximum = max(1, self._safe_int(stage_up.get("zhufu_show"), 1_000))
        blessing_key = f"{state_key}:祝福"
        current = max(
            0,
            self.store.state.progression.stage_progress.get(blessing_key, 0),
        )
        if current >= maximum:
            self._send_system_chat(f"{state_key}祝福值已经达到上限。")
            return True
        gain = max(0, self._safe_int(definition.parameters.get("zhufu"), 0))
        with self.store.lock:
            consumed, _ = self._consume_parameter_item(slot, definition)
            if consumed is None:
                return True
            self.store.state.progression.stage_progress[blessing_key] = min(
                maximum,
                current + gain,
            )
            self.store.save()
        self._send_cultivation_blessing(server_opcode, state_key)
        return True

    def _send_equipment_pickup(self, item: InventoryItem) -> None:
        """Ask the original client to compare a newly acquired player equipment item."""
        if item.slot <= 0 or not GAME_DATA_CATALOG.is_equipment_item(item.item_id):
            return
        self.send_text(
            f"{op(ServerOpcode.EQUIP_PICKUP)}:{item.item_id}:{item.unique_id}"
        )

    def _send_equipment_slot_update(self, item: InventoryItem) -> None:
        """Send MODIFY_INVENTORY_ITEM flag 11 so Nya refreshes quick stage-up."""
        section = self._inventory_item_section(item)
        inventory_type = self._inventory_type_for_position(section, item.slot)
        if self.wire_mode != "original":
            # 桥接（文本）链路：原版那个 flag 11 是**二进制帧**，桥接客户端收不到，
            # 于是"服务端改了装备属性"（强化/升阶/洗练/刻印/镶嵌/破损修复…）在桥接下
            # **完全没有回传通道** —— 界面强化了、客户端那份装备快照还是旧的。
            # （2026-09-22 实测：强化灵珠扣了、等级也升了，客户端 strengthen 一直是 0。
            #   详见开发记录 §3.18.13。）
            #
            # 这里补一条**同义文本包**，字段序与客户端 `_handle_inventory_change` 的
            # `11:` 分支一致：`flag 11 + slot + inventoryType + 物品体`。
            self.send_text(
                f"{op(ServerOpcode.MODIFY_INVENTORY_ITEM)}:"
                f"{op(InventoryUpdateFlag.UPDATE_EQUIP_SLOT)}:"
                f"{item.slot}:{op(inventory_type)}:{self._encode_item_payload(item)}"
            )
            return
        body = (
            struct.pack("<B", op(InventoryUpdateFlag.UPDATE_EQUIP_SLOT))
            + struct.pack("<iB", item.slot, inventory_type)
            + self._original_item_payload(item)
        )
        self.send_original_packet(ServerOpcode.MODIFY_INVENTORY_ITEM, body)

    def _send_cultivation_states(self) -> None:
        """Initialize every original character cultivation tab after entering the map."""
        # The client needs a stage-one panel to begin training, but merely opening
        # that panel must not persist or grant stage-one combat attributes.
        self._send_an_qi_state()
        self._send_cultivation_blessing(ServerOpcode.AN_QI, "手里剑")
        self._send_jie_yin_state()
        self._send_progress_cultivation_state(ServerOpcode.ROU_QUAN, "柔拳", "RouQuan")
        self._send_cultivation_blessing(ServerOpcode.ROU_QUAN, "柔拳")
        self._send_progress_cultivation_state(
            ServerOpcode.XIELUNYAN_ACTION,
            "写轮眼",
            "XieLunYan",
        )
        self._send_xielunyan_blessing()
        self._send_progress_cultivation_state(
            ServerOpcode.LUN_HUI_YAN,
            "轮眼",
            "LunHuiYan",
        )
        self._send_cultivation_blessing(ServerOpcode.LUN_HUI_YAN, "轮眼")
        self._send_mai_statistics()
        self._send_equipped_kun_chong()

    def _send_equipped_kun_chong(self) -> None:
        """Refresh the original insect panel with all four equipped KunChong slots."""
        equipped_positions = {op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS}
        encoded = "@".join(
            self._encode_item_payload(item)
            for item in sorted(self.store.state.inventory.values(), key=lambda value: value.slot)
            if item.slot in equipped_positions
        ) or "-"
        self.send_text(f"{op(ServerOpcode.EQUIPPED_KUNCHONG)}:{encoded}")

    def _cultivation_stage(self, state_key: str, maximum: int) -> int:
        """Return a client-visible stage; missing keys remain unowned in stat aggregation."""
        stage = self.store.state.progression.stages.get(state_key, 1)
        return min(max(1, stage), maximum)

    def _send_progress_cultivation_state(
        self,
        opcode: ServerOpcode,
        state_key: str,
        config_name: str,
    ) -> None:
        """Send the shared action-0 stage/count packet used by eye and fist panels."""
        stage = self._cultivation_stage(
            state_key,
            GAME_DATA_CATALOG.cultivation_max_stage(config_name),
        )
        requirement = GAME_DATA_CATALOG.cultivation_progress_requirement(config_name, stage)
        count = min(
            requirement,
            max(
                0,
                self.store.state.progression.stage_progress.get(
                    state_key,
                    0,
                ),
            ),
        )
        self.send_text(
            f"{op(opcode)}:{op(CultivationResponseAction.STATUS)}:{stage}:{count}"
        )

    def handle_ling_qi(self, read_str: str) -> None:
        """Run the original six Totsuka Blade actions (0-3 materials, 4-6 appearance)."""
        fields = self._request_fields(read_str, ClientOpcode.LING)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == op(LingQiAction.COMBINE):
            self._combine_ling_qi()
            return
        # 4/5/6 是「改变外观」那三支（`LingEquipProcessor` 的 FACE_LIST / CHANGE_FACE /
        # CHANGE_COLOR）。它们不带物品 id/slot ⇒ 必须在下面那条三项校验**之前**分出去。
        if action == op(LingQiAction.FACE_LIST):
            self._send_ling_qi_face_list()
            return
        if action in (op(LingQiAction.CHANGE_FACE), op(LingQiAction.CHANGE_COLOR)):
            self._change_ling_qi_appearance(action, fields)
            return
        if len(fields) < 3:
            return
        item_id = self._safe_int(fields[1], 0)
        slot = self._safe_int(fields[2], 0)
        item = self.store.state.inventory.get(slot)
        if (
            item is None
            or slot <= 0
            or item.item_id != item_id
            or item_id not in (op(ItemId.TOTSUKA_BLADE), op(ItemId.OPENED_TOTSUKA_BLADE))
        ):
            self.send_text(f"{op(ServerOpcode.LING)}:{action}:0:-")
            return
        if action == op(LingQiAction.KAI_GUANG):
            self._open_ling_qi(item)
        elif action == op(LingQiAction.LING_HUA):
            self._spiritualize_ling_qi(item)
        elif action == op(LingQiAction.WASH):
            self._wash_ling_qi(item)

    def _ling_qi_appearance_unlocked(self) -> tuple[bool, int]:
        """Return (开光十拳剑已装备, 写轮眼阶数) —— 原版 4/5/6 的共同两条件。"""
        equipped = self.store.state.inventory.get(op(EquipmentPosition.LING_QI))
        has_opened_sword = (
            equipped is not None
            and equipped.item_id == op(ItemId.OPENED_TOTSUKA_BLADE)
        )
        # Nya 那边 `max(1, ...)`：没写过阶段的老号按 1 阶算，不是 0。
        sharingan_stage = max(
            1,
            int(self.store.state.progression.stages.get("写轮眼", 1)),
        )
        return has_opened_sword, sharingan_stage

    def _send_ling_qi_face_list(self) -> None:
        """Frame 2081:4 — the four Susanoo faces plus the 33 color transforms.

        文本帧口径（本服 amf3 模式；原版是二进制 `<B action><i count>…`）：
            `2081:4:<脸数>:<脸行@…>:<色数>:<色行@…>`
            脸行 = `faceId&requiredStage&unlocked&name`
            色行 = `id&name&rMul&gMul&bMul&aMul&rOff&gOff&bOff&aOff`
        ⚠ 名字里不能出现 `:` `@` `&` —— 这四条与 33 个「原色/颜色N」都不会。
        """
        has_opened_sword, sharingan_stage = self._ling_qi_appearance_unlocked()
        face_rows = "@".join(
            f"{face_id}&{required_stage}&{1 if has_opened_sword and sharingan_stage >= required_stage else 0}&{name}"
            for face_id, required_stage, name in LING_QI_FACES
        )
        color_rows = "@".join(
            "{}&{}&{}&{}&{}&{}&{}&{}&{}&{}".format(
                color_id,
                "原色" if color_id == 0 else f"颜色{color_id}",
                red_mul,
                green_mul,
                blue_mul,
                alpha_mul,
                red_off,
                green_off,
                blue_off,
                alpha_off,
            )
            for (
                color_id,
                red_mul,
                green_mul,
                blue_mul,
                alpha_mul,
                red_off,
                green_off,
                blue_off,
                alpha_off,
            ) in LING_QI_COLORS
        )
        self.send_text(
            f"{op(ServerOpcode.LING)}:{op(LingQiAction.FACE_LIST)}:"
            f"{len(LING_QI_FACES)}:{face_rows}:{len(LING_QI_COLORS)}:{color_rows}"
        )

    def _change_ling_qi_appearance(self, action: int, fields: list[str]) -> None:
        """Frame 2081:5 / 2081:6 — validate, persist, re-broadcast the look."""
        requested = self._safe_int(fields[1], -1) if len(fields) > 1 else -1
        has_opened_sword, sharingan_stage = self._ling_qi_appearance_unlocked()
        if action == op(LingQiAction.CHANGE_FACE):
            definition = next(
                (row for row in LING_QI_FACES if row[0] == requested),
                None,
            )
            success = int(
                has_opened_sword
                and definition is not None
                and sharingan_stage >= definition[1]
            )
            if success:
                with self.store.lock:
                    self.character.ling_face = requested
                    self.store.save()
                self._send_character_look()
        else:
            valid_color_ids = {row[0] for row in LING_QI_COLORS}
            success = int(
                has_opened_sword
                and int(self.character.ling_face)
                in {row[0] for row in LING_QI_FACES}
                and requested in valid_color_ids
            )
            if success:
                with self.store.lock:
                    self.character.ling_color = requested
                    self.store.save()
                self._send_character_look()
        self.send_text(f"{op(ServerOpcode.LING)}:{action}:{success}:{requested}")

    def _ling_qi_materials_available(self, requirements: tuple[tuple[int, int], ...]) -> bool:
        return all(
            self._inventory_item_quantity(item_id) >= quantity
            for item_id, quantity in requirements
        )

    def _consume_ling_qi_materials(
        self,
        requirements: tuple[tuple[int, int], ...],
    ) -> list[tuple[InventoryItem, bool]]:
        changes: list[tuple[InventoryItem, bool]] = []
        for item_id, quantity in requirements:
            changes.extend(self._consume_inventory_quantity(item_id, quantity))
        return changes

    def _send_ling_qi_inventory_changes(
        self,
        changes: list[tuple[InventoryItem, bool]],
    ) -> None:
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)

    @staticmethod
    def _encode_ling_qi_attributes(item: InventoryItem) -> str:
        return "@".join(
            f"{values[0]}&{values[1]}"
            for values in item.plus_attributes
            if len(values) >= 2
        ) or "-"

    def _combine_ling_qi(self) -> None:
        requirements = tuple(
            (item_id, 1)
            for item_id in range(
                op(ItemId.TOTSUKA_FRAGMENT_1),
                op(ItemId.TOTSUKA_FRAGMENT_6) + 1,
            )
        )
        if not self._ling_qi_materials_available(requirements):
            self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.COMBINE)}:0")
            return
        with self.store.lock:
            changes = self._consume_ling_qi_materials(requirements)
            sword, _ = self._add_inventory_item(op(ItemId.TOTSUKA_BLADE), 1)
            self.store.save()
        self._send_ling_qi_inventory_changes(changes)
        self._send_inventory_add(sword, from_drop=0)
        self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.COMBINE)}:1")

    def _open_ling_qi(self, item: InventoryItem) -> None:
        requirements = (
            (op(ItemId.KAI_GUANG_HAMMER), 1),
            (op(ItemId.KAI_GUANG_STONE), 100),
        )
        if item.item_id != op(ItemId.TOTSUKA_BLADE) or not self._ling_qi_materials_available(requirements):
            self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.KAI_GUANG)}:0")
            return
        with self.store.lock:
            changes = self._consume_ling_qi_materials(requirements)
            item.item_id = op(ItemId.OPENED_TOTSUKA_BLADE)
            self.store.save()
        self._send_ling_qi_inventory_changes(changes)
        self._send_inventory_clear(item.slot, InventoryType.BAG)
        self._send_inventory_add(item, from_drop=0)
        self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.KAI_GUANG)}:1")
        self._send_all_stats()

    def _spiritualize_ling_qi(self, item: InventoryItem) -> None:
        requirements = ((op(ItemId.LING_HUA_STONE), 100),)
        if item.plus_attributes or not self._ling_qi_materials_available(requirements):
            self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.LING_HUA)}:0:-")
            return
        with self.store.lock:
            changes = self._consume_ling_qi_materials(requirements)
            item.plus_attributes = [[op(EquipmentAttribute.ATTACK), 1] for _ in range(6)]
            self.store.save()
        self._send_ling_qi_inventory_changes(changes)
        encoded = self._encode_ling_qi_attributes(item)
        self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.LING_HUA)}:1:{encoded}")
        self._send_inventory_clear(item.slot, InventoryType.BAG)
        self._send_inventory_add(item, from_drop=0)
        self._send_all_stats()

    def _wash_ling_qi(self, item: InventoryItem) -> None:
        requirements = ((op(ItemId.LING_QI_WASH_STONE), 1),)
        if len(item.plus_attributes) != 6 or not self._ling_qi_materials_available(requirements):
            self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.WASH)}:0:-")
            return
        if all(len(values) >= 2 and values[1] >= 600 for values in item.plus_attributes):
            self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.WASH)}:0:{self._encode_ling_qi_attributes(item)}")
            return
        roll = self.random.randrange(100)
        increase = 1 if roll < 60 else 2 if roll < 90 else 3
        with self.store.lock:
            changes = self._consume_ling_qi_materials(requirements)
            for values in item.plus_attributes:
                if len(values) >= 2:
                    values[1] = min(600, values[1] + increase)
            self.store.save()
        self._send_ling_qi_inventory_changes(changes)
        encoded = self._encode_ling_qi_attributes(item)
        self.send_text(f"{op(ServerOpcode.LING)}:{op(LingQiAction.WASH)}:1:{encoded}")
        self._send_inventory_clear(item.slot, InventoryType.BAG)
        self._send_inventory_add(item, from_drop=0)
        self._send_all_stats()

    def _send_cultivation_blessing(
        self,
        opcode: ServerOpcode,
        state_key: str,
    ) -> None:
        blessing = max(
            0,
            self.store.state.progression.stage_progress.get(f"{state_key}:祝福", 0),
        )
        self.send_text(f"{op(opcode)}:1:{blessing}")

    def _advance_stage_cultivation(
        self,
        state_key: str,
        config_name: str,
        maximum_stage: int,
        server_opcode: ServerOpcode,
    ) -> None:
        """Settle authored material, probability, blessing, and talisman stage-up rules."""
        stage = self._cultivation_stage(state_key, maximum_stage)
        if stage >= maximum_stage:
            self._send_system_chat(f"{state_key}已达到最高阶。")
            return
        requirement = GAME_DATA_CATALOG.cultivation_progress_requirement(config_name, stage)
        current_progress = self.store.state.progression.stage_progress.get(state_key, 0)
        if current_progress < requirement:
            self._send_system_chat(f"{state_key}修炼进度还没有满。")
            return
        next_stage = stage + 1
        next_config = GAME_DATA_CATALOG.get_cultivation_stage(config_name, next_stage)
        stage_up = (
            next_config.get("stageUp")
            if isinstance(next_config.get("stageUp"), dict)
            else {}
        )
        item_id = max(0, self._safe_int(stage_up.get("needItemId"), 0))
        item_count = max(0, self._safe_int(stage_up.get("needItemCnt"), 0))
        fake_item_id = max(0, self._safe_int(stage_up.get("fakeItemId"), 0))
        money_cost = max(0, self._safe_int(stage_up.get("needMoney"), 0))
        zq_cost = max(0, self._safe_int(stage_up.get("needZq"), 0))
        use_fake = False
        if item_id and self._inventory_item_quantity(item_id) < item_count:
            if fake_item_id and self._inventory_item_quantity(fake_item_id) > 0:
                use_fake = True
            else:
                material_name = self._item_display_name(item_id, "所需升阶道具")
                self._send_system_chat(f"请先在木叶商店购买{material_name}。")
                self.send_text(f"{op(server_opcode)}:{op(CultivationResponseAction.RESULT)}:0:false")
                return
        if self.store.state.money < money_cost:
            self._send_stats(
                {
                    StatType.MONEY: self.store.state.money,
                    StatType.ZQ: self.character.zq,
                }
            )
            self._send_system_chat("金币不足。")
            return
        if self.character.zq < zq_cost:
            self._send_stats(
                {
                    StatType.MONEY: self.store.state.money,
                    StatType.ZQ: self.character.zq,
                }
            )
            self._send_system_chat("查克拉精华不足。")
            return
        blessing_key = f"{state_key}:祝福"
        blessing = max(
            0,
            self.store.state.progression.stage_progress.get(blessing_key, 0),
        )
        probability = max(0, min(100, self._safe_int(stage_up.get("prob"), 100)))
        threshold_stage_up = config_name in {"RouQuan", "AnQi"}
        # The substitute stake replaces missing normal stakes, but the original
        # client has separate substitute-item success and failure messages. It
        # must therefore obey the same luck threshold and probability roll.
        # Other cultivation systems use their authored fake item as a guaranteed
        # promotion item, so keep that behavior scoped away from AnQi.
        success = (use_fake and config_name != "AnQi") or (
            self._threshold_stage_up_success(stage_up, blessing, probability)
            if threshold_stage_up
            else self.random.randint(1, 1_000) <= probability * 10 + blessing
        )
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            if use_fake:
                inventory_changes = self._consume_inventory_quantity(fake_item_id, 1)
            elif item_id and item_count:
                inventory_changes = self._consume_inventory_quantity(item_id, item_count)
            self.store.state.money -= money_cost
            self.character.zq -= zq_cost
            if success:
                self._apply_cultivation_attribute_delta(config_name, stage, next_stage)
                self.store.state.progression.stages[state_key] = next_stage
                self.store.state.progression.stage_progress[state_key] = 0
                self.store.state.progression.stage_progress[blessing_key] = 0
                if config_name == "AnQi":
                    # Commit the new stage and its first level before emitting
                    # STATUS. The Flash window ignores later updates when only
                    # the within-stage level changes.
                    self.store.state.progression.stages["手里剑:等级"] = 1
            else:
                blessing_limit = max(0, self._safe_int(stage_up.get("zhufu_show"), 1_000))
                # zhufu_min/zhufu_max are the rising-chance and guaranteed-success
                # thresholds shown by the client, not the amount awarded by one
                # failed attempt.  Nya's own panel explicitly says every failure
                # grants only 1-3 blessing points for these cultivation systems.
                blessing += self.random.randint(1, 3)
                self.store.state.progression.stage_progress[blessing_key] = min(
                    blessing_limit,
                    blessing,
                )
            self.store.save()
        self._send_stats(
            {
                StatType.MONEY: self.store.state.money,
                StatType.ZQ: self.character.zq,
            }
        )
        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        result_action = 3 if server_opcode == ServerOpcode.AN_QI else op(CultivationResponseAction.RESULT)
        self.send_text(
            f"{op(server_opcode)}:{result_action}:{1 if success else 0}:"
            f"{'true' if use_fake else 'false'}"
        )
        if server_opcode == ServerOpcode.AN_QI:
            self._send_an_qi_state()
            self._send_cultivation_blessing(server_opcode, state_key)
        else:
            self._send_cultivation_blessing(server_opcode, state_key)
            self._send_progress_cultivation_state(server_opcode, state_key, config_name)
        if success:
            self._send_all_stats()
            if config_name == "XieLunYan":
                self._send_character_look()
            cultivation_name = {
                "AnQi": "手里剑",
                "RouQuan": "柔拳",
                "XieLunYan": "写轮眼",
                "LunHuiYan": "轮回六道",
            }.get(config_name, state_key)
            self._broadcast_rare_event(
                f"{self.character.name}成功将【{cultivation_name}】进阶至{next_stage}阶！",
                highlights=(
                    self.character.name,
                    cultivation_name,
                    f"{next_stage}阶",
                ),
            )

    def _apply_cultivation_attribute_delta(
        self,
        config_name: str,
        current_stage: int,
        next_stage: int,
    ) -> None:
        """Keep base AP immutable because cultivation bonuses are derived from saved stages."""
        del config_name, current_stage, next_stage

    def _cultivation_attributes(self, config_name: str, stage: int) -> dict[str, int]:
        """Decode an original cultivation stage's named attribute totals."""
        return self._cultivation_attributes_from_catalog(config_name, stage)

    def handle_mai(self, read_str: str) -> None:
        """Handle original Eight Gates statistics, point attempts, and list advancement."""
        fields = self._request_fields(read_str, ClientOpcode.MAI); self._resolve_pending_mai_explosion()  # 到点就引爆：`_resolve_pending_mai_explosion` 原来**只有"进游戏/切图"那一处会调**（`_resume_pending_mai_explosion`）⇒ 玩家点完开通起完倒计时，**没有任何东西去引爆它**，永远等不到结果（2026-10-16 在线门实测：倒计时帧到了、已开数 12 秒不动）。八门请求进来先结算一次即可闭环。同行行尾写法：本文件 126+ 处行号引用，不许增行。
        action = self._safe_int(fields[0], op(MaiAction.STATISTICS)) if fields else op(MaiAction.STATISTICS)
        if action == op(MaiAction.EXPLODE_POINT):
            self._attempt_mai_point(fields)
            return
        if action == op(MaiAction.LEVEL_UP):
            self._level_up_mai()
            return
        if action == op(MaiAction.LEVEL_UP_INFO):
            self._send_mai_level_up_info()
            return
        self._send_mai_statistics()

    def _restore_pending_mai_explosion(self) -> PendingMaiExplosion | None:
        """Convert the persisted wall-clock deadline into this session's monotonic clock."""
        persisted = self.store.state.pending_mai_explosion
        if persisted is None:
            return None
        remaining = max(0.0, persisted.due_at - time.time())
        return PendingMaiExplosion(
            due_at=time.monotonic() + remaining,
            list_id=persisted.list_id,
            mai_id=persisted.mai_id,
            point_id=persisted.point_id,
            point_count=persisted.point_count,
            succeeded=persisted.succeeded,
            last_point=persisted.last_point,
            map_id=persisted.map_id,
            x=persisted.x,
            y=persisted.y,
        )

    def _resume_pending_mai_explosion(self) -> None:
        """Resume or immediately finish a persisted countdown after entering the map."""
        pending = self.pending_mai_explosion
        if pending is None:
            return
        now = time.monotonic()
        if now >= pending.due_at:
            self._resolve_pending_mai_explosion(now)
            return
        remaining_seconds = max(1, int(pending.due_at - now + 0.999))
        self.send_text(
            f"{op(ServerOpcode.MAI)}:1:{self.character.character_id}:"
            f"{remaining_seconds}:{str(pending.last_point).lower()}"
        )

    def _attempt_mai_point(self, fields: list[str]) -> None:
        """Validate and reserve one point attempt before the original delayed explosion."""
        list_id = self._current_mai_list_id()
        mai_id = max(0, self._safe_int(fields[1], 0)) if len(fields) > 1 else 0
        if self.pending_mai_explosion is not None:
            self._send_system_chat("八门穴道正在倒计时，请等待本次开通结束。")
            self._send_mai_attempt_result(list_id, mai_id, None)
            return
        point_id = max(0, self._safe_int(fields[2], 0)) if len(fields) > 2 else 0
        helper_count = min(9, max(0, self._safe_int(fields[3], 0))) if len(fields) > 3 else 0
        mai = self._mai_gate(list_id, mai_id)
        points = mai.get("pts") if isinstance(mai.get("pts"), dict) else {}
        ordered_points = self._mai_client_ordered_points(points)
        point = (
            ordered_points[point_id][1]
            if 0 <= point_id < len(ordered_points)
            else None
        )
        if not isinstance(point, dict):
            self._send_system_chat("八门穴位数据无效，请重新打开八门界面。")
            self._send_mai_attempt_result(list_id, mai_id, 0)
            return
        key = f"八门:{list_id}:{mai_id}"
        current_count = min(len(points), max(0, self.store.state.progression.stage_progress.get(key, 0)))
        if point_id != current_count:
            self._send_system_chat("八门穴位必须按顺序开通。")
            self._send_mai_attempt_result(list_id, mai_id, current_count)
            return
        zq_cost = max(0, self._safe_int(point.get("zq"), 0))
        mai_info = GAME_DATA_CATALOG.get_mai_info()
        helper_item_id = max(0, self._safe_int(mai_info.get("itemid"), 0))
        helper_bonus = max(0, self._safe_int(mai_info.get("itemprob"), 0))
        if list_id != 0:
            helper_count = 0
        if self.character.zq < zq_cost:
            self._send_system_chat("查克拉精华不足。")
            self._send_mai_attempt_result(list_id, mai_id, current_count)
            return
        if helper_count and self._inventory_item_quantity(helper_item_id) < helper_count:
            self._send_system_chat("八门铜人不足。")
            self._send_mai_attempt_result(list_id, mai_id, current_count)
            return
        probability = min(
            100,
            max(0, self._safe_int(point.get("prob"), 0))
            + helper_count * helper_bonus,
        )
        # Endpoints are deterministic; rates strictly between 0 and 100 roll.
        # Same shape as the gate level-up roll in `_level_up_mai` below. The client
        # shows this very expression to the player -- `ChongMaiWindow.selectedTongRenHandler`
        # :231-238 prints `ratio`, or `ratio + (selectedIndex + 1) * itemprob`, as the
        # attempt rate -- so the server must not quietly add anything to it.
        if probability >= 100:
            succeeded = True
        elif probability <= 0:
            succeeded = False
        else:
            succeeded = self.random.randrange(100) < probability
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        point_count = current_count + 1 if succeeded else current_count
        pending: PendingMaiExplosion | None = None
        persisted: PersistedMaiExplosion | None = None
        if succeeded:
            due_at = time.monotonic() + self.MAI_EXPLOSION_DELAY_SECONDS
            persisted_due_at = time.time() + self.MAI_EXPLOSION_DELAY_SECONDS
            pending = PendingMaiExplosion(
                due_at=due_at,
                list_id=list_id,
                mai_id=mai_id,
                point_id=point_id,
                point_count=point_count,
                succeeded=True,
                last_point=point_id == len(points) - 1,
                map_id=self.character.map_id,
                x=self.x,
                y=self.y,
            )
            persisted = PersistedMaiExplosion(
                due_at=persisted_due_at,
                list_id=pending.list_id,
                mai_id=pending.mai_id,
                point_id=pending.point_id,
                point_count=pending.point_count,
                succeeded=True,
                last_point=pending.last_point,
                map_id=pending.map_id,
                x=pending.x,
                y=pending.y,
            )
        with self.store.lock:
            self.character.zq -= zq_cost
            if helper_count:
                inventory_changes = self._consume_inventory_quantity(helper_item_id, helper_count)
            self.store.state.pending_mai_explosion = persisted
            self.store.save()
        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self.pending_mai_explosion = pending
        self._send_stats({StatType.ZQ: self.character.zq})
        if pending is None:
            self._send_character_notice("八门穴位开通失败。")
            self._send_mai_attempt_result(list_id, mai_id, current_count)
            self._send_all_stats()
            self._send_mai_statistics()
            return
        self.send_text(
            f"{op(ServerOpcode.MAI)}:1:{self.character.character_id}:"
            f"{self.MAI_EXPLOSION_DELAY_SECONDS}:"
            f"{str(self.pending_mai_explosion.last_point).lower()}"
        )

    def _send_mai_attempt_result(
        self,
        list_id: int,
        mai_id: int,
        point_count: int | None,
    ) -> None:
        """Close Nya's progress overlay after a rejected Eight Gates request."""
        if point_count is None:
            gate = self._mai_gate(list_id, mai_id)
            points = gate.get("pts") if isinstance(gate.get("pts"), dict) else {}
            point_count = min(
                len(points),
                max(
                    0,
                    self.store.state.progression.stage_progress.get(
                        f"八门:{list_id}:{mai_id}",
                        0,
                    ),
                ),
            )
        self.send_text(
            f"{op(ServerOpcode.MAI)}:{op(MaiAction.EXPLODE_POINT)}:"
            f"{list_id}:{mai_id}:{max(0, point_count)}"
        )

    def _resolve_pending_mai_explosion(self, now: float | None = None) -> None:
        """Finish one due Eight Gates attempt and apply its successful area effects once."""
        pending = self.pending_mai_explosion
        if pending is None:
            return
        current_time = time.monotonic() if now is None else now
        if current_time < pending.due_at:
            return
        self.pending_mai_explosion = None
        with self.store.lock:
            self.store.state.pending_mai_explosion = None
            if pending.succeeded:
                key = f"八门:{pending.list_id}:{pending.mai_id}"
                self.store.state.progression.stage_progress[key] = pending.point_count
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.MAI)}:{op(MaiAction.EXPLODE_POINT)}:"
            f"{pending.list_id}:{pending.mai_id}:{pending.point_count}"
        )
        if pending.succeeded:
            self._apply_mai_explosion_area(pending)
            self._grant_mai_shared_experience()
            self._send_mai_character_progress(pending.list_id)
        else:
            self._send_native_server_message(
                "八门穴位开通失败，本次查克拉精华和辅助道具已消耗。",
                16,
            )
        self._send_all_stats()
        self._send_mai_statistics()

    def _apply_mai_explosion_area(self, pending: PendingMaiExplosion) -> None:
        """Instantly defeat nearby gray/white monsters while keeping every Boss immune."""
        if self.character.map_id != pending.map_id:
            return
        radius_squared = self.MAI_EXPLOSION_RADIUS * self.MAI_EXPLOSION_RADIUS
        for monster in tuple(self.monsters.values()):
            if monster.hp <= 0:
                continue
            distance_squared = (monster.x - pending.x) ** 2 + (monster.y - pending.y) ** 2
            if distance_squared > radius_squared:
                continue
            definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
            # Monster.as renders gray and white names for levels at least six below
            # the player. Enhanced/elite affixes do not change that level-color rule.
            if definition.boss or definition.level > self.character.level - 6:
                continue
            # Public-server captures jump directly to KILL_MONSTER with no numeric
            # damage packet, so the explosion is a kill rule rather than an attack hit.
            monster.hp = 0
            self._handle_monster_killed(monster)

    def _grant_mai_shared_experience(self) -> None:
        """Adapt the original nearby-player share reward to the local on-map character."""
        amount = max(
            1,
            self.character.level
            * self.character.level
            * self.MAI_SHARED_EXP_LEVEL_FACTOR,
        )
        # The official guide gives an exact +50% for inner Eight Gates. It only says
        # soul increases again, without a number; keep that later multiplier unguessed.
        if self._current_mai_list_id() >= 1:
            amount = amount * 3 // 2
        with self.store.lock:
            progression = self.store.state.progression
            progression.mai_shared_exp += amount
            progression.mai_shared_exp_count += 1
            self.store.save()
        self._grant_experience(amount)

    def _level_up_mai(self) -> None:
        """Consume the authored talisman and ZQ costs after every current point is open."""
        list_id = self._current_mai_list_id()
        maximum_list_id = GAME_DATA_CATALOG.mai_max_list_id()
        if list_id >= maximum_list_id:
            self._send_system_chat("八门已经达到最高境界。")
            return
        if self._mai_exploded_point_count(list_id) < self._mai_total_point_count(list_id):
            self._send_system_chat("请先开通当前境界的全部八门穴位。")
            return
        next_list_id = list_id + 1
        requirement = GAME_DATA_CATALOG.get_mai_levelup(next_list_id)
        item = requirement.get("item") if isinstance(requirement.get("item"), dict) else {}
        item_id = max(0, self._safe_int(item.get("id"), 0))
        item_count = max(0, self._safe_int(item.get("count"), 0))
        zq_cost = max(0, self._safe_int(requirement.get("zq"), 0))
        if item_count and self._inventory_item_quantity(item_id) < item_count:
            self._send_system_chat("八门神符不足。")
            return
        if self.character.zq < zq_cost:
            self._send_system_chat("查克拉精华不足。")
            return
        probability = min(100, max(0, self._safe_int(requirement.get("prob"), 100)))
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            self.character.zq -= zq_cost
            if item_count:
                inventory_changes = self._consume_inventory_quantity(item_id, item_count)
            if probability >= 100:
                succeeded = True
            elif probability <= 0:
                succeeded = False
            else:
                succeeded = self.random.randrange(100) < probability
            if succeeded:
                target_prefix = f"八门:{next_list_id}:"
                for progress_key in list(
                    self.store.state.progression.stage_progress
                ):
                    if progress_key.startswith(target_prefix):
                        self.store.state.progression.stage_progress.pop(progress_key, None)
                self.store.state.progression.stages["八门"] = next_list_id
            self.store.save()
        for changed_item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(changed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed_item, from_drop=0)
        if succeeded:
            self._send_mai_character_progress(next_list_id)
            self._send_system_chat("八门境界突破成功。")
        else:
            self._send_system_chat("八门境界突破失败。")
        self._send_all_stats()
        self._send_mai_statistics()

    def _current_mai_list_id(self) -> int:
        """Clamp persisted Eight Gates stages to every list authored by GameData."""
        return min(
            GAME_DATA_CATALOG.mai_max_list_id(),
            max(0, self.store.state.progression.stages.get("八门", 0)),
        )

    @staticmethod
    def _mai_gate(list_id: int, mai_id: int) -> dict[str, Any]:
        """Return one authored gate from an Eight Gates list."""
        mai_root = GAME_DATA_CATALOG.get_mai_list(list_id).get("mai")
        gate = mai_root.get(str(mai_id)) if isinstance(mai_root, dict) else None
        return gate if isinstance(gate, dict) else {}

    @classmethod
    def _mai_client_ordered_points(
        cls, points: dict[str, Any]
    ) -> list[tuple[str, Any]]:
        """Numeric-key (config) order; the Ruffle hash table was retired 2026-10-17 (see :11090 / 编年史 §3.183.E)."""
        order = cls.MAI_POINT_ORDER_BY_COUNT.get(len(points))
        if order is not None and set(points) == {str(point_id) for point_id in order}:
            return [(str(point_id), points[str(point_id)]) for point_id in order]
        return sorted(points.items(), key=lambda entry: cls._safe_int(entry[0], 0))

    def _mai_total_point_count(self, list_id: int) -> int:
        """Count every authored point in one Eight Gates list."""
        mai_root = GAME_DATA_CATALOG.get_mai_list(list_id).get("mai")
        if not isinstance(mai_root, dict):
            return 0
        return sum(
            len(gate.get("pts"))
            for gate in mai_root.values()
            if isinstance(gate, dict) and isinstance(gate.get("pts"), dict)
        )

    def _mai_cumulative_total_point_count(self, list_id: int) -> int:
        """Return the progress-bar ceiling across every unlocked Eight Gates tier."""
        return sum(
            self._mai_total_point_count(stage_id)
            for stage_id in range(max(0, list_id) + 1)
        )

    def _mai_exploded_point_count(self, list_id: int) -> int:
        """Count only valid opened points belonging to the requested list."""
        mai_root = GAME_DATA_CATALOG.get_mai_list(list_id).get("mai")
        if not isinstance(mai_root, dict):
            return 0
        total = 0
        for raw_mai_id, gate in mai_root.items():
            points = gate.get("pts") if isinstance(gate, dict) else None
            if not isinstance(points, dict):
                continue
            saved = self.store.state.progression.stage_progress.get(
                f"八门:{list_id}:{raw_mai_id}", 0
            )
            total += min(len(points), max(0, saved))
        return total

    def _mai_cumulative_exploded_point_count(self, list_id: int) -> int:
        """Keep completed prior tiers visible after an Eight Gates breakthrough."""
        previous = sum(
            self._mai_total_point_count(stage_id)
            for stage_id in range(max(0, list_id))
        )
        return previous + self._mai_exploded_point_count(list_id)

    def _mai_completed_gate_count(self, list_id: int) -> int:
        """Return the character-look count used for completed gate visual effects."""
        mai_root = GAME_DATA_CATALOG.get_mai_list(list_id).get("mai")
        if not isinstance(mai_root, dict):
            return 0
        completed = 0
        for raw_mai_id, gate in mai_root.items():
            points = gate.get("pts") if isinstance(gate, dict) else None
            if not isinstance(points, dict):
                continue
            saved = self.store.state.progression.stage_progress.get(
                f"八门:{list_id}:{raw_mai_id}", 0
            )
            if saved >= len(points):
                completed += 1
        # Character.setMaiExploedCount applies the visual offset for each list.
        # The wire field is only the number of completed gates in this list.
        return min(8, completed)

    def _send_mai_character_progress(self, list_id: int) -> None:
        """Refresh the current character's Eight Gates appearance metadata."""
        self.send_text(
            f"{op(ServerOpcode.MAI)}:{op(MaiAction.LEVEL_UP_INFO)}:"
            f"{self.character.character_id}:{list_id}:{self._mai_completed_gate_count(list_id)}"
        )

    def _mai_sub_attribute_rows(self) -> list[tuple[int, int]]:
        """Return the live Eight Gates bonuses in SubAttribute wire order."""
        attribute_ids = {
            CultivationAttribute.MAX_HP.value: op(EquipmentAttribute.MAX_HP),
            CultivationAttribute.MAX_MP.value: op(EquipmentAttribute.MAX_MP),
            CultivationAttribute.ATTACK.value: op(EquipmentAttribute.ATTACK),
            CultivationAttribute.DEFENCE.value: op(EquipmentAttribute.DEFENCE),
            CultivationAttribute.CRITICAL.value: op(EquipmentAttribute.CRITICAL),
            CultivationAttribute.EVASION.value: op(EquipmentAttribute.EVASION),
        }
        attributes = self._mai_attribute_bonuses()
        return [
            (attribute_id, attributes[attribute_name])
            for attribute_name, attribute_id in attribute_ids.items()
            if attributes.get(attribute_name, 0)
        ]

    def _send_mai_level_up_info(self) -> None:
        """Send MaiLevelupInfo using only the fields decoded by the shipped client."""
        list_id = self._current_mai_list_id()
        next_list_id = list_id
        item_id = 0
        item_count = 0
        zq_cost = 0
        if list_id < GAME_DATA_CATALOG.mai_max_list_id():
            next_list_id = list_id + 1
            requirement = GAME_DATA_CATALOG.get_mai_levelup(next_list_id)
            item = requirement.get("item") if isinstance(requirement.get("item"), dict) else {}
            item_id = max(0, self._safe_int(item.get("id"), 0))
            item_count = max(0, self._safe_int(item.get("count"), 0))
            zq_cost = max(0, self._safe_int(requirement.get("zq"), 0))
        attribute_payload = "@".join(
            f"{attribute_id}&{value}"
            for attribute_id, value in self._mai_sub_attribute_rows()
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.MAI)}:5:{list_id}:{attribute_payload}:"
            f"{next_list_id}:{item_id}:{item_count}:{zq_cost}"
        )

    def _send_mai_statistics(self) -> None:
        """Send MaiStatistic.decode2's original action-3 field layout."""
        list_id = self._current_mai_list_id()
        mai_root = GAME_DATA_CATALOG.get_mai_list(list_id).get("mai")
        exploded_map: list[str] = []
        if isinstance(mai_root, dict):
            for raw_mai_id, gate in sorted(
                mai_root.items(), key=lambda entry: self._safe_int(entry[0], 0)
            ):
                points = gate.get("pts") if isinstance(gate, dict) else None
                if not isinstance(points, dict):
                    continue
                opened = min(
                    len(points),
                    max(
                        0,
                        self.store.state.progression.stage_progress.get(
                            f"八门:{list_id}:{raw_mai_id}", 0
                        ),
                    ),
                )
                if opened:
                    exploded_map.append(f"{raw_mai_id}&{opened}")
        attribute_payload = "@".join(
            f"{attribute_id}&{value}"
            for attribute_id, value in self._mai_sub_attribute_rows()
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.MAI)}:{op(MaiAction.LEVEL_UP)}:{list_id}:"
            f"{'@'.join(exploded_map) or '-'}:{attribute_payload}:"
            f"{self._mai_cumulative_total_point_count(list_id)}:"
            f"{self._mai_cumulative_exploded_point_count(list_id)}:"
            f"{self.store.state.progression.mai_shared_exp}:"
            f"{self.store.state.progression.mai_shared_exp_count}"
        )

    def _forge_myth_attribute(self, item: InventoryItem, quality: int) -> None:
        """Settle the five-step myth forge contract exposed by the Nya client."""
        material_ids = {1: 16_000_185, 2: 16_000_186, 3: 16_000_187}
        value_ranges = {1: (2, 5), 2: (5, 10), 3: (10, 18)}
        material_id = material_ids.get(quality, 0)
        if material_id <= 0:
            self._send_system_chat("请先选择普通、精良或完美锻造品质。")
            return
        if item.myth_forge_count >= 5:
            self._send_system_chat("该装备的五条神话属性已经锻造完成。")
            self._send_myth_attribute_result(item, ForgeResult.FAILURE)
            return
        if self._inventory_item_quantity(material_id) < 1:
            self._send_system_chat("神话属性锻造石不足。")
            return
        gold_cost = 5_000_000
        if self.store.state.money < gold_cost:
            self._send_system_chat("金币不足，需要5000000金币。")
            return
        success_rates = (100, 80, 60, 40, 20)
        success_rate = success_rates[item.myth_forge_count]
        with self.store.lock:
            changes = self._consume_inventory_quantity(material_id, 1)
            self.store.state.money -= gold_cost
            succeeded = self.random.randrange(100) < success_rate
            if succeeded:
                used_types = {
                    values[0]
                    for values in item.myth_attributes
                    if len(values) >= 2
                }
                candidates = [
                    int(attribute_type)
                    for attribute_type in (
                        EquipmentAttribute.MAX_HP,
                        EquipmentAttribute.MAX_MP,
                        EquipmentAttribute.ATTACK,
                        EquipmentAttribute.DEFENCE,
                        EquipmentAttribute.CRITICAL,
                        EquipmentAttribute.EVASION,
                    )
                    if int(attribute_type) not in used_types
                ]
                attribute_type = self.random.choice(candidates or [int(EquipmentAttribute.ATTACK)])
                value_min, value_max = value_ranges[quality]
                item.myth_attributes.append(
                    [attribute_type, self.random.randint(value_min, value_max)]
                )
                item.myth_forge_count += 1
                item.myth_forge_type = (item.myth_forge_type * 10 + quality) % 100_000
                if item.myth_wuxing <= 0:
                    item.myth_wuxing = self.random.randint(1, 5)
                item.myth_wuxing_level = max(item.myth_wuxing_level, quality)
                if item.myth_forge_count >= 3 and item.myth_skill_id <= 0:
                    item.myth_skill_id = self.random.choice(
                        (101, 102, 103, 104, 105, 201, 202, 203, 301, 302)
                    )
                if item.myth_skill_id > 0:
                    item.myth_skill_level = max(item.myth_skill_level, quality)
            self._finish_forge(item, changes, succeeded)
        result = ForgeResult.SUCCESS if succeeded else ForgeResult.FAILURE
        self._send_myth_attribute_result(item, result)
        if succeeded:
            self._send_all_stats()
        else:
            self._send_system_chat("神话属性锻造失败，本次锻造次数不增加。")

    def _reset_myth_forge(self, item: InventoryItem) -> None:
        material_id = 16_000_188
        if item.myth_forge_count <= 0:
            self._send_system_chat("该装备还没有可重置的神话锻造成果。")
            return
        if self._inventory_item_quantity(material_id) < 1 or self.store.state.money < 5_000_000:
            self._send_system_chat("神话锻造重置石或金币不足。")
            return
        with self.store.lock:
            changes = self._consume_inventory_quantity(material_id, 1)
            self.store.state.money -= 5_000_000
            item.myth_attributes = []
            item.myth_forge_count = 0
            item.myth_forge_type = 0
            item.myth_skill_id = 0
            item.myth_skill_level = 0
            item.myth_wuxing = 0
            item.myth_wuxing_level = 0
            self._finish_forge(item, changes, True)
        self._send_myth_attribute_result(item, ForgeResult.SUCCESS)
        self._send_all_stats()

    def _swap_transform_card_attributes(
        self,
        first_slot: int,
        second_slot: int,
        *,
        special: bool,
    ) -> None:
        """Atomically exchange the two permanent bag cards' instance attributes."""
        first = self.store.state.inventory.get(first_slot)
        second = self.store.state.inventory.get(second_slot)
        permanent_ids = set(GAME_DATA_CATALOG.permanent_transform_card_ids)
        material_id = 16_000_555
        valid = (
            first is not None
            and second is not None
            and first_slot > 0
            and second_slot > 0
            and first_slot != second_slot
            and first.item_id in permanent_ids
            and second.item_id in permanent_ids
            and (special or (first.reforge_time <= 0 and second.reforge_time <= 0))
        )
        if not valid:
            self._send_system_chat("请放入两张符合条件的永久变身卡。")
            return
        if self._inventory_item_quantity(material_id) < 1:
            self._send_system_chat("需要一个研究所凭证才能交换属性。")
            return
        with self.store.lock:
            changes = self._consume_inventory_quantity(material_id, 1)
            if special:
                first.special_attributes, second.special_attributes = (
                    second.special_attributes,
                    first.special_attributes,
                )
                first.special_level, second.special_level = (
                    second.special_level,
                    first.special_level,
                )
                first.special_effect_type, second.special_effect_type = (
                    second.special_effect_type,
                    first.special_effect_type,
                )
            else:
                first.plus_attributes, second.plus_attributes = (
                    second.plus_attributes,
                    first.plus_attributes,
                )
                first.born_attr_value, second.born_attr_value = (
                    second.born_attr_value,
                    first.born_attr_value,
                )
                first.tale_attr_type, second.tale_attr_type = (
                    second.tale_attr_type,
                    first.tale_attr_type,
                )
                first.tale_attr_value, second.tale_attr_value = (
                    second.tale_attr_value,
                    first.tale_attr_value,
                )
                swap_time = int(time.time())
                first.reforge_time = swap_time
                second.reforge_time = swap_time
            self.store.save()
        for changed, removed in changes:
            if removed:
                self._send_inventory_clear(changed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed, from_drop=0)
        self._send_inventory_update(first, from_drop=0)
        self._send_inventory_update(second, from_drop=0)
        self._send_all_stats()
        self._send_system_chat("变身卡属性交换成功。")

    def _convert_equipment_job(self, slot: int) -> None:
        """Convert one bag equipment template while preserving every instance property."""
        material_id = 16_000_183
        item = self.store.state.inventory.get(slot)
        source_definition = (
            GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            if item is not None and item.slot > 0
            else None
        )
        job_group = self.character.job // 100
        source_job_group = item.item_id % 10 if item is not None else 0
        target_item_id = (
            item.item_id // 10 * 10 + job_group
            if item is not None and 1 <= job_group <= 4
            else 0
        )
        target_definition = GAME_DATA_CATALOG.get_equipment_definition(target_item_id)

        if (
            item is None
            or source_definition is None
            or item.slot <= 0
            or source_job_group == 0
            or source_job_group == job_group
            or target_definition is None
            or target_definition.required_job not in (0, self.character.job)
        ):
            self._send_system_chat("该装备无法转换为当前职业对应装备。")
            return

        normalized_aptitude = 6 if item.aptitude > 5 else item.aptitude
        is_myth = (
            normalized_aptitude >= 6
            or item.myth_forge_count > 0
            or item.myth_skill_id > 0
            or item.myth_wuxing > 0
        )
        material_count = 10 if is_myth else max(1, normalized_aptitude)
        if self._inventory_item_quantity(material_id) < material_count:
            self._send_system_chat("职业装备转换材料不足。")
            return

        with self.store.lock:
            inventory_changes = self._consume_inventory_quantity(
                material_id, material_count
            )
            item.item_id = target_item_id
            self.store.save()
        for changed_item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(changed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed_item, from_drop=0)
        # A template-id change cannot use the quantity-only UPDATE packet. Flash
        # otherwise retains the old ItemData object until the bag is reopened.
        self._refresh_inventory_item(item)
        self._send_system_chat("职业装备转换成功。")

    def _merge_badge_stone(self, slot: int) -> None:
        """Batch three authored badge stones into each next-level stone atomically."""
        item = self.store.state.inventory.get(slot)
        progression = (
            GAME_DATA_CATALOG.get_stone_progression(item.item_id)
            if item is not None and item.slot > 0 and item.item_id // 100_000 == 132
            else None
        )
        if item is None or progression is None:
            self._send_system_chat("请放入徽章石。")
            return
        level, next_item_id, _ = progression
        attempts = item.quantity // 3
        if attempts <= 0:
            self._send_system_chat("每次合成至少需要三个同级徽章石。")
            return
        if next_item_id <= 0 or GAME_DATA_CATALOG.get_item_definition(next_item_id) is None:
            self._send_system_chat("该徽章石已达到最高等级。")
            return
        consumed_count = attempts * 3
        source_will_remain = item.quantity > consumed_count
        if source_will_remain and not self._has_inventory_capacity([(next_item_id, attempts)]):
            self._send_system_chat("背包已满，无法合成徽章石。")
            return
        with self.store.lock:
            item.quantity -= consumed_count
            removed = item.quantity <= 0
            if removed:
                self.store.state.inventory.pop(slot, None)
            result, created = self._add_inventory_item(
                next_item_id,
                attempts,
                can_trade=item.can_trade,
            )
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        if created:
            self._send_inventory_add(result, from_drop=0)
        else:
            self._send_inventory_update(result, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.HUI_ZHANG_STONE_MERGE_RES)}:{attempts}:"
            f"{next_item_id}:{max(0, item.quantity)}:{item.item_id}"
        )

    def _stage_up_badge(self, slot: int) -> None:
        """Consume the exact EquipSystem material and replace one badge in place."""
        item = self.store.state.inventory.get(slot)
        definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id) if item else None
        if item is None or definition is None or definition.position != EquipmentPosition.BADGE:
            self._send_system_chat("请放入可进阶的徽章。")
            return
        next_definition = GAME_DATA_CATALOG.get_equipment_definition(definition.next_item_id)
        stage_config = GAME_DATA_CATALOG.get_equipment_system_config(
            "huiZhangStageUp"
        ).get(str(item.item_id))
        if next_definition is None or not isinstance(stage_config, dict):
            self._send_system_chat("该徽章已达到最高阶。")
            return
        material_id = self._safe_int(stage_config.get("needItemId"), 0)
        material_count = max(1, self._safe_int(stage_config.get("needItemCnt"), 1))
        if self._inventory_item_quantity(material_id) < material_count:
            self._send_system_chat("徽章进阶石不足。")
            return
        old_item_id = item.item_id
        with self.store.lock:
            changes = self._consume_inventory_quantity(material_id, material_count)
            item.item_id = next_definition.item_id
            item.base_attr_type = next_definition.base_attr_type
            item.base_attr_value = next_definition.base_attr_value
            item.max_endure = next_definition.max_endure
            item.endure = next_definition.max_endure
            item.plus_attributes = [
                [int(attribute_type), int(value)]
                for attribute_type, value in next_definition.additional_attributes
            ]
            # The upgraded badge wears its new tail's aptitude, not the old one's.
            self._apply_badge_aptitude(item)
            self.store.save()
        for changed, removed in changes:
            if removed:
                self._send_inventory_clear(changed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed, from_drop=0)
        inventory_type = InventoryType.EQUIPPED if slot < 0 else InventoryType.BAG
        self._send_inventory_clear(slot, inventory_type)
        self._send_inventory_add(item, from_drop=0)
        self._send_all_stats()
        old_name = self._item_display_name(old_item_id, "原徽章")
        new_name = self._item_display_name(item.item_id, "新徽章")
        self._send_system_chat(f"徽章进阶成功：{old_name}提升为{new_name}。")

    def _merge_equipment_stone(self, slot: int) -> None:
        """Merge every complete group of three gems in the selected stack."""
        item = self.store.state.inventory.get(slot)
        if item is None or item.slot <= 0:
            return
        raw_stone = GAME_DATA_CATALOG.raw_item_sections.get("BaoShi", {}).get(
            f"{item.item_id:08d}"
        )
        decoded = (
            GAME_DATA_CATALOG._decode_section(raw_stone)
            if raw_stone is not None
            else {}
        )
        inlay = decoded.get("inlay") if isinstance(decoded, dict) else None
        current_level = (
            max(1, self._safe_int(inlay.get("stoneLevel"), 1))
            if isinstance(inlay, dict)
            else 0
        )
        next_item_id = (
            self._safe_int(inlay.get("next"), 0)
            if isinstance(inlay, dict)
            else 0
        )
        next_stone = GAME_DATA_CATALOG.get_stone_inlay(next_item_id)
        if current_level <= 0 or next_item_id <= 0 or next_stone is None:
            self._send_system_chat("该宝石已达到最高等级。")
            return
        if item.quantity < 3:
            self._send_system_chat("合成需要三个同等级宝石。")
            return
        batches, remainder = divmod(item.quantity, 3)
        result_stack = InventoryItem(item_id=next_item_id, slot=0, can_trade=item.can_trade)
        occupied = sum(current.slot > 0 for current in self.store.state.inventory.values())
        stack_fits = any(
            current.slot > 0
            and self._items_can_stack(current, result_stack)
            and current.quantity + batches <= _item_stack_limit(next_item_id)
            for current in self.store.state.inventory.values()
        )
        if remainder > 0 and occupied >= self.store.state.bag_capacity and not stack_fits:
            self._send_system_chat("背包已满，无法合成宝石。")
            return
        merge_root = GAME_DATA_CATALOG.get_equipment_system_config("merge")
        merge_config = (
            merge_root.get(f"level{current_level + 1}")
            if isinstance(merge_root, dict)
            else None
        )
        probability = (
            self._safe_int(merge_config.get("prob"), 0)
            if isinstance(merge_config, dict)
            else 0
        )
        money_cost = max(0, self._safe_int((merge_config or {}).get("needMoney"), 0)) * batches
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足。")
            return
        with self.store.lock:
            succeeded = sum(self._roll_forge(probability) for _ in range(batches))
            # 失败批次回收两颗、退还一颗（EQUIP_STONE_COMPOSITE_DESCS_1），退的那颗回原堆叠
            item.quantity = remainder + (batches - succeeded)
            removed = item.quantity <= 0
            if removed:
                self.store.state.inventory.pop(slot, None)
            self.store.state.money -= money_cost
            result = None
            created = False
            if succeeded:
                result, created = self._add_inventory_item(
                    next_item_id,
                    succeeded,
                    can_trade=item.can_trade,
                )
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        if result is not None and created:
            self._send_inventory_add(result, from_drop=0)
        elif result is not None:
            self._send_inventory_update(result, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self.send_text(
            f"{op(ServerOpcode.STONE_MERGE_RESPONSE)}:{succeeded}:"
            f"{next_item_id if succeeded else 0}:{next_stone[0]}:"
            f"{batches - succeeded}:{item.item_id}:{current_level}:"
            f"{item.quantity}:{item.item_id}:{current_level}"
        )

    def _strengthen_kun_chong(
        self,
        slot: int,
        use_guarantee: bool = False,
        requested_help_count: int = 0,
    ) -> None:
        """Consume original insect-strength gold and apply its live attribute ratio."""
        item = self.store.state.inventory.get(slot)
        if item is None or item.item_id // 10_000 != 131:
            self._send_system_chat("请放入昆虫" if item is None else "很抱歉，该物品不是昆虫不能强化！")
            return
        next_level = item.strength_level + 1
        strength_root = GAME_DATA_CATALOG.get_equipment_system_config("KunChong").get(
            "strength"
        )
        config = strength_root.get(str(next_level)) if isinstance(strength_root, dict) else None
        if not isinstance(config, dict):
            self._send_system_chat("昆虫已达到强化上限。")
            return
        money_cost = max(0, self._safe_int(config.get("needMoney"), 0))
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足。")
            return
        kun_chong_root = GAME_DATA_CATALOG.get_equipment_system_config("KunChong")
        help_config = (
            kun_chong_root.get("help") if isinstance(kun_chong_root, dict) else {}
        )
        guarantee_config = (
            kun_chong_root.get("guarantee")
            if isinstance(kun_chong_root, dict)
            else {}
        )
        help_item_id = self._safe_int(help_config.get("helpItemId"), 0)
        maximum_help_count = max(0, self._safe_int(help_config.get("maxHelpCnt"), 0))
        help_count = min(max(0, requested_help_count), maximum_help_count)
        probability_up = max(0, self._safe_int(help_config.get("probUp"), 3))
        guarantee_item_id = self._safe_int(guarantee_config.get("guaranteeId"), 0)
        guarantee_minimum_level = max(
            0, self._safe_int(guarantee_config.get("levelCanUse"), 0)
        )
        guarantee_enabled = use_guarantee and next_level >= guarantee_minimum_level
        if help_count and self._inventory_item_quantity(help_item_id) < help_count:
            self._send_system_chat("幸运符数量不足。")
            return
        if guarantee_enabled and self._inventory_item_quantity(guarantee_item_id) < 1:
            self._send_system_chat("保底符数量不足。")
            return
        destroyed = False
        item_changed = False
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            self.store.state.money -= money_cost
            if help_count:
                inventory_changes.extend(
                    self._consume_inventory_quantity(help_item_id, help_count)
                )
            probability = self._safe_int(config.get("ratio"), 0)
            succeeded = self._roll_forge(probability + help_count * probability_up)
            if succeeded:
                self._apply_kun_chong_profile(item, item.aptitude, next_level)
                item_changed = True
            else:
                if guarantee_enabled:
                    inventory_changes.extend(
                        self._consume_inventory_quantity(guarantee_item_id, 1)
                    )
                else:
                    fail_result = self._safe_int(config.get("failResult"), 0)
                    if fail_result == 1:
                        self._apply_kun_chong_profile(
                            item, item.aptitude, max(0, item.strength_level - 1)
                        )
                        item_changed = True
                    elif fail_result == 2:
                        self._apply_kun_chong_profile(item, item.aptitude, 0)
                        item_changed = True
                    elif fail_result == 3:
                        del self.store.state.inventory[slot]
                        destroyed = True
            self.store.save()
        for changed_item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(changed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed_item, from_drop=0)
        insect_inventory_type = InventoryType.EQUIPPED if slot < 0 else InventoryType.BAG
        if destroyed:
            self._send_inventory_clear(slot, insect_inventory_type)
        elif item_changed:
            # **整件**回帧（flag 11 `UpdateEquipSlotInfo`），不能只发 flag 1 的数量帧：
            # flag 1 只带 `quantity`，客户端镜像里的 `strengthen` / `strength_info` /
            # `plus_attributes` 全停在发起前 ⇒ 强化成功后人物窗的昆虫详情框、背包提示框
            # 都是旧星级，面板按旧星级查表也就"成功几率不变"，重复成功仍显示 1 星；
            # 把虫穿上时那条链路本来就会送整件，所以"佩戴后才显示正确等级"（用户 2026-10-31 报）。
            # 与 `_finish_forge` 末尾那次 `_send_equipment_slot_update` 同处置；包里的虫也走这一条 —— 原版客户端
            # `Client.onUpdateEquipSlot:5995-6020` 的 `position > 0` 分支就是背包件。
            self._send_equipment_slot_update(item)
        result = ForgeResult.SUCCESS if succeeded else ForgeResult.FAILURE
        client_slot = (
            73 + (op(EquipmentPosition.KUN_CHONG_A) - slot)
            if slot in {op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS}
            else slot
        )
        self.send_text(
            f"{op(ServerOpcode.KUNCHONG_STRENGTH_RESULT)}:{client_slot}:{op(result)}"
        )
        self._send_stats(
            {StatType.MONEY: self.store.state.money, **self._client_base_combat_stats()}
        )
        self._send_equipped_kun_chong()

    def _inlay_equipment_stone(self, equipment_slot: int, stone_slot: int) -> None:
        """Consume one compatible original BaoShi and append its five-field inlay row."""
        equipment = self.store.state.inventory.get(equipment_slot)
        definition = (
            GAME_DATA_CATALOG.get_equipment_definition(equipment.item_id)
            or GAME_DATA_CATALOG.get_pet_equipment_definition(equipment.item_id)
            if equipment
            else None
        )
        stone = self.store.state.inventory.get(stone_slot)
        stone_config = GAME_DATA_CATALOG.get_stone_inlay(stone.item_id) if stone else None
        if equipment is None or definition is None or stone is None or stone_config is None:
            return
        if (
            equipment.item_id // 10_000 == 120
            and definition.type_name == "EquipS1"
        ):
            maximum_slots = max(1, definition.stage)
        else:
            maximum_slots = 6 if equipment.aptitude >= 5 else 5
        if len(equipment.inlays) >= maximum_slots:
            self._send_system_chat("宝石孔已满。")
            return
        stone_level, attribute_type, skill_id, attribute_value = stone_config
        inlay_config = GAME_DATA_CATALOG.get_equipment_system_config("inlay")
        allowed_names = str(inlay_config.get(definition.type_name) or "").split(";")
        attribute_names = {
            int(value): name for name, value in EQUIPMENT_ATTRIBUTE_BY_NAME.items()
        }
        if skill_id <= 0 and attribute_names.get(attribute_type, "") not in allowed_names:
            self._send_system_chat("这类宝石不能镶嵌在该装备上。")
            return
        with self.store.lock:
            consumed, removed = self._consume_bag_slot(stone_slot, stone.item_id)
            if consumed is None:
                return
            if not consumed.can_trade:
                self._bind_item_instance(equipment)
            equipment.inlays.append(
                [stone.item_id, stone_level, attribute_type, skill_id, attribute_value]
            )
            self.store.save()
        if removed:
            self._send_inventory_clear(stone_slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed, from_drop=0)
        self._send_equipment_inlays(equipment)
        equipment_section = self._inventory_item_section(equipment)
        self._send_inventory_clear(
            equipment.slot,
            self._inventory_type_for_position(equipment_section, equipment.slot),
        )
        self._send_inventory_add(equipment, from_drop=0)
        if equipment.slot < 0:
            self._send_all_stats()
            self._refresh_skill_gem_levels({skill_id})

    def _remove_equipment_stone(self, equipment_slot: int, inlay_index: int) -> None:
        """Remove one indexed gem, return its template to the bag, and refresh the panel."""
        equipment = self.store.state.inventory.get(equipment_slot)
        if equipment is None or not (0 <= inlay_index < len(equipment.inlays)):
            return
        removed_skill_id = equipment.inlays[inlay_index][3] if len(
            equipment.inlays[inlay_index]
        ) >= 4 else 0
        stone_id = equipment.inlays[inlay_index][0]
        if not self._has_inventory_capacity([(stone_id, 1)]):
            self._send_system_chat("背包已满，无法拆下宝石。")
            return
        with self.store.lock:
            del equipment.inlays[inlay_index]
            returned, created = self._add_inventory_item(
                stone_id,
                1,
                can_trade=equipment.can_trade,
            )
            self.store.save()
        if created:
            self._send_inventory_add(returned, from_drop=0)
        else:
            self._send_inventory_update(returned, from_drop=0)
        self._send_equipment_inlays(equipment)
        equipment_section = self._inventory_item_section(equipment)
        self._send_inventory_clear(
            equipment.slot,
            self._inventory_type_for_position(equipment_section, equipment.slot),
        )
        self._send_inventory_add(equipment, from_drop=0)
        self._clamp_resources_after_equipment_change()
        if equipment.slot < 0:
            self._send_all_stats()
            if removed_skill_id > 0:
                self._refresh_skill_gem_levels({removed_skill_id})

    def _send_equipment_inlays(self, equipment: InventoryItem) -> None:
        """Send EQUIP_INLAY_INFO in the exact five ampersand-field row format."""
        encoded = "@".join(
            "&".join(str(value) for value in entry[:5]) for entry in equipment.inlays
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.EQUIPMENT_INLAY_INFO)}:{equipment.slot}:{encoded}"
        )

    def _consume_forge_cost(
        self,
        config: dict[str, Any],
        requested_help_count: int = 0,
    ) -> tuple[list[tuple[InventoryItem, bool]], int] | None:
        """Validate and consume one original forge row's material, lucky-item, and gold costs."""
        material_id = self._safe_int(config.get("needItemId"), 0)
        material_count = max(0, self._safe_int(config.get("needItemCnt"), 0))
        money_cost = max(0, self._safe_int(config.get("needMoney"), 0))
        help_item_id = self._safe_int(config.get("helpItemId"), 0)
        max_help_count = max(0, self._safe_int(config.get("maxHelpCnt"), requested_help_count))
        help_count = min(max(0, requested_help_count), max_help_count)
        if material_count > 0 and self._inventory_item_quantity(material_id) < material_count:
            material_name = self._item_display_name(material_id, "所需打造材料")
            self._send_system_chat(f"请先在木叶商店购买{material_name}。")
            return None
        if help_count > 0 and self._inventory_item_quantity(help_item_id) < help_count:
            help_item_name = self._item_display_name(help_item_id, "幸运精华")
            self._send_system_chat(f"{help_item_name}数量不足。")
            return None
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足。")
            return None
        changes = self._consume_inventory_quantity(material_id, material_count)
        if help_count > 0:
            changes.extend(self._consume_inventory_quantity(help_item_id, help_count))
        self.store.state.money -= money_cost
        return changes, help_count

    def _roll_forge(self, probability: int, help_count: int = 0) -> bool:
        """Roll the original percent chance with each lucky essence adding three percent."""
        chance = min(100, max(0, probability + help_count * 3))
        return self.random.randrange(100) < chance

    def _finish_forge(
        self,
        item: InventoryItem,
        inventory_changes: list[tuple[InventoryItem, bool]],
        item_changed: bool,
    ) -> None:
        """Persist one forge transaction and refresh materials, equipment, gold, and live stats."""
        self.store.save()
        for changed_item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(changed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed_item, from_drop=0)
        self._send_equipment_slot_update(item)
        self._send_stats({StatType.MONEY: self.store.state.money})
        if item_changed and item.slot < 0:
            self._clamp_resources_after_equipment_change()

    def _forge_strength_level(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Raise equipment strength from level 0 through 10 using EquipSystem.strength."""
        next_level = item.strength_level + 1
        config = GAME_DATA_CATALOG.get_equipment_system_config("strength").get(f"level{next_level}")
        if not isinstance(config, dict) or next_level > 10:
            self._send_system_chat("已达普通强化上限，请使用百炼升到 11 级。")
            return
        help_count = max(0, self._safe_int(fields[2], 0)) if len(fields) > 2 else 0
        with self.store.lock:
            paid = self._consume_forge_cost(config, help_count)
            if paid is None:
                return
            changes, effective_help = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0), effective_help)
            if succeeded:
                item.strength_level = next_level
                item.strength_value = round(item.base_attr_value * self._safe_int(config.get("addRatio"), 0) / 100)
                item.strength_info = [True] * next_level
            self._finish_forge(item, changes, succeeded)
        if not succeeded:
            self._send_system_chat("装备强化失败，强化等级保留。")

    def _forge_stage_up(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Advance an equipment template to its original next item and stage configuration."""
        next_stage = definition.stage + 1
        config = GAME_DATA_CATALOG.get_equipment_system_config("stageup").get(f"stage{next_stage}")
        next_definition = (
            GAME_DATA_CATALOG.get_equipment_definition(definition.next_item_id)
            or GAME_DATA_CATALOG.get_pet_equipment_definition(definition.next_item_id)
        )
        if not isinstance(config, dict) or next_definition is None:
            self._send_system_chat("这件装备已无法继续进阶。")
            return
        help_count = max(0, self._safe_int(fields[2], 0)) if len(fields) > 2 else 0
        with self.store.lock:
            paid = self._consume_forge_cost(config, help_count)
            if paid is None:
                return
            changes, effective_help = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0), effective_help)
            if succeeded:
                item.item_id = next_definition.item_id
                item.base_attr_type = next_definition.base_attr_type
                item.base_attr_value = next_definition.base_attr_value
                item.max_endure = next_definition.max_endure
                item.endure = next_definition.max_endure
                strength_config = GAME_DATA_CATALOG.get_equipment_system_config("strength").get(
                    f"level{item.strength_level}"
                )
                ratio = self._safe_int(strength_config.get("addRatio"), 0) if isinstance(strength_config, dict) else 0
                item.strength_value = round(item.base_attr_value * ratio / 100)
            self._finish_forge(item, changes, succeeded)
        if not succeeded:
            self._send_system_chat("装备进阶失败，原装备保留。")

    def _forge_stage_up_120(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Use 升阶灵石/升阶神石 to advance a 6-stage equip to stage 7."""
        if definition.stage != 6 or definition.next_item_id <= 0:
            self._send_system_chat("该装备不能使用快速升阶。")
            return
        next_definition = GAME_DATA_CATALOG.get_equipment_definition(
            definition.next_item_id
        )
        if next_definition is None:
            self._send_system_chat("该装备无法继续升阶。")
            return
        config = GAME_DATA_CATALOG.get_equipment_system_config("stageup120").get("stage")
        if not isinstance(config, dict):
            self._send_system_chat("快速升阶配置缺失。")
            return
        normal = config.get("needItem")
        alternative = config.get("needItemAlternative")
        normal_id = self._safe_int(normal.get("itemId"), 0) if isinstance(normal, dict) else 0
        alternative_id = (
            self._safe_int(alternative.get("itemId"), 0)
            if isinstance(alternative, dict)
            else 0
        )
        normal_percent = (
            self._safe_int(normal.get("upPercent"), 25)
            if isinstance(normal, dict)
            else 25
        )
        alternative_percent = (
            self._safe_int(alternative.get("upPercent"), 25)
            if isinstance(alternative, dict)
            else 25
        )
        threshold = self._safe_int(config.get("thresholdForUseAlternative"), 75)
        material_slot = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
        material = self.store.state.inventory.get(material_slot)
        if (
            material is None
            or material.slot <= 0
            or material.item_id not in {normal_id, alternative_id}
            or material.quantity <= 0
        ):
            self._send_system_chat("升阶材料不足。")
            return
        if item.stageup120_percent >= 100:
            self._send_system_chat("该装备升阶进度已满。")
            return
        if material.item_id == alternative_id and item.stageup120_percent < threshold:
            self._send_system_chat(
                f"升阶进度需达到 {threshold}% 后才能使用升阶神石。"
            )
            return
        percent = (
            alternative_percent
            if material.item_id == alternative_id
            else normal_percent
        )
        changes: list[tuple[InventoryItem, bool]] = []
        promoted = False
        with self.store.lock:
            consumed = self.store.state.inventory.get(material_slot)
            if (
                consumed is None
                or consumed.item_id != material.item_id
                or consumed.quantity <= 0
            ):
                return
            consumed.quantity -= 1
            removed = consumed.quantity == 0
            if removed:
                del self.store.state.inventory[material_slot]
            changes.append((consumed, removed))
            item.stageup120_percent = min(
                100,
                item.stageup120_percent + percent,
            )
            if item.stageup120_percent >= 100:
                item.item_id = next_definition.item_id
                item.base_attr_type = next_definition.base_attr_type
                item.base_attr_value = next_definition.base_attr_value
                item.max_endure = next_definition.max_endure
                item.endure = next_definition.max_endure
                item.stageup120_percent = 0
                strength_config = GAME_DATA_CATALOG.get_equipment_system_config(
                    "strength"
                ).get(f"level{item.strength_level}")
                ratio = (
                    self._safe_int(strength_config.get("addRatio"), 0)
                    if isinstance(strength_config, dict)
                    else 0
                )
                item.strength_value = round(item.base_attr_value * ratio / 100)
                promoted = True
            self.store.save()
        self._finish_forge(item, changes, True)
        self._send_equipment_slot_update(item)
        if promoted:
            old_name = self._item_display_name(definition.item_id, "装备")
            new_name = self._item_display_name(next_definition.item_id, "装备")
            self._send_system_chat(f"快速升阶成功：{old_name}提升为{new_name}。")
        else:
            self._send_system_chat(
                f"使用升阶材料成功，当前升阶进度 {item.stageup120_percent}%。"
            )

    def _forge_change_aptitude(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """重掷附加属性的**类型**（数值随新类型随机刷新），**不动品级、不动条数**。

        ⚠️ 2026-09-23 重写（§3.18.21）。这一段原来是**提升品级**，与这一页对不上：
        客户端本页（`EquipPropResetPanel`）的说明是「附加属性重置成功后，你装备的附加属性将
        随机重新生成 …」，标签是「重新生成附加属性的条数、类型和数值大小」——
        洗的是**附加属性**，不是品级。服务端后来干脆在前面加了一句
        `_send_system_chat("装备掉落后品级固定…"); return` 把整段停用掉了，
        于是这一页点下去**什么都不发生、连回包都没有**（全流程体检逮到的）。

        用户口径（2026-09-23）：
          「洗附加属性不应该改变装备品质和附加属性条数，只改附加属性的类型，
            每次改变后数值也是随机刷新」。
        → 所以：`aptitude` 一个字节都不动；条数照旧；类型重抽；数值跟着新类型随机。
        """
        root = GAME_DATA_CATALOG.get_equipment_system_config("changeAptitude")
        # 成本按**当前资质**分档（`apt1..apt4`）—— 品级不变，但用料是分档的，照旧取。
        tier = root.get(f"apt{min(4, max(1, item.aptitude))}")
        if not isinstance(tier, dict):
            return
        if not item.plus_attributes:
            # 没有附加属性就没有"类型"可洗。**不再**顺手补一批（那是"改条数"，违反口径）。
            self._send_system_chat("该装备没有可洗练的附加属性。")
            return
        config = {**tier, "needItemId": root.get("needItemId"), "helpItemId": root.get("helpItemId"), "maxHelpCnt": root.get("maxHelpCnt")}
        help_count = max(0, self._safe_int(fields[2], 0)) if len(fields) > 2 else 0
        条数 = len(item.plus_attributes)
        with self.store.lock:
            paid = self._consume_forge_cost(config, help_count)
            if paid is None:
                return
            changes, effective_help = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0), effective_help)
            if succeeded:
                item.plus_attributes = self._generate_plus_attributes(item, definition, 条数)
            self._finish_forge(item, changes, succeeded)
        if not succeeded:
            self._send_system_chat("附加属性重置失败，原属性保留。")

    def _forge_reset_strength(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Reset strengthening to zero with the original stage-based reset cost."""
        config = GAME_DATA_CATALOG.get_equipment_system_config("resetStrength").get(
            f"stage{definition.stage}"
        )
        if not isinstance(config, dict):
            return
        help_count = max(0, self._safe_int(fields[2], 0)) if len(fields) > 2 else 0
        with self.store.lock:
            paid = self._consume_forge_cost(config, help_count)
            if paid is None:
                return
            changes, effective_help = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0), effective_help)
            if succeeded:
                item.strength_level = 0
                item.strength_value = 0
                item.strength_info = []
            self._finish_forge(item, changes, succeeded)

    def _repair_all_equipped(self, repair_type: int) -> None:
        """Repair every worn character item once, at the original per-stage repair price.

        Ground truth is ``MendEtcWindow.setData()`` (the NPC-shop 装备修理 window): it sums
        ``(maxEndure - endure) * getEtcXiuliPrice(stage)[0|1]`` over ``equippedItems`` and the
        single ``writeInt`` in ``requestRepairEquip`` is that index — 0 = ``normalPrice``,
        1 = ``specialPrice`` (``StringTool.as:510-518``).  The window's own guard is
        ``total == 0`` ⇒ ``CN.BUXUYAO_XIULI``, so an empty request never reaches here.
        """
        field = "specialPrice" if repair_type == 1 else "normalPrice"
        if repair_type not in (0, 1):
            return
        repairs = GAME_DATA_CATALOG.get_equipment_system_config("naijiu").get("repair")
        if not isinstance(repairs, dict):
            return
        damaged: list[InventoryItem] = []
        total = 0
        with self.store.lock:
            for item in self.store.state.inventory.values():
                # 与 `_send_equipped_info:17476-17484` 同一份清单：客户端算钱用的就是它。
                if not -199 <= item.slot < 0 or item.max_endure < 0:
                    continue
                if item.endure >= item.max_endure:
                    continue
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                row = (
                    repairs.get(f"stage{definition.stage}")
                    if definition is not None
                    else None
                )
                price = (
                    max(0, self._safe_int(row.get(field), 0))
                    if isinstance(row, dict)
                    else 0
                )
                if price <= 0:
                    continue
                damaged.append(item)
                total += (item.max_endure - item.endure) * price
            if not damaged:
                return
            if self.store.state.money < total:
                self._send_system_chat("金币不足。")
                return
            self.store.state.money -= total
            for item in damaged:
                # `MENDETC_WINDOW_SAY_POTONG` 说普通修理"有可能减少耐久上限"，但那行表里只剩
                # `normalLose`（`_apply_death_durability_loss:44825-44854` 用作**死亡掉耐久**的
                # 扣减量），没有第二个字段能当那个概率 ⇒ 上限不动，别拿 deathLoseProb 凑。
                item.endure = item.max_endure
            self.store.save()
        for item in damaged:
            self._send_equipment_slot_update(item)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self._clamp_resources_after_equipment_change()

    def _forge_recover_broken(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Recover a fragmented equipment instance with EquipSystem.crash material."""
        if item.crash_time <= 0 or item.slot == op(EquipmentPosition.BADGE):
            return
        config = dict(GAME_DATA_CATALOG.get_equipment_system_config("crash"))
        if not config:
            return
        config["needItemCnt"] = 1
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0))
            if succeeded:
                item.crash_time = 0
            self._finish_forge(item, changes, succeeded)
        if succeeded:
            self._send_character_notice("装备破碎修复成功")
            self._send_all_stats()
        else:
            self._send_character_notice("装备破碎修复失败")

    def _forge_born_attribute(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Roll the innate attribute value using EquipSystem.born type and stage costs."""
        root = GAME_DATA_CATALOG.get_equipment_system_config("born")
        type_config = root.get(definition.type_name)
        money = root.get("needMoney")
        if not isinstance(type_config, dict) or not isinstance(money, dict):
            return
        config = {
            **type_config,
            "needItemId": root.get("needItemId"),
            "needMoney": money.get(f"stage{definition.stage}"),
        }
        # 满天生（天生值 == 基础值）后掷点恒为 max() 不变，再点只会白扣金币和材料。
        # 原版只靠按钮不禁用（服务端没有这条闸），用户 2026-11-04 明确要求满后停手。
        if item.base_attr_value > 0 and item.born_attr_value >= item.base_attr_value:
            self._send_system_chat("天生属性已达上限，无需继续打造。")
            return
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0))
            if succeeded and item.base_attr_value > 0:
                # 成功必须真涨（原版 EQUIP_STRENGTH_DESC_TEMPLATE_7_2「强化成功将带来天生属性
                # 的随机幅度上涨」，最高 100%）：掷出的幅度可能低于当前值，不能 max 回原地
                rolled = round(item.base_attr_value * self.random.randint(10, 100) / 100)
                item.born_attr_value = min(
                    item.base_attr_value,
                    max(item.born_attr_value + 1, rolled),
                )
            self._finish_forge(item, changes, succeeded)
        if not succeeded:
            self._send_system_chat("天生属性打造失败，原属性保留。")

    def _forge_carve(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Carve one of the four original secret seals and persist its percentage value."""
        root = GAME_DATA_CATALOG.get_equipment_system_config("carve")
        requirements = root.get("req") if isinstance(root.get("req"), dict) else {}
        config = requirements.get(f"stage{definition.stage}")
        values = root.get("value") if isinstance(root.get("value"), dict) else {}
        if not isinstance(config, dict) or not values:
            return
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            # EquipKeYinPanel presents this action as 100%; keep the server result aligned.
            succeeded = True
            if succeeded:
                carve_id = self.random.choice(sorted(self._safe_int(key, 0) for key in values if self._safe_int(key, 0) > 0))
                carve = values.get(str(carve_id)) if isinstance(values.get(str(carve_id)), dict) else {}
                carve_types = {
                    "ATK_RATE": EquipmentAttribute.ATTACK_RATE,
                    "DAMAGE_REFLECT": EquipmentAttribute.DAMAGE_REFLECT,
                    "DAMAGE_REDUCE": EquipmentAttribute.DAMAGE_REDUCE,
                    "IGNORE_DEF": EquipmentAttribute.IGNORE_DEFENCE,
                }
                item.carve_id = carve_id
                item.carve_type = int(carve_types.get(str(carve.get("type")), EquipmentAttribute.ATTACK_RATE))
                item.carve_value = self.random.randint(
                    self._safe_int(carve.get("value_min"), 1),
                    max(1, self._safe_int(carve.get("value_max"), 1)),
                )
                self._bind_item_instance(item)
            self._finish_forge(item, changes, succeeded)
        if not succeeded:
            self._send_system_chat("秘印刻印失败，原秘印保留。")

    def _forge_wash_plus_attributes(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """掷一份**只改数值**的预览，交给原版的"保存/取消"弹窗。

        用户口径（2026-09-23，§3.18.21）：「洗附加数值就是随机数值，**不改变附加属性类型**」。
        ⚠️ 原实现调的是 `_generate_plus_attributes` —— 那是**连类型一起重抽**，与"洗数值"
        这一页对不上（页面自己的说明是「条数和类型均不会有任何改变」）。
        """
        plus_root = GAME_DATA_CATALOG.get_equipment_system_config("plus")
        wash = plus_root.get("washvalue") if isinstance(plus_root.get("washvalue"), dict) else {}
        needs = wash.get("need") if isinstance(wash.get("need"), dict) else {}
        stage = needs.get(f"stage{definition.stage}") if isinstance(needs.get(f"stage{definition.stage}"), dict) else {}
        current_count = len(item.plus_attributes)
        if current_count <= 0:
            self._send_system_chat("该装备没有可洗练的附加属性。")
            return
        count_config = stage.get(f"plus{current_count}") if isinstance(stage.get(f"plus{current_count}"), dict) else {}
        config = {**count_config, "needItemId": wash.get("needItemId"), "needMoney": stage.get("needMoney")}
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            # 面板上写死的是 **100%**（`getPropRestCfg` 里一句 `_loc4_.prob = 100`），
            # 也就是**没有"失败"这一说** —— 每一次洗都会出一份预览，
            # 好点在哪儿由下面那三个 rate 决定（上升/下降/不变），不是"成不成"。
            succeeded = True
            preview = self._wash_plus_values(item, definition)
            self.pending_plus_attributes[item.slot] = preview
            self._finish_forge(item, changes, False)
        encoded = "@".join(f"{values[0]}&{values[1]}" for values in preview) or "-"
        self.send_text(
            f"{op(ServerOpcode.WASH_PLUS_VALUE_RESULT)}:{item.slot}:"
            f"{op(ForgeResult.SUCCESS if succeeded else ForgeResult.FAILURE)}:{encoded}"
        )

    def _forge_select_plus_attributes(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Accept or discard the pending secondary attributes selected in the Flash dialog."""
        accepted = bool(self._safe_int(fields[2], 0)) if len(fields) > 2 else False
        preview = self.pending_plus_attributes.pop(item.slot, None)
        if not accepted or preview is None:
            return
        with self.store.lock:
            item.plus_attributes = preview
            self._finish_forge(item, [], True)

    def _forge_full_plus_attribute(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Max one selected secondary attribute using the original perfect-refine item."""
        # The client sends PropItem.prop.index, which is 1-based
        # (MengHuanPropResetWindow.as:96 `_loc3_.index = _loc2_ + 1`).
        attribute_index = self._safe_int(fields[3], 0) - 1 if len(fields) > 3 else -1
        if attribute_index < 0 or attribute_index >= len(item.plus_attributes):
            return
        plus_root = GAME_DATA_CATALOG.get_equipment_system_config("plus")
        full_config = plus_root.get("fullone") if isinstance(plus_root.get("fullone"), dict) else {}
        config = {"needItemId": full_config.get("needItemId"), "needItemCnt": 1}
        stage_root = plus_root.get(f"stage{definition.stage}")
        type_root = stage_root.get(definition.type_name) if isinstance(stage_root, dict) else {}
        attribute_type = item.plus_attributes[attribute_index][0]
        maximum = item.plus_attributes[attribute_index][1]
        if isinstance(type_root, dict):
            for candidate in type_root.values():
                if not isinstance(candidate, dict):
                    continue
                candidate_type = EQUIPMENT_ATTRIBUTE_BY_NAME.get(str(candidate.get("type") or "").lower())
                if candidate_type is not None and int(candidate_type) == attribute_type:
                    maximum = max(maximum, self._safe_int(candidate.get("valueTo"), maximum))
                    break
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            item.plus_attributes[attribute_index][1] = maximum
            self._finish_forge(item, changes, True)

    def _forge_level_eleven(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Use the original hundred-refine stone to raise a level-10 item to level 11."""
        config = GAME_DATA_CATALOG.get_equipment_system_config("strength").get("level11")
        succeeded = False
        if not isinstance(config, dict) or item.strength_level != 10:
            self.send_text(
                f"{op(ServerOpcode.EQUIPMENT_FORGE_STRENGTH_RESULT)}:"
                f"{item.slot}:{op(ForgeResult.FAILURE)}"
            )
            return
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0))
            if succeeded:
                item.strength_level = 11
                item.strength_value = round(item.base_attr_value * self._safe_int(config.get("addRatio"), 0) / 100)
                item.strength_info = [True] * 11
            self._finish_forge(item, changes, succeeded)
        self.send_text(
            f"{op(ServerOpcode.EQUIPMENT_FORGE_STRENGTH_RESULT)}:"
            f"{item.slot}:{op(ForgeResult.SUCCESS if succeeded else ForgeResult.FAILURE)}"
        )

    def _forge_additive(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Increase the persisted hundred-refine additive ratio and return opcode 2065."""
        config = GAME_DATA_CATALOG.get_equipment_system_config("forgeAdditive")
        succeeded = False
        if item.strength_level < 11 or item.forge_additive_ratio >= self.MAX_FORGE_ADDITIVE_RATIO:
            self.send_text(
                f"{op(ServerOpcode.EQUIPMENT_FORGE_ADDITIVE_RESULT)}:"
                f"{item.slot}:{op(ForgeResult.FAILURE)}"
            )
            return
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0))
            if succeeded:
                roll = self.random.randrange(100)
                gain = 3 if roll >= 90 else 2 if roll >= 60 else 1
                item.forge_additive_ratio = min(
                    self.MAX_FORGE_ADDITIVE_RATIO,
                    item.forge_additive_ratio + gain,
                )
            self._finish_forge(item, changes, succeeded)
        self.send_text(
            f"{op(ServerOpcode.EQUIPMENT_FORGE_ADDITIVE_RESULT)}:"
            f"{item.slot}:{op(ForgeResult.SUCCESS if succeeded else ForgeResult.FAILURE)}"
        )

    def _forge_change_to_orange(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Consume original orange stones and promote any lower aptitude to orange."""
        root = GAME_DATA_CATALOG.get_equipment_system_config("changeToOrange")
        type_config = root.get(definition.type_name)
        # 原版客户端 `YellowEquipLianZhiWindow.strengthHandler:165-180` 的三道闸门
        # （非紫 / 未满 10 星 / 低于 60 级）都必须在这里再判一次：客户端拦得住事，
        # 但请求是裸露的文本协议，绕过客户端直接发 23 仍会白嫖一次打造。
        if (
            not isinstance(type_config, dict)
            or item.aptitude != 4
            or item.strength_level < 10
            or definition.required_level < 60
        ):
            self._send_system_chat("只有60级以上的紫色10星装备可以打造为橙装。")
            return
        config = {**type_config, "needItemId": root.get("needItemId")}
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            item.aptitude = 5
            self._roll_tale_attribute(item)
            self._finish_forge(item, changes, True)

    def _forge_change_tale_attribute(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        fields: list[str],
    ) -> None:
        """Reroll one original legendary core attribute and persist it in CocoEquip."""
        config = GAME_DATA_CATALOG.get_equipment_system_config("changeTaleAttribute")
        # 原版 `strengthHandler:185-190` 的 `aptitude != ORANGE` 闸门：
        # 没有它，紫色（或任何装备）都能直接发 24 重掷传说属性，白拿一条橙装词条。
        if item.aptitude != 5:
            self._send_system_chat("该装备不符合橙装精炼要求，无法进行精炼。")
            return
        with self.store.lock:
            paid = self._consume_forge_cost(config)
            if paid is None:
                return
            changes, _ = paid
            self._roll_tale_attribute(item)
            self._finish_forge(item, changes, True)

    def _start_solo_trial(self) -> None:
        """Start a four-kill local trial that uses the original forest monsters and rewards."""
        progression = self.store.state.progression
        if progression.trial_active:
            self._send_npc_dialog(
                f"单人试炼进行中：{progression.trial_kills}/4。",
                self.QUEST_NPC_TEMPLATE_ID,
            )
            return
        progression.trial_active = True
        progression.trial_kills = 0
        progression.trial_return_map = self.character.map_id
        self.store.save()
        self._warp_to_map(int(MapId.KONOHA_FOREST))
        self._send_system_chat("单人试炼开始：击败三只怪物和最后一只首领，共四只。")

    @staticmethod
    def _is_normal_quick_sale_equipment(
        item: InventoryItem,
        definition: EquipmentDefinition | None,
    ) -> bool:
        """Match ItemType.isItemAZhuangBei while excluding protected equipment families."""
        if item.slot <= 0 or definition is None:
            return False
        item_family = item.item_id // 1_000_000
        equipment_type = item.item_id // 10_000
        if item_family == 1:
            return 101 <= equipment_type <= 112
        if item_family == 2:
            return 201 <= equipment_type <= 204
        return False

    def _sell_matching_equipment(
        self,
        *,
        maximum_aptitude: int,
        maximum_strength: int,
        maximum_required_level: int | None = None,
        sell_targets: int = 1,
    ) -> None:
        """Atomically sell every bag instance accepted by Nya's quick-sale filters.

        The three combo caps filter **equipment only** (`SHOP_QUICKSALE_TIPS` rules 1-2);
        fragments and jade chains carry their own exclusions (rules 3-4).
        """
        if maximum_aptitude < 1 or maximum_strength < 0:
            self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)
            return
        active_npc = self.npcs.get(self.active_npc_object_id or -1)
        config = self._merchant_shop_config(
            active_npc.template_id if active_npc is not None else 0
        )
        sold_slots: list[int] = []
        total_price = 0
        with self.store.lock:
            for slot, item in list(self.store.state.inventory.items()):
                definition = (
                    GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                    or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
                )
                category = self._quick_sale_category(item, definition, sell_targets)
                if category == 0:
                    continue
                # 三枚下拉 + 「镶宝石 / 强化+7」这两条例外只作用于**装备**
                # （`SHOP_QUICKSALE_TIPS` :2473 的第 1、2 条讲的就是装备）。
                if category == 1:
                    if item.aptitude > maximum_aptitude:
                        continue
                    if item.strength_level > maximum_strength or item.strength_level >= 7:
                        continue
                    if item.inlays:
                        continue
                    if (
                        maximum_required_level is not None
                        and definition is not None
                        and definition.required_level > maximum_required_level
                    ):
                        continue
                # TIPS 第 3 条：玉链只卖「非紫色品质、且未镶嵌勾玉」，与那三枚下拉无关。
                if category == 4 and (item.aptitude == 4 or item.inlays):
                    continue
                item_definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
                if item_definition is None:
                    continue
                base_price = max(
                    1,
                    self._safe_int(
                        config["prices"].get(str(item.item_id), item_definition.price),
                        item_definition.price,
                    ),
                )
                unit_price = max(1, round(base_price * config["sell_multiplier"]))
                total_price += unit_price * max(1, item.quantity)
                sold_slots.append(slot)
                del self.store.state.inventory[slot]
            if sold_slots:
                self.store.state.money += total_price
                self.store.save()
        for slot in sold_slots:
            self._send_inventory_clear(slot, InventoryType.BAG)
        if sold_slots:
            self._send_stats({StatType.MONEY: self.store.state.money})
            self._refresh_all_original_quests()
        self._send_shop_confirmation(ShopConfirmCode.SELL_SUCCESS)

    def _send_original_equipment_text(self, opcode: int, fields: list[str]) -> bool:
        """Encode equipment lists and forge results already implemented by the server."""
        if opcode == op(ServerOpcode.WASH_MYTH_ATTRIBUTE_RESULT) and len(fields) >= 10:
            rows = [
                row.split("&")
                for row in fields[3].split("@")
                if row and row != "-"
            ]
            body = bytearray(
                struct.pack(
                    "<3i",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                    len(rows),
                )
            )
            for values in rows:
                values.extend(["0", "0"])
                body.extend(
                    struct.pack(
                        "<2i",
                        self._safe_int(values[0], 0),
                        self._safe_int(values[1], 0),
                    )
                )
            body.extend(
                struct.pack(
                    "<6i",
                    *(self._safe_int(value, 0) for value in fields[4:10]),
                )
            )
            self.send_original_packet(
                ServerOpcode.WASH_MYTH_ATTRIBUTE_RESULT,
                bytes(body),
            )
            return True
        if opcode in {
            op(ServerOpcode.EQUIPPED_INFO),
            op(ServerOpcode.EQUIPPED_KUNCHONG),
        }:
            if opcode == op(ServerOpcode.EQUIPPED_INFO):
                items = [
                    item
                    for item in sorted(
                        self.store.state.inventory.values(),
                        key=lambda value: value.slot,
                    )
                    if -199 <= item.slot < 0
                    and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
                    and self._inventory_item_section(item)
                    not in {"ShenQi", "HunJie", "LingQi", "RenJu"}
                ]
                response_opcode = ServerOpcode.EQUIPPED_INFO
            else:
                equipped_positions = {
                    op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS
                }
                items = [
                    item
                    for item in sorted(
                        self.store.state.inventory.values(),
                        key=lambda value: value.slot,
                    )
                    if item.slot in equipped_positions
                ]
                response_opcode = ServerOpcode.EQUIPPED_KUNCHONG
            self.send_original_packet(
                response_opcode,
                self._original_item_list_payload(items),
            )
            return True
        fixed_widths = {
            op(ServerOpcode.HUI_ZHANG_STONE_MERGE_RES): 4,
            op(ServerOpcode.STONE_MERGE_RESPONSE): 9,
            op(ServerOpcode.KUNCHONG_STRENGTH_RESULT): 2,
            op(ServerOpcode.EQUIPMENT_FORGE_STRENGTH_RESULT): 2,
            op(ServerOpcode.EQUIPMENT_FORGE_ADDITIVE_RESULT): 2,
        }
        if opcode in fixed_widths:
            width = fixed_widths[opcode]
            if len(fields) < width + 1:
                return False
            self.send_original_packet(
                opcode,
                struct.pack(
                    f"<{width}i",
                    *(self._safe_int(value, 0) for value in fields[1 : width + 1]),
                ),
            )
            return True
        if opcode == op(ServerOpcode.EQUIPMENT_INLAY_INFO) and len(fields) >= 3:
            rows = [
                row.split("&")
                for row in fields[2].split("@")
                if row and row != "-"
            ]
            body = bytearray(
                struct.pack("<ii", self._safe_int(fields[1], 0), len(rows))
            )
            for values in rows:
                values.extend(["0"] * max(0, 5 - len(values)))
                body.extend(
                    struct.pack(
                        "<5i",
                        *(self._safe_int(value, 0) for value in values[:5]),
                    )
                )
            self.send_original_packet(ServerOpcode.EQUIPMENT_INLAY_INFO, bytes(body))
            return True
        if opcode == op(ServerOpcode.WASH_PLUS_VALUE_RESULT) and len(fields) >= 4:
            rows = [
                row.split("&")
                for row in fields[3].split("@")
                if row and row != "-"
            ]
            body = bytearray(
                struct.pack(
                    "<3i",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                    len(rows),
                )
            )
            for values in rows:
                values.extend(["0", "0"])
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(values[0], 0),
                        self._safe_int(values[1], 0),
                    )
                )
            self.send_original_packet(ServerOpcode.WASH_PLUS_VALUE_RESULT, bytes(body))
            return True
        if opcode == op(ServerOpcode.WASH_SPECIAL_ATTR_RESULT) and len(fields) >= 7:
            rows = [
                row.split("&")
                for row in fields[3].split("@")
                if row and row != "-"
            ]
            body = bytearray(struct.pack(
                "<3i", self._safe_int(fields[1], 0), self._safe_int(fields[2], 0), len(rows)
            ))
            for values in rows:
                body.extend(struct.pack(
                    "<ii", self._safe_int(values[0], 0), self._safe_int(values[1], 0)
                ))
            body.extend(struct.pack(
                "<3i", self._safe_int(fields[4], 0), self._safe_int(fields[5], 0), self._safe_int(fields[6], 0)
            ))
            self.send_original_packet(ServerOpcode.WASH_SPECIAL_ATTR_RESULT, bytes(body))
            return True
        return False

    def _send_original_mai_text(self, fields: list[str]) -> bool:
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == 1 and len(fields) >= 5:
            body.extend(struct.pack("<ii?", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0), fields[4].lower() in {"1", "true"}))
        elif action == 2 and len(fields) >= 5:
            body.extend(struct.pack("<iii", *(self._safe_int(value, 0) for value in fields[2:5])))
        elif action == 4 and len(fields) >= 5:
            body.extend(struct.pack("<iBi", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0) & 0xFF, self._safe_int(fields[4], 0)))
        elif action == 3 and len(fields) >= 9:
            exploded = [row.split("&") for row in fields[3].split("@") if row and row != "-"]
            attributes = [row.split("&") for row in fields[4].split("@") if row and row != "-"]
            body.extend(struct.pack("<hhh", self._safe_int(fields[2], 0), self._safe_int(fields[6], 0), self._safe_int(fields[5], 0)))
            body.extend(struct.pack("<d", float(self._safe_int(fields[7], 0))))
            body.extend(struct.pack("<h", len(attributes)))
            for values in attributes:
                values.extend(["0", "0"])
                body.extend(struct.pack("<Bh", self._safe_int(values[0], 0) & 0xFF, self._safe_int(values[1], 0)))
            body.extend(struct.pack("<h", len(exploded)))
            for values in exploded:
                values.extend(["0", "0"])
                body.extend(struct.pack("<hh", self._safe_int(values[0], 0), self._safe_int(values[1], 0)))
            body.extend(struct.pack("<h", self._safe_int(fields[8], 0)))
        elif action == 5 and len(fields) >= 8:
            attributes = [
                row.split("&", 1)
                for row in fields[3].split("@")
                if row and row != "-"
            ]
            body.extend(struct.pack("<iH", self._safe_int(fields[2], 0), len(attributes)))
            for values in attributes:
                values.extend(["0", "0"])
                value = max(-32768, min(32767, self._safe_int(values[1], 0)))
                body.extend(
                    struct.pack(
                        "<Bh",
                        self._safe_int(values[0], 0) & 0xFF,
                        value,
                    )
                )
            item_count = max(-32768, min(32767, self._safe_int(fields[6], 0)))
            body.extend(
                struct.pack(
                    "<iihi",
                    self._safe_int(fields[4], 0),
                    self._safe_int(fields[5], 0),
                    item_count,
                    self._safe_int(fields[7], 0),
                )
            )
        else:
            return False
        self.send_original_packet(ServerOpcode.MAI, bytes(body))
        return True

    def _merge_equipment_stone_lucky(self, slot: int, help_count: int) -> None:
        """宝石幸运合成（`ITEM_CHANGE` 子命令 **31**）—— 原版 `StoneLuckyCompositeWindow`。

        2026-10-11 §3.100 实装。**与动作 0（普通合成）走同一条 `STONE_MERGE_RESPONSE`**
        （9 个 int，三组 `(数量, id, 等级)` = 成功 / 退还 / 剩余），差别只有两点，
        两条都写在**原版这一页的说明**（`EQUIP_STONE_LUCKY_DESC`，`:1126`）里：

          * 「可使用【宝石幸运符】提升成功率；每张幸运符增加3%成功率，最多可使用20张」
            —— 幸运符 id / 上限 / 每张加成取自原版常量
            `LUCKY_HELP_ITEM_ID = 16000556` / `LUCKY_MAX_COUNT = 20` / `LUCKY_RATIO_PER_CHARM = 3`；
            掷骰直接复用既有的 `_roll_forge(prob, 张数)` = `min(100, prob + 张数*3)`。
          * 「**合成失败将退还1个宝石**」—— 真退回原堆叠：每批消耗 3 颗，失败那批净 -2
            （退 1 颗），回包"退还"位报 1、"剩余"位报退回后的真实堆叠数。
        """
        item = self.store.state.inventory.get(slot)
        if item is None or item.slot <= 0:
            return
        raw_stone = GAME_DATA_CATALOG.raw_item_sections.get("BaoShi", {}).get(
            f"{item.item_id:08d}"
        )
        decoded = (
            GAME_DATA_CATALOG._decode_section(raw_stone)
            if raw_stone is not None
            else {}
        )
        inlay = decoded.get("inlay") if isinstance(decoded, dict) else None
        current_level = (
            max(1, self._safe_int(inlay.get("stoneLevel"), 1))
            if isinstance(inlay, dict)
            else 0
        )
        next_item_id = (
            self._safe_int(inlay.get("next"), 0)
            if isinstance(inlay, dict)
            else 0
        )
        next_stone = GAME_DATA_CATALOG.get_stone_inlay(next_item_id)
        if current_level <= 0 or next_item_id <= 0 or next_stone is None:
            self._send_system_chat("该宝石已达到最高等级。")
            return
        if item.quantity < LUCKY_STONE_NEED:
            self._send_system_chat("对不起，宝石合成需要三颗以上的宝石！")
            return
        if (
            item.quantity > LUCKY_STONE_NEED
            and not self._has_inventory_capacity([(next_item_id, 1)])
        ):
            self._send_system_chat("背包已满，无法合成宝石。")
            return
        merge_root = GAME_DATA_CATALOG.get_equipment_system_config("merge")
        merge_config = (
            merge_root.get(f"level{current_level + 1}")
            if isinstance(merge_root, dict)
            else None
        )
        probability = (
            self._safe_int(merge_config.get("prob"), 0)
            if isinstance(merge_config, dict)
            else 0
        )
        # 幸运符：张数夹到 [0, 20]，再受"背包里真有几张"限制（不够就按现有的来，不报错）。
        charms = max(0, min(LUCKY_MAX_COUNT, self._safe_int(help_count, 0)))
        charms = min(charms, self._inventory_item_quantity(LUCKY_HELP_ITEM_ID))
        with self.store.lock:
            charm_changes = (
                self._consume_inventory_quantity(LUCKY_HELP_ITEM_ID, charms)
                if charms > 0
                else []
            )
            item.quantity -= LUCKY_STONE_NEED
            succeeded = self._roll_forge(probability, charms)
            if not succeeded:
                item.quantity += 1
            result = None
            created = False
            if succeeded:
                result, created = self._add_inventory_item(
                    next_item_id,
                    1,
                    can_trade=item.can_trade,
                )
            removed = item.quantity <= 0
            if removed:
                self.store.state.inventory.pop(slot, None)
            self.store.save()
        for changed, was_removed in charm_changes:
            if was_removed:
                self._send_inventory_clear(changed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed, from_drop=0)
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        if succeeded and result is not None:
            if created:
                self._send_inventory_add(result, from_drop=0)
            else:
                self._send_inventory_update(result, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.STONE_MERGE_RESPONSE)}:{1 if succeeded else 0}:"
            f"{next_item_id if succeeded else 0}:{next_stone[0] if succeeded else 0}:"
            f"{0 if succeeded else 1}:{item.item_id}:{current_level}:"
            f"{max(0, item.quantity)}:{item.item_id}:{current_level}"
        )
