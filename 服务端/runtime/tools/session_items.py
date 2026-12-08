"""The bag and everything that comes into it: items, storage, gifts, drops and rewards.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits ItemsMixin."""
from __future__ import annotations

import binascii
import json
import math
import re
import struct
import time
import zlib
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import date
from editor_runtime_config import BALANCE_DEFAULTS, conditions_match
from enum import IntEnum
from game_data_catalog import (
    EDITOR_RUNTIME,
    EquipmentAttribute,
    EquipmentDefinition,
    EquipmentPosition,
    GAME_DATA_CATALOG,
    ItemDefinition,
    MonsterDefinition,
    QuestObjectiveKind,
    SIMPLIFIED_TRANSLATION,
    StatType,
)
from game_entities import InventoryItem, PetPosition, SkillState
from protocol import ClientOpcode, ServerOpcode, decode_original_client_payload, op
from server_support import (
    BAG_PAGE_SIZE,
    CLIENT_VERSION,
    ChestState,
    CultivationAttribute,
    DROP_PUBLICATION_BATCH_SIZE,
    DropRemoveAnimation,
    DropState,
    ForgeResult,
    FudaiTransaction,
    INVENTORY_PAGE_SIZE,
    InventoryCapacityError,
    InventorySortContainer,
    InventoryType,
    InventoryUpdateFlag,
    ItemChangeAction,
    ItemCodecType,
    KUN_CHONG_EQUIPPED_POSITIONS,
    KUN_CHONG_ITEM_IDS,
    LEGACY_RATION_PILL_ITEM_ID,
    MAX_BAG_CAPACITY,
    MAX_STORAGE_CAPACITY,
    NYA208_CHARM_REWARDS,
    NYA208_EXCHANGE_CATALOG,
    PetResponseAction,
    PlayerHitResult,
    QuestState,
    SinglePlayerStore,
    StorageAction,
    _item_stack_limit,
    _safe_item_quantity,
    _trace_packet,
    apply_nya208_transform_card_profile,
    build_original_object_buffer,
    equipment_plus_attribute_count,
    expanded_capacity,
    log_unhandled_opcode,
)
from typing import Any, Callable
from world_map import FootholdState, MonsterState

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class ItemsMixin:
    @staticmethod
    def _looks_like_original_packet(packet: bytes) -> bool:
        """Recognize the original sid/opcode/body/checksum packet layout."""
        if len(packet) < 6 or packet[0] != 0:
            return False
        opcode = int.from_bytes(packet[2:4], "little")
        return 0 < opcode <= 0xFFFF

    def _handle_original_packet(self, packet: bytes) -> None:
        """Handle the original Flash binary handshake used by the unpacked client."""
        sid = int.from_bytes(packet[:2], "big")
        opcode = int.from_bytes(packet[2:4], "little")
        payload = decode_original_client_payload(packet[4:-2])
        if opcode in {
            op(ClientOpcode.HELLO),
            op(ClientOpcode.LOGIN_PASSWORD),
            op(ClientOpcode.CHAR_SELECT),
            op(ClientOpcode.PLAYER_LOGGEDIN),
        }:
            print(
                f"[handshake:{self.conn.getsockname()[1]}] opcode={opcode} "
                f"payload={len(payload)}",
                flush=True,
            )
        _trace_packet(
            "recv-original",
            f"sid={sid} opcode={opcode} bytes={len(packet)} payload={payload.hex()[:160]}",
        )

        if opcode == op(ClientOpcode.HELLO):
            self.send_original_packet(ServerOpcode.HELLO, struct.pack("<i", CLIENT_VERSION))
            return
        if opcode == op(ClientOpcode.LOGIN_PASSWORD):
            self._handle_original_login_password(payload)
            return
        if opcode == op(ClientOpcode.SERVERSTATUS_REQUEST):
            self.send_original_packet(ServerOpcode.SERVERSTATUS, struct.pack("<H", 0))
            return
        if opcode == op(ClientOpcode.CHAR_SELECT):
            self.send_original_server_ip()
            return
        if opcode == op(ClientOpcode.PLAYER_LOGGEDIN):
            self._handle_original_player_logged_in(payload)
            return

        read_str = self._original_request_text(opcode, payload)
        if read_str is not None:
            self._dispatch(opcode, read_str)
            return
        log_unhandled_opcode(self.address, opcode, f"binary-decoded:{payload.hex()}")

    def send_original_packet(self, opcode: int | IntEnum, payload: bytes = b"") -> None:
        """Write one original server frame with little-endian opcode and payload."""
        with self.send_lock:
            if self._transport_closed:
                return
            sid = self.server_sequence & 0xFFFF
            self.server_sequence = (self.server_sequence + 1) & 0xFFFF
            opcode_payload = struct.pack("<H", int(opcode)) + payload
            checksum = (binascii.crc_hqx(opcode_payload, 0) * 31 + sid) & 0xFFFF
            packet = struct.pack(">HH", checksum, sid) + opcode_payload
            frame = struct.pack(">I", len(packet)) + packet
            if not self._enqueue_outbound_locked(frame):
                return
        _trace_packet("send-original", f"sid={sid} opcode={int(opcode)} bytes={len(packet)}")

    def _original_item_payload(self, item: InventoryItem) -> bytes:
        """Serialize one item for the unpacked MainLoginServer ItemCodec contract."""
        quantity = _safe_item_quantity(item.item_id, item.quantity)
        section = self._inventory_item_section(item)
        codec_type = {
            "ShenQi": ItemCodecType.SHEN_QI,
            "HunJie": ItemCodecType.COUPLE_RING,
            "LingQi": ItemCodecType.LING_QI,
            "RenJu": ItemCodecType.REN_JU,
        }.get(section)
        is_equipment = (
            GAME_DATA_CATALOG.is_equipment_item(item.item_id)
            and section not in {"ShenQi", "HunJie", "LingQi", "RenJu"}
        )
        item_type = op(
            codec_type
            or (ItemCodecType.EQUIPMENT if is_equipment else ItemCodecType.ITEM)
        )
        common = b"".join(
            (
                struct.pack(
                    "<BiiHiii",
                    item_type,
                    item.item_id,
                    item.slot,
                    quantity,
                    0,
                    0,
                    int(item.can_trade),
                ),
                self._original_utf(self.character.name),
                struct.pack("<id", 0, float(item.unique_id)),
            )
        )
        if section == "ShenQi":
            definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            base_attributes = (
                definition.template_attributes if definition is not None else ()
            )
            holy_attributes = (
                definition.holy_attributes if definition is not None else ()
            )
            return b"".join(
                (
                    common,
                    struct.pack("<i", len(base_attributes)),
                    b"".join(
                        struct.pack("<2i", int(attribute_type), int(value))
                        for attribute_type, value in base_attributes
                    ),
                    struct.pack("<i", len(holy_attributes)),
                    b"".join(
                        struct.pack(
                            "<3i",
                            int(attribute_type),
                            int(value),
                            int(skill_id),
                        )
                        for attribute_type, value, skill_id in holy_attributes
                    ),
                )
            )
        if section == "HunJie":
            return common + struct.pack("<i", 0) + self._original_utf("-")
        if section == "LingQi":
            plus_attributes = [
                values for values in item.plus_attributes if len(values) >= 2
            ]
            return b"".join(
                (
                    common,
                    struct.pack("<i", len(plus_attributes)),
                    b"".join(
                        struct.pack("<2i", int(values[0]), int(values[1]))
                        for values in plus_attributes
                    ),
                )
            )
        if section == "RenJu":
            plus_attributes = [
                values for values in item.plus_attributes if len(values) >= 2
            ]
            if not plus_attributes:
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                if definition is not None:
                    plus_attributes = [list(values) for values in definition.additional_attributes]
            return b"".join(
                (
                    common,
                    struct.pack("<i", len(plus_attributes)),
                    b"".join(
                        struct.pack("<2i", int(values[0]), int(values[1]))
                        for values in plus_attributes
                    ),
                )
            )
        if not is_equipment:
            return common
        plus_attributes = b"".join(
            struct.pack("<ii", int(values[0]), int(values[1]))
            for values in item.plus_attributes
            if len(values) >= 2
        )
        special_attributes = b"".join(
            struct.pack("<ii", int(values[0]), int(values[1]))
            for values in item.special_attributes
            if len(values) >= 2
        )
        inlays = b"".join(
            struct.pack("<iiiii", *(int(value) for value in values[:5]))
            for values in item.inlays
            if len(values) >= 5
        )
        strength_info = bytes(1 if value else 0 for value in item.strength_info)
        return b"".join(
            (
                common,
                struct.pack(
                    "<8i",
                    item.aptitude,
                    item.max_endure,
                    item.endure,
                    item.base_attr_type,
                    item.base_attr_value,
                    item.born_attr_value,
                    item.strength_value,
                    len(item.plus_attributes),
                ),
                plus_attributes,
                struct.pack(
                    "<3i",
                    item.tale_attr_type,
                    item.tale_attr_value,
                    len(item.special_attributes),
                ),
                special_attributes,
                struct.pack(
                    "<5i",
                    item.special_level,
                    item.special_effect_type,
                    item.afterimage_flag,
                    item.forge_additive_ratio,
                    len(item.inlays),
                ),
                inlays,
                struct.pack("<2i", item.strength_level, len(item.strength_info)),
                strength_info,
                struct.pack(
                    "<7i",
                    item.crash_time,
                    item.carve_id,
                    item.carve_type,
                    item.carve_value,
                    item.stageup120_percent,
                    item.reforge_time,
                    item.zb_ling_hua,
                ),
            )
        )

    def _original_item_list_payload(self, items: list[InventoryItem]) -> bytes:
        """Serialize an ItemList terminated by ItemCodec's zero discriminator."""
        return b"".join(self._original_item_payload(item) for item in items) + b"\x00"

    def _calculate_biguan_rewards(self, seconds: int, double_reward: bool) -> tuple[int, int]:
        minutes = max(0, seconds) // 60
        if minutes <= 0:
            return 0, 0
        level = max(1, self.character.level)
        experience = minutes * level * self.BIGUAN_EXPERIENCE_PER_LEVEL_MINUTE
        chakra = max(
            1,
            minutes * level // self.BIGUAN_CHAKRA_LEVEL_MINUTE_DIVISOR,
        )
        multiplier = 2 if double_reward else 1
        return experience * multiplier, chakra * multiplier

    def _claim_biguan_rewards(self, use_double: bool) -> None:
        seconds = self._current_biguan_seconds()
        double_applied = False
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            if use_double and self._inventory_item_quantity(self.BIGUAN_DOUBLE_REWARD_ITEM_ID) > 0:
                inventory_changes = self._consume_inventory_quantity(
                    self.BIGUAN_DOUBLE_REWARD_ITEM_ID,
                    1,
                )
                double_applied = True
            experience, chakra = self._calculate_biguan_rewards(seconds, double_applied)
            self._add_zq(chakra)
            progression = self.store.state.progression
            progression.biguan_seconds = 0
            progression.biguan_updated_at = int(time.time())
            self.store.save()
        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        if use_double and not double_applied:
            self._send_system_chat("Cultivation scroll not found; claimed the single reward.")
        if experience:
            self._grant_experience(experience)
        if chakra:
            self._send_stats({StatType.ZQ: self.character.zq})
        self._send_biguan_info(0, 0, 0)

    def _send_xiuxing_packet(self, action: int, data: dict[str, Any]) -> None:
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.XIUXING,
                struct.pack("<i", action) + build_original_object_buffer(data),
            )
            return
        self.send_json({"jylx": ServerOpcode.XIUXING, "action": action, **data})

    def _send_chest_items(self, chest: ChestState) -> None:
        if self.wire_mode == "original":
            body = bytearray(struct.pack("<Bi", 3, chest.object_id))
            for item in chest.rewards:
                body.extend(self._original_item_payload(item))
            body.extend(b"\x00")
            self.send_original_packet(ServerOpcode.BAO_XIANG_ACTION, bytes(body))
            return
        items = "@".join(self._encode_item_payload(item) for item in chest.rewards) or "-"
        self.send_text(
            f"{op(ServerOpcode.BAO_XIANG_ACTION)}:3:{chest.object_id}:{items}"
        )

    def _roll_chest_reward(self, chest: ChestState) -> InventoryItem | None:
        reward_type = max(1, chest.type_id - 9_999)
        table = GAME_DATA_CATALOG.baoxiang_reward_tables.get(reward_type, ())
        if not table:
            pool = GAME_DATA_CATALOG.baoxiang_reward_pools.get(reward_type, ())
            table = tuple((item_id, 1) for item_id in pool)
        if not table:
            return None
        roll = self.random.randrange(sum(weight for _, weight in table))
        selected_id = table[-1][0]
        for item_id, weight in table:
            if roll < weight:
                selected_id = item_id
                break
            roll -= weight
        return InventoryItem(
            item_id=selected_id,
            slot=1,
            quantity=1,
            unique_id=int((time.time_ns() + chest.object_id) % 9_000_000_000),
        )

    def _claim_chunin_prize(self) -> None:
        tournament = self._prepare_chunin_season()
        if tournament is None:
            return
        with self.hub.lock:
            entry = tournament.entries.get(self.character.character_id)
            if entry is None or entry.prize_claimed:
                self._send_native_server_message("当前没有可领取的中忍考试奖励。", 16)
                return
            reward_stage = min(5, max(0, entry.stage))
            rules = GAME_DATA_CATALOG.war_worldcup_rules()
            prize = rules.get("prize", {}) if isinstance(rules.get("prize"), dict) else {}
            item_rows = prize.get("prizeItems", {}) if isinstance(prize.get("prizeItems"), dict) else {}
            quantity_rows = prize.get("winnerPrize", {}) if isinstance(prize.get("winnerPrize"), dict) else {}
            quantity_row = quantity_rows.get(str(reward_stage), {})
            quantities = [
                self._safe_int(value, 0)
                for value in str(quantity_row.get("quantitys") or "0,3,2").split(",")
            ]
            item_ids = [self._safe_int(item_rows.get(str(index)), 0) for index in range(3)]
            rewards = [
                (item_id, quantity)
                for item_id, quantity in zip(item_ids, quantities)
                if item_id > 0 and quantity > 0
            ]
            if tournament.champion_id == self.character.character_id:
                champion_values = str(prize.get("championPrize") or "1210249,1").split(",")
                rewards.append((self._safe_int(champion_values[0], 1_210_249), 1))
            if not self._has_inventory_capacity(rewards):
                self._send_native_server_message("背包空间不足，无法领取奖励。", 16)
                return
            entry.prize_claimed = True
            self.hub.persist_chunin()
        with self.store.lock:
            changed: list[tuple[InventoryItem, bool]] = []
            for item_id, quantity in rewards:
                changed.append(self._add_inventory_item(item_id, quantity))
            self.store.save()
        for item, created in changed:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_native_server_message("中忍考试奖励领取成功。", 16)

    @staticmethod
    def _is_bond_pair_item(item_id: int) -> bool:
        """Accept only the eight whole-ring IDs authored by Nya 2.1.1 GameData."""
        return bool(re.fullmatch(r"190[1-8]0001", str(max(0, int(item_id)))))

    def _bond_pair_item(self, item_id: int) -> InventoryItem | None:
        return next(
            (
                item
                for item in self.store.state.inventory.values()
                if item.slot > 0 and item.item_id == item_id and item.quantity > 0
            ),
            None,
        )

    @staticmethod
    def _clone_escrow_item(item: InventoryItem, quantity: int) -> InventoryItem:
        values = asdict(item)
        values["slot"] = 1
        values["quantity"] = max(1, _safe_item_quantity(item.item_id, quantity))
        return InventoryItem(**values)

    def _restore_escrow_item(
        self, store: SinglePlayerStore, item: InventoryItem
    ) -> tuple[InventoryItem | None, bool]:
        inventory = store.state.inventory
        quantity = max(1, _safe_item_quantity(item.item_id, item.quantity))
        stack_limit = _item_stack_limit(item.item_id)
        if not GAME_DATA_CATALOG.is_equipment_item(item.item_id):
            for current in inventory.values():
                if (
                    self._items_can_stack(current, item)
                    and _safe_item_quantity(current.item_id, current.quantity) + quantity
                    <= stack_limit
                ):
                    current.quantity = (
                        _safe_item_quantity(current.item_id, current.quantity) + quantity
                    )
                    return current, False
        slot = next(
            (
                value
                for value in range(1, store.state.bag_capacity + 1)
                if value not in inventory
            ),
            0,
        )
        if slot <= 0:
            return None, False
        restored = self._clone_escrow_item(item, quantity)
        restored.slot = slot
        inventory[slot] = restored
        return restored, True

    @staticmethod
    def _pack_long(value: int) -> bytes:
        value = max(0, int(value))
        return struct.pack("<Ii", value & 0xFFFFFFFF, value >> 32)

    def _claim_bounty(self, bounty_id: int) -> None:
        restored: list[tuple[InventoryItem | None, bool]] = []
        completion: tuple[str, int, int, int] | None = None
        with self.hub.lock, self.store.lock:
            entry = self.hub.bounties.get(bounty_id)
            if entry is None:
                return
            own_id = self.character.character_id
            if entry.status == 2 and entry.winner_id == own_id and not entry.claimed:
                net_items = []
                for item in entry.reward_items:
                    fee = (item.quantity + 5) // 10
                    quantity = max(0, item.quantity - fee)
                    if quantity:
                        net_items.append(self._clone_escrow_item(item, quantity))
                if not self._has_inventory_capacity([(item.item_id, item.quantity) for item in net_items]):
                    self._send_bounty_result(-1, bounty_id, "背包空间不足。")
                    return
                restored = [self._restore_escrow_item(self.store, item) for item in net_items]
                net_gold = max(0, entry.gold - (entry.gold + 5) // 10)
                net_yb = max(0, entry.yb - (entry.yb + 5) // 10)
                self.store.state.money += net_gold
                self.store.state.cash_money += net_yb + 500
                entry.claimed = True
                completion = (entry.target_name, net_gold, net_yb, len(net_items))
            elif entry.status == 2 and entry.publisher_id == own_id and not entry.publisher_deposit_settled:
                self.store.state.cash_money += entry.publisher_deposit_yb
                entry.publisher_deposit_settled = True
            elif entry.status == 4 and entry.publisher_id == own_id and not entry.claimed:
                if not self._has_inventory_capacity([(item.item_id, item.quantity) for item in entry.reward_items]):
                    self._send_bounty_result(-1, bounty_id, "背包空间不足。")
                    return
                restored = [self._restore_escrow_item(self.store, item) for item in entry.reward_items]
                self.store.state.money += entry.gold
                self.store.state.cash_money += entry.yb
                entry.claimed = True
            else:
                self._send_bounty_result(-1, bounty_id, "当前没有可领取的悬赏资产。")
                return
            self.store.save()
            self.hub.persist_bounties()
        for item, created in restored:
            if item is not None:
                self._send_inventory_add(item, 0) if created else self._send_inventory_update(item, 0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        self._send_bounty_result(0, bounty_id, "悬赏资产领取成功。")
        if completion is not None:
            target_name, gold, yb, item_count = completion
            body = bytearray(b"\x05" + self._pack_long(bounty_id))
            body.extend(self._original_utf(target_name))
            body.extend(self._pack_long(gold))
            body.extend(struct.pack("<ii", yb, item_count))
            self.send_original_packet(ServerOpcode.BOUNTY_ACTION, bytes(body))

    def handle_bag_capacity_extend(self, _: str) -> None:
        """Expand the persisted bag by one client-authored page."""
        self._extend_item_capacity(storage=False)

    def handle_storage_capacity_extend(self, _: str) -> None:
        """Expand the persisted storage by one client-authored page."""
        self._extend_item_capacity(storage=True)

    def _extend_item_capacity(self, *, storage: bool) -> None:
        """Consume the authored scroll cost and publish the new item capacity."""
        state = self.store.state
        current = state.storage_capacity if storage else state.bag_capacity
        maximum = MAX_STORAGE_CAPACITY if storage else MAX_BAG_CAPACITY
        label = "仓库" if storage else "背包"
        if current >= maximum:
            self._send_system_chat(f"{label}容量已经达到上限。")
            return
        item_id, costs = GAME_DATA_CATALOG.capacity_expansion_config(storage=storage)
        # 背包 90 格/页、仓库 30 格/页：页号与每次增量都必须用同一个页宽。
        page_size = INVENTORY_PAGE_SIZE if storage else BAG_PAGE_SIZE
        page_index = max(0, math.ceil(current / page_size) - 1)
        required = costs[min(page_index, len(costs) - 1)] if costs else 1
        with self.store.lock:
            if self._inventory_item_quantity(item_id) < required:
                self._send_system_chat(f"扩充{label}需要{required}个扩充密卷。")
                return
            changes = self._consume_inventory_quantity(item_id, required)
            capacity = expanded_capacity(current, page_size, maximum=maximum,
                                         page_aligned=not storage)
            if storage:
                state.storage_capacity = capacity
                server_opcode = ServerOpcode.CASH_STORAGE_CAPACITY
            else:
                state.bag_capacity = capacity
                server_opcode = ServerOpcode.CASH_CATEGORY_CAPACITY
            self.store.save()
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self.send_text(f"{op(server_opcode)}:{capacity}")
        self._send_system_chat(f"{label}已扩充到{capacity}格。")

    @staticmethod
    def _iruka_exchange_recipes() -> tuple[dict[str, Any], ...]:
        """Return captured recipes with validated editor changes hot-applied by SN."""
        result: list[dict[str, Any]] = []
        for source in NYA208_EXCHANGE_CATALOG:
            recipe = dict(source)
            override = EDITOR_RUNTIME.override("exchange_recipes", int(source["sn"]))
            if override.get("enabled") is False:
                continue
            required = override.get("requiredItems")
            if isinstance(required, list):
                recipe["needs"] = [
                    [int(row.get("itemId", row.get("item_id", 0))), max(1, int(row.get("count", 1)))]
                    for row in required if isinstance(row, dict)
                ]
            rewards = override.get("rewardItems")
            if isinstance(rewards, list) and rewards and isinstance(rewards[0], dict):
                reward = rewards[0]
                recipe["target_id"] = int(reward.get("itemId", reward.get("item_id", recipe["target_id"])))
                recipe["target_quantity"] = max(1, int(reward.get("count", recipe["target_quantity"])))
                recipe["target_bind"] = bool(reward.get("bound", recipe.get("target_bind", False)))
            mappings = {
                "goldCost": "jinbi", "couponCost": "lijin", "cashCost": "yuanbao",
                "totalLimit": "total_limit", "personalLimit": "single_limit",
            }
            for editor_key, runtime_key in mappings.items():
                if editor_key in override:
                    recipe[runtime_key] = max(0, int(override[editor_key]))
            result.append(recipe)
        return tuple(result)

    def _send_exchange_recipe_list(
        self,
        action: int,
        recipes: tuple[dict[str, Any], ...],
    ) -> None:
        """Encode ExchangeItem.decode rows for the native exchange window."""
        counts = self.store.state.progression.exchange_counts
        body = bytearray(struct.pack("<Bi", action & 0xFF, len(recipes)))
        for recipe in recipes:
            sn = int(recipe["sn"])
            local_count = max(0, int(counts.get(str(sn), 0)))
            total_exchanged = max(0, int(recipe.get("exchange_count", 0))) + local_count
            personal_exchanged = max(0, int(recipe.get("single_exchanged", 0))) + local_count
            needs = tuple(recipe.get("needs", ()))
            body.extend(
                struct.pack(
                    "<iBi6iB4i",
                    sn,
                    int(bool(recipe.get("limited", False))),
                    max(0, int(recipe.get("rest_time", 0))),
                    max(0, int(recipe.get("total_limit", 0))),
                    max(0, int(recipe.get("single_limit", 0))),
                    total_exchanged,
                    personal_exchanged,
                    int(recipe["target_id"]),
                    int(recipe["target_quantity"]),
                    int(bool(recipe["target_bind"])),
                    max(0, int(recipe.get("jinbi", 0))),
                    max(0, int(recipe.get("lijin", 0))),
                    max(0, int(recipe.get("yuanbao", 0))),
                    len(needs),
                )
            )
            for need_item_id, need_quantity in needs:
                body.extend(struct.pack("<2i", int(need_item_id), int(need_quantity)))
        self.send_original_packet(ServerOpcode.EXCHANGE_ACTION, bytes(body))

    def _handle_legacy_exchange_action(self, read_str: str) -> None:
        """List, search, and settle Iruka's GameData-backed native exchanges."""
        fields = self._request_fields(read_str, ClientOpcode.EXCHANGE_ACTION)
        if not fields:
            return
        active_npc = (
            self.npcs.get(self.active_npc_object_id)
            if self.active_npc_object_id is not None
            else None
        )
        if active_npc is None or active_npc.template_id != 11:
            return
        action = self._safe_int(fields[0], -1)
        recipes = self._iruka_exchange_recipes()
        if action == 0:
            self._send_exchange_recipe_list(0, recipes)
            return
        if action == 1:
            keyword = fields[1].strip().casefold() if len(fields) > 1 else ""
            matches = tuple(
                recipe
                for recipe in recipes
                if not keyword
                or keyword
                in (
                    GAME_DATA_CATALOG.get_item_definition(
                        int(recipe["target_item_id"])
                    ).name.casefold()
                )
            )
            self._send_exchange_recipe_list(1, matches)
            return
        if action != 2 or len(fields) < 2:
            return
        sn = self._safe_int(fields[1], 0)
        recipe = next((row for row in recipes if int(row["sn"]) == sn), None)
        if recipe is None:
            return
        cost = int(recipe["need_money"])
        if self.store.state.money < cost:
            self._send_system_chat("金币不足，无法兑换。")
            return
        try:
            with self.store.lock:
                item, created = self._add_inventory_item(
                    int(recipe["target_item_id"]),
                    int(recipe["target_quantity"]),
                    can_trade=not bool(recipe["target_bind"]),
                )
                self.store.state.money -= cost
                count = self.store.state.progression.exchange_counts.get(str(sn), 0) + 1
                self.store.state.progression.exchange_counts[str(sn)] = count
                self.store.save()
        except InventoryCapacityError:
            self._send_system_chat("背包空间不足，无法兑换。")
            return
        self._send_stats({StatType.MONEY: self.store.state.money})
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self.send_original_packet(
            ServerOpcode.EXCHANGE_ACTION,
            struct.pack("<Biii", 2, sn, count, count),
        )

    def handle_exchange_action(self, read_str: str) -> None:
        """List, search, and atomically settle the captured Nya exchange catalog."""
        fields = self._request_fields(read_str, ClientOpcode.EXCHANGE_ACTION)
        if not fields:
            return
        active_npc = (
            self.npcs.get(self.active_npc_object_id)
            if self.active_npc_object_id is not None
            else None
        )
        if active_npc is None or active_npc.template_id != 11:
            return
        action = self._safe_int(fields[0], -1)
        recipes = self._iruka_exchange_recipes()
        if action == 0:
            self._send_exchange_recipe_list(0, recipes)
            return
        if action == 1:
            keyword = fields[1].strip().translate(SIMPLIFIED_TRANSLATION).casefold() if len(fields) > 1 else ""
            matches = []
            for recipe in recipes:
                definition = GAME_DATA_CATALOG.get_item_definition(int(recipe["target_id"]))
                name = (
                    definition.name.translate(SIMPLIFIED_TRANSLATION).casefold()
                    if definition is not None
                    else ""
                )
                if not keyword or keyword in name:
                    matches.append(recipe)
            self._send_exchange_recipe_list(1, tuple(matches))
            return
        if action != 2 or len(fields) < 2:
            return
        sn = self._safe_int(fields[1], 0)
        recipe = next((row for row in recipes if int(row["sn"]) == sn), None)
        if recipe is None:
            return

        local_count = max(
            0, int(self.store.state.progression.exchange_counts.get(str(sn), 0))
        )
        total_exchanged = max(0, int(recipe.get("exchange_count", 0))) + local_count
        personal_exchanged = max(0, int(recipe.get("single_exchanged", 0))) + local_count
        total_limit = max(0, int(recipe.get("total_limit", 0)))
        personal_limit = max(0, int(recipe.get("single_limit", 0)))
        if total_limit and total_exchanged >= total_limit:
            self._send_system_chat("该兑换项目的总次数已经用完。")
            return
        if personal_limit and personal_exchanged >= personal_limit:
            self._send_system_chat("你本次可兑换的次数已经用完。")
            return

        money_cost = max(0, int(recipe.get("jinbi", 0)))
        coupon_cost = max(0, int(recipe.get("lijin", 0)))
        cash_cost = max(0, int(recipe.get("yuanbao", 0)))
        needs = tuple(
            (int(item_id), max(0, int(quantity)))
            for item_id, quantity in recipe.get("needs", ())
        )
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足，无法兑换。")
            return
        if self.store.state.coupon_money < coupon_cost:
            self._send_system_chat("礼金不足，无法兑换。")
            return
        if self.store.state.cash_money < cash_cost:
            self._send_system_chat("元宝不足，无法兑换。")
            return
        if any(self._inventory_item_quantity(item_id) < quantity for item_id, quantity in needs):
            self._send_system_chat("兑换材料不足。")
            return

        target_id = int(recipe["target_id"])
        target_quantity = max(1, int(recipe["target_quantity"]))
        if not self._has_inventory_capacity([(target_id, target_quantity)]):
            self._send_system_chat("背包空间不足，无法兑换。")
            return

        consumed: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            if (
                self.store.state.money < money_cost
                or self.store.state.coupon_money < coupon_cost
                or self.store.state.cash_money < cash_cost
                or any(
                    self._inventory_item_quantity(item_id) < quantity
                    for item_id, quantity in needs
                )
            ):
                return
            for need_item_id, need_quantity in needs:
                consumed.extend(
                    self._consume_inventory_quantity(need_item_id, need_quantity)
                )
            try:
                item, created = self._add_inventory_item(
                    target_id,
                    target_quantity,
                    can_trade=not bool(recipe["target_bind"]),
                )
            except InventoryCapacityError:
                # Capacity was validated before material consumption while the lock was held.
                raise RuntimeError("exchange capacity invariant failed")
            self.store.state.money -= money_cost
            self.store.state.coupon_money -= coupon_cost
            self.store.state.cash_money -= cash_cost
            count = local_count + 1
            self.store.state.progression.exchange_counts[str(sn)] = count
            self.store.save()

        for consumed_item, removed in consumed:
            if removed:
                self._send_inventory_clear(consumed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(consumed_item, from_drop=0)
        self._send_stats(
            {
                StatType.MONEY: self.store.state.money,
                StatType.CASH_BIND: self.store.state.coupon_money,
            }
        )
        if cash_cost:
            self.handle_cash_money("")
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self.send_original_packet(
            ServerOpcode.EXCHANGE_ACTION,
            struct.pack(
                "<Biii",
                2,
                sn,
                max(0, int(recipe.get("exchange_count", 0))) + count,
                max(0, int(recipe.get("single_exchanged", 0))) + count,
            ),
        )

    @staticmethod
    def _online_reward_week_key() -> str:
        """Return a stable local ISO-week key for persisted online-duration rewards."""
        iso_year, iso_week, _ = date.today().isocalendar()
        return f"{iso_year:04d}-W{iso_week:02d}"

    @staticmethod
    def _online_reward_for_minutes(minutes: int) -> int:
        """Resolve the highest GameData monthly-online tier reached last week."""
        hours = max(0, minutes) / 60
        reward = 0
        for required_hours, coupons in GAME_DATA_CATALOG.monthly_online_rewards():
            if hours >= required_hours:
                reward = max(reward, coupons)
        return reward

    def _refresh_online_reward_week(self) -> None:
        """Roll the persisted counter once when the local ISO week changes."""
        progression = self.store.state.progression
        current_key = self._online_reward_week_key()
        if not progression.online_week_key:
            progression.online_week_key = current_key
            self.store.save()
            return
        if progression.online_week_key == current_key:
            return
        minutes = max(0, progression.online_week_seconds // 60)
        reward = self._online_reward_for_minutes(minutes)
        progression.online_last_week_minutes = minutes
        progression.online_last_week_reward = reward
        progression.online_last_week_claimed = reward <= 0
        progression.online_week_key = current_key
        progression.online_week_seconds = 0
        self.store.save()

    def _tick_online_duration_reward(self, now: float) -> None:
        """Accumulate authoritative in-game time without losing sub-second ticks."""
        self._refresh_online_reward_week()
        elapsed = max(0, int(now - self.last_online_reward_tick))
        if elapsed <= 0:
            return
        self.last_online_reward_tick += elapsed
        with self.store.lock:
            progression = self.store.state.progression
            progression.online_week_seconds += elapsed
            gift_rows = self._first_login_gift_rows()
            if len(progression.first_login_claimed_gifts) < len(gift_rows):
                progression.first_login_online_seconds = min(
                    gift_rows[-1][0],
                    progression.first_login_online_seconds + elapsed,
                )
            self.store.save()
        current_minute = progression.online_week_seconds // 60
        if (
            self.entered_game
            and current_minute != self.last_online_reward_published_minute
        ):
            self.last_online_reward_published_minute = current_minute
            self._send_monthly_online_reward()

    def _first_login_gift_rows(self) -> tuple[tuple[int, int, int], ...]:
        if self.hub is not None:
            rows = self.hub.activity_overrides.get("firstLogin")
            if isinstance(rows, list):
                normalized = tuple(
                    (
                        max(1, self._safe_int(row[0], 1)),
                        self._safe_int(row[1], 0),
                        max(1, self._safe_int(row[2], 1)),
                    )
                    for row in rows
                    if isinstance(row, (list, tuple)) and len(row) >= 3
                    and self._safe_int(row[1], 0) > 0
                )
                if normalized:
                    return normalized
        return self.FIRST_LOGIN_GIFTS

    def _first_login_gift_status(self) -> tuple[int, int, int]:
        """Return the next authored gift and its remaining/total countdown."""
        progression = self.store.state.progression
        gift_rows = self._first_login_gift_rows()
        claimed = set(progression.first_login_claimed_gifts)
        if len(claimed) >= len(gift_rows):
            # An unknown gift index makes Nya remove both first-login gift panes.
            return -1, 0, 0
        next_index = next(
            (index for index in range(len(gift_rows)) if index not in claimed),
            -1,
        )
        total_seconds = gift_rows[next_index][0]
        remaining = max(0, total_seconds - progression.first_login_online_seconds)
        return next_index, remaining, total_seconds

    def _send_first_login_gift_status(self) -> None:
        gift_index, remaining, total = self._first_login_gift_status()
        self.send_text(
            f"{op(ServerOpcode.GIFT_INFO)}:1:{gift_index}:{remaining}:{total}"
        )

    def _claim_first_login_gift(self, requested_index: int) -> None:
        """Grant one matured first-login gift as a bound item and advance the bar."""
        progression = self.store.state.progression
        gift_index, remaining, _ = self._first_login_gift_status()
        if requested_index != gift_index or remaining > 0:
            self._send_first_login_gift_status()
            return
        if gift_index in progression.first_login_claimed_gifts:
            self._send_first_login_gift_status()
            return
        _, item_id, quantity = self._first_login_gift_rows()[gift_index]
        if not self._has_inventory_capacity([(item_id, quantity)]):
            self._send_system_chat("背包空间不足，暂时无法领取在线时长礼物。")
            return
        with self.store.lock:
            item, created = self._add_inventory_item(
                item_id, quantity, can_trade=False
            )
            progression.first_login_claimed_gifts.append(gift_index)
            progression.first_login_claimed_gifts.sort()
            self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_first_login_gift_status()

    def _send_monthly_online_reward(self) -> None:
        """Refresh the native PrizeOnlinePane2 state."""
        progression = self.store.state.progression
        gainable = (
            progression.online_last_week_reward > 0
            and not progression.online_last_week_claimed
        )
        self.send_text(
            f"{op(ServerOpcode.GIFT_INFO)}:4:"
            f"{progression.online_last_week_minutes}:"
            f"{progression.online_last_week_reward}:"
            f"{progression.online_week_seconds // 60}:"
            f"{'true' if gainable else 'false'}"
        )

    def _everyday_gift_status(self) -> tuple[int, int]:
        """Return today's claimed flag and completed day count, resetting broken streaks."""
        progression = self.store.state.progression
        today = date.today()
        claimed = 0
        accumulated = max(0, min(7, progression.everyday_gift_accumulate_days))
        try:
            last_claim = date.fromisoformat(progression.everyday_gift_last_claim_date)
        except ValueError:
            last_claim = None
        if last_claim == today:
            claimed = 1
        elif (
            last_claim is None
            or last_claim.toordinal() != today.toordinal() - 1
            or accumulated >= 7
        ):
            accumulated = 0
        if accumulated != progression.everyday_gift_accumulate_days:
            with self.store.lock:
                progression.everyday_gift_accumulate_days = accumulated
                self.store.save()
        return claimed, accumulated

    def _send_everyday_gift_status(self) -> tuple[int, int]:
        """Refresh the native seven-day check-in pane and return its state."""
        claimed, accumulated = self._everyday_gift_status()
        self.send_text(
            f"{op(ServerOpcode.GIFT_INFO)}:5:{claimed}:{accumulated}"
        )
        return claimed, accumulated

    def _claim_everyday_gift(self) -> None:
        """Atomically grant the next authored daily reward as bound inventory items."""
        claimed, accumulated = self._everyday_gift_status()
        if claimed:
            self._send_everyday_gift_status()
            return
        reward_day = accumulated + 1
        rewards = GAME_DATA_CATALOG.everyday_gift_rewards(reward_day)
        if not rewards:
            self._send_system_chat("每日在线奖励配置缺失，暂时无法领取。")
            return
        if not self._has_inventory_capacity(list(rewards)):
            self._send_system_chat("背包已满，无法领取每日在线奖励。")
            return
        granted: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            for item_id, count in rewards:
                granted.append(
                    self._add_inventory_item(item_id, count, can_trade=False)
                )
            progression = self.store.state.progression
            progression.everyday_gift_last_claim_date = date.today().isoformat()
            progression.everyday_gift_accumulate_days = reward_day
            self.store.save()
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self.send_text(f"{op(ServerOpcode.GIFT_INFO)}:7")
        self._send_everyday_gift_status()

    def _send_weekly_login_gift_status(self) -> None:
        days = self._refresh_weekly_login()
        claimed = set(self.store.state.progression.weekly_login_claimed_days)
        states = "@".join(
            f"{day}&{2 if day in claimed else 1 if days >= day else 0}"
            for day in range(1, 8)
        )
        self.send_text(f"{op(ServerOpcode.GIFT_INFO)}:2:7:{states}:{days}")

    def _claim_weekly_login_gift(self, required_days: int) -> None:
        rewards = self.WEEKLY_LOGIN_GIFTS.get(required_days)
        days = self._refresh_weekly_login()
        progression = self.store.state.progression
        if rewards is None or required_days > days or required_days in progression.weekly_login_claimed_days:
            self._send_weekly_login_gift_status()
            return
        if not self._has_inventory_capacity(list(rewards)):
            self._send_system_chat("背包空间不足，无法领取周登录奖励。")
            return
        granted: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            if required_days in progression.weekly_login_claimed_days:
                return
            for item_id, count in rewards:
                granted.append(self._add_inventory_item(item_id, count, can_trade=False))
            progression.weekly_login_claimed_days.append(required_days)
            progression.weekly_login_claimed_days.sort()
            self.store.save()
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_weekly_login_gift_status()

    def _grant_due_level_gifts(self) -> int:
        """Grant the single authored 5-level growth gift once; return its level."""
        progression = self.store.state.progression
        level = self.LEVEL_GIFT_FIRST_LEVEL
        item_id = self.LEVEL_GIFT_FIRST_ITEM_ID
        if (
            self.character.level < level
            or level in progression.level_gift_claimed_levels
        ):
            return 0
        if not self._has_inventory_capacity([(item_id, 1)]):
            self._send_system_chat("背包空间不足，剩余等级礼包将在下次登录时发放。")
            return 0
        with self.store.lock:
            if level in progression.level_gift_claimed_levels:
                return 0
            item, created = self._add_inventory_item(item_id, 1, can_trade=False)
            progression.level_gift_claimed_levels.append(level)
            progression.level_gift_claimed_levels.sort()
            self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        return level

    def _claim_fixed_gift(self, key: str, rewards: tuple[tuple[int, int], ...]) -> bool:
        """Atomically grant one fixed code/date gift once per save."""
        progression = self.store.state.progression
        is_may7 = key == "may7"
        if is_may7 and progression.may7_gift_claimed:
            return False
        if not is_may7 and key in progression.claimed_activation_gift_codes:
            return False
        if not self._has_inventory_capacity(list(rewards)):
            self._send_system_chat("背包空间不足，无法领取礼包。")
            return False
        granted: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            for item_id, count in rewards:
                granted.append(self._add_inventory_item(item_id, count, can_trade=False))
            if is_may7:
                progression.may7_gift_claimed = True
            else:
                progression.claimed_activation_gift_codes.append(key)
                progression.claimed_activation_gift_codes.sort()
            self.store.save()
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        return True

    def handle_gift_query(self, read_str: str) -> None:
        """Serve native login, weekly, level, online-duration, and daily gift states."""
        fields = self._request_fields(read_str, ClientOpcode.GIFT)
        action = self._safe_int(fields[0], 0) if fields else 0
        if action == 1 and len(fields) > 1:
            self._tick_online_duration_reward(time.monotonic())
            self._claim_first_login_gift(self._safe_int(fields[1], -1))
            return
        if action == 2:
            self._tick_online_duration_reward(time.monotonic())
            self._send_first_login_gift_status()
            return
        if action in {31, 32}:
            if self.entered_game:
                self._tick_online_duration_reward(time.monotonic())
            else:
                self._refresh_online_reward_week()
            progression = self.store.state.progression
            if action == 32 and not progression.online_last_week_claimed:
                reward = max(0, progression.online_last_week_reward)
                with self.store.lock:
                    self.store.state.coupon_money += reward
                    progression.online_last_week_claimed = True
                    self.store.save()
                self._send_stats({StatType.CASH_BIND: self.store.state.coupon_money})
            self._send_monthly_online_reward()
            return
        if action == 42:
            self._claim_everyday_gift()
            return
        if action == 43:
            self._send_everyday_gift_status()
            return
        if action == 11 and len(fields) > 1:
            self._claim_weekly_login_gift(self._safe_int(fields[1], 0))
            return
        if action == 12:
            self._send_weekly_login_gift_status()
            return
        if action == 21:
            last_level = self._grant_due_level_gifts()
            self.send_text(f"{op(ServerOpcode.GIFT_INFO)}:3:{last_level}")
            return
        if action == 41 and len(fields) > 1:
            raw_code = fields[1].strip()
            code = raw_code.upper()
            if self.hub is not None and code in self.hub.redemption_codes:
                self._redeem_code(raw_code)
                return
            legacy_code = code[3:] if code.startswith(("NTS", "NYA")) else code
            rewards = self.ACTIVATION_GIFTS.get(legacy_code)
            if rewards is None:
                self._send_system_chat("激活码无效。")
            elif self._claim_fixed_gift(code, rewards):
                self._send_system_chat("礼包领取成功。")
            else:
                self._send_system_chat("该礼包已经领取。")
            return
        if action == 51:
            # No plaintext activity configuration was captured. Return an empty
            # object so the client clears stale badges without inventing rewards.
            if self.wire_mode == "original":
                self.send_original_packet(
                    ServerOpcode.GIFT_INFO,
                    b"\x06" + build_original_object_buffer({}),
                )
            else:
                self.send_text(f"{op(ServerOpcode.GIFT_INFO)}:6:-")
            return
        if action == 62:
            success = self._claim_fixed_gift("may7", ((11_000_160, 10),))
            self.send_text(f"{op(ServerOpcode.GIFT_INFO)}:62:{1 if success else 0}")

    @staticmethod
    def _czhuodong_item_rows(
        rewards: tuple[tuple[int, int, int], ...],
    ) -> list[dict[str, int]]:
        return [
            {
                "id": item_id,
                "count": count,
                "bind": bind,
                "cash": 0,
                "cashbind": 0,
                "meso": 0,
            }
            for item_id, count, bind in rewards
        ]

    def _grant_czhuodong_rewards(
        self,
        rewards: tuple[tuple[int, int, int], ...],
    ) -> list[tuple[InventoryItem, bool]] | None:
        capacity_rows = [(item_id, count) for item_id, count, _bind in rewards]
        if not self._has_inventory_capacity(capacity_rows):
            self._send_native_server_message("背包空间不足，无法领取活动奖励。", 16)
            return None
        return [
            self._add_inventory_item(item_id, count, can_trade=not bool(bind))
            for item_id, count, bind in rewards
        ]

    def _claim_local_pk_prize(self, prize_index: int) -> None:
        self._refresh_local_pk_daily()
        progression = self.store.state.progression
        prize = GAME_DATA_CATALOG.local_pk_prizes().get(prize_index)
        if prize is None or prize_index in progression.local_pk_claimed_prizes:
            self._send_local_pk_status()
            return
        prize_type, required, rewards = prize
        if not rewards:
            self._send_local_pk_status()
            return
        progress = {
            "join": progression.local_pk_battles,
            "win": progression.local_pk_wins,
            "cwin": progression.local_pk_best_win_streak_today,
        }.get(prize_type, 0)
        reward_list = list(rewards)
        if progress < required or not self._has_inventory_capacity(reward_list):
            self._send_local_pk_status()
            return
        changed_items: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            for item_id, quantity in reward_list:
                changed_items.append(self._add_inventory_item(item_id, quantity))
            progression.local_pk_claimed_prizes.append(prize_index)
            progression.local_pk_claimed_prizes.sort()
            self.store.save()
        for item, created in changed_items:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_local_pk_status()

    def _treasure_candidate_item(
        self, transaction: FudaiTransaction, index: int
    ) -> InventoryItem:
        """Build one treasure preview/gained item carrying its authored profile."""
        item = InventoryItem(item_id=transaction.candidates[index], slot=0, unique_id=0)
        aptitude = (
            transaction.candidate_aptitudes[index]
            if index < len(transaction.candidate_aptitudes)
            else 0
        )
        strength = (
            transaction.candidate_strengths[index]
            if index < len(transaction.candidate_strengths)
            else 0
        )
        if aptitude <= 0 and strength <= 0:
            return item
        definition = (
            GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
        )
        if definition is None:
            return item
        # 预览件也要带基础属性，`strength_value` 才是真的强化加成（同 `_add_inventory_item`）。
        item.base_attr_type = definition.base_attr_type
        item.base_attr_value = definition.base_attr_value
        self._apply_gift_equipment_profile(item, aptitude or 1, strength)
        return item

    def _fudai_candidate_item(
        self, transaction: FudaiTransaction, index: int
    ) -> InventoryItem:
        """Build one preview/reward item from a persisted Fudai candidate."""
        item = InventoryItem(
            item_id=transaction.candidates[index], slot=0, unique_id=0
        )
        if item.item_id in KUN_CHONG_ITEM_IDS:
            aptitude = (
                transaction.candidate_aptitudes[index]
                if index < len(transaction.candidate_aptitudes)
                else 1
            )
            strength = (
                transaction.candidate_strengths[index]
                if index < len(transaction.candidate_strengths)
                else 0
            )
            self._apply_kun_chong_profile(item, aptitude or 1, strength)
        return item

    @staticmethod
    def _defined_rewards(
        rewards: tuple[tuple[int, int], ...],
    ) -> list[tuple[int, int]]:
        """Discard stale captured references that have no item definition."""
        return [
            (item_id, count)
            for item_id, count in rewards
            if count > 0 and GAME_DATA_CATALOG.get_item_definition(item_id) is not None
        ]

    def _claim_next_activity_reward(self) -> None:
        """Grant the next eligible GameData tier exactly once."""
        self._refresh_daily_activity()
        progression = self.store.state.progression
        rewards = GAME_DATA_CATALOG.huoyuedu_rewards()
        next_level = progression.activity_claimed_level + 1
        if not 0 <= next_level < len(rewards):
            self.send_text(
                f"{op(ServerOpcode.HUO_YUE)}:1:"
                f"{progression.activity_claimed_level}"
            )
            return
        reward = rewards[next_level]
        if progression.activity_score < reward["requiredScore"]:
            self.send_text(
                f"{op(ServerOpcode.HUO_YUE)}:1:"
                f"{progression.activity_claimed_level}"
            )
            return
        items = [
            (reward["itemId1"], reward["count1"]),
            (reward["itemId2"], reward["count2"]),
        ]
        items = [(item_id, count) for item_id, count in items if item_id > 0 and count > 0]
        if not self._has_inventory_capacity(items):
            self._send_system_chat("背包空间不足，活跃度奖励暂未领取。")
            return
        gained_items: list[tuple[InventoryItem, bool]] = []
        experience = reward["experienceRate"] * self.character.level ** 3 // 100
        with self.store.lock:
            for item_id, count in items:
                gained_items.append(self._add_inventory_item(item_id, count))
            self.store.state.coupon_money += reward["coupon"]
            progression.activity_claimed_level = next_level
            self.store.save()
        for item, created in gained_items:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        if experience > 0:
            self._grant_experience(experience)
        self._send_stats({StatType.CASH_BIND: self.store.state.coupon_money})
        self.send_text(f"{op(ServerOpcode.HUO_YUE)}:1:{next_level}")

    def _store_hokage_collection_item(self, item_id: int, category: int) -> None:
        catalog = set(
            GAME_DATA_CATALOG.permanent_pet_transform_card_ids
            if category == 1
            else GAME_DATA_CATALOG.permanent_transform_card_ids
        )
        if item_id not in catalog or item_id in self.store.state.transform_card_storage:
            self._send_hokage_collection_info()
            return
        source = next(
            (
                item
                for item in self.store.state.inventory.values()
                if item.slot > 0 and item.item_id == item_id and item.quantity > 0
            ),
            None,
        )
        if source is None:
            self._send_system_chat("背包中没有这张永久变身卡。")
            return
        stored = replace(source, slot=0, quantity=1)
        source.quantity -= 1
        removed = source.quantity == 0
        with self.store.lock:
            if removed:
                del self.store.state.inventory[source.slot]
            self.store.state.transform_card_storage[item_id] = stored
            if item_id not in self.store.state.transform_card_collection:
                self.store.state.transform_card_collection.append(item_id)
                self.store.state.transform_card_collection.sort()
            self.store.save()
        if removed:
            self._send_inventory_clear(source.slot, InventoryType.BAG)
        else:
            self._send_inventory_update(source, from_drop=0)
        self._send_hokage_collection_info()

    def _retrieve_hokage_collection_item(self, item_id: int, category: int) -> None:
        catalog = set(
            GAME_DATA_CATALOG.permanent_pet_transform_card_ids
            if category == 1
            else GAME_DATA_CATALOG.permanent_transform_card_ids
        )
        stored = self.store.state.transform_card_storage.get(item_id)
        if item_id not in catalog or stored is None:
            self._send_hokage_collection_info()
            return
        slot = next(
            (value for value in range(1, self.store.state.bag_capacity + 1) if value not in self.store.state.inventory),
            0,
        )
        if slot == 0:
            self._send_system_chat("背包空间不足，无法取出变身卡。")
            return
        restored = replace(stored, slot=slot)
        with self.store.lock:
            self.store.state.inventory[slot] = restored
            del self.store.state.transform_card_storage[item_id]
            self.store.save()
        self._send_inventory_add(restored, from_drop=0)
        self._send_hokage_collection_info()

    def _claim_hokage_charm_reward(self, reward_id: int) -> None:
        reward = next((row for row in NYA208_CHARM_REWARDS if row[0] == reward_id), None)
        if reward is None:
            return
        _, need_charm, items = reward
        if reward_id in self.store.state.charm_claimed_reward_ids:
            self._send_hokage_charm_info()
            return
        if self._hokage_collection_charm()[2] < need_charm:
            self._send_system_chat("藏品魅力不足，暂时无法领取。")
            self._send_hokage_charm_info()
            return
        rewards = [(item_id, count) for item_id, count, _ in items]
        if not self._has_inventory_capacity(rewards):
            self._send_system_chat("背包空间不足，无法领取魅力奖励。")
            return
        granted: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            if reward_id in self.store.state.charm_claimed_reward_ids:
                return
            for item_id, count, bind in items:
                granted.append(self._add_inventory_item(item_id, count, can_trade=not bool(bind)))
            self.store.state.charm_claimed_reward_ids.append(reward_id)
            self.store.state.charm_claimed_reward_ids.sort()
            self.store.save()
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_hokage_charm_info()

    def _mixin_reward_values(self) -> tuple[int, int]:
        """Return the base card reward scaled by the pending escort level."""
        color = self._mixin_pending_color()
        return self.character.level * 1200 * color, self.character.level * 20 * color

    def _claim_mixin_escort_reward(self) -> None:
        """Settle the selected reward card once and restore normal movement speed."""
        progress = self.store.state.original_quests.get(8100)
        if progress is None or QuestState(progress.state) != QuestState.READY_TO_COMPLETE:
            self._send_native_server_message("请先把护送目标送到终点。", 16)
            return
        multiplier = 2 if self.random.randrange(5) == 0 else 1
        exp = max(0, self._safe_int(progress.progress.get("exp"), 0))
        zq = max(0, self._safe_int(progress.progress.get("zq"), 0))
        with self.store.lock:
            progress.state = int(QuestState.COMPLETED)
            progress.finish_count += 1
            self._add_zq(zq * multiplier)
            self.store.state.progression.stage_progress["护送:品质"] = 1
            self.store.state.progression.stage_progress["护送:刷新次数"] = 0
            self.store.save()
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.MIXIN,
                b"\x04" + struct.pack("<i", multiplier),
            )
        else:
            self.send_text(f"{op(ServerOpcode.MIXIN)}:4:{multiplier}")
        self._grant_experience(exp * multiplier)
        self._send_stats(
            {
                StatType.ZQ: self.character.zq,
                StatType.WALK_SPEED: self._current_walk_speed(),
            }
        )
        self._send_original_quest_lists()
        self._send_npc_quest_status()
        self._advance_activity(5)
        self._send_native_server_message(
            f"护送完成，获得经验 {exp * multiplier}、查克拉精华 {zq * multiplier}。",
            5,
        )

    def _tick_meditation_rewards(self, now: float) -> None:
        """Grant the original periodic sitting rewards and trigger native gain floaters."""
        if not self.healing_active or not self.last_meditation_reward_at:
            return
        config = EDITOR_RUNTIME.entity("balance_rules", "meditation", BALANCE_DEFAULTS["meditation"])
        interval = float(config.get("dualIntervalSeconds" if self.healing_partner_id else "singleIntervalSeconds", 25 if self.healing_partner_id else 30))
        if now - self.last_meditation_reward_at < interval:
            return
        self.last_meditation_reward_at = now
        progression = self.store.state.progression
        experience_multiplier = max(0.0, float(config.get("dualExperienceMultiplier" if self.healing_partner_id else "singleExperienceMultiplier", 1.2 if self.healing_partner_id else 1.0)))
        essence_multiplier = max(0.0, float(config.get("dualEssenceMultiplier" if self.healing_partner_id else "singleEssenceMultiplier", 1.2 if self.healing_partner_id else 1.0)))
        spouse = self._bond_partner_session()
        if (
            self.character.level >= 40
            and spouse is not None
            and self.healing_partner_id == spouse.character.character_id
            and spouse.character.map_id == self.character.map_id
            and spouse.line_id == self.line_id
            and spouse.copy_instance_id == self.copy_instance_id
        ):
            # Nya 2.1.1 skill 3304 grants a further 13% while cultivating together.
            experience_multiplier += 0.13
            essence_multiplier += 0.13
        _, meditation_event = self._active_double_gain()
        event_bonus = 1.0 if meditation_event else 0.0
        if self._has_active_vip():
            experience_multiplier *= 2.0
            essence_multiplier *= 2.0
        experience_item_bonus = self._active_gain_item_rate("exp") / 100.0
        essence_item_bonus = self._active_gain_item_rate("zq") / 100.0
        experience_multiplier += event_bonus + experience_item_bonus
        essence_multiplier += event_bonus + essence_item_bonus
        experience, progression.meditation_experience_remainder = divmod(
            progression.meditation_experience_remainder
            + round(max(2_000, self.character.level * 100 + 2_000) * experience_multiplier),
            self.MEDITATION_REWARD_DIVISOR,
        )
        chakra, progression.meditation_chakra_remainder = divmod(
            progression.meditation_chakra_remainder
            + round(max(400, self.character.level * 8 + 200) * essence_multiplier),
            self.MEDITATION_REWARD_DIVISOR,
        )
        self._grant_experience(experience, apply_item_effect=False)
        xinfa_update: SkillState | None = None
        with self.store.lock:
            self._add_zq(chakra)
            xinfa_id = self._default_xinfa_id()
            xinfa_skill = self.store.state.skills.get(xinfa_id)
            xinfa_definition = GAME_DATA_CATALOG.get_skill_definition(xinfa_id)
            if (
                xinfa_skill is not None
                and xinfa_definition is not None
                and GAME_DATA_CATALOG.is_xinfa_skill(xinfa_id)
                and self._increase_skill_mastery(xinfa_skill, xinfa_definition)
            ):
                xinfa_update = xinfa_skill
            current_zq = self.character.zq
            self.store.save()
        self._send_stats({StatType.ZQ: current_zq})
        if xinfa_update is not None:
            self._send_skill_update(xinfa_update)

    @staticmethod
    def _item_display_name(item_id: int, fallback: str = "所需物品") -> str:
        """Resolve a player-facing item name without exposing its internal template id."""
        definition = GAME_DATA_CATALOG.get_item_definition(int(item_id))
        if definition is None:
            return fallback
        name = str(definition.name or "").strip()
        if not name or name.isdigit():
            return fallback
        if re.fullmatch(
            r"(?i)(?:物品|道具|装备|材料)\s*(?:ID|编号)?\s*[:：#-]?\s*\d+",
            name,
        ):
            return fallback
        return name

    def _rare_reward_announcement(
        self,
        source_name: str,
        reward_name: str,
        quantity: int,
        *,
        source_kind: str,
    ) -> tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]]:
        """Build one screenshot-matched rare-reward line without consuming drop RNG."""
        player_label = f"[{self.line_id}区]{self.character.name}"
        quantity_text = f"{max(1, int(quantity))}个"
        if source_kind == "gift":
            templates = (
                "{player}打开‘{source}’意外获得了{quantity}{reward}，"
                "运气真是太好了！简直是人品大爆发啊！",
                "{player}在开启‘{source}’的时候竟然获得了{quantity}{reward}，"
                "真是太走运了！",
                "{player}开启‘{source}’，居然得到了{quantity}{reward}，"
                "这运气真让人羡慕！",
            )
        else:
            templates = (
                "恭喜{player}击败‘{source}’后意外获得了{quantity}{reward}，"
                "运气真是太好了！",
                "{player}战胜‘{source}’时竟然获得了{quantity}{reward}，"
                "简直是人品大爆发啊！",
                "{player}击败‘{source}’，居然得到了{quantity}{reward}，"
                "真是鸿运当头！",
            )
        variant_key = (
            f"{self.character.character_id}:{source_kind}:{source_name}:"
            f"{reward_name}:{quantity_text}"
        ).encode("utf-8", errors="replace")
        template = templates[zlib.crc32(variant_key) % len(templates)]
        message = template.format(
            player=player_label,
            source=source_name,
            quantity=quantity_text,
            reward=reward_name,
        )
        return (
            message,
            (player_label, quantity_text),
            ((source_name, "#ff5498"), (reward_name, "#ff5498")),
        )

    @staticmethod
    def _settle_client_pve_claim(
        monster: MonsterState,
        claim: tuple[int, bool, bool],
    ) -> PlayerHitResult:
        """Commit the native client's damage/critical/alive result without rerolling it."""
        claimed_damage, critical, client_alive = claim
        old_hp = max(0, int(monster.hp))
        damage = max(0, min(old_hp, int(claimed_damage)))
        if client_alive:
            damage = min(damage, max(0, old_hp - 1))
            monster.hp = max(1, old_hp - damage) if old_hp > 0 else 0
        else:
            monster.hp = 0
        return PlayerHitResult(monster, damage, bool(critical))

    @staticmethod
    def _crime_drop_range(tier: dict[str, Any]) -> tuple[int, int]:
        """Parse GameData's inclusive `2-3` style item-drop range."""
        values = str(tier.get("dropCnt", "0-0")).split("-", 1)
        try:
            minimum = max(0, int(values[0]))
            maximum = max(minimum, int(values[-1]))
        except (TypeError, ValueError):
            return 0, 0
        return minimum, maximum

    def _drop_crime_inventory_items(self, tier: dict[str, Any]) -> list[DropState]:
        """Drop one unit from distinct eligible, unbound, non-quest bag entries."""
        minimum, maximum = self._crime_drop_range(tier)
        if maximum <= 0:
            return []
        inventory = self.store.state.inventory
        eligible = [
            item
            for item in inventory.values()
            if item.slot > 0
            and item.quantity > 0
            and item.can_trade
            and (
                (definition := GAME_DATA_CATALOG.get_item_definition(item.item_id))
                is not None
                and definition.section != "RenWuWuPin"
            )
        ]
        count = min(len(eligible), self.random.randint(minimum, maximum))
        if count <= 0:
            return []
        selected = self.random.sample(eligible, count)
        changed_stacks: list[InventoryItem] = []
        removed_slots: list[int] = []
        drops: list[DropState] = []
        drop_batch_positions: list[tuple[int, int]] = []
        with self.store.lock:
            for index, item in enumerate(selected):
                is_equipment = GAME_DATA_CATALOG.is_equipment_item(item.item_id)
                snapshot = replace(item, slot=0, quantity=1) if is_equipment else None
                item.quantity -= 1
                if item.quantity <= 0:
                    inventory.pop(item.slot, None)
                    removed_slots.append(item.slot)
                else:
                    changed_stacks.append(item)
                object_id = (
                    self.hub.allocate_drop_id(self)
                    if self.hub is not None
                    else self.next_drop_object_id
                )
                if self.hub is None:
                    self.next_drop_object_id += 1
                drop_x, drop_y, drop_foothold = self._next_drop_position(
                    self.x,
                    self.y,
                    self.character.foothold,
                    batch_positions=drop_batch_positions,
                )
                drop = DropState(
                    object_id=object_id,
                    item_id=item.item_id,
                    x=drop_x,
                    y=drop_y,
                    quantity=1,
                    aptitude=item.aptitude,
                    inventory_item=snapshot,
                    foothold=drop_foothold,
                )
                self.drops[object_id] = drop
                drops.append(drop)
            self.store.save()
        for slot in removed_slots:
            self._send_inventory_clear(slot, InventoryType.BAG)
        for item in changed_stacks:
            self._send_inventory_update(item, from_drop=0)
        for drop in drops:
            self._send_drop(drop)
        self._refresh_all_original_quests()
        return drops

    @staticmethod
    def _is_elite_reward_source(
        monster: MonsterState | None,
        definition: MonsterDefinition | None,
    ) -> bool:
        """Classify both random-affix and authored ``【精英】`` reward sources."""
        if monster is None or definition is None:
            return False
        return bool(monster.elite_affixes) or definition.name.startswith("【精英】")

    def _active_gain_item_rate(self, gain_name: str) -> int:
        now = int(time.time())
        return sum(
            self._safe_int(definition.parameters.get("rate"), 0)
            for item_id, expires_at in self.store.state.active_item_effects.items()
            if expires_at > now
            and (definition := GAME_DATA_CATALOG.get_item_definition(item_id)) is not None
            and definition.use_type == "shuangbei"
            and str(definition.parameters.get("name") or "") == gain_name
        )

    def _expire_map_drops(self, now: float | None = None) -> None:
        """Remove abandoned shared-map drops once their five-minute window expires."""
        if self.hub is not None and not self.hub.claim_monster_control(self):
            return
        current = time.monotonic() if now is None else now
        expired_ids: list[int] = []
        released_owner_ids: list[int] = []
        lock = self.hub.lock if self.hub is not None else nullcontext()
        with lock:
            for object_id, drop in tuple(self.drops.items()):
                if drop.persistent or drop.scheduled_event_key:
                    continue
                lifetime = (
                    drop.lifetime_seconds
                    if drop.lifetime_seconds > 0
                    else self.MAP_DROP_LIFETIME_SECONDS
                )
                if current - drop.spawned_at >= lifetime:
                    self.drops.pop(object_id, None)
                    expired_ids.append(object_id)
                    continue
                if (
                    drop.owner_character_id not in (None, 0)
                    and drop.owner_release_at > 0
                    and current >= drop.owner_release_at
                ):
                    drop.owner_character_id = 0
                    drop.owner_release_at = 0.0
                    released_owner_ids.append(object_id)
        for object_id in released_owner_ids:
            self._send_visible(
                f"{op(ServerOpcode.REMOVE_DROP_ITEM_OWNER)}:{object_id}"
            )
        for object_id in expired_ids:
            self._send_visible(
                f"{op(ServerOpcode.REMOVE_ITEM_FROM_MAP)}:"
                f"{op(DropRemoveAnimation.EXPIRE)}:{object_id}:false:0"
            )
        if not expired_ids or any(not drop.persistent for drop in self.drops.values()):
            return
        hidden = (
            GAME_DATA_CATALOG.hidden_copy_config(self.active_copy_id)
            if self.active_copy_id is not None
            else None
        )
        if hidden is not None and self._safe_int(hidden.get("type"), 0) == 101:
            for member in self._active_copy_members():
                member._complete_active_copy()

    def _remove_one_battle_item(self, item_id: int, *, notify: bool = True) -> bool:
        """Remove one globally unique battlefield item from the character bag."""
        with self.store.lock:
            row = next(
                (
                    item
                    for item in self.store.state.inventory.values()
                    if item.item_id == int(item_id) and item.quantity > 0
                ),
                None,
            )
            if row is None:
                return False
            if row.quantity <= 1:
                self.store.state.inventory.pop(row.slot, None)
                removed = True
            else:
                row.quantity -= 1
                removed = False
            self.store.save()
        if notify:
            if removed:
                self._send_inventory_clear(row.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(row, from_drop=0)
        return True

    def _spawn_battle_item_drop(
        self,
        item_id: int,
        *,
        x: int | None = None,
        y: int | None = None,
        foothold: int | None = None,
        include_self: bool = True,
    ) -> DropState:
        """Create one public shared-map drop for an artifact or battlefield key."""
        origin_x = self.x if x is None else int(x)
        origin_y = self.y if y is None else int(y)
        origin_foothold = self.character.foothold if foothold is None else int(foothold)
        drop_x, drop_y, drop_foothold = self._next_drop_position(
            origin_x, origin_y, origin_foothold
        )
        drop = DropState(
            object_id=(
                self.hub.allocate_drop_id(self)
                if self.hub is not None
                else self.next_drop_object_id
            ),
            item_id=int(item_id),
            x=drop_x,
            y=drop_y,
            quantity=1,
            can_trade=False,
            owner_character_id=0,
            foothold=drop_foothold,
        )
        if self.hub is None:
            self.next_drop_object_id += 1
        self.drops[drop.object_id] = drop
        self._send_visible(self._drop_payload(drop), include_self=include_self)
        return drop

    def _release_global_battle_items(self, reason: str) -> None:
        """Drop active key/relic ownership on death, disconnect, or battlefield exit."""
        if self.hub is None:
            return
        character_id = self.character.character_id
        changed_artifact = False
        changed_war = False
        with self.hub.lock:
            artifact = self.hub.artifact_war
            if (
                artifact.holder_id == character_id
                and artifact.held_item_id > 0
                and not artifact.settled
            ):
                item_id = artifact.held_item_id
                if self._remove_one_battle_item(item_id, notify=reason != "disconnect"):
                    drop = self._spawn_battle_item_drop(
                        item_id, include_self=reason != "disconnect"
                    )
                    artifact.ground_drop_id = drop.object_id
                artifact.holder_id = 0
                artifact.holder_name = ""
                artifact.held_item_id = 0
                changed_artifact = True
            for relic in self.hub.war_relics.values():
                if relic.holder_id != character_id:
                    continue
                if self._remove_one_battle_item(relic.item_id, notify=reason != "disconnect"):
                    drop = self._spawn_battle_item_drop(
                        relic.item_id, include_self=reason != "disconnect"
                    )
                    relic.ground_drop_id = drop.object_id
                relic.holder_id = 0
                relic.holder_name = ""
                relic.channel_id = 0
                changed_war = True
        if changed_artifact:
            self.hub.persist_artifact_war()
        if changed_war:
            self.hub.persist_war_relics()

    def _claim_global_battle_drop(self, drop: DropState) -> None:
        """Bind a picked-up shared drop to exactly one authoritative carrier."""
        if self.hub is None:
            return
        changed_artifact = False
        changed_war = False
        with self.hub.lock:
            artifact = self.hub.artifact_war
            if artifact.ground_drop_id == drop.object_id:
                artifact.holder_id = self.character.character_id
                artifact.holder_name = self.character.name
                artifact.held_item_id = drop.item_id
                artifact.ground_drop_id = 0
                changed_artifact = True
            for relic in self.hub.war_relics.values():
                if relic.ground_drop_id != drop.object_id:
                    continue
                relic.holder_id = self.character.character_id
                relic.holder_name = self.character.name
                relic.channel_id = self.war_battle_channel
                relic.ground_drop_id = 0
                changed_war = True
                break
        if changed_artifact:
            self.hub.persist_artifact_war()
            self._broadcast_rare_event(
                f"{self.character.name}\u83b7\u5f97\u4e86\u795e\u5668\u6218\u573a\u552f\u4e00\u4fe1\u7269\uff01",
                highlights=(self.character.name,),
            )
        if changed_war:
            self.hub.persist_war_relics()
            self._broadcast_rare_event(
                f"{self.character.name}\u593a\u5f97\u4e86\u5fcd\u754c\u5927\u6218\u795e\u5668\uff01",
                highlights=(self.character.name,),
            )

    def _send_drop(self, drop: DropState) -> None:
        """Create a map drop in ItemDropInfo.decode2's exact field order."""
        if (
            not drop.is_money
            and GAME_DATA_CATALOG.is_equipment_item(drop.item_id)
        ):
            drop.aptitude = min(4, max(1, int(drop.aptitude)))
        now = time.monotonic()
        if not drop.persistent:
            if drop.owner_character_id is None:
                drop.owner_character_id = self.character.character_id
            if drop.owner_release_at <= 0:
                drop.owner_release_at = (
                    now + self.DERIVED_DROP_OWNER_PROTECTION_SECONDS
                )
            if drop.lifetime_seconds <= 0:
                drop.lifetime_seconds = self.DERIVED_DROP_LIFETIME_SECONDS
        # The first drop in a normal kill remains immediate.  Subsequent drops
        # in the same short burst (including an AOE kill's drops) are retained
        # in ``self.drops`` but published by the runtime ticker in bounded
        # batches.  This preserves pickup authority and rewards while avoiding
        # a single Flash frame containing dozens of object-create packets.
        if self.pending_drop_publications or now < self.drop_publication_burst_until:
            if drop.object_id not in self.pending_drop_publications:
                self.pending_drop_publications.append(drop.object_id)
        else:
            self._send_visible(self._drop_payload(drop))
        self.drop_publication_burst_until = now + 0.12

    def _flush_pending_drop_publications(self) -> None:
        """Publish a bounded number of queued drops and skip picked/expired ones."""
        published = 0
        while (
            self.pending_drop_publications
            and published < DROP_PUBLICATION_BATCH_SIZE
        ):
            object_id = self.pending_drop_publications.popleft()
            drop = self.drops.get(object_id)
            if drop is None:
                continue
            self._send_visible(self._drop_payload(drop))
            published += 1
        if not self.pending_drop_publications:
            self.drop_publication_burst_until = 0.0

    def _next_drop_position(
        self,
        origin_x: int,
        origin_y: int,
        foothold_id: int = 0,
        *,
        batch_positions: list[tuple[int, int]] | None = None,
    ) -> tuple[int, int, int]:
        """Reserve a visible slot on the nearest walkable floor.

        A supplied batch contains only drops from the same defeated unit, so
        that unit's rewards form one alternating row. Existing drops from other
        units are intentionally ignored and may occupy the same coordinates.
        Callers without a unit batch keep the global non-overlap behavior used
        by persistent event and battlefield objects.
        """
        used_positions = (
            tuple(batch_positions)
            if batch_positions is not None
            else tuple((drop.x, drop.y) for drop in self.drops.values())
        )
        floors: list[FootholdState] = []
        if self.current_map is not None:
            requested = self.current_map.footholds.get(foothold_id)
            below = self.current_map.foothold_below(origin_x, origin_y)
            for floor in (requested, below):
                if floor is not None and floor not in floors:
                    floors.append(floor)
            nearby = sorted(
                self.current_map.footholds.values(),
                key=lambda floor: abs(floor.y_at(max(floor.left, min(floor.right, origin_x))) - origin_y),
            )
            for floor in nearby:
                if floor.x1 != floor.x2 and floor not in floors:
                    floors.append(floor)

        def free(candidate_x: int, candidate_y: int) -> bool:
            return all(
                abs(candidate_x - drop_x) >= 30 or abs(candidate_y - drop_y) >= 24
                for drop_x, drop_y in used_positions
            )

        def reserve(candidate_x: int, candidate_y: int, candidate_foothold: int) -> tuple[int, int, int]:
            if batch_positions is not None:
                batch_positions.append((candidate_x, candidate_y))
            return candidate_x, candidate_y, candidate_foothold

        for floor in floors:
            center_x = max(floor.left, min(floor.right, int(origin_x)))
            width = max(1, floor.right - floor.left)
            slots = min(96, max(1, width // 30 + 1))
            for index in range(slots):
                if index == 0:
                    offset = 0
                else:
                    distance = ((index + 1) // 2) * 30
                    offset = -distance if index % 2 else distance
                candidate_x = max(floor.left, min(floor.right, center_x + offset))
                candidate_y = round(floor.y_at(candidate_x))
                if free(candidate_x, candidate_y):
                    return reserve(candidate_x, candidate_y, floor.foothold_id)

        # There is no walkable floor (or every nearby floor is saturated). Keep
        # the position deterministic but never reuse an occupied coordinate.
        step = 30 * (len(used_positions) + 1)
        for direction in (1, -1, 2, -2, 3, -3):
            candidate_x = int(origin_x + direction * step)
            if free(candidate_x, int(origin_y)):
                return reserve(candidate_x, int(origin_y), int(foothold_id))
        return reserve(int(origin_x + step), int(origin_y), int(foothold_id))

    def _drop_payload(self, drop: DropState) -> str:
        """Encode one retained world drop without broadcasting it twice."""
        owner_character_id = (
            self.character.character_id
            if drop.owner_character_id is None
            else drop.owner_character_id
        )
        return (
            f"{op(ServerOpcode.DROP_ITEM_FROM_MAPOBJECT)}:{drop.object_id}:"
            f"{'true' if drop.is_money else 'false'}:{drop.item_id}:"
            f"{'true' if drop.touch_up else 'false'}:"
            f"{drop.aptitude if not drop.is_money else 0}:"
            f"{owner_character_id}:{drop.x}:{drop.y}:{drop.x}:{drop.y}:"
            f"{drop.drop_mode}:{drop.foothold}"
        )

    def handle_item_pickup(self, read_str: str) -> None:
        """Move a known map drop into an existing stack or the first free bag slot."""
        fields = self._request_fields(read_str, ClientOpcode.ITEM_PICKUP)
        if not fields:
            return
        object_id = self._safe_int(fields[0], -1)
        drop = self.drops.get(object_id)
        if drop is None:
            return
        if drop.persistent:
            return
        now = time.monotonic()
        if (
            drop.owner_character_id not in (None, 0, self.character.character_id)
            and drop.owner_release_at > now
        ):
            self._send_system_chat("该掉落仍在归属保护时间内。")
            return
        self.drops.pop(object_id, None)
        if drop.is_money:
            with self.store.lock:
                self.store.state.money += drop.item_id
                self.store.save()
            self._send_stats({StatType.MONEY: self.store.state.money})
        else:
            definition = GAME_DATA_CATALOG.get_item_definition(drop.item_id)
            if drop.touch_up and definition is not None and definition.use_type == "zhenqi":
                amount = max(1, self._safe_int(definition.parameters.get("capacity"), 1))
                with self.store.lock:
                    self._add_zq(amount)
                    self.store.save()
                self._send_stats({StatType.ZQ: self.character.zq})
                self._send_visible(
                    f"{op(ServerOpcode.REMOVE_ITEM_FROM_MAP)}:"
                    f"{op(DropRemoveAnimation.PICKUP)}:{drop.object_id}:false:"
                    f"{self.character.character_id}"
                )
                return
            if definition is not None and definition.use_type == "zidong":
                with self.store.lock:
                    previous_hp = self.character.hp
                    previous_mp = self.character.mp
                    self.character.hp = min(
                        self._current_max_hp(),
                        self.character.hp + definition.hp_restore * drop.quantity,
                    )
                    self.character.mp = min(
                        self._current_max_mp(),
                        self.character.mp + definition.mp_restore * drop.quantity,
                    )
                    self.store.save()
                updates: dict[StatType, int] = {}
                if self.character.hp != previous_hp:
                    updates[StatType.HP] = self.character.hp
                if self.character.mp != previous_mp:
                    updates[StatType.MP] = self.character.mp
                if updates:
                    self._send_stats(updates)
                self._send_visible(
                    f"{op(ServerOpcode.REMOVE_ITEM_FROM_MAP)}:"
                    f"{op(DropRemoveAnimation.PICKUP)}:{drop.object_id}:false:"
                    f"{self.character.character_id}"
                )
                return
            with self.store.lock:
                if not self._has_inventory_capacity([(drop.item_id, drop.quantity)]):
                    self.drops[object_id] = drop
                    self._send_system_chat("背包已满，无法拾取。")
                    return
                if drop.inventory_item is not None:
                    slot = next(
                        (
                            value
                            for value in range(1, self.store.state.bag_capacity + 1)
                            if value not in self.store.state.inventory
                        ),
                        0,
                    )
                    if slot == 0:
                        self.drops[object_id] = drop
                        return
                    item = replace(drop.inventory_item, slot=slot)
                    self.store.state.inventory[slot] = item
                    created = True
                else:
                    item, created = self._add_inventory_item(
                        drop.item_id,
                        drop.quantity,
                        can_trade=drop.can_trade,
                    )
                if (
                    drop.inventory_item is None
                    and created
                    and GAME_DATA_CATALOG.is_equipment_item(drop.item_id)
                ):
                    item.aptitude = min(4, max(1, drop.aptitude))
                    # A picked-up badge keeps its tail aptitude, not the ground clamp.
                    self._apply_badge_aptitude(item)
                    equipment = GAME_DATA_CATALOG.get_equipment_definition(drop.item_id)
                    if equipment is not None and equipment.position != EquipmentPosition.TRANSFORM:
                        item.plus_attributes = self._generate_plus_attributes(
                            item,
                            equipment,
                            equipment_plus_attribute_count(item.aptitude, self.random),
                        )
                self.store.save()
            if created:
                if GAME_DATA_CATALOG.is_equipment_item(item.item_id):
                    self.pending_equipment_pickups.add(item.unique_id)
                self._send_inventory_add(item, from_drop=1)
            else:
                self._send_inventory_update(item, from_drop=1)
            self._refresh_all_original_quests()
            self._claim_global_battle_drop(drop)
        self._send_visible(
            f"{op(ServerOpcode.REMOVE_ITEM_FROM_MAP)}:{op(DropRemoveAnimation.PICKUP)}:"
            f"{drop.object_id}:false:{self.character.character_id}"
        )
        hidden = (
            GAME_DATA_CATALOG.hidden_copy_config(self.active_copy_id)
            if self.active_copy_id is not None
            else None
        )
        if (
            hidden is not None
            and self._safe_int(hidden.get("type"), 0) == 101
            and not any(not value.persistent for value in self.drops.values())
        ):
            for member in self._active_copy_members():
                member._complete_active_copy()

    @staticmethod
    def _items_can_stack(first: InventoryItem, second: InventoryItem) -> bool:
        """Keep bound and unbound instances in separate stacks in every container."""
        return (
            first.item_id == second.item_id
            and first.can_trade == second.can_trade
            and not GAME_DATA_CATALOG.is_equipment_item(first.item_id)
        )

    @staticmethod
    def _item_can_leave_owner(item: InventoryItem | None) -> bool:
        """Return whether an item may cross character ownership boundaries."""
        if item is None or item.slot <= 0 or item.quantity <= 0 or not item.can_trade:
            return False
        definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
        return definition is None or definition.section != "RenWuWuPin"

    def _bind_item_instance(self, item: InventoryItem) -> bool:
        """Persist one irreversible instance bind and report whether it changed."""
        if not item.can_trade or item.item_id in GAME_DATA_CATALOG.never_bind_item_ids():
            return False
        item.can_trade = False
        return True

    def _add_inventory_item(
        self,
        item_id: int,
        quantity: int,
        *,
        can_trade: bool | None = None,
    ) -> tuple[InventoryItem, bool]:
        """Add an item without stacking equipment and report whether a slot was created."""
        inventory = self.store.state.inventory
        definition = GAME_DATA_CATALOG.get_item_definition(item_id)
        stack_limit = _item_stack_limit(item_id)
        # Native ItemCodec serializes quantity as an unsigned short. Clamp
        # malformed/replayed requests before they can poison the save or socket.
        quantity = max(1, _safe_item_quantity(item_id, quantity))
        if can_trade is None:
            can_trade = item_id not in GAME_DATA_CATALOG.bind_item_ids()
        if item_id in GAME_DATA_CATALOG.never_bind_item_ids():
            can_trade = True
        equipment = (
            GAME_DATA_CATALOG.get_equipment_definition(item_id)
            or GAME_DATA_CATALOG.get_pet_equipment_definition(item_id)
        )
        if equipment is None:
            for item in inventory.values():
                if (
                    item.slot > 0
                    and self._items_can_stack(
                        item,
                        InventoryItem(item_id=item_id, slot=0, can_trade=can_trade),
                    )
                    and _safe_item_quantity(item.item_id, item.quantity) + quantity
                    <= stack_limit
                ):
                    item.quantity = _safe_item_quantity(item.item_id, item.quantity) + quantity
                    return item, False
        slot = next(
            (slot for slot in range(1, self.store.state.bag_capacity + 1) if slot not in inventory),
            0,
        )
        if slot == 0:
            raise InventoryCapacityError("character bag is full")
        item = InventoryItem(
            item_id=item_id,
            slot=slot,
            quantity=quantity,
            unique_id=int(time.time_ns() % 9_000_000_000),
            can_trade=can_trade,
        )
        if equipment is not None:
            # New equipment starts with the original stage base value and durability.
            item.base_attr_type = equipment.base_attr_type
            item.base_attr_value = equipment.base_attr_value
            item.max_endure = equipment.max_endure
            item.endure = equipment.max_endure
            if equipment.type_name == "RenJu":
                item.plus_attributes = [
                    [int(attribute_type), int(value)]
                    for attribute_type, value in equipment.additional_attributes
                ]
            elif equipment.position == EquipmentPosition.BADGE:
                item.plus_attributes = [
                    [int(attribute_type), int(value)]
                    for attribute_type, value in equipment.additional_attributes
                ]
            if equipment.position == EquipmentPosition.TRANSFORM:
                apply_nya208_transform_card_profile(item)
                if item_id not in self.store.state.transform_card_collection:
                    self.store.state.transform_card_collection.append(item_id)
                    self.store.state.transform_card_collection.sort()
            if equipment.position == EquipmentPosition.BADGE:
                # Badge aptitude is pinned to the tail count, never the dataclass default.
                self._apply_badge_aptitude(item)
        inventory[slot] = item
        if GAME_DATA_CATALOG.is_equipment_item(item_id):
            self.pending_equipment_pickups.add(item.unique_id)
        return item, True

    def _normalize_item_binding(self) -> None:
        """Apply GameData's acquisition binding policy to existing item instances."""
        bind_ids = GAME_DATA_CATALOG.bind_item_ids()
        never_bind_ids = GAME_DATA_CATALOG.never_bind_item_ids()
        changed = False
        with self.store.lock:
            for item in (
                *self.store.state.inventory.values(),
                *self.store.state.storage.values(),
                *self.store.state.transform_card_storage.values(),
            ):
                if item.item_id in bind_ids:
                    expected = False
                elif item.item_id in never_bind_ids:
                    expected = True
                else:
                    # Ordinary items may be bound later by the player. Preserve
                    # that persisted instance state across login normalization.
                    continue
                if item.can_trade != expected:
                    item.can_trade = expected
                    changed = True
            if changed:
                self.store.save()

    def handle_item_move(self, read_str: str) -> None:
        """Drop a requested quantity or swap validated bag/equipment positions."""
        fields = self._request_fields(read_str, ClientOpcode.ITEM_MOVE)
        if len(fields) < 3:
            return
        source = self._safe_int(fields[1], 0)
        destination = self._safe_int(fields[2], 0)
        if source == 0:
            return
        if destination == 0:
            if source < 0:
                with self.store.lock:
                    if source not in self.store.state.inventory:
                        return
                    destination = next(
                        (
                            slot
                            for slot in range(1, self.store.state.bag_capacity + 1)
                            if slot not in self.store.state.inventory
                        ),
                        0,
                    )
                if destination == 0:
                    self._send_system_chat(
                        "\u80cc\u5305\u5df2\u6ee1\uff0c\u65e0\u6cd5\u5378\u4e0b\u88c5\u5907\u3002"
                    )
                    return
            else:
                quantity = self._safe_int(fields[3], 0) if len(fields) > 3 else 0
                self._discard_inventory_item(source, quantity)
                return
        if source == destination:
            return
        newly_bound: list[InventoryItem] = []
        with self.store.lock:
            inventory = self.store.state.inventory
            source_item = inventory.get(source)
            if source_item is None:
                return
            destination_item = inventory.get(destination)
            if destination < 0 and not self._can_equip(source_item, destination):
                return
            if source < 0 and destination_item is not None and not self._can_equip(
                destination_item, source
            ):
                return
            equip_candidates = (
                (source_item, destination),
                (destination_item, source),
            )
            for candidate, target_slot in equip_candidates:
                if (
                    candidate is not None
                    and target_slot < 0
                    and self._binds_when_equipped(
                        candidate,
                        character_equipment=True,
                    )
                ):
                    self._bind_item_instance(candidate)
                    newly_bound.append(candidate)
            source_item = inventory.pop(source, None)
            destination_item = inventory.pop(destination, None)
            # source_item was checked above while the inventory was still intact.
            assert source_item is not None
            source_item.slot = destination
            inventory[destination] = source_item
            if destination_item is not None:
                destination_item.slot = source
                inventory[source] = destination_item
            self.store.save()
        moved_section = self._inventory_item_section(source_item)
        displaced_section = self._inventory_item_section(destination_item)
        special_sections = {"ShenQi", "HunJie", "LingQi", "RenJu"}
        if moved_section in special_sections or displaced_section in special_sections:
            self._send_special_equipment_move(
                source,
                destination,
                source_item,
                destination_item,
                moved_section,
                displaced_section,
            )
        else:
            equip_indicator = 3 if source < 0 or destination < 0 else 0
            self.send_text(
                f"{op(ServerOpcode.MODIFY_INVENTORY_ITEM)}:{op(InventoryUpdateFlag.MOVE)}:"
                f"{source}:{destination}:{equip_indicator}"
            )
        self._clamp_resources_after_equipment_change()
        if source < 0 or destination < 0:
            # MOVE rebuilds Flash's equipment attributes. Follow it with the
            # authoritative base values so dependent panels refresh in the same tick.
            self._send_all_stats()
            affected_skill_ids = self._skill_gem_ids(
                source_item
            ) | self._skill_gem_ids(destination_item)
            if affected_skill_ids:
                self._refresh_skill_gem_levels(affected_skill_ids)
        if source < 0 or destination < 0:
            self._send_character_look()
        if (
            source
            in {
                op(EquipmentPosition.NINJA_TOOL_SWORD),
                op(EquipmentPosition.NINJA_TOOL_MIRROR),
            }
            or destination
            in {
                op(EquipmentPosition.NINJA_TOOL_SWORD),
                op(EquipmentPosition.NINJA_TOOL_MIRROR),
            }
            or moved_section == "ShenQi"
            or displaced_section == "ShenQi"
        ):
            self._send_shenqi_status()
        for item in newly_bound:
            section = self._inventory_item_section(item)
            self._send_inventory_clear(
                item.slot,
                self._inventory_type_for_position(section, item.slot),
            )
            self._send_inventory_add(item, from_drop=0)
        if newly_bound:
            self._send_character_notice("装备成功，物品已绑定。")
        equipped_positions = {op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS}
        if source in equipped_positions or destination in equipped_positions:
            self._send_equipped_kun_chong()

    @staticmethod
    def _inventory_item_section(item: InventoryItem | None) -> str:
        """Return the GameData family used to route one inventory update."""
        if item is None:
            return ""
        definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
        return definition.section if definition is not None else ""

    def handle_item_split(self, read_str: str) -> None:
        """Split part of a stack into the first free original bag slot."""
        fields = self._request_fields(read_str, ClientOpcode.ITEM_SPLIT)
        if len(fields) < 2:
            return
        source_slot = self._safe_int(fields[0], 0)
        split_count = self._safe_int(fields[1], 0)
        with self.store.lock:
            inventory = self.store.state.inventory
            source = inventory.get(source_slot)
            if source is None or source_slot <= 0 or split_count <= 0 or split_count >= source.quantity:
                return
            destination = next(
                (slot for slot in range(1, self.store.state.bag_capacity + 1) if slot not in inventory),
                0,
            )
            if destination == 0:
                self._send_system_chat("背包已满，无法拆分。")
                return
            source.quantity -= split_count
            split_item = replace(
                source,
                slot=destination,
                quantity=split_count,
                unique_id=int(time.time_ns() % 9_000_000_000),
            )
            inventory[destination] = split_item
            self.store.save()
        self._send_inventory_update(source, from_drop=0)
        self._send_inventory_add(split_item, from_drop=0)

    def handle_item_sort(self, read_str: str) -> None:
        """Merge stackable duplicates and compact the character bag in stable item order."""
        fields = self._request_fields(read_str, ClientOpcode.ITEM_SORT)
        container = self._safe_int(fields[0], op(InventorySortContainer.BAG)) if fields else 0
        if container == op(InventorySortContainer.STORAGE):
            self._sort_storage_items()
            return
        if container != op(InventorySortContainer.BAG):
            return
        with self.store.lock:
            inventory = self.store.state.inventory
            original_slots = {
                id(item): slot for slot, item in inventory.items() if slot > 0
            }
            ordered = sorted(
                (item for item in inventory.values() if item.slot > 0),
                key=lambda item: (item.item_id, not item.can_trade, item.unique_id),
            )
            compacted: list[InventoryItem] = []
            merged_items: list[InventoryItem] = []
            changed_quantities: set[int] = set()
            for item in ordered:
                is_stackable = not GAME_DATA_CATALOG.is_equipment_item(item.item_id)
                original_quantity = item.quantity
                remaining = _safe_item_quantity(item.item_id, original_quantity)
                if is_stackable and remaining > 0:
                    stack_limit = _item_stack_limit(item.item_id)
                    for target in compacted:
                        if (
                            target.item_id != item.item_id
                            or target.can_trade != item.can_trade
                            or _safe_item_quantity(target.item_id, target.quantity)
                            >= stack_limit
                        ):
                            continue
                        room = stack_limit - _safe_item_quantity(
                            target.item_id, target.quantity
                        )
                        added = min(remaining, room)
                        if added <= 0:
                            continue
                        target.quantity = _safe_item_quantity(
                            target.item_id, target.quantity
                        ) + added
                        remaining -= added
                        changed_quantities.add(id(target))
                        if remaining == 0:
                            break
                if remaining > 0:
                    item.quantity = remaining
                    if item.quantity != original_quantity:
                        changed_quantities.add(id(item))
                    compacted.append(item)
                else:
                    merged_items.append(item)

            # Build the same swap sequence the Flash inventory manager will execute. Clear
            # merged-away stacks first, then move surviving instances into compacted slots.
            simulated_slots = {
                slot: item
                for slot, item in inventory.items()
                if slot > 0 and item not in merged_items
            }
            move_packets: list[tuple[int, int]] = []
            for target_slot, desired_item in enumerate(compacted, start=1):
                source_slot = next(
                    slot for slot, item in simulated_slots.items() if item is desired_item
                )
                if source_slot == target_slot:
                    continue
                displaced = simulated_slots.pop(target_slot, None)
                simulated_slots[target_slot] = simulated_slots.pop(source_slot)
                if displaced is not None:
                    simulated_slots[source_slot] = displaced
                move_packets.append((source_slot, target_slot))

            equipped = {slot: item for slot, item in inventory.items() if slot < 0}
            inventory.clear()
            inventory.update(equipped)
            for slot, item in enumerate(compacted, start=1):
                item.slot = slot
                inventory[slot] = item
            self.store.save()
        for item in merged_items:
            self._send_inventory_clear(original_slots[id(item)], InventoryType.BAG)
        for source_slot, target_slot in move_packets:
            self.send_text(
                f"{op(ServerOpcode.MODIFY_INVENTORY_ITEM)}:{op(InventoryUpdateFlag.MOVE)}:"
                f"{source_slot}:{target_slot}:0"
            )
        for item in compacted:
            if id(item) in changed_quantities:
                self._send_inventory_update(item, from_drop=0)

    def _sort_storage_items(self) -> None:
        """Merge and compact public-storage contents, then refresh its native list."""
        with self.store.lock:
            ordered = sorted(
                self.store.state.storage.values(),
                key=lambda item: (item.item_id, not item.can_trade, item.unique_id),
            )
            compacted: list[InventoryItem] = []
            for item in ordered:
                remaining = _safe_item_quantity(item.item_id, item.quantity)
                if (
                    not GAME_DATA_CATALOG.is_equipment_item(item.item_id)
                    and remaining > 0
                ):
                    stack_limit = _item_stack_limit(item.item_id)
                    for target in compacted:
                        if (
                            target.item_id != item.item_id
                            or target.can_trade != item.can_trade
                            or target.quantity >= stack_limit
                        ):
                            continue
                        added = min(remaining, stack_limit - target.quantity)
                        target.quantity += added
                        remaining -= added
                        if remaining == 0:
                            break
                if remaining > 0:
                    item.quantity = remaining
                    compacted.append(item)
            self.store.state.storage.clear()
            for slot, item in enumerate(compacted, start=1):
                item.slot = slot
                self.store.state.storage[slot] = item
            self.store.save()
        self._send_storage_positions()

    def _active_item_parameter(self, name: str, *, effect_type: str = "shuxing") -> int:
        """Sum one parameter from currently active, persisted item effects."""
        now = int(time.time())
        total = 0
        for item_id, expires_at in self.store.state.active_item_effects.items():
            if expires_at <= now:
                continue
            definition = GAME_DATA_CATALOG.get_item_definition(item_id)
            if definition is None or definition.use_type not in {effect_type, "bianshen"}:
                continue
            total += self._safe_int(definition.parameters.get(name), 0)
        return total

    def _apply_active_item_rate(
        self,
        value: int,
        rate_name: str,
        flat_name: str | None = None,
    ) -> int:
        """Apply original percentage and optional flat timed-item modifiers."""
        rate = self._active_item_parameter(rate_name)
        flat = self._active_item_parameter(flat_name) if flat_name else 0
        return max(1, round(value * (100 + rate) / 100) + flat)

    @staticmethod
    def _merge_growth_attributes(
        destination: dict[CultivationAttribute, int],
        source: dict[str, int],
    ) -> None:
        """Merge named GameData values into the enum-keyed derived-stat accumulator."""
        by_name = {attribute.value: attribute for attribute in CultivationAttribute}
        for raw_name, value in source.items():
            attribute = by_name.get(raw_name)
            if attribute is not None:
                destination[attribute] += max(0, value)

    @staticmethod
    def _timed_item_effect_seconds(definition: ItemDefinition) -> int:
        """Read an item's authored duration, using one minute only for malformed data."""
        return max(1, FakeFlashSession._safe_int(definition.parameters.get("interval"), 60))

    def _send_active_item_effects(self) -> None:
        """Restore valid timed icons and discard expired or misclassified material effects."""
        now = int(time.time())
        expired = [
            item_id
            for item_id, expires_at in self.store.state.active_item_effects.items()
            if expires_at <= now
            or (
                (definition := GAME_DATA_CATALOG.get_item_definition(item_id)) is None
                or definition.use_type.lower()
                not in {"shuxing", "shuangbei", "bianshen"}
            )
        ]
        if expired:
            with self.store.lock:
                for item_id in expired:
                    self.store.state.active_item_effects.pop(item_id, None)
                self.store.save()
        for item_id, expires_at in sorted(self.store.state.active_item_effects.items()):
            definition = GAME_DATA_CATALOG.get_item_definition(item_id)
            if definition is None:
                continue
            self._send_timed_item_effect_state(
                definition,
                max(1, expires_at - now),
                self._timed_item_effect_seconds(definition),
            )

    @staticmethod
    def _double_reward_effect_type(definition: ItemDefinition) -> int:
        """Map GameData reward names to the original SHUANGBEI type byte."""
        return {"exp": 0, "zq": 1, "petexp": 2}.get(
            str(definition.parameters.get("name") or "").lower(),
            0,
        )

    def _send_timed_item_effect_state(
        self,
        definition: ItemDefinition,
        remaining: int,
        total: int,
    ) -> None:
        """Send attribute and double-reward effects with their distinct packet contracts."""
        if definition.use_type == "shuangbei":
            effect_type = self._double_reward_effect_type(definition)
            rate = max(-128, min(127, self._safe_int(definition.parameters.get("rate"), 0)))
            self.send_text(
                f"{op(ServerOpcode.DOUBLE_REWARD)}:{effect_type}:{rate}:"
                f"{definition.item_id}:{remaining}:{total}"
            )
            return
        self.send_text(
            f"{op(ServerOpcode.ATTRIBUTE_ITEM_EFFECT)}:{definition.item_id}:"
            f"{remaining}:{total}"
        )

    def _refresh_active_item_effects(self) -> None:
        """Remove expired item effects and immediately restore unmodified live stats."""
        now = int(time.time())
        expired = [
            item_id
            for item_id, expires_at in self.store.state.active_item_effects.items()
            if expires_at <= now
            or (
                (definition := GAME_DATA_CATALOG.get_item_definition(item_id)) is None
                or definition.use_type.lower()
                not in {"shuxing", "shuangbei", "bianshen"}
            )
        ]
        if not expired:
            return
        with self.store.lock:
            for item_id in expired:
                self.store.state.active_item_effects.pop(item_id, None)
            self.store.save()
        for item_id in expired:
            definition = GAME_DATA_CATALOG.get_item_definition(item_id)
            if definition is not None:
                self._send_timed_item_effect_state(
                    definition,
                    0,
                    self._timed_item_effect_seconds(definition),
                )
        if self.entered_game:
            self._send_all_stats()

    def _use_timed_item_effect(
        self,
        slot: int,
        definition: ItemDefinition,
        consume_count: int = 1,
    ) -> None:
        """Consume the requested stack amount and accumulate its authored duration."""
        duration = self._timed_item_effect_seconds(definition)
        now = int(time.time())
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if (
                item is None
                or item.item_id != definition.item_id
                or item.quantity <= 0
            ):
                return
            used = min(max(1, consume_count), item.quantity)
            item.quantity -= used
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            current_expiry = self.store.state.active_item_effects.get(definition.item_id, now)
            expires_at = max(now, current_expiry) + duration * used
            self.store.state.active_item_effects[definition.item_id] = expires_at
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_timed_item_effect_state(
            definition,
            expires_at - now,
            duration * used,
        )
        if definition.use_type in {"shuxing", "bianshen"}:
            self._send_all_stats()
        if definition.use_type == "bianshen":
            self._send_character_look()

    def _use_auto_consume_item(
        self,
        slot: int,
        definition: ItemDefinition,
        consume_count: int,
    ) -> None:
        """Load life/chakra elixirs into the original persistent capacity Buff."""
        unit_capacity = max(definition.hp_restore, definition.mp_restore)
        if unit_capacity <= 0:
            return
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if (
                item is None
                or item.item_id != definition.item_id
                or item.quantity <= 0
            ):
                return
            used = min(max(1, consume_count), item.quantity)
            item.quantity -= used
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            effect = self.store.state.auto_consume_effects.setdefault(
                definition.item_id,
                {"remaining": 0, "total": 0},
            )
            previous_remaining = max(0, self._safe_int(effect.get("remaining"), 0))
            added = unit_capacity * used
            remaining = min(2_147_483_647, previous_remaining + added)
            effect["remaining"] = remaining
            effect["total"] = remaining
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_auto_consume_effect_state(definition.item_id, remaining, remaining)

    def _consume_parameter_item(
        self, slot: int, definition: ItemDefinition
    ) -> tuple[InventoryItem | None, bool]:
        consumed, removed = self._consume_bag_slot(slot, definition.item_id)
        if consumed is None:
            return None, False
        self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed, from_drop=0)
        return consumed, removed

    def _authored_gift_reward_rows(
        self, definition: ItemDefinition
    ) -> list[dict[str, int]]:
        """Return common and current-job gift rows without discarding bind metadata."""
        raw_items = definition.parameters.get("items")
        if not isinstance(raw_items, dict):
            return []
        job_group = str((max(0, int(self.character.job)) // 100) * 100)
        groups = [("0", raw_items.get("0"))]
        if job_group != "0":
            groups.append((job_group, raw_items.get(job_group)))
        rewards: list[dict[str, int]] = []
        for group_name, group in groups:
            if not isinstance(group, dict):
                continue
            # AVM2 enumerates integer-like object keys numerically. Captured JSON
            # preserves wire insertion order instead, so following dict order can
            # map a displayed choice (for example Hinata) to a different reward.
            ordered_keys = sorted(
                group,
                key=lambda key: (
                    0,
                    self._safe_int(key, 0),
                )
                if str(key).lstrip("-").isdigit()
                else (1, str(key)),
            )
            for reward_key in ordered_keys:
                raw_reward = group[reward_key]
                if not isinstance(raw_reward, dict):
                    continue
                item_id = self._safe_int(raw_reward.get("id"), 0)
                quantity = self._safe_int(raw_reward.get("count"), 1)
                if item_id <= 0 or quantity <= 0:
                    continue
                rewards.append(
                    {
                        "item_id": item_id,
                        "quantity": quantity,
                        "weight": max(0, self._safe_int(raw_reward.get("weight"), 0)),
                        "bind": 1 if self._safe_int(raw_reward.get("bind"), 0) else 0,
                        "publish": 1 if self._safe_int(raw_reward.get("pub"), 0) else 0,
                        "aptitude": min(
                            4, max(0, self._safe_int(raw_reward.get("aptitude"), 0))
                        ),
                        "star": min(19, max(0, self._safe_int(raw_reward.get("star"), 0))),
                        "job": self._safe_int(group_name, 0),
                    }
                )
        return rewards

    def _choose_weighted_gift_reward(
        self, rewards: list[dict[str, int]]
    ) -> dict[str, int] | None:
        if not rewards:
            return None
        total_weight = sum(reward["weight"] for reward in rewards)
        if total_weight <= 0:
            return rewards[self.random.randrange(len(rewards))]
        roll = self.random.randrange(total_weight)
        for reward in rewards:
            roll -= reward["weight"]
            if roll < 0:
                return reward
        return rewards[-1]

    def _use_authored_gift_item(
        self,
        slot: int,
        definition: ItemDefinition,
        consume_count: int = 1,
        selection: dict[str, Any] | None = None,
    ) -> int | None:
        """Open deterministic or weighted GameData packages atomically."""
        kind = definition.use_type.lower()
        if kind not in {"libao", "libao_fufei", "libao_rand", "libao_select"}:
            return None
        consume_count = max(1, int(consume_count))
        rewards = self._authored_gift_reward_rows(definition)
        for reward in rewards:
            reward["announcement_probability_ppm"] = (
                self._gift_reward_probability_ppm(reward, rewards)
                if kind == "libao_rand"
                else 1_000_000
            )
        if kind == "libao_select" or (
            kind == "libao_rand" and isinstance(selection, dict)
        ):
            current_job = (max(0, int(self.character.job)) // 100) * 100
            selected_job = self._safe_int(
                selection.get("job") if isinstance(selection, dict) else None,
                -1,
            )
            selected_index = self._safe_int(
                selection.get("index") if isinstance(selection, dict) else None,
                -1,
            )
            if (
                selected_job not in {0, current_job}
                or selected_index < 0
                or selected_index >= len(rewards)
                or rewards[selected_index]["job"] != selected_job
            ):
                self._send_character_notice(
                    "\u8bf7\u5148\u5728\u81ea\u9009\u793c\u5305\u4e2d\u9009\u62e9\u4e00\u4ef6\u5956\u52b1\u3002"
                )
                return 0
            rewards = [rewards[selected_index]]
            # A manually selected reward has no random rarity, even when the
            # client reuses libao_rand for a choice-shaped package window.
            rewards[0]["announcement_probability_ppm"] = 1_000_000
        elif kind == "libao_rand":
            grouped: dict[tuple[int, int, int, int, int, int], dict[str, int]] = {}
            for _ in range(consume_count):
                selected = self._choose_weighted_gift_reward(rewards)
                if selected is None:
                    continue
                key = (
                    selected["item_id"],
                    selected["bind"],
                    selected["publish"],
                    selected["aptitude"],
                    selected["star"],
                    selected["announcement_probability_ppm"],
                )
                row = grouped.setdefault(key, dict(selected, quantity=0))
                row["quantity"] += selected["quantity"]
            rewards = list(grouped.values())
        elif consume_count > 1:
            rewards = [
                dict(reward, quantity=reward["quantity"] * consume_count)
                for reward in rewards
            ]
        # `SelectGiftWindow` 底部那两行「金币：N / 点券：N」是**礼包内含的奖励**
        # （`showIcon:226-233` 把 `money.point` / `money.cashbind` 原样写上，且可开
        # 判定只查等级与 `money.cash`：`showIcon:154-189`）。别把它们当成本扣掉 ——
        # 「金币大礼包」11000241 就是 preview=1、point=20000，开了要加 20000 金币。
        # 唯一像成本的是 `libao_fufei` 的 `money.cash`：窗上那行「礼包开启需要支付 N 元宝」
        # （`OPEN_DEFRAY_GIFT`），原版用 `Math.abs(money.cash)` 并查 `cashMoney`。
        is_preview_gift = definition.preview and kind in {"libao", "libao_fufei"}
        charge_cash = 0
        if is_preview_gift and kind == "libao_fufei":
            money = (
                definition.parameters.get("money")
                if isinstance(definition.parameters.get("money"), dict)
                else {}
            )
            charge_cash = abs(self._safe_int(money.get("cash"), 0)) * consume_count
            if charge_cash and self.store.state.cash_money < charge_cash:
                self._send_character_notice("很抱歉，你的元宝不足！")
                return 0
        capacity_rows = [
            (reward["item_id"], reward["quantity"])
            for reward in rewards
        ]
        if not self._has_inventory_capacity(capacity_rows):
            self._send_character_notice("背包空间不足，无法打开礼包。")
            return 0
        granted: list[tuple[InventoryItem, bool, dict[str, int]]] = []
        with self.store.lock:
            consumed = self.store.state.inventory.get(slot)
            if (
                consumed is None
                or consumed.item_id != definition.item_id
                or consumed.quantity < consume_count
            ):
                return 0
            consumed.quantity -= consume_count
            removed = consumed.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            for reward in rewards:
                is_equipment = GAME_DATA_CATALOG.is_equipment_item(reward["item_id"])
                grant_counts = [1] * reward["quantity"] if is_equipment else [reward["quantity"]]
                for grant_count in grant_counts:
                    item, created = self._add_inventory_item(
                        reward["item_id"],
                        grant_count,
                        can_trade=not bool(reward["bind"]),
                    )
                    if is_equipment and (
                        reward["aptitude"] > 0 or reward["star"] > 0
                    ):
                        self._apply_gift_equipment_profile(
                            item,
                            reward["aptitude"],
                            reward["star"],
                        )
                    granted.append(
                        (
                            item,
                            created,
                            dict(reward, quantity=grant_count),
                        )
                    )
            self.store.state.money += definition.money_reward * consume_count
            self.store.state.coupon_money += definition.coupon_reward * consume_count
            if charge_cash:
                self.store.state.cash_money -= charge_cash
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed, from_drop=0)
        for item, created, reward in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
            if self._should_announce_reward_probability(
                reward.get("announcement_probability_ppm", 0)
            ):
                reward_definition = GAME_DATA_CATALOG.get_item_definition(
                    reward["item_id"]
                )
                reward_name = (
                    reward_definition.name
                    if reward_definition is not None
                    else "稀有物品"
                )
                self._broadcast_rare_reward(
                    definition.name,
                    reward_name,
                    reward["quantity"],
                    source_kind="gift",
                )
        updates: dict[StatType, int] = {}
        if definition.money_reward:
            updates[StatType.MONEY] = self.store.state.money
        if definition.coupon_reward:
            updates[StatType.CASH_BIND] = self.store.state.coupon_money
        if updates:
            self._send_stats(updates)
        if charge_cash:
            self.handle_cash_money("")
        return consume_count

    def _use_parameterized_item(self, slot: int, definition: ItemDefinition, selection: dict[str, Any] | None = None) -> bool:
        """Execute direct GameData item types whose complete effect is in params."""
        kind = definition.use_type.lower()
        params = definition.parameters
        pet = self._active_pet_for_item()
        # GameData stores cultivation talismans and experience/yueli pills as
        # ordinary `xiaohao` rows. They are immediate consumables, not buffs.
        exp_gain = self._safe_int(params.get("exp"), 0)
        if kind == "xiaohao" and exp_gain > 0:
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
            self._grant_experience(exp_gain, apply_item_effect=False)
            self._send_character_notice(f"\u83b7\u5f97\u7ecf\u9a8c {exp_gain}")
            return True
        yueli_gain = self._safe_int(params.get("yueli"), 0)
        if kind == "xiaohao" and yueli_gain > 0:
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                self.store.state.progression.pve_points += yueli_gain
                self.store.save()
            self._send_pve_status()
            self._send_character_notice(f"获得阅历 {yueli_gain}")
            return True
        if kind == "petcard":
            return self._use_pet_card(slot, definition)
        if kind == "zhufu":
            return self._use_pet_blessing(slot, definition)
        cultivation_blessings = {
            "rouquan_zhufu": ("柔拳", "RouQuan", ServerOpcode.ROU_QUAN),
            "xielunyan_zhufu": (
                "写轮眼",
                "XieLunYan",
                ServerOpcode.XIELUNYAN_ACTION,
            ),
            "lunhuiyan_zhufu": (
                "轮眼",
                "LunHuiYan",
                ServerOpcode.LUN_HUI_YAN,
            ),
        }
        blessing_target = cultivation_blessings.get(kind)
        if blessing_target is not None:
            state_key, config_name, server_opcode = blessing_target
            return self._use_cultivation_blessing(
                slot,
                definition,
                state_key,
                config_name,
                server_opcode,
            )
        if kind == "boss_reel":
            return self._use_boss_reel(slot, definition)
        if kind == "tan_xian":
            return self._use_hidden_treasure_scroll(slot, definition)
        if kind == "zhenqi" and self._safe_int(params.get("full"), 0):
            amount = max(0, self._safe_int(params.get("capacity"), 0))
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                self._add_zq(amount)
                self.store.save()
            self._send_stats({StatType.ZQ: self.character.zq})
            return True
        if kind == "qiandai" and self._safe_int(params.get("full"), 0):
            amount = max(0, self._safe_int(params.get("capacity"), 0))
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                self.store.state.money += amount
                self.store.save()
            self._send_stats({StatType.MONEY: self.store.state.money})
            return True
        if kind == "huicheng":
            if self._is_in_combat(time.monotonic()):
                self._send_system_chat("战斗中不能使用回城卷轴。")
                return True
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
            if consumed is not None:
                self._warp_to_map(100_000_000)
            return True
        if kind == "xidian":
            baseline = self._level_attribute_baseline()
            current = self._base_attributes()
            refunded = sum(
                max(0, value - minimum)
                for value, minimum in zip(current, baseline)
            )
            if refunded <= 0:
                self._send_native_server_message("当前没有已分配的潜能点需要重洗。", 16)
                return True
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                (
                    self.character.ap_atk,
                    self.character.ap_def,
                    self.character.ap_dex,
                    self.character.ap_phy,
                ) = baseline
                self.character.remaining_ap += refunded
                self.store.save()
            self._send_attribute_stats()
            self._send_system_chat(f"洗点成功，返还 {refunded} 点潜能。")
            return True
        if kind == "lianzhan_extend":
            if self.lianzhan_stage <= 0 or self.lianzhan_buff_expires_at <= time.monotonic():
                self._send_system_chat("当前没有可延长的连斩增益。")
                return True
            extension = max(1, self._safe_int(params.get("interval"), 1800))
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
            self.lianzhan_buff_expires_at += extension
            self.store.state.progression.lianzhan_buff_expires_at = int(time.time()) + max(
                0, round(self.lianzhan_buff_expires_at - time.monotonic())
            )
            self.store.save()
            self._send_lianzhan_stage()
            return True
        if kind == "shoulijian":
            self._train_an_qi(use_all=False)
            return True
        if kind == "lunhuiyan_jingpo":
            gain = max(0, self._safe_int(params.get("jingpo"), 0))
            stage = self._cultivation_stage("轮眼", 8)
            maximum = GAME_DATA_CATALOG.cultivation_progress_requirement("LunHuiYan", stage)
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                current = self.store.state.progression.stage_progress.get("轮眼", 0)
                self.store.state.progression.stage_progress["轮眼"] = min(
                    maximum, current + gain
                )
                self.store.save()
            self._send_progress_cultivation_state(
                ServerOpcode.LUN_HUI_YAN, "轮眼", "LunHuiYan"
            )
            return True
        if kind in {"pet_potent", "wuxing", "zizhi", "huolishendan", "pet_dream"}:
            if pet is None:
                self._send_system_chat("请先选择一只宠物。")
                return True
            pet_stage = GAME_DATA_CATALOG.pet_stage(pet.item_id)
            if kind == "wuxing" and pet_stage < 8:
                self._send_system_chat("超级悟性符仅限八阶及以上宠物使用。")
                return True
            if kind == "zizhi" and pet_stage < 7:
                self._send_system_chat("超级资质符仅限七阶及以上宠物使用。")
                return True
            if kind == "wuxing" and pet.savvy >= 100:
                self._send_system_chat("当前宠物悟性已经达到满值。")
                return True
            if kind == "pet_dream" and pet.dream >= 100:
                self._send_system_chat("当前宠物梦幻灵珠进度已经达到满值。")
                return True
            selected_attr: str | None = None
            if kind == "pet_potent":
                raw_attr = selection.get("potent") if isinstance(selection, dict) else None
                if raw_attr in {"atk", "def", "dex", "str"}:
                    selected_attr = raw_attr
                else:
                    self._send_system_chat("请选择需要提升的通灵兽属性。")
                    return True
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                if kind == "pet_potent":
                    attr = selected_attr
                    # Potential charms use GameData gain verbatim. Do not restore
                    # the legacy gain *= 10 multiplier.
                    gain = max(0, self._safe_int(params.get(attr), 0))
                    total_name = f"potential_total_{attr}"
                    real_name = f"potential_real_{attr}"
                    old_real = max(0, getattr(pet, real_name))
                    old_total = max(old_real, getattr(pet, total_name), 0)
                    new_total = old_total + gain
                    setattr(pet, total_name, new_total)
                    setattr(pet, real_name, min(new_total, old_real + gain))
                elif kind == "wuxing":
                    pet.savvy = 100
                elif kind == "zizhi":
                    maximum = GAME_DATA_CATALOG.get_pet_maximum_potential(
                        pet.item_id, pet.aptitude
                    )
                    for attr in ("atk", "def", "dex", "str"):
                        real_name = f"potential_real_{attr}"
                        total_name = f"potential_total_{attr}"
                        target = max(
                            0,
                            maximum,
                            getattr(pet, real_name),
                            getattr(pet, total_name),
                        )
                        setattr(pet, real_name, target)
                        setattr(pet, total_name, target)
                elif kind == "huolishendan":
                    for candidate in self.store.state.pets.values():
                        candidate.fullness = 100
                elif kind == "pet_dream":
                    pet.dream = min(100, pet.dream + 1)
                self.store.save()
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.UPDATE)}:"
                f"{self._encode_pet_update(pet)}"
            )
            self._send_all_stats()
            if kind == "pet_dream":
                self._send_character_notice(f"梦幻灵珠进度提升至 {pet.dream}/100。")
            elif kind == "wuxing":
                self._send_character_notice("通灵兽悟性已提升至满值 100。")
            elif kind == "zizhi":
                self._send_character_notice("通灵兽四项潜力已提升至当前满值。")
            elif kind == "pet_potent":
                attr_name = {"atk": "攻击", "def": "防御", "dex": "灵巧", "str": "健体"}.get(selected_attr, "")
                self._send_character_notice(f"通灵兽{attr_name}潜力与潜力上限均已提升。")
            return True
        if kind == "vip_card":
            now = int(time.time())
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                was_active = self._has_active_vip(now)
                if not was_active or self.store.state.vip_item_id <= 0:
                    self.store.state.vip_item_id = definition.item_id
                current_expiry = self.store.state.vip_expires_at if was_active else now
                duration_days = max(1, self._safe_int(params.get("expiredays"), 1))
                self.store.state.vip_expires_at = max(now, current_expiry) + duration_days * 86_400
                self.character.vip = True
                self.store.save()
            self._send_vip_status()
            return True
        if kind == "level_up":
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
            if consumed is not None:
                self._grant_experience(self._experience_required_for_level(self.character.level))
            return True
        if kind == "shemian":
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                previous_crime = self.character.crime
                self.character.crime = max(
                    0, previous_crime - self._safe_int(params.get("value"), 0)
                )
                self.store.save()
            if self.character.crime != previous_crime:
                self._send_crime_update()
            return True
        if kind == "damoshi":
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                equipment = [item for pos, item in self.store.state.inventory.items() if pos < 0]
                for item in equipment:
                    item.endure = item.max_endure
                self.store.save()
            for item in equipment:
                self._send_inventory_update(item, from_drop=0)
            return True
        if kind == "addattr":
            gain = max(0, self._safe_int(params.get("randomAddAttrValue"), 0))
            with self.store.lock:
                consumed, _ = self._consume_parameter_item(slot, definition)
                if consumed is None:
                    return True
                attr = self.random.choice(("ap_atk", "ap_def", "ap_dex", "ap_phy"))
                setattr(self.character, attr, getattr(self.character, attr) + gain)
                self.store.save()
            self._send_all_stats()
            return True
        return False

    def _use_editor_item_effect(self, slot: int, item_id: int) -> bool:
        config = EDITOR_RUNTIME.entity("item_effects", item_id)
        if not config or config.get("enabled") is not True:
            return False
        context = self._editor_runtime_context({
            "item_id": item_id,
            "item_count": sum(item.quantity for item in self.store.state.inventory.values() if item.item_id == item_id),
        })
        if not conditions_match(config.get("conditions", []), context):
            self._send_character_notice(str(config.get("failureText") or "当前条件不满足，无法使用。"))
            return True
        if config.get("consume", True):
            with self.store.lock:
                consumed, removed = self._consume_bag_slot(slot, item_id)
                if consumed is None:
                    return True
                self.store.save()
            self._send_inventory_clear(slot, InventoryType.BAG) if removed else self._send_inventory_update(consumed, from_drop=0)
        self._execute_editor_actions(config.get("actions", []), context)
        self._trigger_editor_events("使用物品", {**context, "item_id": item_id})
        return True

    def handle_use_item(self, read_str: str) -> None:
        """Apply original consumables, player/pet books, and pet skill-reset items."""
        if self._is_dead():
            return
        fields = self._use_item_request_fields(read_str)
        if len(fields) < 2:
            return
        slot = self._safe_int(fields[0], 0)
        requested_item_id = self._safe_int(fields[1], 0)
        definition = GAME_DATA_CATALOG.get_item_definition(requested_item_id)
        if definition is None or self.character.level < definition.required_level:
            return
        if definition.mp_restore > 0 and self._is_mp_sealed():
            self._send_item_cooldown(requested_item_id, 0, 0)
            self._send_system_chat("五行封印期间无法使用回复查克拉的药品。")
            return
        if self.arena_opponent is not None and (
            definition.hp_restore
            or definition.mp_restore
            or definition.use_type.lower() == "zidong"
        ):
            self._send_dynamic_info("竞技场内不能使用回复类药品。")
            return
        use_all_requested = len(fields) > 3 and fields[3].strip().lower() == "true"
        inventory_item = self.store.state.inventory.get(slot)
        is_auto_consume_elixir = definition.use_type.lower() == "zidong"
        consume_count = (
            inventory_item.quantity
            if (
                use_all_requested
                and definition.use_all
                and inventory_item is not None
                and inventory_item.item_id == requested_item_id
            )
            else 1
        )
        if self._use_editor_item_effect(slot, requested_item_id):
            return
        if requested_item_id == LEGACY_RATION_PILL_ITEM_ID:
            self._use_legacy_ration_pill(slot, requested_item_id, consume_count)
            return
        if definition.section == "ShenQi" and slot > 0:
            equipment = GAME_DATA_CATALOG.get_equipment_definition(requested_item_id)
            if equipment is not None:
                self.handle_item_move(
                    f"{op(ClientOpcode.ITEM_MOVE)}:0:{slot}:{op(equipment.position)}"
                )
            return
        if definition.use_type.lower() == "rouquan" or self._is_rouquan_progress_item(
            requested_item_id
        ):
            self._use_rouquan_progress_item(slot, requested_item_id, consume_count)
            return
        if definition.use_type.lower() == "jinghun" or self._is_xielunyan_progress_item(
            requested_item_id
        ):
            self._use_xielunyan_progress_item(slot, requested_item_id, consume_count)
            return
        # Life/chakra elixirs load a persistent recovery capacity. They must be
        # usable while resources are full and are not ordinary auto-potions,
        # so neither the auto-use threshold nor the shared potion CD applies.
        if is_auto_consume_elixir:
            self._use_auto_consume_item(slot, definition, consume_count)
            return
        restorative = bool(definition.hp_restore or definition.mp_restore)
        use_started_at = int(time.time() * 1_000)
        persisted_item_cooldowns = self.store.state.item_cooldowns
        if restorative and (
            use_started_at < persisted_item_cooldowns.get(-1, 0)
            or use_started_at < persisted_item_cooldowns.get(requested_item_id, 0)
        ):
            self._send_item_cooldown(requested_item_id, 0, 0)
            return
        if definition.use_type in {"shuxing", "shuangbei", "bianshen"}:
            self._use_timed_item_effect(slot, definition, consume_count)
            return
        gift_selection: dict[str, Any] | None = None
        if len(fields) > 2 and fields[2] not in {"", "-", "null"}:
            try:
                decoded_selection = json.loads(fields[2])
                if isinstance(decoded_selection, dict):
                    gift_selection = decoded_selection
            except json.JSONDecodeError:
                pass
        if definition.use_type == "jineng" and requested_item_id == 15018001:
            self._use_pet_skill_symbol(
                slot,
                definition,
                gift_selection if isinstance(gift_selection, dict) else {},
            )
            return
        gift_consumed = self._use_authored_gift_item(
            slot,
            definition,
            consume_count,
            gift_selection,
        )
        if gift_consumed is not None:
            if gift_consumed > 0:
                self._advance_original_quests(
                    QuestObjectiveKind.USE_ITEM,
                    requested_item_id,
                    amount=gift_consumed,
                    map_id=self.character.map_id,
                )
                self._refresh_all_original_quests()
            return
        initial_quantity = (
            inventory_item.quantity
            if inventory_item is not None and inventory_item.item_id == requested_item_id
            else 0
        )
        if self._use_parameterized_item(slot, definition, gift_selection):
            consumed_count = max(
                0,
                initial_quantity
                - (
                    current.quantity
                    if (
                        (current := self.store.state.inventory.get(slot)) is not None
                        and current.item_id == requested_item_id
                    )
                    else 0
                ),
            )
            while consumed_count < consume_count:
                current = self.store.state.inventory.get(slot)
                if current is None or current.item_id != requested_item_id:
                    break
                before = current.quantity
                if not self._use_parameterized_item(slot, definition, gift_selection):
                    break
                current = self.store.state.inventory.get(slot)
                after = (
                    current.quantity
                    if current is not None and current.item_id == requested_item_id
                    else 0
                )
                if after >= before:
                    break
                consumed_count += before - after
            if consumed_count:
                self._advance_original_quests(
                    QuestObjectiveKind.USE_ITEM,
                    requested_item_id,
                    amount=consumed_count,
                    map_id=self.character.map_id,
                )
                self._refresh_all_original_quests()
            return
        pet_unique_id = self._safe_int(fields[4], 0) if len(fields) > 4 else 0
        old_pet_skill = self._safe_int(fields[5], 0) if len(fields) > 5 else 0
        new_pet_skill = self._safe_int(fields[6], 0) if len(fields) > 6 else 0
        if pet_unique_id and old_pet_skill and new_pet_skill:
            self._reset_pet_skill(
                slot, requested_item_id, pet_unique_id, old_pet_skill, new_pet_skill
            )
            return
        if definition.skill_id > 0:
            if requested_item_id // 1_000_000 == 7:
                pet = next(
                    (
                        value
                        for value in self.store.state.pets.values()
                        if value.position != op(PetPosition.BAG)
                    ),
                    next(iter(self.store.state.pets.values()), None),
                )
                if pet is not None:
                    self._learn_pet_skill(pet, requested_item_id, slot)
                    self._send_all_stats()
                return
            skill_definition = GAME_DATA_CATALOG.get_skill_definition(definition.skill_id)
            if skill_definition is not None:
                self._learn_skill(skill_definition, selected_slot=slot)
            return
        if not (
            definition.hp_restore
            or definition.mp_restore
            or definition.contents
            or definition.money_reward
            or definition.coupon_reward
        ):
            self._send_system_chat(f"{definition.name}是材料或任务物品，不能直接使用。")
            return
        restores_hp = definition.hp_restore > 0 and self.character.hp < self._current_max_hp()
        restores_mp = definition.mp_restore > 0 and self.character.mp < self._current_max_mp()
        config = self.store.state.character_config
        maximum_hp = self._current_max_hp()
        maximum_mp = self._current_max_mp()
        hp_threshold = max(1, min(99, self._config_int(config, "auotReplyHpValue", 70)))
        mp_threshold = max(1, min(99, self._config_int(config, "auotReplyMpValue", 50)))
        auto_use_requested = bool(
            restorative
            and len(fields) > 3
            and fields[3].strip().lower() == "true"
        )
        auto_use = auto_use_requested and bool(
            (
                restores_hp
                and self._config_bool(config, "autoReplyHp", True)
                and self.character.hp * 100 <= maximum_hp * hp_threshold
            )
            or (
                restores_mp
                and self._config_bool(config, "autoReplyMp", True)
                and self.character.mp * 100 <= maximum_mp * mp_threshold
            )
        )
        if auto_use_requested and not auto_use:
            # The client can make this decision from a stale/clipped WarpToMap HP
            # value.  Return authoritative resource pairs together with the
            # cancelled use so its bar and automatic-item poll converge at once.
            self._send_authoritative_resources(
                include_hp=definition.hp_restore > 0,
                include_mp=definition.mp_restore > 0,
            )
            self._send_item_cooldown(requested_item_id, 0, 0)
            return
        if (
            (definition.hp_restore or definition.mp_restore)
            and not restores_hp
            and not restores_mp
            and not definition.contents
            and not definition.money_reward
            and not definition.coupon_reward
        ):
            # Cancel the client's pending-use overlay without consuming the stack.
            self._send_item_cooldown(requested_item_id, 0, 0)
            return
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if item is None or item.item_id != requested_item_id or item.quantity <= 0:
                return
            if definition.contents and not self._has_inventory_capacity(
                [
                    (item_id, quantity * consume_count)
                    for item_id, quantity in definition.contents
                ]
            ):
                self._send_system_chat("背包空间不足，无法打开礼包。")
                return
            consume_count = min(consume_count, item.quantity)
            hp_before = self.character.hp
            mp_before = self.character.mp
            item.quantity -= consume_count
            self.character.hp = min(
                self._current_max_hp(),
                self.character.hp + definition.hp_restore,
            )
            self.character.mp = min(
                self._current_max_mp(),
                self.character.mp + definition.mp_restore,
            )
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            self.store.state.money += definition.money_reward * consume_count
            self.store.state.coupon_money += definition.coupon_reward * consume_count
            rewards = [
                self._add_inventory_item(item_id, quantity * consume_count)
                for item_id, quantity in definition.contents
            ]
            if restorative:
                self.store.state.item_cooldowns[-1] = use_started_at + round(
                    self.ITEM_PUBLIC_COOLDOWN_SECONDS * 1_000
                )
                self.store.state.item_cooldowns[requested_item_id] = (
                    use_started_at + round(self.ITEM_SERVER_COOLDOWN_SECONDS * 1_000)
                )
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        for reward, created in rewards:
            if created:
                self._send_inventory_add(reward, from_drop=0)
            else:
                self._send_inventory_update(reward, from_drop=0)
        updates: dict[StatType, int] = {}
        if definition.hp_restore:
            updates[StatType.HP] = self.character.hp
        if definition.mp_restore:
            updates[StatType.MP] = self.character.mp
        if definition.money_reward:
            updates[StatType.MONEY] = self.store.state.money
        if definition.coupon_reward:
            updates[StatType.CASH_BIND] = self.store.state.coupon_money
        if updates:
            self._send_stats(updates)
        if restorative:
            self._share_bond_potion(
                definition.hp_restore,
                definition.mp_restore,
            )
        if restorative:
            self._send_item_cooldown(
                requested_item_id,
                0,
                int(self.ITEM_SERVER_COOLDOWN_SECONDS),
            )
            if auto_use:
                restored: list[str] = []
                if self.character.hp > hp_before:
                    restored.append(f"生命 {self.character.hp - hp_before}")
                if self.character.mp > mp_before:
                    restored.append(f"查克拉 {self.character.mp - mp_before}")
                if restored:
                    self._send_character_notice(
                        f"自动使用{definition.name}，恢复{'、'.join(restored)}。"
                    )
        if definition.coupon_reward:
            self.handle_cash_money("")
        self._advance_original_quests(
            QuestObjectiveKind.USE_ITEM,
            requested_item_id,
            amount=consume_count,
            map_id=self.character.map_id,
        )
        self._refresh_all_original_quests()

    def _consume_bag_item(self, item_id: int) -> tuple[InventoryItem | None, bool]:
        """Consume one matching positive-slot item and report whether its stack vanished."""
        for slot, item in list(self.store.state.inventory.items()):
            if slot <= 0 or item.item_id != item_id or item.quantity <= 0:
                continue
            item.quantity -= 1
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            return item, removed
        return None, False

    def _consume_bag_slot(
        self,
        slot: int,
        expected_item_id: int,
    ) -> tuple[InventoryItem | None, bool]:
        """Consume one item from an exact client-selected bag slot."""
        item = self.store.state.inventory.get(slot)
        if item is None or slot <= 0 or item.item_id != expected_item_id or item.quantity <= 0:
            return None, False
        item.quantity -= 1
        removed = item.quantity == 0
        if removed:
            del self.store.state.inventory[slot]
        return item, removed

    def _encode_item_payload(self, item: InventoryItem) -> str:
        """Serialize every ItemCodec family using the original client's field contract."""
        owner = self.character.name.replace("&", "")
        quantity = _safe_item_quantity(item.item_id, item.quantity)
        common_fields: list[int | str] = [
            op(ItemCodecType.ITEM),
            item.item_id,
            item.slot,
            quantity,
            0,
            0,
            int(item.can_trade),
            owner,
            0,
            item.unique_id,
        ]
        item_definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
        equipment_definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
        section = item_definition.section if item_definition is not None else ""
        if section == "ShenQi" and equipment_definition is not None:
            common_fields[0] = op(ItemCodecType.SHEN_QI)
            base_attributes = "!".join(
                f"{attribute_type}*{value}"
                for attribute_type, value in equipment_definition.template_attributes
            ) or "-"
            holy_attributes = "!".join(
                f"{attribute_type}*{value}*{skill_id}"
                for attribute_type, value, skill_id in equipment_definition.holy_attributes
            ) or "-"
            return "&".join(
                str(value) for value in [*common_fields, base_attributes, holy_attributes]
            )
        if section == "HunJie":
            common_fields[0] = op(ItemCodecType.COUPLE_RING)
            return "&".join(str(value) for value in [*common_fields, 0, "-"])
        if section == "LingQi" and equipment_definition is not None:
            common_fields[0] = op(ItemCodecType.LING_QI)
            plus_attributes = "!".join(
                "*".join(str(value) for value in entry[:2]) for entry in item.plus_attributes
            ) or "-"
            return "&".join(str(value) for value in [*common_fields, plus_attributes])
        if not GAME_DATA_CATALOG.is_equipment_item(item.item_id):
            return "&".join(str(value) for value in common_fields)
        common_fields[0] = op(ItemCodecType.EQUIPMENT)
        plus_attributes = "!".join("*".join(str(value) for value in entry[:2]) for entry in item.plus_attributes) or "-"
        inlays = "!".join("*".join(str(value) for value in entry[:5]) for entry in item.inlays) or "-"
        strength_info = "!".join("true" if value else "false" for value in item.strength_info) or "-"
        equipment_fields: list[int | str] = [  # ⚠️ 行数**必须保持不变**：改过服务端要有行号引用对账（开发工具/校对服务端引用.py）
            item.aptitude, item.max_endure,
            item.endure, item.base_attr_type,
            item.base_attr_value, item.born_attr_value,
            item.strength_value, plus_attributes,
            item.tale_attr_type,
            item.tale_attr_value,
            item.forge_additive_ratio,
            inlays,
            item.strength_level,
            strength_info,
            item.crash_time,
            item.carve_id,
            item.carve_type,
            item.carve_value,
            item.stageup120_percent,
            "!".join("*".join(str(value) for value in entry[:2]) for entry in item.special_attributes) or "-",  # 尾部补的四段：specialAttrList/specialLevel/specialEffectType/afterimageFlag
            item.special_level,
            item.special_effect_type,
            item.afterimage_flag,
        ]
        return "&".join(str(value) for value in [*common_fields, *equipment_fields])

    def _refresh_inventory_item(self, item: InventoryItem) -> None:
        """Recreate one item so Flash decodes changed durability and broken state."""
        section = self._inventory_item_section(item)
        inventory_type = self._inventory_type_for_position(section, item.slot)
        self._send_inventory_clear(item.slot, inventory_type)
        self._send_inventory_add(item, from_drop=0)

    @staticmethod
    def _captured_merchant_item(config: dict[str, Any], item_id: int) -> dict[str, Any] | None:
        """Return the captured row metadata for one item in the active merchant."""
        for tab in config.get("tabs", ()):
            for row in tab.get("items", ()) if isinstance(tab, dict) else ():
                if isinstance(row, dict) and int(row.get("item_id", 0)) == item_id:
                    return row
        return None

    def _is_xielunyan_progress_item(self, item_id: int) -> bool:
        stage = self._cultivation_stage(
            "写轮眼",
            GAME_DATA_CATALOG.cultivation_max_stage("XieLunYan"),
        )
        stage_data = GAME_DATA_CATALOG.get_cultivation_stage("XieLunYan", stage)
        level_up = stage_data.get("levelUp") if isinstance(stage_data.get("levelUp"), dict) else {}
        return item_id == self._safe_int(level_up.get("itemId"), 0)

    def _is_rouquan_progress_item(self, item_id: int) -> bool:
        stage = self._cultivation_stage("柔拳", 8)
        stage_data = GAME_DATA_CATALOG.get_cultivation_stage("RouQuan", stage)
        level_up = (
            stage_data.get("levelUp")
            if isinstance(stage_data.get("levelUp"), dict)
            else {}
        )
        return item_id > 0 and item_id == self._safe_int(level_up.get("itemId"), 0)

    def _use_rouquan_progress_item(
        self, slot: int, item_id: int, consume_count: int = 1
    ) -> None:
        """Consume the current-stage manual and apply its authored random progress."""
        stage = self._cultivation_stage("柔拳", 8)
        stage_data = GAME_DATA_CATALOG.get_cultivation_stage("RouQuan", stage)
        level_up = (
            stage_data.get("levelUp")
            if isinstance(stage_data.get("levelUp"), dict)
            else {}
        )
        requirement = GAME_DATA_CATALOG.cultivation_progress_requirement(
            "RouQuan",
            stage,
        )
        expected_item_id = self._safe_int(level_up.get("itemId"), 0)
        if expected_item_id > 0 and item_id != expected_item_id:
            expected = GAME_DATA_CATALOG.get_item_definition(expected_item_id)
            self._send_system_chat(
                f"当前柔拳阶段需要使用{self._item_display_name(expected_item_id, '对应阶段的柔拳秘籍')}。"
            )
            return
        current = max(
            0,
            self.store.state.progression.stage_progress.get("柔拳", 0),
        )
        if requirement <= 0 or current >= requirement:
            self._send_system_chat("当前柔拳修炼进度已满，请先提升阶数。")
            return
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if (
                item is None
                or slot <= 0
                or item.item_id != item_id
                or item.quantity <= 0
            ):
                return
            maximum_uses = min(max(1, consume_count), item.quantity)
            used = 0
            gain = 0
            while used < maximum_uses and current + gain < requirement:
                # GameData's gain band reaches 90-100 while a whole stage only
                # needs 20-55 points. maxItemCnt equals the stage requirement,
                # so one manual represents one authored progress point.
                gain += 1
                used += 1
            item.quantity -= used
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            current += gain
            self.store.state.progression.stages.setdefault("柔拳", 1)
            self.store.state.progression.stage_progress["柔拳"] = current
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_progress_cultivation_state(
            ServerOpcode.ROU_QUAN,
            "柔拳",
            "RouQuan",
        )

    def _use_xielunyan_progress_item(
        self, slot: int, item_id: int, consume_count: int = 1
    ) -> None:
        stage = self._cultivation_stage(
            "写轮眼",
            GAME_DATA_CATALOG.cultivation_max_stage("XieLunYan"),
        )
        stage_data = GAME_DATA_CATALOG.get_cultivation_stage("XieLunYan", stage)
        level_up = (
            stage_data.get("levelUp")
            if isinstance(stage_data.get("levelUp"), dict)
            else {}
        )
        expected_item_id = self._safe_int(level_up.get("itemId"), 0)
        if expected_item_id > 0 and item_id != expected_item_id:
            expected = GAME_DATA_CATALOG.get_item_definition(expected_item_id)
            self._send_system_chat(
                f"当前写轮眼阶段需要使用{self._item_display_name(expected_item_id, '对应阶段的精魄')}。"
            )
            return
        requirement = GAME_DATA_CATALOG.cultivation_progress_requirement("XieLunYan", stage)
        current = max(0, self.store.state.progression.stage_progress.get("写轮眼", 0))
        if requirement <= 0 or current >= requirement:
            self._send_system_chat("当前写轮眼修炼进度已满，请先提升阶数。")
            return
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if item is None or slot <= 0 or item.item_id != item_id or item.quantity <= 0:
                return
            used = min(max(1, consume_count), item.quantity, requirement - current)
            item.quantity -= used
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            current = min(requirement, current + used)
            self.store.state.progression.stages.setdefault("写轮眼", 1)
            self.store.state.progression.stage_progress["写轮眼"] = current
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_progress_cultivation_state(
            ServerOpcode.XIELUNYAN_ACTION,
            "写轮眼",
            "XieLunYan",
        )
        self._send_all_stats()

    def _inventory_item_quantity(self, item_id: int) -> int:
        """Return the total bag quantity for one cultivation material."""
        return sum(
            item.quantity
            for item in self.store.state.inventory.values()
            if item.slot > 0 and item.item_id == item_id
        )

    def handle_item_change(self, read_str: str) -> None:
        """Dispatch original equipment-building requests by their ITEM_CHANGE subcommand."""
        fields = self._request_fields(read_str, ClientOpcode.ITEM_CHANGE)
        if not fields:
            return
        try:
            action = ItemChangeAction(self._safe_int(fields[0], -1))
        except ValueError:
            return
        slot = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
        if action == ItemChangeAction.REPAIR:
            # 这条**不是**"修某一件"：`ItemChangeProcessor.requestRepairEquip:249-255` 只写
            # `writeByte(7) + writeInt(repairType)`，那个 int 是**修理方式**（0 普通 / 1 特殊），
            # 不是格位 ⇒ 走下面通用路径拿它查背包，等于 NPC 商店的「修理」永远修不到东西。
            self._repair_all_equipped(
                self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            )
            return
        if action == ItemChangeAction.BIND:
            item = self.store.state.inventory.get(slot)
            if item is None or item.slot <= 0:
                return
            if item.item_id in GAME_DATA_CATALOG.never_bind_item_ids():
                self._send_system_chat("该物品不能绑定。")
                return
            if self._bind_item_instance(item):
                with self.store.lock:
                    self.store.save()
                self._send_inventory_clear(item.slot, InventoryType.BAG)
                self._send_inventory_add(item, from_drop=0)
                self._send_character_notice("物品绑定成功。")
            return
        if action == ItemChangeAction.RECOVER_BROKEN:
            item = self.store.state.inventory.get(slot)
            definition = (
                GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                if item is not None
                else None
            )
            if item is not None and definition is not None:
                self._forge_recover_broken(item, definition, fields)
            return
        if action == ItemChangeAction.MERGE_STONE:
            self._merge_equipment_stone(slot)
            return
        if action == ItemChangeAction.MERGE_STONE_LUCKY:
            self._merge_equipment_stone_lucky(
                slot,
                self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
            )
            return
        if action == ItemChangeAction.MERGE_JADE:
            self._merge_jade(slot)
            return
        if action == ItemChangeAction.CHANGE_JADE:
            self._change_jade_attribute(slot)
            return
        if action == ItemChangeAction.SPECIAL_STAGE_UP:
            self._special_stage_up(slot)
            return
        if action == ItemChangeAction.MERGE_BADGE_STONE:
            self._merge_badge_stone(slot)
            return
        if action == ItemChangeAction.STAGE_UP_BADGE:
            self._stage_up_badge(slot)
            return
        if action == ItemChangeAction.JOB_CONVERT:
            self._convert_equipment_job(slot)
            return
        if action in {
            ItemChangeAction.WASH_SPECIAL_ATTR,
            ItemChangeAction.SELECT_SPECIAL_ATTR,
        }:
            item = self.store.state.inventory.get(slot)
            if item is None:
                return
            is_transform_card = item.item_id // 10_000 in {121, 205}
            definition = (
                None
                if is_transform_card
                else GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
            )
            if not is_transform_card and (definition is None or item.aptitude < 5):
                self._send_system_chat("只有橙色装备和变身卡可以洗练特性属性。")
                return
            if action == ItemChangeAction.WASH_SPECIAL_ATTR:
                self._wash_special_attribute(item, is_transform_card)
            else:
                self._select_special_attribute(
                    item, self._safe_int(fields[2], 0) == 1 if len(fields) > 2 else False
                )
            return
        if action in {
            ItemChangeAction.TRANSFORM_CARD_SWAP,
            ItemChangeAction.TRANSFORM_CARD_SPECIAL_SWAP,
        } and len(fields) > 2:
            self._swap_transform_card_attributes(
                slot,
                self._safe_int(fields[2], 0),
                special=action == ItemChangeAction.TRANSFORM_CARD_SPECIAL_SWAP,
            )
            return
        if action in {
            ItemChangeAction.WASH_MYTH_ATTRIBUTES,
            ItemChangeAction.SELECT_MYTH_ATTRIBUTES,
            ItemChangeAction.RESET_MYTH_WUXING,
            ItemChangeAction.RESET_MYTH_FORGE,
        }:
            item = self.store.state.inventory.get(slot)
            definition = (
                GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                if item is not None
                else None
            )
            if (
                item is None
                or definition is None
                or not self._supports_standard_equipment_forge(definition)
            ):
                self._send_system_chat("请先放入可进行神话锻造的普通角色装备。")
                return
            if action == ItemChangeAction.WASH_MYTH_ATTRIBUTES:
                quality = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
                self._forge_myth_attribute(item, quality)
            elif action == ItemChangeAction.SELECT_MYTH_ATTRIBUTES:
                self._send_myth_attribute_result(item, ForgeResult.SUCCESS)
            elif action == ItemChangeAction.RESET_MYTH_WUXING:
                self._reset_myth_wuxing(item)
            else:
                self._reset_myth_forge(item)
            return
        if action in (ItemChangeAction.INLAY, ItemChangeAction.INLAY_JADE) and len(fields) > 2:
            self._inlay_equipment_stone(slot, self._safe_int(fields[2], 0))
            return
        if action in (
            ItemChangeAction.REMOVE_INLAY,
            ItemChangeAction.REMOVE_JADE,
        ) and len(fields) > 2:
            self._remove_equipment_stone(slot, self._safe_int(fields[2], -1))
            return
        if action == ItemChangeAction.STRENGTH_KUNCHONG:
            if 73 <= slot <= 76:
                slot = op(EquipmentPosition.KUN_CHONG_A) - (slot - 73)
            use_guarantee = (
                self._safe_int(fields[2], 0) != 0 if len(fields) > 2 else False
            )
            help_count = self._safe_int(fields[3], 0) if len(fields) > 3 else 0
            self._strengthen_kun_chong(slot, use_guarantee, help_count)
            return
        handlers: dict[ItemChangeAction, Callable[[InventoryItem, EquipmentDefinition, list[str]], None]] = {
            ItemChangeAction.STRENGTH: self._forge_strength_level,
            ItemChangeAction.STAGE_UP: self._forge_stage_up,
            ItemChangeAction.STAGE_UP_120: self._forge_stage_up_120,
            ItemChangeAction.CHANGE_APTITUDE: self._forge_change_aptitude,
            ItemChangeAction.RESET_STRENGTH: self._forge_reset_strength,
            ItemChangeAction.WASH_BORN_ATTRIBUTE: self._forge_born_attribute,
            ItemChangeAction.CARVE: self._forge_carve,
            ItemChangeAction.WASH_PLUS_ATTRIBUTES: self._forge_wash_plus_attributes,
            ItemChangeAction.SELECT_PLUS_ATTRIBUTES: self._forge_select_plus_attributes,
            ItemChangeAction.FULL_PLUS_ATTRIBUTE: self._forge_full_plus_attribute,
            ItemChangeAction.FORGE_STRENGTH: self._forge_level_eleven,
            ItemChangeAction.FORGE_ADDITIVE: self._forge_additive,
            ItemChangeAction.CHANGE_TO_ORANGE: self._forge_change_to_orange,
            ItemChangeAction.CHANGE_TALE_ATTRIBUTE: self._forge_change_tale_attribute,
        }
        handler = handlers.get(action)
        if handler is None:
            return
        item = self.store.state.inventory.get(slot)
        definition = (
            GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
            if item is not None
            else None
        )
        if item is None or definition is None:
            self._send_system_chat("请先放入可打造的装备。")
            return
        if not self._supports_standard_equipment_forge(definition):
            self._send_system_chat("该装备只支持自身专属玩法，不能使用普通装备打造。")
            return
        handler(item, definition, fields)

    def _merge_jade(self, slot: int) -> None:
        """Batch merge Gouyu: two same-level stones become one next-level stone."""
        item = self.store.state.inventory.get(slot)
        progression = (
            GAME_DATA_CATALOG.get_stone_progression(item.item_id)
            if item is not None and item.slot > 0 and item.item_id // 100_000 == 131
            else None
        )
        if item is None or progression is None or not progression[2]:
            self._send_system_chat("请放入可合成的勾玉。")
            return
        level, next_item_id, _ = progression
        next_progression = GAME_DATA_CATALOG.get_stone_progression(next_item_id)
        if next_item_id <= 0 or next_progression is None:
            self._send_system_chat("勾玉已到最高等级，无法继续合成。")
            return
        source_count = 2
        if item.quantity < source_count:
            self._send_system_chat("合成需要两个同等级勾玉。")
            return
        config = GAME_DATA_CATALOG.get_equipment_system_config("jade").get("merge")
        row = config.get(f"level{next_progression[0]}") if isinstance(config, dict) else None
        if not isinstance(row, dict):
            self._send_system_chat("未找到该等级的勾玉合成配置。")
            return
        material_id = self._safe_int(row.get("needItemId"), 0)
        material_count = max(1, self._safe_int(row.get("needItemCnt"), 1))
        attempts = item.quantity // source_count
        required_material = material_count * attempts
        if (
            material_id > 0
            and self._inventory_item_quantity(material_id) < required_material
        ):
            self._send_system_chat("勾玉合成符不足。")
            return
        success_count = 0
        for _ in range(attempts):
            if self._roll_forge(self._safe_int(row.get("prob"), 0)):
                success_count += 1
        remaining_source = item.quantity - attempts * source_count
        if (
            success_count > 0
            and remaining_source > 0
            and not self._has_inventory_capacity([(next_item_id, success_count)])
        ):
            self._send_system_chat("背包已满，无法合成勾玉。")
            return
        with self.store.lock:
            item.quantity -= attempts * source_count
            removed = item.quantity <= 0
            if removed:
                self.store.state.inventory.pop(slot, None)
            changes = (
                self._consume_inventory_quantity(material_id, required_material)
                if material_id > 0
                else []
            )
            result_item = None
            result_created = False
            if success_count > 0:
                result_item, result_created = self._add_inventory_item(
                    next_item_id,
                    success_count,
                    can_trade=item.can_trade,
                )
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        for changed, changed_removed in changes:
            if changed_removed:
                self._send_inventory_clear(changed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed, from_drop=0)
        if result_item is not None:
            if result_created:
                self._send_inventory_add(result_item, from_drop=0)
            else:
                self._send_inventory_update(result_item, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.STONE_MERGE_RESPONSE)}:{success_count}:"
            f"{next_item_id if success_count else 0}:{next_progression[0] if success_count else 0}:"
            f"{attempts - success_count}:{item.item_id}:{level}:"
            f"{max(0, item.quantity)}:{item.item_id}:{level}"
        )

    def _send_storage_open(self) -> None:
        """Open the persisted single-player warehouse with full item instances."""
        items = "@".join(
            self._encode_item_payload(item)
            for item in sorted(self.store.state.storage.values(), key=lambda value: value.slot)
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.OPEN_STORAGE)}:{op(StorageAction.MOVE)}:"
            f"{self.QUEST_NPC_TEMPLATE_ID}:{self.store.state.storage_capacity}:"
            f"{self.store.state.storage_money}:{len(self.store.state.storage)}:{items}"
        )

    def handle_storage(self, read_str: str) -> None:
        """Move items and gold between the bag and persisted local warehouse."""
        fields = self._request_fields(read_str, ClientOpcode.STORAGE)
        if not fields:
            return
        try:
            action = StorageAction(self._safe_int(fields[0], -1))
        except ValueError:
            return
        if action == StorageAction.STORE_ITEM and len(fields) >= 3:
            self._store_inventory_item(self._safe_int(fields[1], 0), self._safe_int(fields[2], 0))
        elif action == StorageAction.TAKE_ITEM and len(fields) >= 3:
            self._take_storage_item(self._safe_int(fields[1], 0), self._safe_int(fields[2], 0))
        elif action == StorageAction.MOVE and len(fields) >= 3:
            self._move_storage_item(self._safe_int(fields[1], 0), self._safe_int(fields[2], 0))
        elif action == StorageAction.STORE_MONEY and len(fields) >= 2:
            self._move_storage_money(self._safe_int(fields[1], 0))
        elif action == StorageAction.TAKE_MONEY and len(fields) >= 2:
            self._move_storage_money(-self._safe_int(fields[1], 0))
        elif action == StorageAction.REMOVE_ITEM and len(fields) >= 2:
            self._remove_storage_item(self._safe_int(fields[1], 0))

    def _store_inventory_item(self, bag_slot: int, requested_quantity: int) -> None:
        """Move a bag quantity into the first free or matching storage stack."""
        with self.store.lock:
            source = self.store.state.inventory.get(bag_slot)
            if source is None or bag_slot <= 0:
                return
            source_quantity = _safe_item_quantity(source.item_id, source.quantity)
            requested = requested_quantity if requested_quantity > 0 else source_quantity
            quantity = min(source_quantity, requested)
            if quantity <= 0:
                return
            stack_limit = _item_stack_limit(source.item_id)
            target = next(
                (
                    item for item in self.store.state.storage.values()
                    if self._items_can_stack(item, source)
                    and _safe_item_quantity(item.item_id, item.quantity) < stack_limit
                ),
                None,
            )
            if target is None:
                slot = next(
                    (value for value in range(1, self.store.state.storage_capacity + 1) if value not in self.store.state.storage),
                    0,
                )
                if slot == 0:
                    self._send_system_chat("仓库已满。")
                    return
                target = self._copy_inventory_item(source, slot, quantity)
                self.store.state.storage[slot] = target
            else:
                room = stack_limit - _safe_item_quantity(target.item_id, target.quantity)
                quantity = min(quantity, room)
                if quantity <= 0:
                    return
                target.quantity = _safe_item_quantity(target.item_id, target.quantity) + quantity
            source.quantity -= quantity
            removed = source.quantity == 0
            if removed:
                del self.store.state.inventory[bag_slot]
            self.store.save()
        if removed:
            self._send_inventory_clear(bag_slot, InventoryType.BAG)
        else:
            self._send_inventory_update(source, from_drop=0)
        self.send_text(f"{op(ServerOpcode.OPEN_STORAGE)}:4:{self._encode_item_payload(target)}")
        self._refresh_all_original_quests()

    def _take_storage_item(self, storage_slot: int, requested_quantity: int) -> None:
        """Move a warehouse quantity back into the character bag."""
        with self.store.lock:
            source = self.store.state.storage.get(storage_slot)
            if source is None:
                return
            source_quantity = _safe_item_quantity(source.item_id, source.quantity)
            requested = requested_quantity if requested_quantity > 0 else source_quantity
            quantity = min(source_quantity, requested)
            if quantity <= 0:
                return
            stack_limit = _item_stack_limit(source.item_id)
            can_merge = any(
                item.slot > 0
                and self._items_can_stack(item, source)
                and _safe_item_quantity(item.item_id, item.quantity) < stack_limit
                for item in self.store.state.inventory.values()
            )
            matching_room = max(
                (
                    max(
                        0,
                        stack_limit
                        - _safe_item_quantity(item.item_id, item.quantity),
                    )
                    for item in self.store.state.inventory.values()
                    if item.slot > 0 and self._items_can_stack(item, source)
                ),
                default=0,
            )
            has_free_slot = any(
                slot not in self.store.state.inventory
                for slot in range(1, self.store.state.bag_capacity + 1)
            )
            if not has_free_slot and not GAME_DATA_CATALOG.is_equipment_item(source.item_id):
                # A matching stack is only useful for the amount of room it has.
                # Move that room instead of raising InventoryCapacityError.
                quantity = min(quantity, matching_room)
                if quantity <= 0:
                    self._send_system_chat("背包已满。")
                    return
            if not can_merge and not has_free_slot:
                self._send_system_chat("背包已满。")
                return
            if GAME_DATA_CATALOG.is_equipment_item(source.item_id):
                bag_slot = next(
                    slot
                    for slot in range(1, self.store.state.bag_capacity + 1)
                    if slot not in self.store.state.inventory
                )
                item = self._copy_inventory_item(source, bag_slot, quantity)
                self.store.state.inventory[bag_slot] = item
                created = True
            else:
                item, created = self._add_inventory_item(
                    source.item_id,
                    quantity,
                    can_trade=source.can_trade,
                )
            source.quantity = source_quantity - quantity
            removed = source.quantity == 0
            if removed:
                del self.store.state.storage[storage_slot]
            self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        if removed:
            self.send_text(f"{op(ServerOpcode.OPEN_STORAGE)}:5:{storage_slot}")
        else:
            self.send_text(f"{op(ServerOpcode.OPEN_STORAGE)}:4:{self._encode_item_payload(source)}")
        self._refresh_all_original_quests()

    def _move_storage_item(self, source_slot: int, destination_slot: int) -> None:
        """Swap two warehouse slots and send the compact storage position refresh."""
        if source_slot <= 0 or destination_slot <= 0 or source_slot == destination_slot:
            return
        with self.store.lock:
            source = self.store.state.storage.pop(source_slot, None)
            if source is None:
                return
            destination = self.store.state.storage.pop(destination_slot, None)
            source.slot = destination_slot
            self.store.state.storage[destination_slot] = source
            if destination is not None:
                destination.slot = source_slot
                self.store.state.storage[source_slot] = destination
            self.store.save()
        self._send_storage_positions()

    def _move_storage_money(self, amount: int) -> None:
        """Deposit positive gold or withdraw negative gold with balance validation."""
        with self.store.lock:
            if amount > 0:
                moved = min(amount, self.store.state.money)
                self.store.state.money -= moved
                self.store.state.storage_money += moved
            else:
                moved = min(-amount, self.store.state.storage_money)
                self.store.state.storage_money -= moved
                self.store.state.money += moved
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.OPEN_STORAGE)}:3:{self.store.state.storage_capacity}:"
            f"{self.store.state.storage_money}"
        )
        self._send_stats({StatType.MONEY: self.store.state.money})

    def _remove_storage_item(self, slot: int) -> None:
        """Discard one item stack directly from the local warehouse."""
        with self.store.lock:
            if self.store.state.storage.pop(slot, None) is None:
                return
            self.store.save()
        self.send_text(f"{op(ServerOpcode.OPEN_STORAGE)}:5:{slot}")

    def _send_storage_positions(self) -> None:
        """Refresh warehouse positions using ItemSortInfo.decode2 field order."""
        encoded = "@".join(
            f"{item.item_id}&{item.slot}&{_safe_item_quantity(item.item_id, item.quantity)}&{item.unique_id}"
            for item in sorted(self.store.state.storage.values(), key=lambda value: value.slot)
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.OPEN_STORAGE)}:6:{self.store.state.storage_capacity}:"
            f"{self.store.state.storage_money}:{encoded}"
        )

    def _original_item_node(self, raw: str) -> bytes:
        """Encode ItemNode with the concrete IItem object used by reward cells."""
        if raw in {"", "-"}:
            return struct.pack("<ihhB", 0, 0, 0, 0)
        values = raw.split("&")
        item_id = self._safe_int(values[1], 0) if len(values) > 1 else 0
        slot = self._safe_int(values[2], 0) if len(values) > 2 else 0
        quantity = max(1, self._safe_int(values[3], 1)) if len(values) > 3 else 1
        unique_id = self._safe_int(values[9], 0) if len(values) > 9 else 0
        aptitude = self._safe_int(values[10], 0) if len(values) > 10 else 0
        star = self._safe_int(values[22], 0) if len(values) > 22 else 0
        item = InventoryItem(
            item_id=item_id,
            slot=slot,
            quantity=quantity,
            unique_id=unique_id,
            aptitude=max(1, aptitude) if aptitude else 2,
            max_endure=self._safe_int(values[11], 100) if len(values) > 11 else 100,
            endure=self._safe_int(values[12], 100) if len(values) > 12 else 100,
            base_attr_type=self._safe_int(values[13], op(EquipmentAttribute.ATTACK))
            if len(values) > 13
            else op(EquipmentAttribute.ATTACK),
            base_attr_value=self._safe_int(values[14], 40) if len(values) > 14 else 40,
            born_attr_value=self._safe_int(values[15], 0) if len(values) > 15 else 0,
            strength_value=self._safe_int(values[16], 0) if len(values) > 16 else 0,
            strength_level=max(0, star),
            strength_info=[True] * max(0, star),
        )
        return struct.pack("<ihh", item_id, aptitude, star) + self._original_item_payload(item)
