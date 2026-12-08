"""The player's pets and spirits: growth, skills, equipment, evolution and battle.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits PetsMixin."""
from __future__ import annotations

import json
import math
import struct
import time
from game_data_catalog import (
    EquipmentAttribute,
    GAME_DATA_CATALOG,
    ItemDefinition,
    PetEquipmentPosition,
    PetSkillDefinition,
    QuestObjectiveKind,
    SIMPLIFIED_TRANSLATION,
    StatType,
)
from game_entities import InventoryItem, PetPosition, PetState, PetTemplateId, SkillState
from protocol import ClientOpcode, OriginalPacketReader, ServerOpcode, op
from server_support import (
    CultivationAttribute,
    InventoryType,
    MAX_PET_CAPACITY,
    MonsterRemovalAnimation,
    PET_MONSTER_DEBUFF_EFFECTS,
    PET_OWNER_BUFF_TYPE_BY_EFFECT,
    PetRequestAction,
    PetResponseAction,
    PetSoulFusionSelection,
    PetSpeedField,
    QuestState,
    SpiritState,
    StallListing,
    StallState,
    build_original_object_buffer,
)
from typing import Any
from world_map import MonsterState

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class PetsMixin:
    def _decode_original_pet_attack_request(self, opcode: int, payload: bytes) -> str:
        """Decode PetAttackInfo.encode without trusting its client-authored combat stats."""
        reader = OriginalPacketReader(payload)
        values: list[Any] = [reader.integer(), int(reader.double())]
        values.extend(reader.integer() for _ in range(4))
        values.extend((reader.byte(signed=True), reader.byte(signed=True), reader.byte()))
        values.extend(reader.integer() for _ in range(4))
        for _ in range(2):
            count = max(0, min(reader.integer(), 256))
            values.append("@".join(str(reader.integer()) for _ in range(count)) or "-")
        tag = reader.object_buffer() if reader.remaining >= 2 else None
        values.append(json.dumps(tag, ensure_ascii=False, separators=(",", ":")))
        return str(opcode) + ":" + ":".join(str(value) for value in values)

    def _decode_original_pet_action_request(self, opcode: int, payload: bytes) -> str:
        """Decode the action-specific PET_ACTION request layouts used by PetProcessor."""
        reader = OriginalPacketReader(payload)
        action = reader.integer()
        values: list[Any] = [action]
        if action in {0, 19, 21}:
            if reader.remaining >= 4:
                values.append(reader.integer())
        elif reader.remaining >= 8:
            values.append(int(reader.double()))
            if action == op(PetRequestAction.RENAME) and reader.remaining >= 2:
                values.append(reader.utf())
            elif action == op(PetRequestAction.MOVE) and reader.remaining >= 4:
                start_x, start_y = reader.short(), reader.short()
                final_x, final_y = self._decode_original_movement_list(
                    reader.data, reader.pos, start_x, start_y
                )
                values.extend((0, 0, start_x, start_y, final_x, final_y, 0, 0, 0, 0, 0, 0, 0))
            else:
                while reader.remaining >= 4:
                    values.append(reader.integer())
        return str(opcode) + ":" + ":".join(str(value) for value in values)

    def _original_pet_payload(self, pet: PetState) -> bytes:
        """Serialize one CocoPet without the outer ItemCodec discriminator."""
        body = bytearray(
            struct.pack(
                "<iiHiii",
                pet.item_id,
                pet.position,
                1,
                0,
                0,
                int(pet.can_trade),
            )
        )
        body.extend(self._original_utf(self.character.name))
        body.extend(struct.pack("<id", 0, float(pet.unique_id)))
        body.extend(struct.pack("<id", self.character.character_id, float(pet.unique_id)))
        body.extend(self._original_utf(pet.name))
        body.extend(
            struct.pack(
                "<17i",
                pet.level,
                0,
                self.character.foothold,
                pet.blessing,
                pet.aptitude,
                pet.savvy,
                pet.experience,
                pet.fullness,
                pet.potential_real_atk,
                pet.potential_real_def,
                pet.potential_real_dex,
                pet.potential_real_str,
                pet.potential_total_atk,
                pet.potential_total_def,
                pet.potential_total_dex,
                pet.potential_total_str,
                self._pet_skin(pet),
            )
        )
        equipment = sorted(pet.equipment.values(), key=lambda value: value.slot)
        body.extend(struct.pack("<i", len(equipment)))
        for item in equipment:
            encoded = self._original_item_payload(item)
            body.extend(struct.pack("<B", item.slot & 0xFF))
            body.extend(encoded[1:])
        skills = sorted(pet.skills.values(), key=lambda value: value.skill_id)
        body.extend(struct.pack("<i", len(skills)))
        for skill in skills:
            body.extend(struct.pack("<3i", skill.skill_id, skill.level, skill.master_level))
        body.extend(struct.pack("<i", pet.dream))
        return bytes(body)

    def _send_pet_list(self) -> None:
        """Initialize the pet window using CocoPet.decode3's 31 ampersand fields."""
        self._normalize_active_pet_positions()
        self._normalize_pet_levels()
        encoded = "@".join(
            self._encode_pet(pet)
            for pet in sorted(self.store.state.pets.values(), key=lambda item: item.unique_id)
        )
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.INITIAL_LIST)}:"
            f"{self.store.state.pet_capacity}:{encoded or '-'}"
        )

    def _normalize_pet_levels(self) -> None:
        """Clamp persisted pets that outlevel the owner down to the owner level.

        Older saves could reach the hard 120 ceiling regardless of the owner's
        level (the level-up loop only knew ``level < 120``). Routing every pet
        list through here makes the pet panel show the owner's level at worst
        and clears the leftover experience of a pet that sits on the cap.
        """
        cap = self._pet_level_cap()
        changed = False
        for pet in self.store.state.pets.values():
            if pet.level > cap:
                pet.level = cap
                pet.experience = 0
                changed = True
            elif pet.level >= cap and pet.experience:
                pet.experience = 0
                changed = True
        if changed:
            self.store.save()

    def _normalize_active_pet_positions(self) -> None:
        """Keep one attached pet and one attacking pet in persisted character data."""
        seen: set[int] = set()
        changed = False
        for pet in sorted(
            self.store.state.pets.values(), key=lambda value: value.unique_id
        ):
            if pet.position not in {
                op(PetPosition.ATTACHED),
                op(PetPosition.ATTACKING),
            }:
                continue
            if pet.position in seen:
                pet.position = op(PetPosition.BAG)
                changed = True
            else:
                seen.add(pet.position)
        if changed:
            self.store.save()

    def _send_pet_unshow(
        self,
        pet: PetState,
        new_position: PetPosition | int | None = None,
    ) -> None:
        """Remove one live pet actor and tell the client its resulting bag slot.

        A pet can occasionally be switched between attached and attacking roles
        before the previous response has updated the pet window.  In that case
        the persisted position already contains the final role, while the
        UNSHOW packet must still carry BAG so the client destroys the old
        controller before creating the new one.
        """
        position = pet.position if new_position is None else op(new_position)
        payload = (
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UNSHOW)}:"
            f"{self.character.character_id}:{pet.unique_id}:{position}"
        )
        self._send_visible(payload)

    def _activate_pet(self, pet: PetState, position: PetPosition) -> None:
        """Replace the existing occupant of one pet role, then spawn the selected pet."""
        target_position = op(position)
        previous_position = pet.position
        changed_role = (
            previous_position
            in {op(PetPosition.ATTACHED), op(PetPosition.ATTACKING)}
            and previous_position != target_position
        )
        retired = [
            other
            for other in self.store.state.pets.values()
            if other.unique_id != pet.unique_id and other.position == target_position
        ]
        with self.store.lock:
            for other in retired:
                other.position = op(PetPosition.BAG)
            pet.position = target_position
            self.store.save()
        for other in retired:
            self._send_pet_unshow(other)
        if changed_role:
            # PetHandler.showPet reuses actors with the same uid, but does not
            # replace FuShenPetController with AttackPetController (or the
            # reverse).  Explicitly remove the old actor first so myPet and its
            # shortcut skills are always initialized against the right role.
            self._send_pet_unshow(pet, PetPosition.BAG)
        self._send_pet_spawn(pet)

    def _encode_pet(self, pet: PetState) -> str:
        """Serialize one pet in the exact field order consumed by CocoPet.decode3."""
        skills = "!".join(
            f"{skill.skill_id}#{skill.level}#{skill.master_level}"
            for skill in sorted(pet.skills.values(), key=lambda value: value.skill_id)
        ) or "-"
        equipment = "!".join(
            self._encode_pet_equipment(item, "#")
            for item in sorted(pet.equipment.values(), key=lambda value: value.slot)
        ) or "-"
        fields: list[int | str] = [
            pet.item_id, pet.position, 1, 0, 0, int(pet.can_trade), self.character.name, 0, pet.unique_id,
            self.character.character_id, pet.name, pet.level, 0, self.character.foothold,
            pet.blessing, pet.aptitude, pet.savvy, pet.experience, pet.fullness,
            pet.potential_real_atk, pet.potential_real_def,
            pet.potential_real_dex, pet.potential_real_str,
            pet.potential_total_atk, pet.potential_total_def,
            pet.potential_total_dex, pet.potential_total_str,
            self._pet_skin(pet), equipment, skills, pet.dream,
        ]
        return "&".join(str(value) for value in fields)

    @staticmethod
    def _pet_skin(pet: PetState) -> int:
        """Resolve the PetE transformation-card face, falling back to the pet template."""
        card = pet.equipment.get(op(PetEquipmentPosition.TRANSFORM))
        definition = (
            GAME_DATA_CATALOG.get_pet_equipment_definition(card.item_id)
            if card is not None
            else None
        )
        return (
            definition.face
            if definition is not None and definition.face > 0
            else pet.item_id
        )

    def _encode_pet_update(self, pet: PetState) -> str:
        """Serialize one pet as colon fields consumed by CocoPet.decode2 update packets."""
        skills = "@".join(
            f"{skill.skill_id}&{skill.level}&{skill.master_level}"
            for skill in sorted(pet.skills.values(), key=lambda value: value.skill_id)
        ) or "-"
        equipment = "@".join(
            self._encode_pet_equipment(item, "&")
            for item in sorted(pet.equipment.values(), key=lambda value: value.slot)
        ) or "-"
        fields = self._encode_pet(pet).split("&")
        fields[28] = equipment
        fields[29] = skills
        return ":".join(fields)

    def _encode_pet_equipment(self, item: InventoryItem, separator: str) -> str:
        """Encode embedded CocoEquip.decode2 fields, which omit the item discriminator."""
        fields = self._encode_item_payload(item).split("&")[1:]
        fields[16] = fields[16].replace("!", "+")
        fields[20] = fields[20].replace("!", "+")
        fields[22] = fields[22].replace("!", "*")
        return separator.join(fields)

    def _send_active_pets(self) -> None:
        """Spawn every active local pet beside its owner after a map transition."""
        for pet in self.store.state.pets.values():
            if pet.position != op(PetPosition.BAG):
                self._send_pet_spawn(pet)

    def _pet_spawn_payload(self, pet: PetState) -> str:
        """Encode one active pet actor without sending it yet."""
        response_action = (
            PetResponseAction.ATTACH
            if pet.position == op(PetPosition.ATTACHED)
            else PetResponseAction.SHOW
        )
        return (
            f"{op(ServerOpcode.PET_ACTION)}:{op(response_action)}:"
            f"{self.character.character_id}:{pet.unique_id}:{pet.item_id}:{pet.name}:"
            f"{self.x - 30}:{self.y}:0:{self.character.foothold}:"
            f"{self._pet_skin(pet)}:{pet.position}"
        )

    def _send_pet_spawn(self, pet: PetState) -> None:
        """Spawn one pet using PetSpawnInfo.decode2's original field order."""
        self._send_visible(self._pet_spawn_payload(pet))

    def _send_foreign_pet_info_to(
        self,
        requester: FakeFlashSession,
        pet_unique_id: int,
    ) -> None:
        """Return one requested pet using the client's PET_INFO decoder."""
        pet = self.store.state.pets.get(pet_unique_id)
        if pet is None:
            if requester.wire_mode == "original":
                requester.send_original_packet(
                    ServerOpcode.PET_INFO,
                    struct.pack("<i", -1),
                )
                return
            requester.send_text(f"{op(ServerOpcode.PET_INFO)}:-1:-")
            return
        if requester.wire_mode == "original":
            requester.send_original_packet(
                ServerOpcode.PET_INFO,
                struct.pack("<i", pet.item_id) + self._original_pet_payload(pet),
            )
            return
        requester.send_text(
            f"{op(ServerOpcode.PET_INFO)}:{pet.item_id}:{self._encode_pet(pet)}"
        )

    def handle_spirit_action(self, read_str: str) -> None:
        """Run the GameData-authored 毅志 acquisition, inventory, and fusion loop."""
        fields = self._request_fields(read_str, ClientOpcode.SPIRIT_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        self._expire_spirit_panel_items(notify=action != 0)
        if action == 0:
            self._send_spirit_panel_state()
        elif action == 1 and len(fields) >= 2:
            self._summon_special_spirit_teacher(self._safe_int(fields[1], -1))
        elif action == 2 and len(fields) >= 2:
            self._gain_spirit_from_teacher(self._safe_int(fields[1], -1))
        elif action == 3 and len(fields) >= 2:
            self._pick_spirit_panel_items([self._safe_int(fields[1], -1)])
        elif action == 4:
            self._pick_spirit_panel_items(
                list(range(len(self.store.state.progression.spirit_panel_items)))
            )
        elif action == 5 and len(fields) >= 2:
            self._sell_spirit_panel_items([self._safe_int(fields[1], -1)])
        elif action == 6:
            self._sell_spirit_panel_items(
                list(range(len(self.store.state.progression.spirit_panel_items))),
                gray_only=True,
            )
        elif action == 7 and len(fields) >= 2:
            self._extend_spirit_bag(self._safe_int(fields[1], 0))
        elif action == 8:
            self._merge_all_bag_spirits()
        elif action == 9 and len(fields) >= 3:
            self._merge_spirit_slots(
                self._safe_int(fields[1], 0),
                self._safe_int(fields[2], 0),
            )
        elif action == 10 and len(fields) >= 3:
            self._move_spirit(
                self._safe_int(fields[1], 0),
                self._safe_int(fields[2], 0),
            )
        elif action == 11:
            self._learn_all_spirits()

    def _spirit_item_definition(self, item_id: int) -> dict[str, Any]:
        definition = GAME_DATA_CATALOG.spirit_items().get(item_id)
        return definition if isinstance(definition, dict) else {}

    def _spirit_color_id(self, item_id: int) -> int:
        definition = self._spirit_item_definition(item_id)
        spec = definition.get("spec")
        color_name = str(spec.get("color") or "") if isinstance(spec, dict) else ""
        return self.SPIRIT_COLOR_IDS.get(color_name, 0)

    def _spirit_text_color(self, item_id: int) -> str:
        definition = self._spirit_item_definition(item_id)
        spec = definition.get("spec")
        color_name = str(spec.get("color") or "") if isinstance(spec, dict) else ""
        return self.SPIRIT_TEXT_COLORS.get(color_name, "#ff5498")

    def _spirit_item_price(self, item_id: int) -> int:
        definition = self._spirit_item_definition(item_id)
        info = definition.get("info")
        return max(0, self._safe_int(info.get("price"), 0)) if isinstance(info, dict) else 0

    def _spirit_by_slot(self, slot: int) -> SpiritState | None:
        return next(
            (
                item
                for item in self.store.state.progression.spirit_items
                if item.slot == slot
            ),
            None,
        )

    @staticmethod
    def _encode_spirit_inventory_item(item: SpiritState) -> str:
        return (
            f"{item.item_id}&{item.color}&{item.slot}&"
            f"{item.experience}&{item.level}"
        )

    def _send_spirit_inventory(self, is_bag: bool) -> None:
        rows = "@".join(
            self._encode_spirit_inventory_item(item)
            for item in sorted(
                (
                    item
                    for item in self.store.state.progression.spirit_items
                    if (item.slot >= 0) == is_bag
                ),
                key=lambda item: item.slot,
                reverse=not is_bag,
            )
        )
        self.send_text(
            f"{op(ServerOpcode.SPIRIT_ACTION)}:7:"
            f"{str(is_bag).lower()}:{rows or '-'}"
        )

    def _send_spirit_limits(self) -> None:
        progression = self.store.state.progression
        self.send_text(
            f"{op(ServerOpcode.SPIRIT_ACTION)}:6:"
            f"{progression.spirit_pack_limit}:"
            f"{GAME_DATA_CATALOG.spirit_equip_limit(self.character.level)}"
        )

    def _send_spirit_npc_status(self) -> None:
        progression = self.store.state.progression
        statuses = "@".join(str(value) for value in progression.spirit_npc_status)
        special_enabled = progression.spirit_special_count < self.SPIRIT_SPECIAL_LIMIT
        self.send_text(
            f"{op(ServerOpcode.SPIRIT_ACTION)}:0:0:"
            f"{progression.spirit_special_count}:"
            f"{str(special_enabled).lower()}:{statuses}"
        )

    def _send_spirit_panel_items(self) -> None:
        # 2026-10-22：持锁取快照再拼串。不持锁的话，另一线程正在成对 pop 时
        # 这里的生成器迭代会撞 "list changed size during iteration"。
        with self.store.lock:
            rows = "@".join(
                str(item_id)
                for item_id in self.store.state.progression.spirit_panel_items
            )
        self.send_text(f"{op(ServerOpcode.SPIRIT_ACTION)}:1:{rows or '-'}")

    def _expire_spirit_panel_items(
        self,
        now_epoch: int | None = None,
        *,
        notify: bool = False,
    ) -> int:
        # ⚠️ 2026-10-22 竞态修复（用户第三次报「一键三钮点了没反应」挖出的服务端
        #    真凶）：本函数**整段持 store 锁**。它干的"归一化"（把
        #    spirit_panel_obtained_at 截断/补齐到与 spirit_panel_items 同长）与
        #    拾取/卖出循环的**成对 pop** 必须互斥 —— runtime 线程每 50ms 一跳的
        #    tick（`_run_runtime_loop` → `_runtime_tick` → 本函数）会和连接线程
        #    的 `_pick/_sell_spirit_panel_items` 并发跑；旧实现只在写回时持锁，
        #    tick 若在循环的 `items.pop(p)` 与 `obtained_at.pop(p)` 之间插进来，
        #    就会把 obtained_at 截断"修复"，挂起的那颗 pop 当场越界
        #    （IndexError 打死连接线程 ⇒ 客户端「后端：离线」）。竞态锤见
        #    `测试/意志面板竞态回归测试.py`。
        progression = self.store.state.progression
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        with self.store.lock:
            timestamps = list(progression.spirit_panel_obtained_at)
            metadata_changed = len(timestamps) != len(progression.spirit_panel_items)
            timestamps = timestamps[: len(progression.spirit_panel_items)]
            if len(timestamps) < len(progression.spirit_panel_items):
                timestamps.extend(
                    [current] * (len(progression.spirit_panel_items) - len(timestamps))
                )
            normalized = [value if value > 0 else current for value in timestamps]
            metadata_changed = metadata_changed or normalized != timestamps
            cutoff = current - self.SPIRIT_PANEL_EXPIRE_SECONDS
            kept_items: list[int] = []
            kept_timestamps: list[int] = []
            expired_count = 0
            for item_id, obtained_at in zip(
                progression.spirit_panel_items, normalized
            ):
                if obtained_at <= cutoff:
                    expired_count += 1
                    continue
                kept_items.append(item_id)
                kept_timestamps.append(obtained_at)
            if expired_count or metadata_changed:
                progression.spirit_panel_items = kept_items
                progression.spirit_panel_obtained_at = kept_timestamps
                self.store.save()
        if expired_count and notify:
            self._send_spirit_panel_items()
        return expired_count

    def _send_spirit_panel_state(self) -> None:
        self._expire_spirit_panel_items()
        self._send_spirit_npc_status()
        self._send_spirit_panel_items()
        self._send_spirit_limits()
        self._send_spirit_inventory(True)
        self._send_spirit_inventory(False)

    def _summon_special_spirit_teacher(self, teacher_index: int) -> None:
        progression = self.store.state.progression
        rules = GAME_DATA_CATALOG.spirit_gain_rules().get(teacher_index)
        special = rules.get("special") if isinstance(rules, dict) else None
        cost = (
            max(0, self._safe_int(special.get("needYuanBao"), 0))
            if isinstance(special, dict)
            else 0
        )
        if (
            rules is None
            or cost <= 0
            or progression.spirit_special_count >= self.SPIRIT_SPECIAL_LIMIT
            or progression.spirit_npc_status[teacher_index] == 2
            or self.store.state.cash_money < cost
        ):
            self._send_spirit_npc_status()
            return
        with self.store.lock:
            self.store.state.cash_money -= cost
            progression.spirit_special_count += 1
            progression.spirit_npc_status[teacher_index] = 2
            self.store.save()
        self.handle_cash_money("")
        self._send_spirit_npc_status()

    def _weighted_spirit_color(self, probabilities: dict[str, Any]) -> str:
        weighted = [
            (
                str(color_name),
                max(1, self._safe_int(weight, 0))
                * (4 if str(color_name) in {"red", "yellow"} else 1),
            )
            for color_name, weight in probabilities.items()
            if str(color_name) in self.SPIRIT_COLOR_IDS
            and max(0, self._safe_int(weight, 0)) > 0
        ]
        total = sum(weight for _, weight in weighted)
        if total <= 0:
            return ""
        roll = self.random.randrange(total)
        for color_name, weight in weighted:
            if roll < weight:
                return color_name
            roll -= weight
        return weighted[-1][0]

    def _random_spirit_item(self, color_name: str) -> int:
        candidates = [
            item_id
            for item_id, definition in GAME_DATA_CATALOG.spirit_items().items()
            if isinstance(definition.get("spec"), dict)
            and str(definition["spec"].get("color") or "") == color_name
            and color_name in self.SPIRIT_COLOR_IDS
        ]
        return self.random.choice(sorted(candidates)) if candidates else 0

    def _gain_spirit_from_teacher(self, teacher_index: int) -> bool:
    # ⚠️⚠️ 2026-10-23 修（用户实机报「点了升级意志没反应」第二刀）：本函数**不再**因
    #    `status==0` 挡学习。原版自动升级无脑学导师 4（`AUTO_UPGRADE_TEACHER = 4`，
    #    `YiZhiManager.as:32`）且该功能在原版是可用的 ⇒ 原版服务端 `gainFromNpc`
    #    不因 status 挡（status 只决定客户端学习钮显隐与 is_special 分支）。工程旧实现
    #    照"手点"思路硬挡 ⇒ 自动升级状态 1 永远学不出，空转 8 轮后停
    #    「意志商店暂无可学习的意志」。手点路径仍安全：`TeacherPanel` 只给点亮的
    #    导师渲染学习钮（UI 层已挡）。
        progression = self.store.state.progression
        rules = GAME_DATA_CATALOG.spirit_gain_rules().get(teacher_index)
        if (
            not isinstance(rules, dict)
            or not 0 <= teacher_index < len(progression.spirit_npc_status)
            or len(progression.spirit_panel_items) >= self.SPIRIT_PANEL_LIMIT
        ):
            self._send_spirit_panel_items()
            self._send_spirit_npc_status()
            return False
        is_special = progression.spirit_npc_status[teacher_index] == 2
        mode = rules.get("special" if is_special else "normal")
        if not isinstance(mode, dict):
            return False
        if teacher_index == 4:
            mode = dict(mode, color2Prob={"red": 40, "yellow": 40, "lpink": 20})
        cost = max(0, self._safe_int(rules.get("needYueLi"), 0))
        if not is_special and progression.pve_points < cost:
            self._send_pve_status()
            return False
        probabilities = mode.get("color2Prob")
        color_name = (
            self._weighted_spirit_color(probabilities)
            if isinstance(probabilities, dict)
            else ""
        )
        item_id = self._random_spirit_item(color_name)
        if item_id <= 0:
            return False
        light_probability = max(
            0, min(100, self._safe_int(mode.get("lightProb"), 0))
        )
        advances = (
            teacher_index + 1 < len(progression.spirit_npc_status)
            and self.random.randrange(100) < light_probability
        )
        with self.store.lock:
            if not is_special:
                progression.pve_points -= cost
            progression.spirit_panel_items.append(item_id)
            progression.spirit_panel_obtained_at.append(int(time.time()))
            progression.spirit_npc_status = [
                0 for _ in progression.spirit_npc_status
            ]
            progression.spirit_npc_status[
                teacher_index + 1 if advances else 0
            ] = 1
            self.store.save()
        if not is_special:
            self._send_pve_status()
        self._send_spirit_panel_items()
        self._send_spirit_npc_status()
        self._advance_activity(9)
        if self._is_strong_spirit(item_id):
            spirit_name = GAME_DATA_CATALOG.spirit_name(item_id)
            self._broadcast_rare_event(
                f"{self.character.name}获得了强力意志【{spirit_name}】！",
                highlights=(self.character.name, spirit_name),
                colored_values=((spirit_name, self._spirit_text_color(item_id)),),
            )
        return True

    def _is_strong_spirit(self, item_id: int) -> bool:
        """Purple, pink, red, and light-pink spirits are real high-grade gains."""
        color = self._spirit_color_id(item_id)
        return color >= self.SPIRIT_COLOR_IDS["pueple"] and color != self.SPIRIT_COLOR_IDS["yellow"]

    def _next_spirit_bag_slot(self) -> int:
        occupied = {
            item.slot
            for item in self.store.state.progression.spirit_items
            if item.slot > 0
        }
        return next(
            (
                slot
                for slot in range(
                    1, self.store.state.progression.spirit_pack_limit + 1
                )
                if slot not in occupied
            ),
            0,
        )

    def _send_spirit_add_or_update(self, item: SpiritState, command: int) -> None:
        self.send_text(
            f"{op(ServerOpcode.SPIRIT_ACTION)}:{command}:"
            f"{item.item_id}:{item.color}:{item.slot}:"
            f"{item.experience}:{item.level}"
        )

    def _pick_spirit_panel_items(self, raw_positions: list[int]) -> None:
        self._expire_spirit_panel_items()
        progression = self.store.state.progression
        picked: list[tuple[int, int]] = []
        added: list[SpiritState] = []
        skipped = 0
        for position in sorted(set(raw_positions), reverse=True):
            if not 0 <= position < len(progression.spirit_panel_items):
                continue
            item_id = progression.spirit_panel_items[position]
            color = self._spirit_color_id(item_id)
            slot = self._next_spirit_bag_slot()
            if color <= self.SPIRIT_COLOR_IDS["gray"] or slot <= 0:
                # 2026-10-20：玩家实机报「学习到的意志无法拾取、一键拾取点了没反应」。
                # 原实现这里静默 continue ⇒ picked 空、只回一张与点前相同的面板帧
                # ⇒ 客户端画面纹丝不动，玩家以为钮是死的。现在记账，末尾给实话。
                skipped += 1
                continue
            item = SpiritState(item_id=item_id, color=color, slot=slot)
            # ⚠️ 2026-10-22：入包 + 两颗 pop 必须**成对且持 store 锁**。
            # runtime 线程的 tick 会并发调 `_expire_spirit_panel_items`（它现在
            # 整段持同一把锁），旧实现不持锁 ⇒ tick 在两颗 pop 之间把
            # obtained_at 截断"修复" ⇒ 挂起的那颗 pop 越界打死连接线程
            # （线上实录 IndexError，见 `测试/意志面板竞态回归测试.py`）。
            # 查色/找槽（慢，要解码整张意志表）留在锁外，别拖着锁做 I/O 之外的重活。
            with self.store.lock:
                progression.spirit_items.append(item)
                progression.spirit_panel_items.pop(position)
                progression.spirit_panel_obtained_at.pop(position)
            picked.append((item_id, position))
            added.append(item)
        if picked:
            with self.store.lock:
                self.store.save()
            for item in sorted(added, key=lambda value: value.slot):
                self._send_spirit_add_or_update(item, 2)
        elif skipped:
            # 一件都没拾成时必须出声，否则「点了没反应」（原版客户端三个全部钮
            # 都是裸发请求、零预判，反馈全靠服务端回帧/提示，见 TeacherPanel.as:89-118）。
            if self._next_spirit_bag_slot() <= 0:
                self._send_system_chat("意志背包已满，无法拾取更多意志")
            else:
                self._send_system_chat("灰色品质的意志无法拾取，只能出售")
        elif not progression.spirit_panel_items:
            # 2026-10-21：面板**全空**（没学过或已全部拾走）时上面两个分支都不进，
            # 只回一张与点前相同的面板帧 ⇒ 玩家眼里钮是死的。用户 10-21 实机报
            # 「一键拾取点了没反应」就是这一格——新档阅历 0、面板恒空，正好全踩中。
            self._send_system_chat("没有可拾取的意志（请先向导师学习）")
        picked_rows = "@".join(
            f"{item_id}&{position}"
            for item_id, position in sorted(picked, key=lambda value: value[1])
        )
        self.send_text(f"{op(ServerOpcode.SPIRIT_ACTION)}:8:{picked_rows or '-'}")
        self._send_spirit_panel_items()

    def _sell_spirit_panel_items(
        self,
        raw_positions: list[int],
        *,
        gray_only: bool = False,
    ) -> None:
        self._expire_spirit_panel_items()
        progression = self.store.state.progression
        sold_value = 0
        for position in sorted(set(raw_positions), reverse=True):
            if 0 <= position < len(progression.spirit_panel_items):
                item_id = progression.spirit_panel_items[position]
                if (
                    gray_only
                    and self._spirit_color_id(item_id)
                    != self.SPIRIT_COLOR_IDS["gray"]
                ):
                    continue
                # ⚠️ 2026-10-22：两颗 pop 必须**成对且持 store 锁**。runtime 线程
                # 的 tick 并发调 `_expire_spirit_panel_items`（整段持同一把锁），
                # 旧实现不持锁 ⇒ tick 在 `items.pop(p)` 与 `obtained_at.pop(p)`
                # 之间把 obtained_at 截断"修复" ⇒ 挂起的那颗越界打死连接线程
                # （线上实录 IndexError，见 `测试/意志面板竞态回归测试.py`）。
                # 查价（慢，要解码整张意志表）留在锁外。
                price = self._spirit_item_price(item_id)
                with self.store.lock:
                    progression.spirit_panel_items.pop(position)
                    progression.spirit_panel_obtained_at.pop(position)
                sold_value += price
        if sold_value:
            with self.store.lock:
                progression.pve_points += sold_value
                self.store.save()
            self._send_pve_status()
        elif progression.spirit_panel_items:
            # 2026-10-20：同上——「一键卖出」按原版口径只卖灰色品质，面板里没灰时
            # 原实现只回一张与点前相同的面板帧，玩家同样以为钮是死的。
            if gray_only:
                self._send_system_chat("没有可出售的意志（仅灰色品质可出售）")
            else:
                self._send_system_chat("没有可出售的意志")
        elif not progression.spirit_panel_items:
            # 2026-10-21：面板**全空**同理（用户 10-21 实机报「一键卖出点了没反应」）。
            self._send_system_chat("没有可出售的意志")
        self._send_spirit_panel_items()

    def _extend_spirit_bag(self, target_limit: int) -> None:
        progression = self.store.state.progression
        target_limit = max(
            progression.spirit_pack_limit,
            min(self.SPIRIT_PACK_MAX, target_limit),
        )
        cost = GAME_DATA_CATALOG.spirit_pack_extension_cost(
            progression.spirit_pack_limit, target_limit
        )
        if target_limit == progression.spirit_pack_limit or self.store.state.cash_money < cost:
            self._send_spirit_limits()
            return
        with self.store.lock:
            self.store.state.cash_money -= cost
            progression.spirit_pack_limit = target_limit
            self.store.save()
        self.handle_cash_money("")
        self._send_spirit_limits()

    def _spirit_absorb_experience(self, item: SpiritState) -> int:
        if item.color == self.SPIRIT_COLOR_IDS["yellow"]:
            return 1_200
        return (
            GAME_DATA_CATALOG.spirit_level_threshold(item.item_id, 1)
            + item.experience
        )

    def _merge_spirit_slots(self, first_slot: int, second_slot: int) -> bool:
        first = self._spirit_by_slot(first_slot)
        second = self._spirit_by_slot(second_slot)
        yellow = self.SPIRIT_COLOR_IDS["yellow"]
        if (
            first is None
            or second is None
            or first is second
            or (first.color == yellow and second.color == yellow)
        ):
            return False
        if first.slot == 0:
            survivor, consumed = first, second
        elif second.slot == 0:
            survivor, consumed = second, first
        elif first.color == yellow:
            survivor, consumed = second, first
        elif second.color == yellow:
            survivor, consumed = first, second
        else:
            survivor = max(
                (first, second),
                key=lambda item: (item.color, item.level, item.experience),
            )
            consumed = second if survivor is first else first
        if survivor.level >= 20:
            return False
        old_slots = (survivor.slot, consumed.slot)
        with self.store.lock:
            survivor.experience += self._spirit_absorb_experience(consumed)
            survivor.level = self._spirit_level_for_experience(
                survivor.item_id, survivor.experience
            )
            self.store.state.progression.spirit_items.remove(consumed)
            self.store.save()
        self.send_text(f"{op(ServerOpcode.SPIRIT_ACTION)}:3:{consumed.slot}")
        self._send_spirit_add_or_update(survivor, 4)
        if any(slot < 0 for slot in old_slots):
            self._refresh_spirit_combat_stats()
        return True

    def _merge_all_bag_spirits(self) -> None:
        while True:
            items = [
                item
                for item in self.store.state.progression.spirit_items
                if item.slot > 0
            ]
            candidates = [
                item
                for item in items
                if item.color != self.SPIRIT_COLOR_IDS["yellow"]
                and item.level < 20
            ]
            if len(items) < 2 or not candidates:
                break
            survivor = max(
                candidates,
                key=lambda item: (item.color, item.level, item.experience),
            )
            consumed = min(
                (item for item in items if item is not survivor),
                key=lambda item: (item.color, item.level, item.experience),
                default=None,
            )
            if consumed is None or not self._merge_spirit_slots(
                survivor.slot, consumed.slot
            ):
                break

    def _move_spirit(self, source_slot: int, target_slot: int) -> None:
        progression = self.store.state.progression
        item = self._spirit_by_slot(source_slot)
        if item is None or self._spirit_by_slot(target_slot) is not None:
            return
        if target_slot > 0:
            allowed = target_slot <= progression.spirit_pack_limit
        else:
            allowed = (
                item.color != self.SPIRIT_COLOR_IDS["yellow"]
                and -target_slot
                <= GAME_DATA_CATALOG.spirit_equip_limit(self.character.level)
            )
            if allowed:
                moving_name = GAME_DATA_CATALOG.spirit_name(item.item_id).strip()
                duplicate = next(
                    (
                        equipped
                        for equipped in progression.spirit_items
                        if equipped is not item
                        and equipped.slot < 0
                        and (
                            equipped.item_id == item.item_id
                            or (
                                moving_name
                                and GAME_DATA_CATALOG.spirit_name(
                                    equipped.item_id
                                ).strip()
                                == moving_name
                            )
                        )
                    ),
                    None,
                )
                if duplicate is not None:
                    self._send_character_notice("同名意志不能同时装备。")
                    return
        if not allowed:
            return
        with self.store.lock:
            item.slot = target_slot
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.SPIRIT_ACTION)}:5:{source_slot}:{target_slot}"
        )
        if source_slot < 0 or target_slot < 0:
            self._refresh_spirit_combat_stats()

    def _learn_all_spirits(self) -> None:
        progression = self.store.state.progression
        learned = 0
        while len(progression.spirit_panel_items) < self.SPIRIT_PANEL_LIMIT:
            available = [
                index
                for index, status in enumerate(progression.spirit_npc_status)
                if status != 0
            ]
            if not available:
                # 2026-10-20：玩家实机报「一键学习点了没反应」——原实现三条失败路径
                # （无导师/阅历不足/学习被挡）全是裸 break、**一帧不回**，客户端
                # 画面纹丝不动。原版客户端 studyAllHandler 也是裸发请求（TeacherPanel.as:89-92），
                # 反馈全靠服务端 ⇒ 这里至少要把状态帧补回去，并给一句实话。
                if learned == 0 and not progression.spirit_panel_items:
                    self._send_system_chat("当前没有可传授意志的老师")
                break
            teacher_index = min(available)
            rules = GAME_DATA_CATALOG.spirit_gain_rules().get(teacher_index, {})
            if (
                progression.spirit_npc_status[teacher_index] != 2
                and progression.pve_points
                < max(0, self._safe_int(rules.get("needYueLi"), 0))
            ):
                if learned == 0:
                    self._send_system_chat("阅历不足，无法学习意志")
                break
            if not self._gain_spirit_from_teacher(teacher_index):
                break
            learned += 1
        # 无论学到没学到，都把面板与导师状态回一遍：客户端靠这两帧重画，
        # 不回帧 = 玩家眼里「点了没反应」。
        self._send_spirit_panel_items()
        self._send_spirit_npc_status()

    def _refresh_spirit_combat_stats(self) -> None:
        self._clamp_resources_after_equipment_change()
        self._send_stats(self._client_base_combat_stats())

    def _has_stage_seven_pet(self) -> bool:
        return any(
            GAME_DATA_CATALOG.pet_stage(pet.item_id) >= 7
            for pet in self.store.state.pets.values()
        )

    @staticmethod
    def _trade_pet_can_leave_owner(pet: PetState) -> bool:
        return bool(pet.can_trade and pet.position == op(PetPosition.BAG))

    def _buy_stall_pet(
        self,
        seller: FakeFlashSession,
        stall: StallState,
        listing: StallListing,
    ) -> bool:
        pet = listing.pet
        if (
            pet is None
            or not pet.can_trade
            or len(self.store.state.pets) >= self.store.state.pet_capacity
            or self.store.state.money < listing.point_price
            or self.store.state.cash_money < listing.cash_price
        ):
            return False
        sessions = sorted((self, seller), key=lambda value: value.character.character_id)
        with sessions[0].store.lock:
            with sessions[1].store.lock:
                if (
                    self.store.state.money < listing.point_price
                    or self.store.state.cash_money < listing.cash_price
                    or len(self.store.state.pets) >= self.store.state.pet_capacity
                ):
                    return False
                new_uid = listing.pet_uid
                while new_uid in self.store.state.pets:
                    new_uid += 1
                pet.unique_id = new_uid
                self.store.state.pets[new_uid] = pet
                self.store.state.money -= listing.point_price
                self.store.state.cash_money -= listing.cash_price
                seller.store.state.money += listing.point_price
                seller.store.state.cash_money += listing.cash_price
                stall.listings.pop(listing.uid, None)
                stall.logs.append(f"{self.character.name}购买了{pet.name}")
                self.store.save()
                seller.store.save()
                self.hub.persist_stalls()
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.CREATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        self._refresh_stall_balances(seller)
        self._publish_stall_sale(seller, stall, listing, pet.name)
        return True

    def _extend_pet_capacity(self) -> None:
        """Expand the persisted pet list by one slot using the original cost curve."""
        state = self.store.state
        current = state.pet_capacity
        if current >= MAX_PET_CAPACITY:
            self._send_system_chat("宠物栏容量已经达到上限。")
            return
        required = max(1, current - 3)
        item_id, _ = GAME_DATA_CATALOG.capacity_expansion_config(storage=False)
        with self.store.lock:
            if self._inventory_item_quantity(item_id) < required:
                self._send_system_chat(f"扩充宠物栏需要{required}个扩充密卷。")
                return
            changes = self._consume_inventory_quantity(item_id, required)
            state.pet_capacity = min(MAX_PET_CAPACITY, current + 1)
            capacity = state.pet_capacity
            self.store.save()
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.PET_LIMIT: capacity})
        self._send_system_chat(f"宠物栏已扩充到{capacity}格。")

    @staticmethod
    def _pet_maxed_potential_count(pet: PetState) -> int:
        """Count original pet potential attributes that reached their saved cap."""
        pairs = (
            (pet.potential_real_atk, pet.potential_total_atk),
            (pet.potential_real_def, pet.potential_total_def),
            (pet.potential_real_dex, pet.potential_total_dex),
            (pet.potential_real_str, pet.potential_total_str),
        )
        return sum(total > 0 and real >= total for real, total in pairs)

    @staticmethod
    def _pet_rank_value(pet: PetState) -> int:
        """Provide a deterministic local equivalent of the original pet-worth score."""
        potential = (
            pet.potential_real_atk
            + pet.potential_real_def
            + pet.potential_real_dex
            + pet.potential_real_str
        )
        return max(0, pet.level * 100 + pet.aptitude * 500 + pet.savvy * 100 + potential)

    def handle_pet_action(self, read_str: str) -> None:
        """Handle original pet summon, growth, skill, equipment, and movement actions."""
        fields = self._request_fields(read_str, ClientOpcode.PET_ACTION)
        if not fields:
            return
        try:
            action = PetRequestAction(self._safe_int(fields[0], -1))
        except ValueError:
            return
        if action == PetRequestAction.CREATE:
            self._send_pet_list()
            return
        if action == PetRequestAction.CATCH:
            if len(fields) > 1:
                self._catch_pet(self._safe_int(fields[1], 0))
            return
        if action == PetRequestAction.EXTEND_LIMIT:
            self._extend_pet_capacity()
            return
        unique_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
        pet = self.store.state.pets.get(unique_id)
        if pet is None:
            return
        if action == PetRequestAction.CALL_OUT:
            self._activate_pet(pet, PetPosition.ATTACHED)
        elif action == PetRequestAction.CALL_BACK:
            pet.position = op(PetPosition.BAG)
            self.store.save()
            self._send_pet_unshow(pet)
        elif action == PetRequestAction.ATTACK_OUT:
            self._activate_pet(pet, PetPosition.ATTACKING)
        elif action == PetRequestAction.ATTACK_BACK:
            pet.position = op(PetPosition.BAG)
            self.store.save()
            self._send_pet_unshow(pet)
        elif action == PetRequestAction.RENAME and len(fields) > 2:
            pet.name = fields[2].replace(":", "")[:12] or pet.name
            self.store.save()
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE_NAME)}:"
                f"{self.character.character_id}:{pet.unique_id}:{pet.name}"
            )
        elif action == PetRequestAction.FEED and len(fields) > 2:
            self._feed_pet(pet, self._safe_int(fields[2], 0))
        elif action == PetRequestAction.REWASH_APTITUDE:
            self._rewash_pet_aptitude(pet)
        elif action == PetRequestAction.CHANGE_SAVVY:
            self._increase_pet_savvy(pet)
        elif action == PetRequestAction.LEARN_SKILL and len(fields) > 2:
            self._learn_pet_skill(pet, self._safe_int(fields[2], 0))
        elif action == PetRequestAction.PUT_EQUIPMENT and len(fields) > 2:
            self._put_on_pet_equipment(pet, self._safe_int(fields[2], 0))
        elif action == PetRequestAction.TAKE_OFF_EQUIPMENT and len(fields) > 2:
            self._take_off_pet_equipment(pet, self._safe_int(fields[2], 0))
        elif action == PetRequestAction.EVOLUTION_UP:
            help_item_count = max(0, self._safe_int(fields[2], 0)) if len(fields) > 2 else 0
            self._advance_pet(pet, help_item_count)
        elif action == PetRequestAction.STRENGTH_POTENTIAL and len(fields) > 3:
            self._strengthen_pet_potential(
                pet,
                max(0, self._safe_int(fields[2], 0)),
                self._safe_int(fields[3], 0),
            )
        elif action == PetRequestAction.SOUL_FUSION and len(fields) > 2:
            self._fuse_pet_soul(pet, self._safe_int(fields[2], -1))
        elif action == PetRequestAction.MOVE:
            # The request already contains MovementList.decode2 fields 2..14; add owner at 15.
            movement = ":".join(fields[1:15])
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.MOVE)}:{movement}:"
                f"{self.character.character_id}"
            )
        elif action == PetRequestAction.RELEASE:
            self._release_pet(pet)
        if action != PetRequestAction.MOVE:
            self._send_all_stats()

    def _release_pet(self, pet: PetState) -> bool:
        """Release one ordinary bag pet without silently deleting active gear."""
        if (
            pet.unique_id == 90_001
            and pet.item_id == int(PetTemplateId.STARTER_DOG)
        ):
            self._send_native_server_message("初始忍犬是绑定伙伴，不能放生。", 16)
            return False
        if pet.position != op(PetPosition.BAG):
            self._send_native_server_message("请先收回宠物，再进行放生。", 16)
            return False
        if pet.equipment:
            self._send_native_server_message("请先卸下宠物装备，再进行放生。", 16)
            return False
        with self.store.lock:
            current = self.store.state.pets.get(pet.unique_id)
            if current is not pet:
                return False
            del self.store.state.pets[pet.unique_id]
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.DELETE)}:"
            f"{pet.unique_id}"
        )
        self._send_native_server_message(f"已放生宠物{pet.name}。", 16)
        return True

    def _catch_pet(self, monster_object_id: int) -> None:
        """Convert one nearby GameData-catchable monster into a persisted pet."""
        monster = self.monsters.get(monster_object_id)
        if monster is None or monster.hp <= 0 or monster.respawn_at:
            return
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        if definition.pet_link <= 0:
            self._send_native_server_message("这个怪物不能捕捉。", 16)
            return
        if len(self.store.state.pets) >= self.store.state.pet_capacity:
            self._send_native_server_message("宠物栏位不足，无法捕捉。", 16)
            return
        if (self.x - monster.x) ** 2 + (self.y - monster.y) ** 2 > 280**2:
            self._send_native_server_message("距离太远，无法捕捉宠物。", 16)
            return
        unique_id = max(self.store.state.pets, default=90_000) + 1
        pet = PetState(
            unique_id=unique_id,
            item_id=definition.pet_link,
            name=f"宠物{definition.pet_link}",
            level=max(1, min(self.character.level, definition.level)),
            position=op(PetPosition.BAG),
            aptitude=definition.pet_aptitude,
            can_trade=True,
        )
        default_skill_id = GAME_DATA_CATALOG.get_pet_default_skill(pet.item_id)
        pet.skills = (
            {default_skill_id: SkillState(default_skill_id)}
            if default_skill_id > 0
            else {}
        )
        minimum, _ = GAME_DATA_CATALOG.get_pet_potential_bounds(
            pet.item_id, pet.aptitude
        )
        pet.potential_total_atk = minimum
        pet.potential_total_def = minimum
        pet.potential_total_dex = minimum
        pet.potential_total_str = minimum
        with self.store.lock:
            self.store.state.pets[pet.unique_id] = pet
            monster.hp = 0
            monster.respawn_at = time.monotonic() + self._monster_respawn_delay(
                monster, definition
            )
            self.store.save()
        self._send_visible(
            f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
            f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
        )
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.CREATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        for quest_id, progress in tuple(self.store.state.original_quests.items()):
            if QuestState(progress.state) != QuestState.ACTIVE:
                continue
            quest = GAME_DATA_CATALOG.get_quest_definition(quest_id)
            if quest is None:
                continue
            if any(
                objective.kind == QuestObjectiveKind.PET
                and objective.target_id == pet.item_id
                for objective in quest.objectives
            ):
                self._advance_original_quest(
                    quest,
                    QuestObjectiveKind.PET,
                    pet.item_id,
                    1,
                    self.character.map_id,
                )
        self._send_native_server_message("捕捉宠物成功。", 16)

    def _consume_pet_growth_cost(
        self,
        config: dict[str, Any],
        requested_help_count: int = 0,
    ) -> tuple[list[tuple[InventoryItem, bool]], int] | None:
        """Consume one original pet-growth row and return changed stacks plus helper count."""
        material_id = self._safe_int(config.get("needItemId"), 0)
        material_count = max(0, self._safe_int(config.get("needItemCnt"), 0))
        money_cost = max(0, self._safe_int(config.get("needMoney"), 0))
        help_item_id = self._safe_int(config.get("helpItemId"), 0)
        help_count = min(max(0, requested_help_count), self._inventory_item_quantity(help_item_id))
        if self._inventory_item_quantity(material_id) < material_count:
            material_name = self._item_display_name(material_id, "宠物培养材料")
            self._send_system_chat(f"请先在木叶商店购买{material_name}。")
            return None
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足。")
            return None
        changes = self._consume_inventory_quantity(material_id, material_count)
        if help_count > 0:
            changes.extend(self._consume_inventory_quantity(help_item_id, help_count))
        self.store.state.money -= money_cost
        return changes, help_count

    def _finish_pet_growth(
        self,
        pet: PetState,
        changes: list[tuple[InventoryItem, bool]],
    ) -> None:
        """Persist a pet growth attempt and refresh its materials, gold, and full data."""
        self.store.save()
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
            f"{self._encode_pet_update(pet)}"
        )

    def _rewash_pet_aptitude(self, pet: PetState) -> None:
        """Raise pet aptitude only when the original template explicitly enables rewashing."""
        pet_config = GAME_DATA_CATALOG.get_pet_config(pet.item_id)
        info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
        aptitude_root = info.get("aptitude") if isinstance(info.get("aptitude"), dict) else {}
        if self._safe_int(aptitude_root.get("enable"), 0) == 0 or pet.aptitude >= 4:
            self._send_system_chat("这只宠物的资质重置未开放。")
            return
        config = GAME_DATA_CATALOG.get_pet_growth_config(pet.item_id, "aptitude", pet.aptitude)
        previous_aptitude = pet.aptitude
        with self.store.lock:
            paid = self._consume_pet_growth_cost(config)
            if paid is None:
                return
            changes, _ = paid
            succeeded = self._roll_forge(self._safe_int(config.get("probability"), 0))
            if succeeded:
                pet.aptitude += 1
                self._reroll_pet_potential_totals(pet)
            self._finish_pet_growth(pet, changes)
        if succeeded:
            self._send_character_notice(
                f"通灵兽品级提升成功，从 {previous_aptitude} 提升至 {pet.aptitude}。"
            )
        else:
            self._send_character_notice("通灵兽品级提升失败，本次属性未改变。")

    def _increase_pet_savvy(self, pet: PetState) -> None:
        """Increase pet savvy using its original aptitude-specific material and gold row."""
        if pet.savvy >= 100:
            self._send_character_notice("该通灵兽悟性已经达到上限。")
            return
        config = GAME_DATA_CATALOG.get_pet_growth_config(pet.item_id, "savvy", pet.aptitude)
        if not config:
            self._send_character_notice("该通灵兽当前无法提升悟性。")
            return
        previous_savvy = pet.savvy
        with self.store.lock:
            paid = self._consume_pet_growth_cost(config)
            if paid is None:
                return
            changes, _ = paid
            succeeded = self._roll_forge(self._safe_int(config.get("probability"), 0))
            if succeeded:
                pet.savvy = min(100, pet.savvy + 1)
            self._finish_pet_growth(pet, changes)
        if succeeded:
            self._send_character_notice(
                f"通灵兽悟性提升成功，从 {previous_savvy} 提升至 {pet.savvy}。"
            )
        else:
            self._send_character_notice("通灵兽悟性提升失败，本次属性未改变。")

    def _strengthen_pet_potential(
        self,
        pet: PetState,
        requested_help_count: int,
        potential_type: int,
    ) -> None:
        """Raise one of attack, defence, dexterity, or strength potential toward its cap."""
        potential_fields = {
            1: ("potential_real_atk", "potential_total_atk", "攻击潜力"),
            2: ("potential_real_def", "potential_total_def", "防御潜力"),
            3: ("potential_real_dex", "potential_total_dex", "灵巧潜力"),
            4: ("potential_real_str", "potential_total_str", "健体潜力"),
        }
        selected = potential_fields.get(potential_type)
        if selected is None:
            self._send_character_notice("请选择需要提升的通灵兽属性。")
            return
        real_field, total_field, attribute_name = selected
        if getattr(pet, real_field) >= getattr(pet, total_field):
            self._send_system_chat("该项宠物潜能已达上限。")
            return
        config = GAME_DATA_CATALOG.get_pet_growth_config(pet.item_id, "potential", pet.aptitude)
        previous_value = getattr(pet, real_field)
        with self.store.lock:
            paid = self._consume_pet_growth_cost(config, requested_help_count)
            if paid is None:
                return
            changes, help_count = paid
            probability = self._safe_int(config.get("probability"), 0) + help_count * 3
            succeeded = self._roll_forge(probability)
            if succeeded:
                setattr(
                    pet,
                    real_field,
                    min(getattr(pet, total_field), getattr(pet, real_field) + 1),
                )
            self._finish_pet_growth(pet, changes)
        if succeeded:
            self._send_character_notice(
                f"通灵兽{attribute_name}提升成功，从 {previous_value} "
                f"提升至 {getattr(pet, real_field)}。"
            )
        else:
            self._send_character_notice(
                f"通灵兽{attribute_name}提升失败，本次属性未改变。"
            )

    def _reroll_pet_potential_totals(self, pet: PetState) -> None:
        """Raise aptitude potentials without erasing permanent charm gains."""
        minimum, maximum = GAME_DATA_CATALOG.get_pet_potential_bounds(
            pet.item_id, pet.aptitude
        )
        for attr in ("atk", "def", "dex", "str"):
            real_field = f"potential_real_{attr}"
            total_field = f"potential_total_{attr}"
            rolled = self.random.randint(minimum, maximum)
            # Potential charms permanently raise both values. Aptitude rerolls
            # may improve their cap, but must never lower it or leave current
            # potential above the cap (the client renders that as a negative).
            new_total = max(
                0,
                rolled,
                getattr(pet, total_field),
                getattr(pet, real_field),
            )
            setattr(pet, total_field, new_total)
            setattr(pet, real_field, max(0, min(getattr(pet, real_field), new_total)))

    def _learn_pet_skill(self, pet: PetState, item_id: int, slot: int = 0) -> None:
        """Consume one original 07 pet skill book and learn or upgrade its configured skill."""
        definition = GAME_DATA_CATALOG.get_item_definition(item_id)
        if definition is None or item_id // 1_000_000 != 7 or definition.skill_id <= 0:
            self._send_system_chat("这不是可学习的宠物技能书。")
            return
        with self.store.lock:
            if slot > 0:
                item = self.store.state.inventory.get(slot)
                if item is None or item.item_id != item_id:
                    return
                consumed, removed = self._consume_bag_slot(slot, item_id)
                changes = [(consumed, removed)] if consumed is not None else []
            else:
                changes = self._consume_inventory_quantity(item_id, 1)
            if not changes:
                self._send_system_chat("背包里没有这本宠物技能书。")
                return
            skill = pet.skills.get(definition.skill_id)
            if skill is None:
                skill = SkillState(definition.skill_id)
                pet.skills[skill.skill_id] = skill
            else:
                skill.level = min(10, skill.level + 1)
            self.store.save()
        for changed_item, removed in changes:
            if removed:
                self._send_inventory_clear(changed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed_item, from_drop=0)
        # Native action 12 appends a numeric id into an Array<SkillInfo> and
        # corrupts the open panel. Action 17 replaces it with decoded SkillInfo
        # rows and action 2 refreshes the rest of the selected pet immediately.
        self._send_pet_skill_list(pet)
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
            f"{self._encode_pet_update(pet)}"
        )

    def _auto_learn_pet_skills(self, pet: PetState) -> list[int]:
        """Unlock one configured pet skill every 10 levels as the pet grows."""
        pet_config = GAME_DATA_CATALOG.get_pet_config(pet.item_id)
        skills_config = (
            pet_config.get("skills")
            if isinstance(pet_config.get("skills"), dict)
            else {}
        )
        learned: list[int] = []
        slots = sorted(
            (int(key) for key in skills_config if str(key).isdigit()),
        )
        for slot in slots:
            row = skills_config.get(str(slot))
            if not isinstance(row, dict):
                continue
            skill_id = self._safe_int(row.get("skillid"), 0)
            if skill_id <= 0 or skill_id in pet.skills:
                continue
            unlock_level = (slot + 1) * 10
            if pet.level >= unlock_level:
                pet.skills[skill_id] = SkillState(skill_id)
                learned.append(skill_id)
        return learned

    def _use_pet_skill_symbol(
        self,
        slot: int,
        definition: ItemDefinition,
        selection: dict[str, Any],
    ) -> None:
        """Use one 神奇技能符 to learn or replace a pet skill."""
        pet_uid = self._safe_int(selection.get("petUid"), 0)
        old_skill_id = self._safe_int(selection.get("oldskill"), 0)
        new_skill_id = self._safe_int(selection.get("newskill"), 0)
        pet = self.store.state.pets.get(pet_uid)
        if pet is None:
            self._send_system_chat("请选择要操作的宠物。")
            return
        new_definition = GAME_DATA_CATALOG.get_pet_skill_definition(new_skill_id)
        if new_skill_id <= 0 or new_definition is None:
            self._send_system_chat("请选择要学习的通灵兽技能。")
            return
        already_owned = new_skill_id in pet.skills
        if already_owned and old_skill_id == new_skill_id:
            self._send_system_chat("新旧技能相同，无需替换。")
            return
        if already_owned and old_skill_id not in pet.skills:
            self._send_system_chat("宠物已拥有该技能，请选择要替换的旧技能。")
            return
        pet_config = GAME_DATA_CATALOG.get_pet_config(pet.item_id)
        skills_config = (
            pet_config.get("skills")
            if isinstance(pet_config.get("skills"), dict)
            else {}
        )
        max_slots = sum(1 for key in skills_config if str(key).isdigit()) or 7
        if (
            not already_owned
            and len(pet.skills) >= max_slots
            and old_skill_id not in pet.skills
        ):
            self._send_system_chat("宠物技能栏已满，请先选择一个要替换的旧技能。")
            return
        with self.store.lock:
            consumed, _ = self._consume_parameter_item(slot, definition)
            if consumed is None:
                return
            if old_skill_id in pet.skills and old_skill_id != new_skill_id:
                del pet.skills[old_skill_id]
            if new_skill_id not in pet.skills:
                pet.skills[new_skill_id] = SkillState(new_skill_id)
            self.store.save()
        self._send_pet_skill_list(pet)
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        self._send_character_notice(
            "新技能已存在，已替换旧技能。"
            if already_owned
            else "宠物技能已学习成功。"
        )

    def _send_pet_skill_list(self, pet: PetState) -> None:
        """Refresh every pet skill after a reset with PetProcessor action 17."""
        encoded = "@".join(
            f"{skill.skill_id}&{skill.level}&{skill.master_level}"
            for skill in sorted(pet.skills.values(), key=lambda value: value.skill_id)
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE_SKILL_LIST)}:"
            f"{self.character.character_id}:{pet.unique_id}:{encoded}"
        )

    def _put_on_pet_equipment(self, pet: PetState, bag_slot: int) -> None:
        """Move one validated PetA-PetE CocoEquip from the bag into the selected pet."""
        item = self.store.state.inventory.get(bag_slot)
        definition = GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id) if item else None
        if item is None or bag_slot <= 0 or definition is None:
            self._send_system_chat("请放入通灵兽装备。")
            return
        if pet.level < definition.required_level:
            self._send_system_chat(f"宠物需要达到 {definition.required_level} 级才能穿戴。")
            return
        position = op(definition.position)
        if (
            position == op(PetEquipmentPosition.TRANSFORM)
            and definition.additional_attributes
        ):
            item.plus_attributes = [
                [int(attribute_type), int(value)]
                for attribute_type, value in definition.additional_attributes
            ]
        newly_bound = self._binds_when_equipped(
            item,
            character_equipment=False,
        )
        with self.store.lock:
            previous = pet.equipment.get(position)
            if newly_bound:
                self._bind_item_instance(item)
            del self.store.state.inventory[bag_slot]
            if previous is not None:
                previous.slot = bag_slot
                self.store.state.inventory[bag_slot] = previous
            item.slot = position
            pet.equipment[position] = item
            self.store.save()
        self._send_inventory_clear(bag_slot, InventoryType.BAG)
        if previous is not None:
            self._send_inventory_add(previous, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE_EQUIPMENT)}:"
            f"{self.character.character_id}:{pet.unique_id}:{self._encode_item_payload(item)}"
        )
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        if position == op(PetEquipmentPosition.TRANSFORM):
            self._send_pet_face_update(pet)
            self._refresh_pet_transform_skin(pet)
        if newly_bound:
            self._send_character_notice("装备成功，物品已绑定。")

    def _take_off_pet_equipment(self, pet: PetState, position: int) -> None:
        """Return one pet equipment instance to the first free character bag slot."""
        item = pet.equipment.get(position)
        if item is None:
            return
        bag_slot = next(
            (slot for slot in range(1, self.store.state.bag_capacity + 1) if slot not in self.store.state.inventory),
            0,
        )
        if bag_slot == 0:
            self._send_system_chat("背包已满，无法卸下宠物装备。")
            return
        with self.store.lock:
            del pet.equipment[position]
            item.slot = bag_slot
            self.store.state.inventory[bag_slot] = item
            self.store.save()
        self._send_inventory_add(item, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.REMOVE_EQUIPMENT)}:"
            f"{self.character.character_id}:{pet.unique_id}:{position}"
        )
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        if position == op(PetEquipmentPosition.TRANSFORM):
            self._send_pet_face_update(pet)
            self._refresh_pet_transform_skin(pet)

    def _refresh_pet_transform_skin(self, pet: PetState) -> None:
        """Recreate a visible pet actor so its equipped transform skin changes now."""
        if pet.position == op(PetPosition.BAG):
            return
        self._send_pet_unshow(pet, PetPosition.BAG)
        self._send_pet_spawn(pet)

    def _send_pet_face_update(self, pet: PetState) -> None:
        """Refresh a live pet actor after equipping or removing its PetE card."""
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE_STATS)}:"
            f"{self.character.character_id}:{pet.unique_id}:"
            f"5&{self._pet_skin(pet)}"
        )

    def _advance_pet(self, pet: PetState, requested_help_count: int) -> None:
        """Consume original Pet.evolution costs and emit actions 15/19 on success or failure."""
        previous_pet_id = pet.item_id
        config = GAME_DATA_CATALOG.get_pet_evolution_config(pet.item_id)
        next_pet_id = self._safe_int(config.get("nextPetId"), 0)
        if not config or self._safe_int(config.get("enable"), 0) == 0 or next_pet_id <= 0:
            self._send_system_chat("这只宠物已无法继续进阶。")
            return
        material_id = self._safe_int(config.get("needItemId"), 0)
        material_count = max(0, self._safe_int(config.get("needItemCnt"), 0))
        money_cost = max(0, self._safe_int(config.get("needMoney"), 0))
        help_item_id = self._safe_int(config.get("helpItemId"), 0)
        available_help = self._inventory_item_quantity(help_item_id) if help_item_id > 0 else 0
        help_count = min(requested_help_count, available_help)
        if self._inventory_item_quantity(material_id) < material_count:
            material_name = self._item_display_name(material_id, "宠物进阶材料")
            self._send_system_chat(f"请先在木叶商店购买{material_name}。")
            return
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足。")
            return
        with self.store.lock:
            inventory_changes = self._consume_inventory_quantity(material_id, material_count)
            if help_count > 0:
                inventory_changes.extend(self._consume_inventory_quantity(help_item_id, help_count))
            self.store.state.money -= money_cost
            probability = self._pet_evolution_success_chance(pet, config)
            succeeded = self.random.randrange(100) < probability
            if succeeded:
                pet.item_id = next_pet_id
                self._apply_pet_template_growth(
                    pet,
                    previous_pet_id,
                    next_pet_id,
                )
                next_name = GAME_DATA_CATALOG.get_pet_name(next_pet_id)
                if next_name:
                    pet.name = next_name.translate(SIMPLIFIED_TRANSLATION)
                pet.blessing = 0
                default_skill = GAME_DATA_CATALOG.get_pet_default_skill(next_pet_id)
                if not pet.skills and default_skill > 0:
                    pet.skills[default_skill] = SkillState(default_skill)
            else:
                pet_config = GAME_DATA_CATALOG.get_pet_config(pet.item_id)
                info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
                maximum_blessing = max(1, self._safe_int(info.get("maxZhuFu"), 1000))
                blessing_config = (
                    config.get("zhufu")
                    if isinstance(config.get("zhufu"), dict)
                    else {}
                )
                # upZhuFu is the authored progress-bar target, not one failure's gain.
                # Twenty failed attempts reaches the guaranteed threshold for every tier.
                guaranteed_at = max(
                    1,
                    self._safe_int(blessing_config.get("reqZhuFu2"), 0),
                )
                blessing_gain = max(1, (guaranteed_at + 19) // 20)
                pet.blessing = min(maximum_blessing, pet.blessing + blessing_gain)
            self.store.save()
        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        if succeeded:
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.EVOLUTION_UP)}:"
                f"{self._encode_pet_update(pet)}"
            )
        else:
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
                f"{self._encode_pet_update(pet)}"
            )
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.EVOLUTION_RESULT)}:"
            f"{self.character.character_id}:{pet.unique_id}:{1 if succeeded else 0}"
        )

    @staticmethod
    def _apply_pet_template_growth(
        pet: PetState,
        previous_pet_id: int,
        next_pet_id: int,
        *,
        fill_target_maximum: bool = False,
    ) -> None:
        """Apply the authored template increase without erasing permanent cultivation."""
        previous_minimum, _ = GAME_DATA_CATALOG.get_pet_potential_bounds(
            previous_pet_id,
            pet.aptitude,
        )
        next_minimum, next_maximum = GAME_DATA_CATALOG.get_pet_potential_bounds(
            next_pet_id,
            pet.aptitude,
        )
        template_gain = max(0, next_minimum - previous_minimum)
        required_value = next_maximum if fill_target_maximum else next_minimum
        for attribute in ("atk", "def", "dex", "str"):
            real_field = f"potential_real_{attribute}"
            total_field = f"potential_total_{attribute}"
            previous_real = max(0, int(getattr(pet, real_field)))
            previous_total = max(previous_real, int(getattr(pet, total_field)))
            updated_real = max(required_value, previous_real + template_gain)
            updated_total = max(
                required_value,
                updated_real,
                previous_total + template_gain,
            )
            setattr(pet, real_field, updated_real)
            setattr(pet, total_field, updated_total)

    def _fuse_pet_soul(self, pet: PetState, raw_selection: int) -> None:
        """Transform an outstanding pet through PetRongHunTab action 22 and persist it."""
        try:
            selection = PetSoulFusionSelection(raw_selection)
        except ValueError:
            self._send_system_chat("该尾兽融魂选项尚未开放。")
            return
        target_pet_id = int(selection.target_pet_id())
        if pet.item_id in {int(value) for value in PetTemplateId if value != PetTemplateId.STARTER_DOG}:
            self._send_system_chat("这只宠物已经完成融魂。")
            return
        if pet.aptitude < 4:
            self._send_system_chat("只有卓越资质的宠物可以融魂。")
            return
        if self._pet_total_dream_score(pet) < 70:
            self._send_system_chat("融魂需要总梦幻度达到 70。")
            return
        target_config = GAME_DATA_CATALOG.get_pet_config(target_pet_id)
        if not target_config:
            self._send_system_chat("本地缺少该尾兽配置。")
            return
        cost_config = GAME_DATA_CATALOG.get_pet_evolution_config(target_pet_id)
        previous_pet_id = pet.item_id
        preserved_dream = max(0, min(100, pet.dream))
        with self.store.lock:
            paid = self._consume_pet_growth_cost(cost_config)
            if paid is None:
                return
            inventory_changes, _ = paid
            target_name = GAME_DATA_CATALOG.get_pet_name(target_pet_id)
            pet.item_id = target_pet_id
            pet.name = (
                target_name.translate(SIMPLIFIED_TRANSLATION)
                if target_name
                else pet.name
            )
            pet.blessing = 0
            self._apply_pet_template_growth(
                pet,
                previous_pet_id,
                target_pet_id,
                fill_target_maximum=True,
            )
            pet.dream = preserved_dream
            pet.skills = {
                skill_id: SkillState(skill_id)
                for skill_id in GAME_DATA_CATALOG.get_pet_default_skills(target_pet_id)
            }
            self.store.save()
        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        # Action 15 invokes PetHandler.onPetEvulutionUp, refreshing both the tab and map skin.
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.EVOLUTION_UP)}:"
            f"{self._encode_pet_update(pet)}"
        )
        # PetHandler's evolution callback rebuilds the displayed CocoPet. Send
        # one ordinary full refresh afterwards so dream and cultivated values
        # cannot fall back to the target template defaults in the open panel.
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        self._send_system_chat(f"{pet.name}融魂成功。")

    def _feed_pet(self, pet: PetState, item_id: int) -> None:
        """Consume one requested food item and refresh the pet's persisted fullness."""
        with self.store.lock:
            consumed, removed = self._consume_bag_item(item_id)
            if consumed is None:
                self._send_system_chat("背包里没有这种宠物食物。")
                return
            pet.fullness = min(100, pet.fullness + 10)
            self.store.save()
        if removed:
            self._send_inventory_clear(consumed.slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:{self._encode_pet_update(pet)}"
        )
        if pet.position == op(PetPosition.ATTACHED):
            self._send_all_stats()

    def handle_pet_attack(self, read_str: str) -> None:
        """Validate one direct or triggered pet skill from the original client."""
        fields = self._request_fields(read_str, ClientOpcode.PET_ATTACK)
        skill_id = self._safe_int(fields[9], 0) if len(fields) > 9 else 0
        # Client.requestPetAttack increments SkillHandler's shared
        # fired_not_replay_count before every request. This counter also gates
        # normal player skills and locks all combat after four unacknowledged
        # pet casts. Release exactly one slot for every request, including a
        # miss, a target that died meanwhile, or a rejected/stale pet skill.
        self.send_text(f"{op(ServerOpcode.SKILL_BACK)}:{skill_id}")
        if len(fields) < 15:
            return
        if self._safe_int(fields[0], 0) != self.character.character_id:
            return
        pet = self.store.state.pets.get(self._safe_int(fields[1], 0))
        if pet is None or pet.position != op(PetPosition.ATTACKING):
            return
        skill_id = self._safe_int(fields[9], 101)
        skill = pet.skills.get(skill_id)
        if skill is None:
            if skill_id != 101:
                return
            skill = SkillState(101)
        definition = GAME_DATA_CATALOG.get_pet_skill_definition(skill.skill_id)
        if definition is None:
            return
        if definition.for_player and definition.effect_type in {"cure_hp", "cure_mp"}:
            self._apply_active_pet_cure(pet, skill, definition)
            return
        if definition.for_player:
            self._apply_triggered_pet_owner_buff(read_str, skill, definition, fields)
            return
        target_ids = fields[14].split("@") if fields[14] != "-" else []
        unique_target_ids = dict.fromkeys(
            target_id
            for raw in target_ids
            if (target_id := self._safe_int(raw, -1)) in self.monsters
            and self.monsters[target_id].hp > 0
        )
        targets = [self.monsters[target_id] for target_id in unique_target_ids]
        if not targets:
            return
        if definition.effect_type in PET_MONSTER_DEBUFF_EFFECTS:
            for target in targets:
                self._apply_pet_monster_status(target, skill, definition)
            return
        if definition.effect_type == "knock_back":
            self._send_visible(self._strip_timestamp(read_str), include_self=False)
            return
        target_limit = len(targets) if definition.target_type == 2 else 1
        for target in targets[:target_limit]:
            self._apply_pet_damage(pet, target, skill, definition)

    def _apply_triggered_pet_owner_buff(
        self,
        read_str: str,
        skill: SkillState,
        definition: PetSkillDefinition,
        fields: list[str],
    ) -> None:
        """Apply one client-triggered owner Buff after the authored probability roll."""
        buff_type = PET_OWNER_BUFF_TYPE_BY_EFFECT.get(definition.effect_type)
        if buff_type is None:
            return
        player_targets = {
            self._safe_int(value, 0)
            for value in (fields[13].split("@") if fields[13] != "-" else ())
        }
        if self.character.character_id not in player_targets:
            return
        level = max(1, skill.level)
        if self.random.random() * 100 >= definition.trigger_percent(level):
            return
        duration_ms = definition.duration_ms(level)
        if duration_ms <= 0:
            return
        self._apply_timed_skill_buff(
            buff_type=buff_type,
            skill_id=skill.skill_id,
            skill_level=level,
            value_percent=definition.value(level),
            duration_ms=duration_ms,
            effect_type=definition.effect_type,
        )
        # The casting client already queued PetBuffEffect locally. Peers still
        # need the original PetAttackInfo to render the pet and affected effect.
        self._send_visible(self._strip_timestamp(read_str), include_self=False)

    def _apply_active_pet_cure(
        self,
        pet: PetState,
        skill: SkillState,
        definition: PetSkillDefinition,
    ) -> None:
        """Apply original pet skills 104/105 to their owner and play their effect."""
        maximum = self._current_max_hp() if definition.effect_type == "cure_hp" else self._current_max_mp()
        current = self.character.hp if definition.effect_type == "cure_hp" else self.character.mp
        gain = max(1, round(definition.value(max(1, skill.level))))
        updated = min(maximum, current + gain)
        with self.store.lock:
            if definition.effect_type == "cure_hp":
                self.character.hp = updated
                stat = StatType.HP
            else:
                self.character.mp = updated
                stat = StatType.MP
            self.store.save()
        self._send_visible(
            f"{op(ServerOpcode.PET_ATTACK)}:{self.character.character_id}:{pet.unique_id}:"
            f"0:0:0:0:0:0:10:{skill.skill_id}:{max(1, skill.level)}:"
            f"{self.x}:{self.y}:{self.character.character_id}:-:0"
        )
        self._send_stats({stat: updated})

    def _apply_pet_damage(
        self,
        pet: PetState,
        monster: MonsterState,
        skill: SkillState | None = None,
        definition: PetSkillDefinition | None = None,
    ) -> None:
        """Animate one pet attack, damage the target, and grant pet experience on a kill."""
        monster.target_character_id = self.character.character_id
        monster.returning_home = False
        skill = skill or self._primary_pet_skill(pet)
        equipment_attack = sum(
            self._equipment_attribute_total(item, op(EquipmentAttribute.ATTACK))
            for item in pet.equipment.values()
        )
        base_damage = 25 + pet.level * 5 + equipment_attack
        definition = definition or GAME_DATA_CATALOG.get_pet_skill_definition(
            skill.skill_id
        )
        damage_percent = (
            max(25, round(100 + definition.value(max(1, skill.level))))
            if definition is not None and definition.effect_type == "attack"
            else 100
        )
        damage = self._monster_damage_amount(
            monster,
            max(1, round(base_damage * damage_percent / 100)),
        )
        damage = self._apply_copy_damage_rules(monster, damage)
        self.send_text(
            f"{op(ServerOpcode.PET_ATTACK)}:{self.character.character_id}:{pet.unique_id}:"
            f"{damage}:0:0:0:0:0:10:{skill.skill_id}:{skill.level}:"
            f"{monster.x}:{monster.y}:-:{monster.object_id}:0"
        )
        self._record_world_boss_damage(monster, damage)
        self._record_xiulian_damage(monster, damage)
        monster.hp -= damage
        self.send_text(f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster.object_id}:{damage}")
        self.send_text(
            f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
            f"{self._monster_hp_percent(monster)}"
        )
        if monster.hp == 0:
            self._handle_monster_killed(monster)

    @staticmethod
    def _primary_pet_skill(pet: PetState) -> SkillState:
        """Return the first learned pet skill or the original basic attack fallback."""
        return min(pet.skills.values(), key=lambda value: value.skill_id) if pet.skills else SkillState(101)

    def _pet_level_cap(self) -> int:
        """A pet can never outlevel its owner; the hard table ceiling stays 120."""
        return max(1, min(120, int(self.character.level)))

    def _grant_pet_experience(
        self,
        pet: PetState,
        amount: int,
        *,
        defer_save: bool = False,
    ) -> None:
        """Persist pet experience and emit the original level-up/update packets.

        The cap is ``min(120, character.level)`` (user rule 2026-10-29): a pet
        already at the cap gains no experience at all — leftovers from older
        saves are cleared the first time it would have gained any.
        """
        cap = self._pet_level_cap()
        leveled = False
        if pet.level >= cap:
            if not pet.experience:
                return
            pet.experience = 0
        else:
            pet.experience += max(0, amount)
            while pet.experience >= pet.level * 100 and pet.level < cap:
                pet.experience -= pet.level * 100
                pet.level += 1
                leveled = True
            if pet.level >= cap:
                pet.experience = 0
        new_skills = self._auto_learn_pet_skills(pet) if leveled else []
        if defer_save:
            self._schedule_combat_save()
        else:
            self.store.save()
        if leveled:
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.LEVEL_UP)}:"
                f"{self.character.character_id}:{pet.unique_id}"
            )
            if new_skills:
                self._send_pet_skill_list(pet)
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:{self._encode_pet_update(pet)}"
        )

    def _current_anti_seal_pet(self) -> int:
        """Return the equipped chance to resist Totsuka Blade pet sealing."""
        return max(
            0,
            self._equipped_attribute_bonus(EquipmentAttribute.ANTI_SEAL_PET),
        )

    def _spirit_attribute_bonuses(self) -> dict[str, int]:
        """Apply every negative-slot spirit's exact authored level attribute."""
        result: dict[str, int] = {}
        for item in self.store.state.progression.spirit_items:
            if item.slot >= 0:
                continue
            for attribute_name, value in GAME_DATA_CATALOG.spirit_attribute_values(
                item.item_id, item.level
            ).items():
                result[attribute_name] = result.get(attribute_name, 0) + value
        return result

    @staticmethod
    def _pet_total_dream_score(pet: PetState) -> int:
        """Mirror PetAddValue.mengHuanDu (displayed dream score, not clamped)."""
        savvy_part = max(0, pet.savvy) / 10
        real_sum = (
            max(0, pet.potential_real_atk)
            + max(0, pet.potential_real_def)
            + max(0, pet.potential_real_dex)
            + max(0, pet.potential_real_str)
        )
        denominator = (
            max(0, pet.potential_total_atk)
            + max(0, pet.potential_real_def)
            + max(0, pet.potential_total_dex)
            + max(0, pet.potential_real_str)
        )
        potential_part = real_sum / denominator * 100 / 3 if denominator > 0 else 0.0
        skill_part = max(0, len(pet.skills)) * 1.25
        dream_part = max(0, pet.dream)
        return int(savvy_part + potential_part + skill_part + dream_part)

    @staticmethod
    def _pet_dream_multiplier(pet: PetState) -> float:
        """Mirror PetAddValue.caculateMengHuandu; returns a [0,1] multiplier."""
        savvy_part = max(0, pet.savvy) / 100 / 10
        real_sum = (
            max(0, pet.potential_real_atk)
            + max(0, pet.potential_real_def)
            + max(0, pet.potential_real_dex)
            + max(0, pet.potential_real_str)
        )
        # Keep the original client's exact denominator (it uses realDef/realStr
        # instead of totalDef/totalStr) so the server matches the client UI.
        denominator = (
            max(0, pet.potential_total_atk)
            + max(0, pet.potential_real_def)
            + max(0, pet.potential_total_dex)
            + max(0, pet.potential_real_str)
        )
        potential_part = real_sum / denominator / 3 if denominator > 0 else 0.0
        skill_part = max(0, len(pet.skills)) / 8 / 10
        dream_part = max(0, pet.dream) / 100
        multiplier = savvy_part + potential_part + skill_part + dream_part
        return min(1.0, max(0.0, round(multiplier, 6)))

    def _attached_pet_attribute_bonuses(self) -> dict[str, int]:
        """Mirror PetAddValue formulas and pet gear only while a pet is attached."""
        result = {attribute.value: 0 for attribute in CultivationAttribute}
        for pet in self.store.state.pets.values():
            if pet.position != op(PetPosition.ATTACHED):
                continue
            base_bonuses = {
                CultivationAttribute.ATTACK: self._pet_attack_bonus(
                    pet.potential_real_atk, pet.level
                ),
                CultivationAttribute.DEFENCE: self._pet_defence_bonus(
                    pet.potential_real_def, pet.level
                ),
                CultivationAttribute.EVASION: self._pet_attack_bonus(
                    pet.potential_real_dex, pet.level
                ),
                CultivationAttribute.CRITICAL: self._pet_critical_bonus(
                    pet.potential_real_str, pet.level
                ),
                CultivationAttribute.MAX_HP: self._pet_hp_bonus(
                    pet.potential_real_str, pet.level
                ),
                CultivationAttribute.MAX_MP: self._pet_mp_bonus(
                    pet.potential_real_dex, pet.level
                ),
            }
            dream_multiplier = self._pet_dream_multiplier(pet)
            for attribute, base_bonus in base_bonuses.items():
                passive_rate = self._pet_passive_attribute_rate(pet, attribute.value)
                passive_bonus = base_bonus * passive_rate // 100
                result[attribute.value] += base_bonus + passive_bonus
                if dream_multiplier > 0:
                    result[attribute.value] += math.floor(
                        (base_bonus + passive_bonus) * dream_multiplier
                    )
            for item in pet.equipment.values():
                for attribute, equipment_attribute in (
                    (CultivationAttribute.MAX_HP, EquipmentAttribute.MAX_HP),
                    (CultivationAttribute.MAX_MP, EquipmentAttribute.MAX_MP),
                    (CultivationAttribute.ATTACK, EquipmentAttribute.ATTACK),
                    (CultivationAttribute.DEFENCE, EquipmentAttribute.DEFENCE),
                    (CultivationAttribute.CRITICAL, EquipmentAttribute.CRITICAL),
                    (CultivationAttribute.EVASION, EquipmentAttribute.EVASION),
                ):
                    result[attribute.value] += self._equipment_attribute_total(
                        item, op(equipment_attribute)
                    )
        return result

    def _attached_pet_speed_bonus(
        self,
        speed_field: PetSpeedField,
        equipment_attribute: EquipmentAttribute,
    ) -> int:
        """Mirror PetAddValue speed, passive-skill rate, and pet-equipment bonuses."""
        total = 0
        for pet in self.store.state.pets.values():
            if pet.position != op(PetPosition.ATTACHED):
                continue
            pet_config = GAME_DATA_CATALOG.get_pet_config(pet.item_id)
            info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
            speeds = info.get("speed") if isinstance(info.get("speed"), dict) else {}
            aptitude_speed = speeds.get(f"apt{pet.aptitude}")
            if not isinstance(aptitude_speed, dict):
                aptitude_speed = {}
            base_speed = max(0, self._safe_int(aptitude_speed.get(speed_field.value), 0))

            passive_rate = self._pet_passive_attribute_rate(pet, speed_field.value)
            equipment_bonus = sum(
                self._equipment_attribute_total(item, op(equipment_attribute))
                for item in pet.equipment.values()
            )
            passive_bonus = base_speed * passive_rate // 100
            total += (
                base_speed
                + passive_bonus
                + equipment_bonus
            )
            dream_multiplier = self._pet_dream_multiplier(pet)
            if dream_multiplier > 0:
                total += math.floor(
                    (base_speed + passive_bonus) * dream_multiplier
                )
        return total

    def _active_pet_for_item(self) -> PetState | None:
        return next(
            (
                pet
                for pet in self.store.state.pets.values()
                if pet.position == op(PetPosition.ATTACHED)
            ),
            next(
                (
                    pet
                    for pet in self.store.state.pets.values()
                    if pet.position == op(PetPosition.ATTACKING)
                ),
                next(iter(self.store.state.pets.values()), None),
            ),
        )

    def _use_pet_card(self, slot: int, definition: ItemDefinition) -> bool:
        """Create the exact GameData pet template carried by a pet card."""
        source_item = self.store.state.inventory.get(slot)
        if source_item is None or source_item.item_id != definition.item_id:
            return True
        pet_id = max(0, self._safe_int(definition.parameters.get("petid"), 0))
        aptitude = min(
            4,
            max(1, self._safe_int(definition.parameters.get("aptitude"), 1)),
        )
        pet_config = GAME_DATA_CATALOG.get_pet_config(pet_id)
        if pet_id <= 0 or not pet_config:
            self._send_system_chat("宠物卡数据无效，无法使用。")
            return True
        if len(self.store.state.pets) >= self.store.state.pet_capacity:
            self._send_system_chat("宠物栏已满，请先扩充或整理宠物栏。")
            return True
        unique_id = max(self.store.state.pets, default=90_000) + 1
        name = GAME_DATA_CATALOG.get_pet_name(pet_id).translate(SIMPLIFIED_TRANSLATION)
        minimum, _ = GAME_DATA_CATALOG.get_pet_potential_bounds(pet_id, aptitude)
        pet = PetState(
            unique_id=unique_id,
            item_id=pet_id,
            name=name or "神秘通灵兽",
            position=op(PetPosition.BAG),
            aptitude=aptitude,
            can_trade=source_item.can_trade,
            potential_real_atk=minimum,
            potential_real_def=minimum,
            potential_real_dex=minimum,
            potential_real_str=minimum,
            potential_total_atk=minimum,
            potential_total_def=minimum,
            potential_total_dex=minimum,
            potential_total_str=minimum,
            skills={
                skill_id: SkillState(skill_id)
                for skill_id in GAME_DATA_CATALOG.get_pet_default_skills(pet_id)
            },
        )
        with self.store.lock:
            consumed, _ = self._consume_parameter_item(slot, definition)
            if consumed is None:
                return True
            self.store.state.pets[pet.unique_id] = pet
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.CREATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        return True

    def _use_pet_blessing(self, slot: int, definition: ItemDefinition) -> bool:
        pet = self._active_pet_for_item()
        if pet is None:
            self._send_system_chat("请先选择一只宠物。")
            return True
        pet_config = GAME_DATA_CATALOG.get_pet_config(pet.item_id)
        info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
        maximum = max(1, self._safe_int(info.get("maxZhuFu"), 1_000))
        if pet.blessing >= maximum:
            self._send_system_chat("当前宠物的通灵祝福值已经达到上限。")
            return True
        gain = max(0, self._safe_int(definition.parameters.get("zhufu"), 0))
        with self.store.lock:
            consumed, _ = self._consume_parameter_item(slot, definition)
            if consumed is None:
                return True
            pet.blessing = min(maximum, pet.blessing + gain)
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
            f"{self._encode_pet_update(pet)}"
        )
        return True

    def _reset_pet_skill(
        self,
        slot: int,
        item_id: int,
        pet_unique_id: int,
        old_skill_id: int,
        new_skill_id: int,
    ) -> None:
        """Consume the selected reset item and replace one learned pet skill."""
        pet = self.store.state.pets.get(pet_unique_id)
        if pet is None or old_skill_id not in pet.skills or new_skill_id <= 0:
            return
        with self.store.lock:
            consumed, removed = self._consume_bag_slot(slot, item_id)
            if consumed is None:
                return
            previous = pet.skills.pop(old_skill_id)
            pet.skills[new_skill_id] = SkillState(
                skill_id=new_skill_id,
                level=previous.level,
                master_level=previous.master_level,
            )
            self.store.save()
        if removed:
            self._send_inventory_clear(consumed.slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed, from_drop=0)
        self._send_pet_skill_list(pet)
        self._send_all_stats()

    @staticmethod
    def _original_spirit_item(values: list[str]) -> bytes:
        """Encode CocoSpirit.decode's slot/id/color/exp/level field order."""
        values = values + ["0"] * max(0, 5 - len(values))
        return struct.pack(
            "<5i",
            FakeFlashSession._safe_int(values[2], 0),
            FakeFlashSession._safe_int(values[0], 0),
            FakeFlashSession._safe_int(values[1], 0),
            FakeFlashSession._safe_int(values[3], 0),
            FakeFlashSession._safe_int(values[4], 0),
        )

    def _send_original_spirit_text(self, fields: list[str]) -> bool:
        """Encode every response emitted by the shared spirit gameplay loop."""
        command = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<b", command))
        if command == 0 and len(fields) >= 6:
            statuses = [
                self._safe_int(value, 0)
                for value in fields[5].split("@")
                if value and value != "-"
            ]
            body.extend(struct.pack("<i", len(statuses)))
            for status in statuses:
                body.extend(struct.pack("<i", status))
            body.extend(
                struct.pack(
                    "<i?i",
                    self._safe_int(fields[2], 0),
                    fields[4].lower() in {"1", "true"},
                    self._safe_int(fields[3], 0),
                )
            )
        elif command == 1 and len(fields) >= 3:
            item_ids = [
                self._safe_int(value, 0)
                for value in fields[2].split("@")
                if value and value != "-"
            ]
            body.extend(struct.pack("<i", len(item_ids)))
            for item_id in item_ids:
                body.extend(struct.pack("<i", item_id))
        elif command in {2, 4} and len(fields) >= 7:
            body.extend(self._original_spirit_item(fields[2:7]))
        elif command == 3 and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif command == 5 and len(fields) >= 4:
            body.extend(
                struct.pack(
                    "<ii",
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                )
            )
        elif command == 6 and len(fields) >= 4:
            body.extend(
                struct.pack(
                    "<ii",
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                )
            )
        elif command == 7 and len(fields) >= 4:
            rows = [
                row.split("&")
                for row in fields[3].split("@")
                if row and row != "-"
            ]
            body.extend(
                struct.pack(
                    "<?i",
                    fields[2].lower() in {"1", "true"},
                    len(rows),
                )
            )
            for values in rows:
                body.extend(self._original_spirit_item(values))
        elif command == 8 and len(fields) >= 3:
            rows = [
                row.split("&")
                for row in fields[2].split("@")
                if row and row != "-"
            ]
            body.extend(struct.pack("<i", len(rows)))
            for values in rows:
                values.extend(["0", "0"])
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(values[0], 0),
                        self._safe_int(values[1], 0),
                    )
                )
        else:
            return False
        self.send_original_packet(ServerOpcode.SPIRIT_ACTION, bytes(body))
        return True

    def _send_original_pet_text(self, fields: list[str]) -> bool:
        """Encode every pet response currently emitted by the shared pet handler."""
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == op(PetResponseAction.INITIAL_LIST):
            pets = sorted(self.store.state.pets.values(), key=lambda value: value.unique_id)
            body.extend(struct.pack("<ii", self._safe_int(fields[2], 10), len(pets)))
            for pet in pets:
                body.extend(self._original_pet_payload(pet))
        elif action in {
            op(PetResponseAction.CREATE),
            op(PetResponseAction.UPDATE),
            op(PetResponseAction.EVOLUTION_UP),
        }:
            unique_id = self._safe_int(fields[10], 0) if len(fields) > 10 else 0
            pet = self.store.state.pets.get(unique_id)
            if pet is None:
                return True
            body.extend(self._original_pet_payload(pet))
        elif action == op(PetResponseAction.DELETE) and len(fields) >= 3:
            body.extend(struct.pack("<d", float(self._safe_int(fields[2], 0))))
        elif action in {op(PetResponseAction.SHOW), op(PetResponseAction.ATTACH)} and len(fields) >= 12:
            body.extend(
                struct.pack(
                    "<idi",
                    self._safe_int(fields[2], self.character.character_id),
                    float(fields[3]),
                    self._safe_int(fields[4], 0),
                )
            )
            body.extend(self._original_utf(fields[5]))
            body.extend(
                struct.pack(
                    "<hhBiii",
                    self._safe_int(fields[6], 0),
                    self._safe_int(fields[7], 0),
                    self._safe_int(fields[8], 0) & 0xFF,
                    self._safe_int(fields[9], 0),
                    self._safe_int(fields[10], 0),
                    self._safe_int(fields[11], 0),
                )
            )
        elif action == op(PetResponseAction.UNSHOW) and len(fields) >= 5:
            body.extend(struct.pack("<idi", self._safe_int(fields[2], 0), float(fields[3]), self._safe_int(fields[4], 0)))
        elif action == op(PetResponseAction.LEVEL_UP) and len(fields) >= 4:
            body.extend(struct.pack("<id", self._safe_int(fields[2], 0), float(fields[3])))
        elif action == op(PetResponseAction.UPDATE_NAME) and len(fields) >= 5:
            body.extend(struct.pack("<id", self._safe_int(fields[2], 0), float(fields[3])))
            body.extend(self._original_utf(fields[4]))
        elif action == op(PetResponseAction.UPDATE_STATS) and len(fields) >= 5:
            rows = [
                row.split("&")
                for row in fields[4].split("@")
                if row and row != "-"
            ]
            body.extend(
                struct.pack(
                    "<idH",
                    self._safe_int(fields[2], 0),
                    float(fields[3]),
                    len(rows),
                )
            )
            for values in rows:
                values.extend(["0"] * (2 - len(values)))
                body.extend(
                    struct.pack(
                        "<Bi",
                        self._safe_int(values[0], 0) & 0xFF,
                        self._safe_int(values[1], 0),
                    )
                )
        elif action == op(PetResponseAction.UPDATE_SKILL) and len(fields) >= 7:
            body.extend(
                struct.pack(
                    "<idiii",
                    self._safe_int(fields[2], 0),
                    float(fields[3]),
                    self._safe_int(fields[4], 0),
                    self._safe_int(fields[5], 0),
                    self._safe_int(fields[6], 0),
                )
            )
        elif action == op(PetResponseAction.UPDATE_EQUIPMENT) and len(fields) >= 5:
            raw_item = fields[4].split("&")
            position = self._safe_int(raw_item[2], 0) if len(raw_item) > 2 else 0
            pet = self.store.state.pets.get(self._safe_int(fields[3], 0))
            item = pet.equipment.get(position) if pet is not None else None
            if item is None:
                return True
            body.extend(
                struct.pack(
                    "<idB",
                    self._safe_int(fields[2], 0),
                    float(fields[3]),
                    position & 0xFF,
                )
            )
            body.extend(self._original_item_payload(item)[1:])
        elif action == op(PetResponseAction.REMOVE_EQUIPMENT) and len(fields) >= 5:
            body.extend(struct.pack("<idB", self._safe_int(fields[2], 0), float(fields[3]), self._safe_int(fields[4], 0) & 0xFF))
        elif action == op(PetResponseAction.UPDATE_SKILL_LIST) and len(fields) >= 5:
            rows = [row for row in fields[4].split("@") if row and row != "-"]
            body.extend(struct.pack("<idi", self._safe_int(fields[2], 0), float(fields[3]), len(rows)))
            for row in rows:
                values = row.split("&")
                values.extend(["0"] * (3 - len(values)))
                body.extend(struct.pack("<iii", *(self._safe_int(value, 0) for value in values[:3])))
        elif action == op(PetResponseAction.EVOLUTION_RESULT) and len(fields) >= 5:
            body.extend(struct.pack("<idi", self._safe_int(fields[2], 0), float(fields[3]), self._safe_int(fields[4], 0)))
        else:
            return False
        self.send_original_packet(ServerOpcode.PET_ACTION, bytes(body))
        return True

    def _send_original_pet_attack_text(self, fields: list[str]) -> bool:
        if len(fields) < 17:
            return False
        players = [] if fields[14] == "-" else fields[14].split("@")
        mobs = [] if fields[15] == "-" else fields[15].split("@")
        body = bytearray(
            struct.pack(
                "<id4i3B4i",
                self._safe_int(fields[1], 0),
                float(fields[2]),
                *(self._safe_int(value, 0) for value in fields[3:7]),
                *(self._safe_int(value, 0) & 0xFF for value in fields[7:10]),
                *(self._safe_int(value, 0) for value in fields[10:14]),
            )
        )
        body.extend(struct.pack("<i", len(players)))
        for value in players:
            body.extend(struct.pack("<i", self._safe_int(value, 0)))
        body.extend(struct.pack("<i", len(mobs)))
        for value in mobs:
            body.extend(struct.pack("<i", self._safe_int(value, 0)))
        tag: Any = None
        if fields[16] not in {"", "-", "0", "null"}:
            try:
                tag = json.loads(fields[16])
            except (ValueError, json.JSONDecodeError):
                tag = fields[16]
        body.extend(build_original_object_buffer(tag))
        self.send_original_packet(ServerOpcode.PET_ATTACK, bytes(body))
        return True
