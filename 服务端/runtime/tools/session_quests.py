"""Quests, achievements and daily tasks.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits QuestsMixin."""
from __future__ import annotations

import base64
import json
import struct
import time
from datetime import date
from game_data_catalog import (
    AchievementDefinition,
    EquipmentPosition,
    GAME_DATA_CATALOG,
    ItemId,
    OriginalQuestDefinition,
    QuestObjective,
    QuestObjectiveKind,
    StatType,
)
from game_entities import InventoryItem
from protocol import ClientOpcode, OriginalPacketReader, ServerOpcode, op
from server_support import (
    BeginUiEffect,
    CHARACTER_EQUIPPED_POSITIONS,
    CultivationRequestAction,
    InventoryType,
    KUN_CHONG_EQUIPPED_POSITIONS,
    NpcQuestStatus,
    OriginalQuestProgress,
    QuestAction,
    QuestListUpdateAction,
    QuestState,
    build_original_object_buffer,
)
from typing import Any
from world_map import NpcState

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class QuestsMixin:
    def _original_request_text(self, opcode: int, payload: bytes) -> str | None:
        """Translate common little-endian desktop requests to existing handlers."""
        prefix = str(opcode)
        try:
            if opcode == op(ClientOpcode.CHARLIST_REQUEST):
                return prefix
            if opcode == op(ClientOpcode.CREATE_CHAR):
                reader = OriginalPacketReader(payload)
                values = {
                    "name": reader.utf(),
                    "job": reader.integer(),
                    "face": reader.integer(),
                    "hair": reader.integer(),
                    "gender": reader.integer(),
                }
                return json.dumps(values, ensure_ascii=False, separators=(",", ":"))
            if opcode == op(ClientOpcode.GENERATE_CHAR_NAME):
                return prefix
            if opcode == op(ClientOpcode.CHANGE_NAMES) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {1, 12} and reader.remaining >= 2:
                    values.append(reader.utf())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CHANGE_CHANNEL) and payload:
                return f"{prefix}:{payload[0]}"
            if opcode == op(ClientOpcode.EDO_TENSEI_CONTROL) and len(payload) >= 5:
                nonce = struct.unpack_from("<i", payload, 0)[0]
                controlled = bool(payload[4])
                return f"{prefix}:{nonce}:{str(controlled).lower()}"
            if opcode == op(ClientOpcode.AUTO_SELL_CONFIG) and len(payload) >= 16:
                flags, max_level, job_mask, max_quality = struct.unpack_from(
                    "<4i", payload, 0
                )
                return f"{prefix}:{flags}:{max_level}:{job_mask}:{max_quality}"
            if opcode == op(ClientOpcode.NEWS):
                return prefix
            if opcode == op(ClientOpcode.EFFECT_SWITCH) and len(payload) >= 8:
                values = struct.unpack_from("<2i", payload, 0)
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.PORTAL_PANEL) and len(payload) >= 5:
                reader = OriginalPacketReader(payload)
                return f"{prefix}:{reader.integer()}:{str(reader.boolean()).lower()}"
            if opcode == op(ClientOpcode.MOVE_PLAYER):
                fields = self._decode_original_movement(payload)
                return prefix + ":" + ":".join(str(value) for value in fields)
            if opcode in {
                op(ClientOpcode.MOB_ATTACK),
                op(ClientOpcode.CLOSE_RANGE_ATTACK),
                op(ClientOpcode.RANGED_ATTACK),
                op(ClientOpcode.MAGIC_ATTACK),
            }:
                return self._decode_original_attack_request(opcode, payload)
            if opcode == op(ClientOpcode.TAKE_DAMAGE):
                reader = OriginalPacketReader(payload)
                values: list[Any] = [reader.integer() for _ in range(6)]
                values.extend((reader.boolean(), reader.byte(signed=True), reader.boolean()))
                return prefix + ":" + ":".join(str(value).lower() for value in values)
            if opcode == op(ClientOpcode.CHAT):
                reader = OriginalPacketReader(payload)
                message = reader.utf()
                if reader.remaining >= 2:
                    reader.object_buffer()
                return f"{prefix}:{message}"
            if opcode == op(ClientOpcode.COUPLE_ATTACK):
                reader = OriginalPacketReader(payload)
                values: list[Any] = [reader.integer(), reader.integer()]
                values.extend(
                    (
                        reader.byte(signed=True),
                        reader.byte(signed=True),
                        reader.byte(),
                    )
                )
                values.extend(reader.integer() for _ in range(6))
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.PLAYER_ATTACK):
                return self._decode_original_player_attack_request(opcode, payload)
            if opcode == op(ClientOpcode.PLAYER_DAMAGE):
                reader = OriginalPacketReader(payload)
                values = [reader.integer() for _ in range(5)]
                values.extend((reader.boolean(), reader.byte(signed=True)))
                return prefix + ":" + ":".join(str(value).lower() for value in values)
            if opcode == op(ClientOpcode.PET_ATTACK):
                return self._decode_original_pet_attack_request(opcode, payload)
            if opcode in {
                op(ClientOpcode.NPC_TALK),
                op(ClientOpcode.ITEM_PICKUP),
            } and len(payload) >= 4:
                return f"{prefix}:{struct.unpack_from('<i', payload)[0]}"
            if opcode == op(ClientOpcode.NPC_TALK_MORE) and len(payload) >= 2:
                command_type, mode = struct.unpack_from("<bb", payload)
                return f"{prefix}:{command_type}:{mode}"
            if opcode == op(ClientOpcode.NPC_TALK_MORE_EX) and len(payload) >= 5:
                command_type = struct.unpack_from("<b", payload)[0]
                value = struct.unpack_from("<i", payload, 1)[0]
                return f"{prefix}:{command_type}:{value}"
            if opcode == op(ClientOpcode.ITEM_MOVE) and len(payload) >= 7:
                item_type = payload[0]
                source, destination, quantity = struct.unpack_from("<hhh", payload, 1)
                return f"{prefix}:{item_type}:{source}:{destination}:{quantity}"
            if opcode == op(ClientOpcode.ITEM_SORT) and payload:
                return f"{prefix}:{payload[0]}"
            if opcode == op(ClientOpcode.QUEST_ACTION) and len(payload) >= 5:
                values: list[int] = [payload[0], struct.unpack_from('<i', payload, 1)[0]]
                if len(payload) >= 9:
                    values.append(struct.unpack_from('<i', payload, 5)[0])
                if len(payload) >= 13:
                    values.append(struct.unpack_from('<i', payload, 9)[0])
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CHANGE_MAP) and len(payload) >= 9:
                reason = payload[0]
                target_object, portal_id = struct.unpack_from("<ii", payload, 1)
                return f"{prefix}:{reason}:{target_object}:{portal_id}"
            if opcode == op(ClientOpcode.HEAL_OVER_TIME) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.EXCHANGE_ACTION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action == 1 and reader.remaining >= 2:
                    values.append(reader.utf())
                elif action == 2 and reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CHAR_INFO_REQUEST) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if reader.remaining >= 4:
                    values.append(reader.integer())
                if action == 2 and reader.remaining >= 8:
                    values.append(int(reader.double()))
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CHAR_SEARCH):
                reader = OriginalPacketReader(payload)
                search_id = reader.integer()
                mode = reader.byte()
                values: list[Any] = [search_id, mode]
                if mode == 1 and reader.remaining >= 2:
                    values.append(reader.utf())
                elif mode == 2 and reader.remaining >= 2:
                    data = reader.object_buffer()
                    values.append(
                        json.dumps(
                            data,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                    )
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.MOVETO_NPCMAP) and len(payload) >= 20:
                reader = OriginalPacketReader(payload)
                return prefix + ":" + ":".join(
                    str(reader.integer()) for _ in range(5)
                )
            if opcode == op(ClientOpcode.HERO_ACTION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action == 1 and reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.REWASH_AP):
                reader = OriginalPacketReader(payload)
                return prefix + ":" + ":".join(str(reader.short()) for _ in range(4))
            if opcode == op(ClientOpcode.MIXIN):
                reader = OriginalPacketReader(payload)
                action = reader.integer()
                data = reader.object_buffer() if reader.remaining >= 2 else {}
                return (
                    prefix
                    + f":{action}:"
                    + json.dumps(data or {}, ensure_ascii=False, separators=(",", ":"))
                )
            if opcode == op(ClientOpcode.DISTRIBUTE_AP):
                reader = OriginalPacketReader(payload)
                return prefix + ":" + ":".join(str(reader.short()) for _ in range(4))
            if opcode == op(ClientOpcode.DISTRIBUTE_AUTO_AP):
                return prefix
            if opcode == op(ClientOpcode.PET_ACTION):
                return self._decode_original_pet_action_request(opcode, payload)
            if opcode == op(ClientOpcode.TUTOR) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CHANGE_KEYMAP):
                reader = OriginalPacketReader(payload)
                data = reader.object_buffer()
                return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            if opcode == op(ClientOpcode.SECOND_LEVEL_PASSWORD) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                string_counts = {
                    0: 0,
                    1: 2,
                    2: 3,
                    3: 4,
                    4: 4,
                    5: 0,
                    6: 4,
                    7: 3,
                    8: 1,
                    9: 0,
                }
                if action not in string_counts:
                    return None
                values = [reader.utf() for _ in range(string_counts[action])]
                if reader.remaining:
                    return None
                return json.dumps(
                    {"action": action, "values": values},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            if opcode == op(ClientOpcode.QUEST_INFO) and payload:
                return f"{prefix}:{payload[0]}"
            if opcode == op(ClientOpcode.FRIENDLIST) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {1, 2, 3, 4, 6, 7, 9, 10, 14, 15, 22, 23, 27, 29}:
                    if reader.remaining >= 4:
                        values.append(reader.integer())
                elif action in {20, 21, 39}:
                    while reader.remaining >= 4:
                        values.append(reader.integer())
                elif action == 8:
                    values.extend((reader.integer(), reader.utf()))
                    if reader.remaining >= 2:
                        values.append(
                            json.dumps(
                                reader.object_buffer(),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                        )
                elif action == 28:
                    values.append(reader.utf())
                    if reader.remaining >= 2:
                        values.append(
                            json.dumps(
                                reader.object_buffer(),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                        )
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.PARTY_OPERATION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {3, 5, 6, 9, 11} and reader.remaining >= 4:
                    values.append(reader.integer())
                elif action in {4, 8, 13, 14} and reader.remaining >= 2:
                    values.append(reader.utf())
                elif action == 12:
                    values.append(reader.integer())
                    values.append(reader.utf())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.PLAYER_INTERACTION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action == 0 and reader.remaining:
                    interaction_type = reader.byte()
                    values.append(interaction_type)
                    if interaction_type == 4 and reader.remaining >= 2:
                        values.extend((reader.utf(), reader.integer()))
                elif action in {2, 3, 4, 13, 15, 17, 19} and reader.remaining >= 4:
                    values.append(reader.integer())
                elif action == 14:
                    values.extend((reader.integer(), reader.integer()))
                elif action == 18:
                    values.extend((int(reader.double()), reader.integer()))
                elif action == 6:
                    values.append(reader.utf())
                    if reader.remaining >= 2:
                        values.append(
                            json.dumps(
                                reader.object_buffer(),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                        )
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.STALL_ACTION) and len(payload) >= 4:
                reader = OriginalPacketReader(payload)
                action = reader.integer()
                values: list[Any] = [action]
                if action == 0:
                    values.extend((reader.integer(), reader.integer()))
                elif action == 1:
                    values.extend(
                        (
                            reader.integer(),
                            reader.utf(),
                            reader.integer(),
                            reader.integer(),
                        )
                    )
                elif action == 2:
                    values.append(reader.integer())
                elif action == 3:
                    values.extend((reader.integer(), reader.utf()))
                elif action == 4:
                    values.extend(
                        (
                            reader.byte(),
                            reader.short(False),
                            reader.short(False),
                            reader.integer(),
                            reader.integer(),
                        )
                    )
                elif action == 5:
                    values.extend((int(reader.double()), reader.integer(), reader.integer()))
                elif action == 6:
                    values.append(reader.integer())
                elif action == 7:
                    values.extend((reader.integer(), reader.utf(), reader.integer()))
                elif action == 8:
                    values.extend((reader.byte(), reader.integer(), reader.integer()))
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.TOWER_ACTION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {1, 3} and reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.BOUNTY_ACTION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action == 0:
                    values.extend((reader.byte(), reader.utf(), reader.integer()))
                elif action == 1:
                    values.append(reader.utf())
                elif action == 2:
                    target_id = reader.integer()
                    gold_lo = reader.integer(signed=False)
                    gold_hi = reader.integer()
                    gold = gold_hi * 4_294_967_296 + gold_lo
                    yb = reader.integer()
                    required_kills = reader.integer()
                    duration_hours = reader.integer()
                    item_count = reader.byte()
                    items = []
                    for _ in range(min(item_count, 12)):
                        items.append(f"{reader.short(False)},{reader.integer()}")
                    anonymous = reader.byte()
                    note = reader.utf().replace(":", "：")
                    values.extend(
                        (
                            target_id,
                            gold,
                            yb,
                            required_kills,
                            duration_hours,
                            ";".join(items) or "-",
                            anonymous,
                            note,
                        )
                    )
                elif action in {3, 4, 5, 6}:
                    low = reader.integer(signed=False)
                    high = reader.integer()
                    values.append(high * 4_294_967_296 + low)
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.AUCTION_ACTION) and len(payload) >= 4:
                reader = OriginalPacketReader(payload)
                action = reader.integer()
                values: list[Any] = [action]
                if action == 1:
                    values.extend(
                        (
                            reader.short(False),
                            reader.integer(),
                            reader.integer(),
                            reader.integer(),
                            reader.integer(),
                        )
                    )
                elif action == 2:
                    values.extend(
                        (reader.integer(), reader.integer(), int(reader.boolean()))
                    )
                elif action in {3, 4}:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CHAT_MESSAGE):
                reader = OriginalPacketReader(payload)
                values: list[Any] = [
                    reader.byte(),
                    reader.integer(signed=False),
                    reader.utf(),
                    reader.utf(),
                    reader.integer(),
                ]
                tag = reader.object_buffer() if reader.remaining >= 2 else None
                values.extend(
                    (
                        json.dumps(tag, ensure_ascii=False, separators=(",", ":")),
                        reader.utf(),
                        reader.integer(),
                        reader.integer(),
                        reader.integer(),
                    )
                )
                # Existing handler order is charType/positions/msgType/targetType/
                # targetId/text/tag/targetName.
                msg_type, positions, message, _name, _char_id, encoded_tag, target_name, target_id, char_type, target_type = values
                return ":".join(
                    str(value)
                    for value in (
                        prefix,
                        char_type,
                        positions,
                        msg_type,
                        target_type,
                        target_id,
                        message,
                        encoded_tag,
                        target_name,
                    )
                )
            if opcode == op(ClientOpcode.MOVE_LIFE):
                reader = OriginalPacketReader(payload)
                mode = reader.byte()
                object_id = reader.integer()
                reader.short(signed=False)  # move id
                reader.byte()  # action
                reader.byte()  # extra data
                start_x = reader.short()
                start_y = reader.short()
                final_x, final_y = self._decode_original_movement_list(
                    reader.data,
                    reader.pos,
                    start_x,
                    start_y,
                )
                return f"{prefix}:{mode}:{object_id}:0:0:{final_x}:{final_y}"
            if opcode == op(ClientOpcode.USE_ITEM):
                reader = OriginalPacketReader(payload)
                slot = reader.short()
                item_id = reader.integer()
                automatic = reader.boolean()
                extra = reader.object_buffer() if reader.remaining >= 2 else None
                return ":".join(
                    (
                        prefix,
                        str(slot),
                        str(item_id),
                        json.dumps(extra, ensure_ascii=False, separators=(",", ":"))
                        if extra is not None
                        else "-",
                        "true" if automatic else "false",
                    )
                )
            if opcode == op(ClientOpcode.CASH_MONEY):
                return prefix
            if opcode == op(ClientOpcode.CASH_CATEGORY):
                reader = OriginalPacketReader(payload)
                values = [reader.integer() for _ in range(4)]
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CASH_SEARCH):
                reader = OriginalPacketReader(payload)
                values: list[Any] = [reader.integer(), reader.utf()]
                values.extend(reader.integer() for _ in range(4))
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CASH_SHOPPING):
                reader = OriginalPacketReader(payload)
                return prefix + ":" + ":".join(str(reader.integer()) for _ in range(3))
            if opcode in {
                op(ClientOpcode.CASH_CATEGORY_EXTEND),
                op(ClientOpcode.CASH_STORAGE_EXTEND),
            }:
                return prefix
            if opcode == op(ClientOpcode.CASH_ITEM_INFO):
                return f"{prefix}:{OriginalPacketReader(payload).integer()}"
            if opcode == op(ClientOpcode.BIGUAN):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if action == 1 and reader.remaining:
                    values.append(reader.byte())
                elif action == 3 and reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.XIUXING):
                reader = OriginalPacketReader(payload)
                action = reader.integer()
                data = reader.object_buffer() if reader.remaining >= 2 else {}
                if reader.remaining:
                    return None
                return ":".join(
                    (
                        prefix,
                        str(action),
                        json.dumps(
                            data,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                    )
                )
            if opcode == op(ClientOpcode.FUDAI) and payload:
                reader = OriginalPacketReader(payload)
                values = [reader.byte()]
                while reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.MAI) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                while reader.remaining >= 4:
                    values.append(reader.integer())
                if reader.remaining:
                    values.append(reader.byte())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.GIFT):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {1, 51, 52, 61} and reader.remaining >= 4:
                    values.append(reader.integer())
                elif action == 11 and reader.remaining:
                    values.append(reader.byte())
                elif action == 41 and reader.remaining >= 2:
                    values.append(reader.utf())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.PAI_HANG):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if reader.remaining >= 4:
                    values.append(reader.integer())
                if action == 0 and reader.remaining:
                    values.append(1 if reader.boolean() else 0)
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.MAP_FLAG_ACTION):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if action in {1, 2} and reader.remaining >= 4:
                    values.append(reader.integer())
                elif action == 3:
                    while reader.remaining >= 4:
                        values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.PVE_ACTION):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if action == 1 and reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.NPC_SHOP):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action == 0:
                    values.extend((reader.integer(), reader.short()))
                elif action == 1:
                    values.extend((reader.short(), reader.integer(), reader.short()))
                elif action == 2:
                    values.append(reader.short())
                elif action == 3:
                    values.append(1 if reader.boolean() else 0)
                elif action == 4:
                    values.extend((reader.integer(), reader.integer()))
                elif action == 5:
                    values.extend((reader.integer(), reader.integer(), reader.integer()))
                elif action == 7:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.MONEY_SELL):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {0, 1}:
                    values.extend(
                        (
                            1 if reader.boolean() else 0,
                            reader.integer(),
                            reader.integer(),
                            reader.integer(),
                        )
                    )
                elif action == 2:
                    values.extend(
                        (reader.integer(), reader.integer(), reader.integer())
                    )
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.STORAGE):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action == 1:
                    values.extend((reader.integer(), reader.integer()))
                elif action in {2, 3}:
                    values.extend((reader.integer(), reader.integer()))
                elif action in {4, 5, 6}:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.CHAR_CONFIG):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                if action == 0:
                    return "0"
                config = reader.object_buffer() if reader.remaining >= 2 else {}
                return json.dumps(config or {}, ensure_ascii=False, separators=(",", ":"))
            if opcode == op(ClientOpcode.ITEM_SPLIT):
                reader = OriginalPacketReader(payload)
                return f"{prefix}:{reader.integer()}:{reader.integer()}"
            if opcode == op(ClientOpcode.SKILL_CHANGE):
                reader = OriginalPacketReader(payload)
                return f"{prefix}:{reader.byte()}:{reader.integer()}"
            if opcode == op(ClientOpcode.MAKE_ALIVE):
                reader = OriginalPacketReader(payload)
                return f"{prefix}:{reader.byte()}:{reader.integer()}"
            if opcode == op(ClientOpcode.COPY_ACTION):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {1, 3} and reader.remaining >= 4:
                    values.append(reader.integer())
                elif action == 2 and reader.remaining:
                    values.append(reader.byte())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.XIULIAN_ACTION):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                data = reader.object_buffer() if reader.remaining >= 2 else {}
                if reader.remaining:
                    return None
                return f"{prefix}:{action}:" + json.dumps(
                    data or {}, ensure_ascii=False, separators=(",", ":")
                )
            if opcode == op(ClientOpcode.BAO_XIANG_ACTION):
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if reader.remaining >= 4:
                    values.append(reader.integer())
                if action == 2 and reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.STOP_AGGRO) and len(payload) >= 4:
                return f"{prefix}:{OriginalPacketReader(payload).integer()}"
            if opcode == op(ClientOpcode.BUFF_HECHENG) and len(payload) >= 4:
                reader = OriginalPacketReader(payload)
                action = reader.integer()
                data = reader.object_buffer() if reader.remaining >= 2 else {}
                return f"{prefix}:{action}:" + json.dumps(
                    data or {}, ensure_ascii=False, separators=(",", ":")
                )
            if opcode == op(ClientOpcode.BANGHUI) and len(payload) >= 2:
                return self._decode_original_banghui_request(opcode, payload)
            if opcode == op(ClientOpcode.MOB_SKILL):
                return self._decode_original_mob_skill_request(opcode, payload)
            if opcode == op(ClientOpcode.CAN_JUAN_ACTION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if reader.remaining >= 8:
                    values.append(int(reader.double()))
                if reader.remaining >= 4:
                    values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.HOKAGE_COLLECTION) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {1, 2, 6} and reader.remaining >= 5:
                    values.extend((reader.integer(), reader.byte()))
                elif action == 3 and reader.remaining >= 4:
                    # Reward claims are exactly action:byte + rewardId:int.
                    # Requiring a fifth byte discarded the reward id and made
                    # every native charm-reward button a no-op.
                    values.append(reader.integer())
                elif action == 5 and reader.remaining >= 8:
                    values.extend((reader.integer(), reader.integer()))
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.HUODONG_ACTION) and payload:
                return f"{prefix}:{OriginalPacketReader(payload).byte()}"
            if opcode == op(ClientOpcode.CZHUODONG) and len(payload) >= 4:
                reader = OriginalPacketReader(payload)
                command = reader.integer()
                params = reader.object_buffer() if reader.remaining >= 2 else {}
                return f"{prefix}:{command}:" + json.dumps(
                    params or {}, ensure_ascii=False, separators=(",", ":")
                )
            if opcode == op(ClientOpcode.VIP) and payload:
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values = [action]
                if action == 7 and reader.remaining >= 4:
                    values.append(reader.integer())
                elif action == 8:
                    if reader.remaining >= 4:
                        values.append(reader.integer())
                    if reader.remaining >= 4:
                        values.append(reader.integer())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.NINJA_3V3_ACTION) and payload:
                # Ninja3v3Processor writes a byte action followed by one of
                # the fixed native layouts below.  Decode it here instead of
                # feeding UTF fields through the generic integer loop.
                reader = OriginalPacketReader(payload)
                action = reader.byte()
                values: list[Any] = [action]
                if action in {0, 1, 2, 3, 14, 16, 21, 22, 23}:
                    if reader.remaining:
                        return None
                elif action in {4, 5, 7, 8, 11, 12, 15, 17, 18}:
                    values.append(reader.integer())
                elif action == 6:
                    values.append(reader.integer())
                    values.append(reader.utf().replace(":", "："))
                elif action in {9, 10}:
                    values.append(reader.utf().replace(":", "："))
                elif action in {13, 19, 20}:
                    values.extend((reader.integer(), reader.integer()))
                else:
                    return None
                if reader.remaining:
                    return None
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode in {
                op(ClientOpcode.OPEN_PVP_ACTION),
                op(ClientOpcode.CHENG_JIU),
                op(ClientOpcode.HUO_DONG_PANEL),
                op(ClientOpcode.PK_ACTION),
                op(ClientOpcode.CARD_ACTION),
                op(ClientOpcode.ITEM_CHANGE),
                op(ClientOpcode.AN_QI),
                op(ClientOpcode.HANG_ACTION),
                op(ClientOpcode.XIELUNYAN_ACTION),
                op(ClientOpcode.SPIRIT_ACTION),
                op(ClientOpcode.WAR_PANEL_ACTION),
                op(ClientOpcode.WAR_WORLDCUP),
                op(ClientOpcode.WAR_3V3_PANEL_ACTION),
                op(ClientOpcode.ROU_QUAN),
                op(ClientOpcode.LUN_HUI_YAN),
                op(ClientOpcode.JIE_YIN),
                op(ClientOpcode.MUYE_BATTLE),
                op(ClientOpcode.HUO_YUE),
                op(ClientOpcode.LOCAL_PK_ACTION),
                op(ClientOpcode.WORLD_BOSS),
                # Keep this fallback for malformed/legacy clients; valid
                # 2343 packets use the typed decoder above.
                op(ClientOpcode.NINJA_3V3_ACTION),
                op(ClientOpcode.LING),
                op(ClientOpcode.RENJU),
            } and payload:
                reader = OriginalPacketReader(payload)
                values: list[Any] = [reader.byte()]
                while reader.remaining >= 4:
                    values.append(reader.integer())
                while reader.remaining:
                    values.append(reader.byte())
                return prefix + ":" + ":".join(str(value) for value in values)
            if opcode == op(ClientOpcode.WAR_3V3_FLAG_OCCUPATION) and len(payload) >= 4:
                return f"{prefix}:{OriginalPacketReader(payload).integer()}"
            if opcode == op(ClientOpcode.WAR_3V3_LEAVE):
                return prefix
            if opcode == op(ClientOpcode.WANG_LIST):
                return prefix
        except (IndexError, struct.error, ValueError):
            return None
        return None

    def _decode_original_attack_request(self, opcode: int, payload: bytes) -> str:
        """Decode the native AttackInfo claim used by the local PvE predictor."""
        reader = OriginalPacketReader(payload)
        is_player = reader.byte(signed=True)
        character_id = reader.integer()
        pet_uid = int(reader.double())
        target_count = reader.byte()
        damage_count = reader.byte()
        skill_trigger = reader.boolean()
        skill_level = reader.byte()
        skill_id = reader.integer()
        stance = reader.byte()
        direction = reader.byte(signed=True)
        target_claims: list[str] = []
        for _ in range(target_count):
            object_id = reader.integer()
            alive = reader.boolean()
            damages: list[str] = []
            for _ in range(damage_count):
                damage = max(0, reader.integer())
                critical = reader.byte()
                damages.append(f"{damage}*{critical}")
            target_claims.append(
                f"{object_id}&{str(alive).lower()}&"
                f"{'!'.join(damages) if damages else '0*0'}"
            )
        fields: list[Any] = [
            is_player,
            character_id,
            pet_uid,
            self.character.level,
            damage_count,
            target_count,
            (target_count << 4) + damage_count,
            str(skill_trigger).lower(),
            skill_level,
            skill_id,
            stance,
            direction,
            "@".join(target_claims) or "-",
        ]
        if opcode == op(ClientOpcode.RANGED_ATTACK) and reader.remaining >= 4:
            fields.extend((reader.short(), reader.short()))
        return str(opcode) + ":" + ":".join(str(value) for value in fields)

    def _decode_original_player_attack_request(self, opcode: int, payload: bytes) -> str:
        """Decode PlayerAttackInfo.encode into the shared authoritative PVP handler."""
        reader = OriginalPacketReader(payload)
        values: list[Any] = [reader.integer() for _ in range(5)]
        values.extend((reader.byte(signed=True), reader.byte(signed=True), reader.byte()))
        values.extend(reader.integer() for _ in range(4))
        for _ in range(4):
            count = max(0, min(reader.integer(), 256))
            values.append("@".join(str(reader.integer()) for _ in range(count)) or "-")
        tag = reader.object_buffer() if reader.remaining >= 2 else None
        values.append(json.dumps(tag, ensure_ascii=False, separators=(",", ":")))
        return str(opcode) + ":" + ":".join(str(value) for value in values)

    def _decode_original_banghui_request(self, opcode: int, payload: bytes) -> str:
        """Decode the established guild action layouts without changing guild behavior."""
        reader = OriginalPacketReader(payload)
        action = reader.short(signed=False)
        values: list[Any] = [action]
        if action == 1 and reader.remaining >= 2:
            name = reader.utf()
            notice = reader.utf()
            flag_name = reader.utf()
            flag_style = reader.integer()
            flag_color = reader.integer()
            values.extend((flag_style, name, notice, flag_name, flag_color))
        elif action in {7, 8, 21} and reader.remaining >= 2:
            values.append(reader.utf())
        elif action == 16 and reader.remaining >= 6:
            values.extend((reader.integer(), reader.utf()))
        elif action == 12 and reader.remaining >= 2:
            decoded = reader.object_buffer() or []
            if isinstance(decoded, dict):
                rows = [decoded] if "itemid" in decoded else list(decoded.values())
            elif isinstance(decoded, list):
                rows = decoded
            else:
                rows = []
            values.append(
                "@".join(
                    f"{self._safe_int(row.get('itemid'), -1)}&"
                    f"{max(0, self._safe_int(row.get('count'), 0))}"
                    for row in rows
                    if isinstance(row, dict)
                )
            )
        else:
            while reader.remaining >= 4:
                values.append(reader.integer())
        return str(opcode) + ":" + ":".join(str(value) for value in values)

    def _request_copy_entry(self, copy_id: int) -> None:
        """Validate the selected copy and open its original confirmation countdown."""
        self._refresh_copy_day()
        definition = self._copy_definition(copy_id)
        if definition is None:
            self._send_system_chat("这个副本没有可用的本地地图。")
            return
        map_id, required_level = definition
        config = GAME_DATA_CATALOG.copy_config(copy_id)
        if config is not None and not self._copy_open_now(copy_id, config):
            self._send_system_chat("该副本当前没有开放。")
            return
        if self.character.level < required_level:
            self._send_system_chat(f"进入该副本需要达到 {required_level} 级。")
            return
        if GAME_DATA_CATALOG.get_map(map_id) is None:
            self._send_system_chat("副本地图资源尚未恢复。")
            return
        if self.active_copy_id is not None or self.active_hero_copy_id is not None:
            self._send_system_chat("当前已经在副本中，不能重复进入。")
            return
        members = [self]
        if config is not None:
            members = self._copy_party_members(config)
            if self._safe_int(config.get("teamType"), 3) == 2 and len(members) < 2:
                self._send_system_chat("该副本需要至少两名队员在同一地图才能进入。")
                return
            if any(member.character.level < required_level for member in members):
                self._send_system_chat(f"队伍成员需要全部达到 {required_level} 级。")
                return
        if copy_id in GAME_DATA_CATALOG.visible_copy_ids() and copy_id != self.XIULIAN_COPY_ID:
            repeat_until_clear = bool(
                config is not None and self._safe_int(config.get("through"), 0) > 0
            )
            for member in members:
                if (
                    repeat_until_clear
                    and member.store.state.progression.stage_progress.get(
                        f"副本周通关:{copy_id}", 0
                    ) == self._current_week_key()
                ):
                    self._send_system_chat(
                        f"队员{member.character.name}本周已经通关该副本。"
                    )
                    return
                item_id, quantity = member._copy_repeat_requirement(copy_id)
                if quantity and item_id <= 0 and not repeat_until_clear:
                    self._send_system_chat(
                        f"队员{member.character.name}今天的副本次数已经用完。"
                    )
                    return
                if (
                    quantity
                    and not repeat_until_clear
                    and member._inventory_item_quantity(item_id) < quantity
                ):
                    self._send_system_chat(
                        f"队员{member.character.name}再次进入需要 {quantity} 个副本令。"
                    )
                    return
        self.pending_copy_id = copy_id
        self.pending_copy_enter_at = time.monotonic() + 5.0
        self.send_text(
            f"{op(ServerOpcode.COPY_ACTION)}:1:{self._copy_client_id(copy_id)}:5"
        )

    def handle_char_info_request(self, read_str: str) -> None:
        """Return self or online-player data in the original character-info layouts."""
        fields = self._request_fields(read_str, ClientOpcode.CHAR_INFO_REQUEST)
        if len(fields) < 2:
            return
        action = self._safe_int(fields[0], -1)
        target_id = self._safe_int(fields[1], -1)
        target_session = self._character_info_session(target_id)
        if action in (0, 1, 2, 4, 6) and target_session is None:
            if action in (0, 4):
                self.send_text(f"{op(ServerOpcode.CHAR_INFO)}:0:-1")
            elif action == 1:
                self.send_text(f"{op(ServerOpcode.CHAR_INFO)}:1:-1")
            elif action == 2:
                self.send_text(f"{op(ServerOpcode.PET_INFO)}:-1:-")
            elif action == 6:
                self.send_text(f"{op(ServerOpcode.CHAR_INFO)}:2:-1")
            return
        if action in (0, 4):
            if action == 4:
                self._send_target_player_info(target_session)
                # 「查看信息」这一发在原版是 `UI.as:674-677 clickCharacter()` →
                # `Client.as:4310 requestCharFullInfo()` ⇒ 要回的是**对方完整的
                # CharacterFullInfo**（喂「人物属性」窗），不只是喂顶栏的 1284 血蓝。
                # 字段表复用旁边 action 0 那个 builder（`_full_character_info_fields`），
                # 只把 action 段写成 4；**用目标的数据、发到我这条连接上**
                # （同文件 `_send_foreign_pet_info_to(self, ...)` 的套路）。
                self.send_text(
                    ":".join(
                        str(value)
                        for value in target_session._full_character_info_fields(
                            ServerOpcode.CHAR_INFO,
                            4,
                        )
                    )
                )
            else:
                self.send_text(
                    ":".join(
                        str(value)
                        for value in target_session._full_character_info_fields()
                    )
                )
        elif action == 1:
            self.send_text(
                ":".join(
                    str(value)
                    for value in target_session._simple_character_info_fields()
                )
            )
        elif action == 2:
            pet_unique_id = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
            target_session._send_foreign_pet_info_to(self, pet_unique_id)
        elif action == 3:
            monster = self.monsters.get(target_id)
            if monster is not None:
                self.send_text(
                    f"{op(ServerOpcode.TARGET_INFO)}:{monster.object_id}:0:"
                    f"{monster.template_id}:{monster.hp}:{monster.max_hp}:0:0"
                )
        elif action == 5 and self.character.map_id in self.MAP_FLAG_LOCATIONS:
            self.send_text(
                f"{op(ServerOpcode.TARGET_INFO)}:{target_id}:2:1:"
                f"10000:10000:0:0"
            )
        elif action == 6:
            self.send_text(
                ":".join(
                    str(value)
                    for value in target_session._flower_character_info_fields(
                        self.account_id,
                        reward_level=self.character.level,
                    )
                )
            )

    @staticmethod
    def _valid_second_level_question(value: str) -> bool:
        return 1 <= len(value.strip()) <= 80

    def _send_achievement_search(self, fields: list[str]) -> None:
        """Return the exact 1-based, end-exclusive page requested by the Flash window."""
        if len(fields) < 4:
            return
        tab_id = self._safe_int(fields[0], 0)
        begin_index = max(1, self._safe_int(fields[1], 1))
        end_index = max(begin_index, self._safe_int(fields[2], begin_index))
        filter_type = self._safe_int(fields[3], 0)
        definitions = list(GAME_DATA_CATALOG.achievement_definitions(tab_id))
        if filter_type == 1:
            definitions = [item for item in definitions if self._achievement_is_gained(item)]
        elif filter_type == 2:
            definitions = [item for item in definitions if not self._achievement_is_gained(item)]
        page = definitions[begin_index - 1 : end_index - 1]
        rows = "@".join(
            f"{definition.index}&{self._achievement_display_value(definition)}"
            for definition in page
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.CHENG_JIU)}:0:{tab_id}:{len(definitions)}:"
            f"{begin_index}:{rows}"
        )

    def _use_achievement_title(self, tab_id: int, index: int) -> None:
        """Equip only a title from an achievement the persisted character has earned."""
        definition = next(
            (
                item
                for item in GAME_DATA_CATALOG.achievement_definitions(tab_id)
                if item.index == index
            ),
            None,
        )
        if (
            definition is None
            or not definition.title
            or not self._achievement_is_gained(definition)
        ):
            return
        with self.store.lock:
            self.store.state.progression.active_achievement_title = definition.title
            self.store.save()
        self._send_visible(
            f"{op(ServerOpcode.CHENG_JIU)}:3:{self.character.character_id}:"
            f"{definition.title}"
        )

    def _gained_achievement_definitions(self) -> tuple[AchievementDefinition, ...]:
        """Evaluate every original ChengJiu condition supported by local persisted state."""
        return tuple(
            definition
            for tab_id in GAME_DATA_CATALOG.achievement_tab_ids
            for definition in GAME_DATA_CATALOG.achievement_definitions(tab_id)
            if self._achievement_is_gained(definition)
        )

    def _refresh_achievement_completion_notices(self, *, notify: bool) -> None:
        """Persist completion edges, grant authored rewards, and show native popups."""
        progression = self.store.state.progression
        known = set(progression.notified_achievements)
        rewarded = set(progression.rewarded_achievements)
        new_rows: list[tuple[AchievementDefinition, int]] = []
        reward_rows: list[tuple[InventoryItem, bool]] = []
        reward_blocked = False
        for definition in self._gained_achievement_definitions():
            key = f"{definition.tab_id}:{definition.index}"
            if key not in known:
                known.add(key)
                new_rows.append((definition, self._achievement_value(definition) or 0))
            if key in rewarded or not definition.rewards:
                continue
            if not self._has_inventory_capacity(list(definition.rewards)):
                reward_blocked = True
                continue
            for item_id, quantity in definition.rewards:
                # 本函数由后台 runtime tick 线程定期调用，而发放奖励会改动
                # store.state.inventory。若不在 store.lock 内进行，就会与连接线程
                # enter_game 里 "持锁遍历 inventory.values()" 相撞，抛
                # RuntimeError: dictionary changed size during iteration，
                # 导致进场帧发不全（客户端现象：收不到宠物列表等）。
                # store.lock 是可重入锁，与本函数末尾的 with 段嵌套安全。
                with self.store.lock:
                    reward_rows.append(self._add_inventory_item(item_id, quantity))
            rewarded.add(key)
        if not new_rows and not reward_rows:
            if notify and reward_blocked:
                self._send_native_server_message("背包空间不足，成就奖励将在腾出空间后自动补发。", 16)
            return
        with self.store.lock:
            progression.notified_achievements = sorted(known)
            progression.rewarded_achievements = sorted(rewarded)
            self.store.save()
        for item, created in reward_rows:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        if notify:
            for definition, value in new_rows:
                self.send_text(
                    f"{op(ServerOpcode.CHENG_JIU)}:2:{definition.tab_id}:"
                    f"{definition.index}:true:{value}"
                )
            if reward_rows:
                self._send_native_server_message("成就奖励已自动发放到背包。", 8)
            elif reward_blocked:
                self._send_native_server_message("背包空间不足，成就奖励将在腾出空间后自动补发。", 16)

    def _achievement_is_gained(self, definition: AchievementDefinition) -> bool:
        """Keep unsupported online-only conditions visible but never falsely complete them."""
        if self._achievement_was_completed(definition):
            return True
        value = self._achievement_value(definition)
        return value is not None and value >= definition.target_value

    def _achievement_was_completed(self, definition: AchievementDefinition) -> bool:
        """Return whether this irreversible completion edge is already persisted."""
        key = f"{definition.tab_id}:{definition.index}"
        progression = self.store.state.progression
        return key in progression.notified_achievements or key in progression.claimed_achievements

    def _achievement_display_value(self, definition: AchievementDefinition) -> int:
        """Keep a permanently completed row at or above its authored target."""
        value = self._achievement_value(definition)
        current = max(0, value or 0)
        if self._achievement_was_completed(definition):
            return max(current, definition.target_value)
        return current

    def _achievement_value(self, definition: AchievementDefinition) -> int | None:
        """Map original ChengJiu condition names to authoritative single-player state."""
        progression = self.store.state.progression
        condition = definition.condition_type
        if condition == "JIN_RI_ZAI_XIAN":
            if progression.activity_day_key != self._activity_day_key():
                return 0
            return max(0, progression.activity_online_seconds // 60)
        if condition == "SHA_GUAI":
            return progression.total_monster_kills
        if condition == "DENG_JI":
            return self.character.level
        if condition == "JING_BI":
            return max(0, (self.store.state.money + self.store.state.storage_money) // 10_000)
        if condition == "RENG_WU":
            original_count = sum(
                max(0, progress.finish_count)
                for progress in self.store.state.original_quests.values()
            )
            legacy_count = int(self.store.state.quest.state == op(QuestState.COMPLETED))
            return original_count + legacy_count
        if condition == "WU_GONG":
            return sum(max(0, skill.level) for skill in self.store.state.skills.values())
        if condition == "JIE_YIN":
            return max(0, progression.stages.get("结印", 1))
        if condition == "JING_MAI":
            return max(0, progression.stages.get("八门", 0))
        if condition == "ZHUA_CHONG_WU":
            if definition.source_id > 0:
                return sum(
                    pet.item_id == definition.source_id
                    for pet in self.store.state.pets.values()
                )
            return len(self.store.state.pets)
        if condition == "CHONG_WU_JINT_JIE":
            stages = [
                pet.item_id % 100
                for pet in self.store.state.pets.values()
                if 100 <= pet.item_id < 200
            ]
            return int(bool(stages) and max(stages) >= definition.source_id)
        if condition == "CHONG_WU_PING_JI":
            return int(any(pet.aptitude >= 4 for pet in self.store.state.pets.values()))
        if condition == "CHONG_WU_MAN_WU_XING":
            return max((pet.savvy for pet in self.store.state.pets.values()), default=0)
        if condition == "CHONG_WU_MAN_QIAN_LI":
            return max((self._pet_maxed_potential_count(pet) for pet in self.store.state.pets.values()), default=0)
        if condition == "CHONG_WU_MAN_JI_NENG":
            return max((len(pet.skills) for pet in self.store.state.pets.values()), default=0)
        if condition in {"WU_QI_QIANG_HUA", "YI_FU_QIANG_HUA"}:
            slot = EquipmentPosition.WEAPON if condition.startswith("WU_QI") else EquipmentPosition.CLOTHES
            item = self.store.state.inventory.get(op(slot))
            return item.strength_level if item is not None else 0
        if condition in {"WU_QI_HE_CHENG", "YI_FU_HE_CHENG"}:
            slot = EquipmentPosition.WEAPON if condition.startswith("WU_QI") else EquipmentPosition.CLOTHES
            item = self.store.state.inventory.get(op(slot))
            item_definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id) if item else None
            return item_definition.stage if item_definition is not None else 0
        if condition == "QUAN_SHENG_QIANG_HUA":
            return sum(
                item.slot in {op(position) for position in CHARACTER_EQUIPPED_POSITIONS}
                and item.strength_level > 0
                for item in self.store.state.inventory.values()
            )
        if condition == "BAO_SHI_XIANG_QIAN":
            return max((len(item.inlays) for item in self.store.state.inventory.values()), default=0)
        if condition == "KUNCHONG_QIANG_HUA":
            return max(
                (
                    item.strength_level
                    for item in self.store.state.inventory.values()
                    if item.slot in {op(position) for position in KUN_CHONG_EQUIPPED_POSITIONS}
                ),
                default=0,
            )
        return None

    @staticmethod
    def _parse_czhuodong_request(read_str: str) -> tuple[int, dict[str, Any]]:
        payload = FakeFlashSession._strip_timestamp(read_str)
        parts = payload.split(":", 2)
        if parts and parts[0] == str(op(ClientOpcode.CZHUODONG)):
            command = FakeFlashSession._safe_int(parts[1] if len(parts) > 1 else 2, 2)
            raw_params = parts[2] if len(parts) > 2 else "{}"
        else:
            command = FakeFlashSession._safe_int(parts[0] if parts else 2, 2)
            raw_params = ":".join(parts[1:]) if len(parts) > 1 else "{}"
        try:
            params = json.loads(raw_params) if raw_params else {}
        except json.JSONDecodeError:
            params = {}
        return command, params if isinstance(params, dict) else {}

    def _use_item_request_fields(self, read_str: str) -> list[str]:
        """Split USE_ITEM while preserving the optional AMF3 object as one JSON field."""
        payload = self._strip_timestamp(read_str)
        prefix = f"{op(ClientOpcode.USE_ITEM)}:"
        if payload.startswith(prefix):
            payload = payload[len(prefix) :]
        head = payload.split(":", 2)
        if len(head) < 2:
            return head
        if len(head) == 2:
            return head
        slot, item_id, tail = head
        stripped = tail.lstrip()
        if not stripped.startswith(("{", "[")):
            return [slot, item_id, *tail.split(":")]
        try:
            _, end = json.JSONDecoder().raw_decode(stripped)
        except json.JSONDecodeError:
            return [slot, item_id, *tail.split(":")]
        json_text = stripped[:end]
        remainder = stripped[end:]
        if remainder.startswith(":"):
            remainder = remainder[1:]
        return [slot, item_id, json_text, *(remainder.split(":") if remainder else [])]

    ## 328 帧里 **menu 段**与 **selection 段**不是一种东西，别混：
    ##   · `menu`（服务菜单行：物品交易 / 离开 …）= `QuestDialog.as:215-255`
    ##     `new SelectionLalel(_loc3_.text, _loc3_.value)` ⇒ **整串由服务端给**，客户端不加工；
    ##   · `selection`（任务行）= `:249-345` ⇒ 服务端只给**裸任务名**，
    ##     `[类型]` 前缀、`(次数/上限)`、`（可接/进行中/可交）` 与**颜色**全在客户端拼
    ##     （`:267-313` 按 `getQuestType(quest)` 加前缀与计数、`:314-334` 按 `tag.status`
    ##     加状态并定色：进行中 #1e90ff，其余 #00ff00）。
    ## ⇒ 下面这个 `_quest_row_label` 只做**名字净化**，别在这儿加装饰。
    def _quest_row_label(self, name: str) -> str:
        """一行任务选择文字 = **裸任务名**。

        `[主线]` 前缀、`(次数/上限)`、`（可接/进行中/可交）` 三样**都是客户端拼的**：
        `QuestDialog.as:267-313`（前缀 + 计数，按 `getQuestType(quest)` 回任务配置查）与
        `:314-334`（`switch(tag.status)` 拼 `CN.QUEST_DIALOG_KEJIE` 等，顺带定色：
        进行中 #1e90ff、其余 #00ff00）。原版服务端只发名字。
        ⚠ 上一轮 #141 把这三样搬到了服务端，而客户端 `NPC对话窗.选择文案()` 那份一直留着
        ⇒ 实机打出「[主线]神奇的防具（可接）（可接）」。**别再加回来。**
        `:` 与 `&` 必须换掉 —— 帧本身拿它们当分隔符。
        """
        return name.replace(":", "\uff1a").replace("&", "\u548c")

    def _npc_quest_selections(
        self,
        npc: NpcState,
        include_automatic: bool = False,
    ) -> str:
        """Encode native QuestDialog selection rows for quests related to one NPC."""
        self._refresh_family_quest_period()
        definitions = list(GAME_DATA_CATALOG.quests_for_npc(npc.template_id))
        if include_automatic:
            definitions.extend(
                definition
                for quest_id in GAME_DATA_CATALOG.quest_ids
                if (definition := GAME_DATA_CATALOG.get_quest_definition(quest_id)) is not None
                and definition.supported
                and definition.start_npc_id == 0
            )
        rows: list[str] = []
        if npc.template_id == 27 and self.character.level >= 20:
            self._refresh_ring_quest_periods()
            daily_quest_id = self._active_ring_template_id("daily")
            daily_progress = self.store.state.original_quests.get(daily_quest_id)
            daily_status = (
                2
                if daily_progress is not None
                and QuestState(daily_progress.state) == QuestState.READY_TO_COMPLETE
                else 1 if daily_progress is not None else 0
            )
            weekly_quest_id = self._active_ring_template_id("weekly")
            weekly_progress = self.store.state.original_quests.get(weekly_quest_id)
            weekly_status = (
                2
                if weekly_progress is not None
                and QuestState(weekly_progress.state) == QuestState.READY_TO_COMPLETE
                else 1 if weekly_progress is not None else 0
            )
            daily_count = self.store.state.ring_daily_count
            if daily_count < 20 or daily_quest_id:
                rows.append(
                    self._quest_row_label("每日环任务")
                    + f"&8001&{daily_status}&{min(daily_count + 1, 20)}&20&8001"
                )
            weekly_count = self.store.state.ring_weekly_count
            if self.character.level >= 35 and (
                weekly_count < 100 or weekly_quest_id
            ):
                rows.append(
                    self._quest_row_label("周试炼任务")
                    + f"&8002&{weekly_status}&{min(weekly_count + 1, 100)}&100&8002"
                )
        escort_definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        escort_start_npc_id = (
            escort_definition.start_npc_id if escort_definition is not None else 23
        )
        if npc.template_id == escort_start_npc_id and self.character.level >= 30:
            escort = self.store.state.original_quests.get(8100)
            finish_count = escort.finish_count if escort is not None else 0
            if finish_count < 3 or (
                escort is not None
                and QuestState(escort.state)
                in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
            ):
                status = 0
                if escort is not None:
                    if QuestState(escort.state) == QuestState.ACTIVE:
                        status = 1
                    elif QuestState(escort.state) == QuestState.READY_TO_COMPLETE:
                        status = 2
                rows.append(
                    self._quest_row_label("护送任务")
                    + f"&8100&{status}&{min(finish_count + 1, 3)}&3&8100"
                )
            if self.character.level >= 35 and self._current_family() is not None:
                family_progress = self.store.state.original_quests.get(8101)
                family_count = self.store.state.progression.family_quest_count
                family_status = 0
                if family_progress is not None:
                    if QuestState(family_progress.state) == QuestState.ACTIVE:
                        family_status = 1
                    elif QuestState(family_progress.state) == QuestState.READY_TO_COMPLETE:
                        family_status = 2
                if family_count < 5 or family_status:
                    rows.append(
                        self._quest_row_label("家族任务")
                        + f"&8101&{family_status}&{min(family_count + 1, 5)}&5&8101"
                    )
        escort_end_npc_id = (
            escort_definition.end_npc_id if escort_definition is not None else 75
        )
        escort = self.store.state.original_quests.get(8100)
        if (
            npc.template_id == escort_end_npc_id
            and escort is not None
            and QuestState(escort.state)
            in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
        ):
            rows.append(
                self._quest_row_label("护送任务")
                + f"&8100&2&{min(escort.finish_count + 1, 3)}&3&8100"
            )
        for definition in {
            definition.quest_id: definition for definition in definitions
        }.values():
            # Fugaku renders 8001/8002 as wrappers.  Keep private templates
            # hidden everywhere except their receiver once they are complete.
            if 8003 <= definition.quest_id <= 8022:
                progress = self.store.state.original_quests.get(definition.quest_id)
                ring_mode = self._ring_mode_for_quest_id(definition.quest_id)
                if (
                    not ring_mode
                    or progress is None
                    or QuestState(progress.state) != QuestState.READY_TO_COMPLETE
                    or definition.end_npc_id != npc.template_id
                ):
                    continue
                rows.append(
                    self._quest_row_label(definition.name)
                    + f"&{definition.quest_id}&2&0&0&{definition.quest_id}"
                )
                continue
            if definition.quest_id in {8001, 8002, 8101}:
                continue
            progress = self.store.state.original_quests.get(definition.quest_id)
            status: int | None = None
            if self._can_start_original_quest(definition) and definition.start_npc_id in (
                npc.template_id,
                0 if include_automatic else -1,
            ):
                status = 0
            elif progress is not None:
                state = QuestState(progress.state)
                if state == QuestState.READY_TO_COMPLETE and definition.end_npc_id == npc.template_id:
                    status = 2
                elif state == QuestState.ACTIVE:
                    has_dialogue_objective = any(
                        objective.kind == QuestObjectiveKind.NPC
                        and objective.target_id == npc.template_id
                        and progress.progress.get(objective.progress_key, 0) < objective.count
                        for objective in definition.objectives
                    )
                    if has_dialogue_objective or definition.end_npc_id == npc.template_id:
                        status = 1
            if status is None:
                continue
            rows.append(
                self._quest_row_label(definition.name)
                + f"&{definition.quest_id}&{status}&0&0&{definition.quest_id}"
            )
        return "@".join(rows) or "-"

    def _refresh_family_quest_period(self) -> None:
        """Reset Oil Girl Shino's five family tasks once per local calendar day."""
        progression = self.store.state.progression
        day_key = date.today().isoformat()
        if progression.family_quest_day_key == day_key:
            return
        with self.store.lock:
            progression.family_quest_day_key = day_key
            progression.family_quest_count = 0
            progress = self.store.state.original_quests.get(8101)
            if progress is not None:
                progress.state = int(QuestState.NOT_STARTED)
                progress.finish_count = 0
                progress.progress.clear()
            self.store.save()

    def _handle_progress_cultivation_request(
        self,
        read_str: str,
        client_opcode: ClientOpcode,
        server_opcode: ServerOpcode,
        state_key: str,
        config_name: str,
    ) -> None:
        """Route the shared action-0 upgrade request emitted by three character tabs."""
        fields = self._request_fields(read_str, client_opcode)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == op(CultivationRequestAction.STATUS_OR_TRAIN):
            self._advance_stage_cultivation(state_key, config_name, 8, server_opcode)

    def _claim_available_achievements(self) -> None:
        """Claim deterministic offline milestones for kills, maps, level, quests, skills, and gear."""
        progression = self.store.state.progression
        completed_quests = sum(
            progress.state == int(QuestState.COMPLETED)
            for progress in self.store.state.original_quests.values()
        )
        conditions = {
            "first_kill": progression.total_monster_kills >= 1,
            "five_maps": len(progression.visited_maps) >= 5,
            "level_five": self.character.level >= 5,
            "first_quest": completed_quests >= 1 or self.store.state.quest.state == int(QuestState.COMPLETED),
            "first_skill": bool(self.store.state.skills),
            "first_equipment": any(slot < 0 for slot in self.store.state.inventory),
            "trial_clear": progression.trial_best >= 4,
        }
        claimable = [key for key, ready in conditions.items() if ready and key not in progression.claimed_achievements]
        if not claimable:
            self._send_npc_dialog("当前没有可领取的成就奖励。", self.QUEST_NPC_TEMPLATE_ID)
            return
        if not self._has_inventory_capacity([(int(ItemId.HEALTH_POTION), len(claimable))]):
            self._send_npc_dialog("背包空间不足，暂时不能领取成就奖励。", self.QUEST_NPC_TEMPLATE_ID)
            return
        with self.store.lock:
            progression.claimed_achievements.extend(claimable)
            self.store.state.money += 200 * len(claimable)
            reward, created = self._add_inventory_item(int(ItemId.HEALTH_POTION), len(claimable))
            self.store.save()
        if created:
            self._send_inventory_add(reward, from_drop=0)
        else:
            self._send_inventory_update(reward, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self._send_npc_dialog(
            f"领取 {len(claimable)} 项成就：金币 {200 * len(claimable)}、药水 {len(claimable)}。",
            self.QUEST_NPC_TEMPLATE_ID,
        )

    def _handle_original_quest_npc(
        self,
        npc: NpcState,
        include_automatic: bool = False,
        selected_quest_id: int | None = None,
    ) -> bool:
        """Advance, turn in, accept, or report an original quest related to one NPC."""
        if npc.template_id == 27 and selected_quest_id == 8001:
            return self._start_ring_quest("daily")
        if npc.template_id == 27 and selected_quest_id == 8002:
            return self._start_ring_quest("weekly")
        escort_definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        escort_start_npc_id = (
            escort_definition.start_npc_id if escort_definition is not None else 23
        )
        escort_end_npc_id = (
            escort_definition.end_npc_id if escort_definition is not None else 75
        )
        if npc.template_id == escort_start_npc_id and selected_quest_id == 8100:
            self._send_mixin_state()
            return True
        if npc.template_id == escort_end_npc_id and selected_quest_id == 8100:
            escort = self.store.state.original_quests.get(8100)
            if escort is not None and QuestState(escort.state) == QuestState.READY_TO_COMPLETE:
                if self.wire_mode == "original":
                    self._send_mixin_state()
                self._send_original_quest_full_progress(
                    escort_definition,
                    escort,
                    flash_status=2,
                )
            else:
                self._mark_mixin_escort_ready()
            return True
        definitions = list(GAME_DATA_CATALOG.quests_for_npc(npc.template_id))
        if include_automatic:
            definitions.extend(
                definition
                for quest_id in GAME_DATA_CATALOG.quest_ids
                if (definition := GAME_DATA_CATALOG.get_quest_definition(quest_id)) is not None
                and definition.supported
                and definition.start_npc_id == 0
            )
        definitions = list({definition.quest_id: definition for definition in definitions}.values())
        if selected_quest_id is not None:
            definitions = [
                definition
                for definition in definitions
                if definition.quest_id == selected_quest_id
            ]

        # Completion has priority, but rewards are not granted until the player confirms
        # every authored receiver line.
        for definition in definitions:
            progress = self.store.state.original_quests.get(definition.quest_id)
            if (
                progress is not None
                and QuestState(progress.state) == QuestState.READY_TO_COMPLETE
                and definition.end_npc_id == npc.template_id
            ):
                self._begin_original_quest_dialog(
                    definition,
                    npc,
                    "complete",
                    definition.complete_dialogues,
                )
                return True

        for definition in definitions:
            progress = self.store.state.original_quests.get(definition.quest_id)
            if progress is None or QuestState(progress.state) != QuestState.ACTIVE:
                continue
            matching = [
                objective
                for objective in definition.objectives
                if objective.kind == QuestObjectiveKind.NPC
                and objective.target_id == npc.template_id
            ]
            if matching:
                self._begin_original_quest_dialog(
                    definition,
                    npc,
                    "npc_complete",
                    definition.complete_dialogues,
                )
                return True

        for definition in definitions:
            if not self._can_start_original_quest(definition):
                continue
            if definition.start_npc_id not in (npc.template_id, 0 if include_automatic else -1):
                continue
            self._begin_original_quest_dialog(
                definition,
                npc,
                "start",
                definition.start_dialogues,
            )
            return True

        for definition in definitions:
            progress = self.store.state.original_quests.get(definition.quest_id)
            if progress is None or QuestState(progress.state) != QuestState.ACTIVE:
                continue
            if definition.end_npc_id != npc.template_id:
                continue
            self._send_npc_dialog(
                self._original_quest_incomplete_npc_text(definition, progress) or npc.dialogue,
                npc.template_id,
                player_text=self._original_quest_incomplete_reply(definition, progress),
            )
            return True
        return False

    def _refresh_ring_quest_periods(self) -> None:
        """Reset daily and ISO-week counters only when their authored period changes."""
        today = date.today()
        iso_year, iso_week, _ = today.isocalendar()
        day_key = today.isoformat()
        week_key = f"{iso_year}-W{iso_week:02d}"
        changed = False
        with self.store.lock:
            state = self.store.state
            if state.ring_daily_day_key != day_key:
                state.ring_daily_day_key = day_key
                state.ring_daily_count = 0
                changed = True
            if state.ring_week_key != week_key:
                state.ring_week_key = week_key
                state.ring_weekly_count = 0
                changed = True
            active_ring_ids = [
                quest_id
                for quest_id, progress in state.original_quests.items()
                if 8003 <= quest_id <= 8022
                and QuestState(progress.state)
                in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
            ]
            normalized_modes = {
                quest_id: mode
                for quest_id, mode in state.ring_quest_modes.items()
                if quest_id in active_ring_ids and mode in {"daily", "weekly"}
            }
            if normalized_modes != state.ring_quest_modes:
                state.ring_quest_modes = normalized_modes
                changed = True
            # Upgrade the former one-slot save without discarding its unfinished
            # ring quest.
            unowned_ring_ids = [
                quest_id
                for quest_id in active_ring_ids
                if quest_id not in state.ring_quest_modes
            ]
            used_modes = set(state.ring_quest_modes.values())
            for quest_id in unowned_ring_ids:
                preferred_mode = (
                    state.ring_active_mode
                    if state.ring_active_mode in {"daily", "weekly"}
                    and state.ring_active_mode not in used_modes
                    else "daily" if "daily" not in used_modes else "weekly"
                )
                if preferred_mode in used_modes:
                    break
                state.ring_quest_modes[quest_id] = preferred_mode
                used_modes.add(preferred_mode)
                changed = True
            if changed:
                self.store.save()

    def _ring_mode_for_quest_id(self, quest_id: int) -> str:
        """Return the independent daily/weekly owner of one active template."""
        mode = self.store.state.ring_quest_modes.get(int(quest_id), "")
        return mode if mode in {"daily", "weekly"} else ""

    def _start_daily_ring_quest(self) -> bool:
        """Compatibility wrapper for tests and older internal callers."""
        return self._start_ring_quest("daily")

    def _start_ring_quest(self, mode: str) -> bool:
        """Start one authored level-band daily or weekly Fugaku ring quest."""
        if mode not in {"daily", "weekly"}:
            return False
        if mode == "weekly" and self.character.level < 35:
            self._send_native_server_message("达到35级后才能领取周试炼任务。", 16)
            return True
        self._refresh_ring_quest_periods()
        active_id = self._active_ring_template_id(mode)
        if active_id:
            definition = GAME_DATA_CATALOG.get_quest_definition(active_id)
            self._send_original_quest_started_notification(active_id)
            self._send_original_quest_full_progress(definition, self.store.state.original_quests[active_id])
            return True
        definition = self._choose_ring_definition()
        if definition is None:
            self._send_native_server_message("当前等级没有可用的环任务。", 16)
            return True
        maximum = 20 if mode == "daily" else 100
        finish_count = (
            self.store.state.ring_daily_count
            if mode == "daily"
            else self.store.state.ring_weekly_count
        )
        if finish_count >= maximum:
            period_name = "今日二十环" if mode == "daily" else "本周一百环"
            self._send_native_server_message(f"{period_name}任务已经全部完成。", 16)
            return True
        with self.store.lock:
            progress = OriginalQuestProgress(
                state=int(QuestState.ACTIVE),
                finish_count=finish_count,
            )
            self.store.state.original_quests[definition.quest_id] = progress
            self.store.state.ring_quest_modes[definition.quest_id] = mode
            self.store.state.ring_active_mode = mode
            self._refresh_original_quest_progress(definition, progress)
            self.store.save()
        self._send_original_quest_started_notification(definition.quest_id)
        # SHOW_STATUS_INFO creates the static 8001/8002 wrapper and opens its
        # native ring window.  Mutate that exact QuestInfoData instance with
        # the selected level-band objective instead of replacing the started
        # list: replacing it leaves the already-open window bound to stale or
        # empty data while the tracker points at the new objective.
        self._send_original_quest_full_progress(definition, progress)
        self._send_original_can_start_quest_list()
        self._send_npc_quest_status()
        return True

    def _client_original_quest_id(self, quest_id: int) -> int:
        """Expose ring objective templates through their original UI wrapper IDs."""
        if 8003 <= quest_id <= 8022:
            mode = self._ring_mode_for_quest_id(quest_id)
            if mode == "daily":
                return 8001
            if mode == "weekly":
                return 8002
        return quest_id

    def _original_quest_incomplete_npc_text(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
    ) -> str:
        """Select the original stop line for the first unfinished objective, if authored."""
        for objective in definition.objectives:
            if progress.progress.get(objective.progress_key, 0) >= objective.count:
                continue
            for kind, index, dialogue in definition.incomplete_dialogues:
                if kind == objective.kind.value and index == objective.index:
                    return dialogue
        return ""

    def _original_quest_incomplete_reply(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
    ) -> str:
        """Create a natural player reply when GameData has no authored stop response."""
        objective = next(
            (
                candidate
                for candidate in definition.objectives
                if progress.progress.get(candidate.progress_key, 0) < candidate.count
            ),
            None,
        )
        if objective is None:
            return f"《{definition.name}》已经完成了。"
        if objective.kind == QuestObjectiveKind.PET:
            return f"我还没有捕捉到{GAME_DATA_CATALOG.get_pet_name(objective.target_id)}。"
        if objective.kind == QuestObjectiveKind.MONSTER:
            monster = GAME_DATA_CATALOG.get_monster_definition(objective.target_id)
            return f"我还没有击败{monster.name}。"
        if objective.kind in {
            QuestObjectiveKind.ITEM,
            QuestObjectiveKind.EQUIPMENT,
            QuestObjectiveKind.USE_ITEM,
        }:
            item = GAME_DATA_CATALOG.get_item_definition(objective.target_id)
            item_name = item.name if item is not None else "需要的物品"
            return f"我还没有准备好{item_name}。"
        if objective.kind == QuestObjectiveKind.NPC:
            npc_name = GAME_DATA_CATALOG.npc_strings.get(objective.target_id, ("那个人", ""))[0]
            return f"我还没有见到{npc_name}。"
        if objective.kind == QuestObjectiveKind.LEVEL:
            return "我的修行还不够。"
        return f"《{definition.name}》还没有完成。"

    def _begin_original_quest_dialog(
        self,
        definition: OriginalQuestDefinition,
        npc: NpcState,
        action: str,
        lines: tuple[str, ...],
    ) -> None:
        """Start an authored quest conversation and defer its state change to the last reply."""
        self.active_quest_dialog_id = definition.quest_id
        self.active_quest_dialog_action = action
        self.active_quest_dialog_lines = lines
        self.active_quest_dialog_index = 0
        if lines:
            self._send_authored_quest_dialog(lines[0], npc.template_id)
            return
        self._finish_original_quest_dialog(npc)

    def _continue_original_quest_dialog(self, npc: NpcState) -> None:
        """Advance one authored line or apply the deferred quest transition."""
        if self.active_quest_dialog_id is None:
            return
        self.active_quest_dialog_index += 1
        if self.active_quest_dialog_index < len(self.active_quest_dialog_lines):
            self._send_authored_quest_dialog(
                self.active_quest_dialog_lines[self.active_quest_dialog_index],
                npc.template_id,
            )
            return
        self._finish_original_quest_dialog(npc)

    def _finish_original_quest_dialog(self, npc: NpcState) -> None:
        """Apply the accept, dialogue objective, or turn-in associated with a conversation."""
        quest_id = self.active_quest_dialog_id
        action = self.active_quest_dialog_action
        self._clear_active_quest_dialog()
        if quest_id is None or action is None:
            return
        definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
        if definition is None:
            return
        progress = self.store.state.original_quests.get(quest_id)
        if action == "start":
            if self._can_start_original_quest(definition) and definition.start_npc_id in (
                npc.template_id,
                0 if npc.object_id == self.QUEST_NPC_OBJECT_ID else -1,
            ):
                self._start_original_quest(definition)
            return
        if action == "npc_complete":
            if progress is None or QuestState(progress.state) != QuestState.ACTIVE:
                return
            self._advance_original_quest(
                definition,
                QuestObjectiveKind.NPC,
                npc.template_id,
                amount=1,
            )
            progress = self.store.state.original_quests.get(quest_id)
        if (
            progress is not None
            and QuestState(progress.state) == QuestState.READY_TO_COMPLETE
            and definition.end_npc_id == npc.template_id
        ):
            交付掉了 = self._complete_original_quest(definition, npc.template_id)
            # 「交完任务、这枚 NPC 还有下一环 ⇒ 对话窗自己再弹一次」只能由服务端做（#182）：
            # 原版客户端点完「交付」只发一个包就结束了 —— `UI.as:2262-2265` 的
            # `onQuestItemHandWindowHand` ⇒ `requestNPCMoreTalkEx(COMMIT, value)`，全量 1898 份
            # .as 里没有任何一处交付之后再 `requestNPCTalk` 的调用；而客户端收到 328 是无条件
            # 开窗的（`小地图面板.gd:133 → _on_backend_npc_dialog → show_npc_dialog`）。
            # ⇒ 所以这里必须**主动重推一帧**；但只在「这枚 NPC 此刻确实还有任务行可说」时推
            #   （`_npc_quest_selections` 空集返回 "-"），否则链尾交完会莫名弹一扇没行的对话窗。
            if 交付掉了:
                自动档 = npc.object_id == self.QUEST_NPC_OBJECT_ID
                if self._npc_quest_selections(npc, include_automatic=自动档) != "-":
                    self._send_current_npc_dialog(npc, include_automatic=自动档)

    def _clear_active_quest_dialog(self) -> None:
        """Discard transient dialogue state without changing persisted quest progress."""
        self.active_quest_dialog_id = None
        self.active_quest_dialog_action = None
        self.active_quest_dialog_lines = ()
        self.active_quest_dialog_index = 0

    def _can_start_original_quest(self, definition: OriginalQuestDefinition) -> bool:
        """Check supported type, level range, save state, and completed prerequisites."""
        if definition.quest_id == 8101:
            self._refresh_family_quest_period()
            if (
                self._current_family() is None
                or self.store.state.progression.family_quest_count >= 5
            ):
                return False
        if not definition.supported or self.character.level < definition.min_level:
            return False
        if definition.max_level and self.character.level > definition.max_level:
            return False
        progress = self.store.state.original_quests.get(definition.quest_id)
        if progress is not None and QuestState(progress.state) != QuestState.NOT_STARTED:
            return False
        return all(
            QuestState(required.state) == QuestState.COMPLETED
            for quest_id in definition.prerequisite_ids
            if (required := self.store.state.original_quests.get(quest_id)) is not None
        ) and all(
            quest_id in self.store.state.original_quests
            for quest_id in definition.prerequisite_ids
        )

    def _start_original_quest(self, definition: OriginalQuestDefinition) -> None:
        """Create active progress, then publish the native accepted-quest notification."""
        with self.store.lock:
            progress = OriginalQuestProgress(state=int(QuestState.ACTIVE))
            self.store.state.original_quests[definition.quest_id] = progress
            self._refresh_original_quest_progress(definition, progress)
            self.store.save()
        self._send_original_quest_lists()
        self._send_original_quest_started_notification(definition.quest_id)
        self._send_npc_quest_status()

    def _start_automatic_original_quests(self) -> list[int]:
        """Persist every currently eligible quest that has no authored starting NPC."""
        started: list[tuple[OriginalQuestDefinition, OriginalQuestProgress]] = []
        with self.store.lock:
            for quest_id in GAME_DATA_CATALOG.quest_ids:
                definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
                if (
                    definition is None
                    or definition.start_npc_id != 0
                    or not self._can_start_original_quest(definition)
                ):
                    continue
                progress = OriginalQuestProgress(state=int(QuestState.ACTIVE))
                self.store.state.original_quests[definition.quest_id] = progress
                self._refresh_original_quest_progress(definition, progress)
                started.append((definition, progress))
            if started:
                self.store.save()
        return [definition.quest_id for definition, _ in started]

    def _send_original_quest_started_notification(self, quest_id: int) -> None:
        """Trigger the client's native accept tip after its quest list contains the quest."""
        client_quest_id = self._client_original_quest_id(quest_id)
        self.send_text(
            f"{op(ServerOpcode.SHOW_STATUS_INFO)}:1:{client_quest_id}:1:0"
        )

    def _send_original_quest_completion_notification(self, quest_id: int) -> None:
        """Trigger the native completion tip, which starts navigation to the turn-in NPC."""
        self.send_text(
            f"{op(ServerOpcode.SHOW_QUEST_COMPLETION)}:"
            f"{self._client_original_quest_id(quest_id)}"
        )

    def _refresh_original_quest_progress(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
    ) -> None:
        """Refresh level and inventory-derived conditions and promote completed objectives."""
        if definition.quest_id == 8100:
            return
        for objective in definition.objectives:
            if objective.kind == QuestObjectiveKind.LEVEL:
                progress.progress[objective.progress_key] = self.character.level
            elif objective.kind in (QuestObjectiveKind.ITEM, QuestObjectiveKind.EQUIPMENT):
                progress.progress[objective.progress_key] = sum(
                    item.quantity
                    for item in self.store.state.inventory.values()
                    if item.item_id == objective.target_id
                )
            else:
                progress.progress.setdefault(objective.progress_key, 0)
        if QuestState(progress.state) == QuestState.ACTIVE and all(
            progress.progress.get(objective.progress_key, 0)
            >= self._quest_objective_count(definition, progress, objective)
            for objective in definition.objectives
        ):
            progress.state = int(QuestState.READY_TO_COMPLETE)

    @staticmethod
    def _quest_objective_count(
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
        objective: QuestObjective,
    ) -> int:
        """Apply the native 1-5 difficulty level to loop-task requirements."""
        if definition.quest_type != "loop":
            return objective.count
        difficulty = max(1, min(5, progress.difficulty_level))
        return max(1, (objective.count * (5 + difficulty) + 9) // 10)

    def _advance_original_quest(
        self,
        definition: OriginalQuestDefinition,
        kind: QuestObjectiveKind,
        target_id: int,
        amount: int,
        map_id: int = 0,
    ) -> bool:
        """Increment matching active objectives and send Flash-compatible progress updates."""
        progress = self.store.state.original_quests.get(definition.quest_id)
        if progress is None or QuestState(progress.state) != QuestState.ACTIVE:
            return False
        changed: list[QuestObjective] = []
        with self.store.lock:
            for objective in definition.objectives:
                if objective.kind != kind or objective.target_id != target_id:
                    continue
                if objective.map_id and map_id and objective.map_id != map_id:
                    continue
                current = progress.progress.get(objective.progress_key, 0)
                next_value = min(
                    self._quest_objective_count(definition, progress, objective),
                    current + max(0, amount),
                )
                if next_value != current:
                    progress.progress[objective.progress_key] = next_value
                    changed.append(objective)
            if not changed:
                return False
            self._refresh_original_quest_progress(definition, progress)
            self.store.save()
        changed_kinds = tuple(dict.fromkeys(objective.kind for objective in changed))
        # Captured Nya traffic publishes the updated objective while the quest is
        # still active, then publishes status 2 when that update completes it.
        self._send_original_quest_full_progress(
            definition,
            progress,
            flash_status=1,
            kinds=changed_kinds,
        )
        if QuestState(progress.state) == QuestState.READY_TO_COMPLETE:
            self._send_original_quest_full_progress(
                definition,
                progress,
                flash_status=2,
            )
            self._send_original_quest_completion_notification(definition.quest_id)
        self._send_npc_quest_status()
        return True

    def _advance_original_quests(
        self,
        kind: QuestObjectiveKind,
        target_id: int,
        amount: int = 1,
        map_id: int = 0,
    ) -> None:
        """Advance every active original quest matching one gameplay event."""
        for quest_id in tuple(self.store.state.original_quests):
            definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
            if definition is not None:
                self._advance_original_quest(definition, kind, target_id, amount, map_id)

    def _refresh_all_original_quests(self) -> None:
        """Refresh inventory/level-derived conditions after item, equipment, or level changes."""
        changed: list[
            tuple[OriginalQuestDefinition, OriginalQuestProgress, QuestState]
        ] = []
        with self.store.lock:
            for quest_id, progress in self.store.state.original_quests.items():
                if QuestState(progress.state) != QuestState.ACTIVE:
                    continue
                definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
                if definition is None:
                    continue
                before = (progress.state, dict(progress.progress))
                self._refresh_original_quest_progress(definition, progress)
                if before != (progress.state, progress.progress):
                    changed.append((definition, progress, QuestState(before[0])))
            if changed:
                self.store.save()
        for definition, progress, previous_state in changed:
            self._send_original_quest_full_progress(
                definition,
                progress,
                flash_status=1 if previous_state == QuestState.ACTIVE else None,
            )
            if QuestState(progress.state) == QuestState.READY_TO_COMPLETE:
                self._send_original_quest_full_progress(
                    definition,
                    progress,
                    flash_status=2,
                )
                self._send_original_quest_completion_notification(definition.quest_id)
        if changed:
            self._send_npc_quest_status()

    # ⚠ 2026-10-11（#182）：这里原先挂着一个形参 show_dialog，函数体**一次都没读过它**，
    #   三个调用点却都写着 False —— 看着像「可选重开对话」，实际是个死参数，
    #   上一轮就是被它骗过去、以为交付后重开对话已经接上了。现在改成返回 bool，
    #   由调用方（只有对话那一支）决定要不要把 328 再推一次。
    def _complete_original_quest(
        self,
        definition: OriginalQuestDefinition,
        npc_template_id: int,
    ) -> bool:
        """Consume delivery items, grant original rewards once, and unlock successor quests.

        Returns True only when a delivery actually landed.
        """
        if npc_template_id != definition.end_npc_id:
            return False
        progress = self.store.state.original_quests.get(definition.quest_id)
        if progress is None or QuestState(progress.state) != QuestState.READY_TO_COMPLETE:
            return False
        ring_mode = self._ring_mode_for_quest_id(definition.quest_id)
        is_ring_quest = bool(ring_mode)
        is_family_quest = definition.quest_id == 8101
        if is_family_quest:
            self._refresh_family_quest_period()
        reward_multiplier = (
            max(
                1,
                min(
                    10 if ring_mode == "weekly" else 5,
                    progress.rich_degree,
                ),
            )
            if is_ring_quest
            else 1
        )
        reward_specs = [
            (reward.item_id, reward.count * reward_multiplier)
            for reward in definition.item_rewards
            if reward.job in (0, self.character.job)
        ]
        if not self._has_inventory_capacity(reward_specs):
            self._send_system_chat("背包空间不足，无法领取任务奖励。")
            return False
        if is_ring_quest:
            self._refresh_ring_quest_periods()
        inventory_updates: list[tuple[InventoryItem, bool]] = []
        reward_updates: list[tuple[InventoryItem, bool]] = []
        next_ring_quest_id = 0
        family_run = min(self.store.state.progression.family_quest_count + 1, 5)
        family_gold = (
            max(1_000, self.character.level * 500) * family_run
            if is_family_quest
            else 0
        )
        family_experience = (
            max(1_000, self.character.level * 1_000) * family_run
            if is_family_quest
            else 0
        )
        family_contribution = (
            max(10, self.character.level // 2) * family_run
            if is_family_quest
            else 0
        )
        with self.store.lock:
            for objective in definition.objectives:
                if objective.kind not in (QuestObjectiveKind.ITEM, QuestObjectiveKind.EQUIPMENT):
                    continue
                remaining = objective.count
                for slot, item in list(self.store.state.inventory.items()):
                    if item.item_id != objective.target_id or remaining <= 0:
                        continue
                    removed_count = min(item.quantity, remaining)
                    item.quantity -= removed_count
                    remaining -= removed_count
                    removed = item.quantity == 0
                    if removed:
                        del self.store.state.inventory[slot]
                    inventory_updates.append((item, removed))
            progress.state = int(QuestState.COMPLETED)
            if is_family_quest:
                progression = self.store.state.progression
                progression.family_quest_count = family_run
                progression.family_contribution += family_contribution
                progression.family_weekly_contribution += family_contribution
                progress.finish_count = family_run
                if family_run < 5:
                    progress.state = int(QuestState.NOT_STARTED)
                    progress.progress.clear()
            elif is_ring_quest and ring_mode == "daily":
                self.store.state.ring_daily_count = min(
                    20, self.store.state.ring_daily_count + 1
                )
                progress.finish_count = self.store.state.ring_daily_count
            elif is_ring_quest and ring_mode == "weekly":
                self.store.state.ring_weekly_count = min(
                    100, self.store.state.ring_weekly_count + 1
                )
                progress.finish_count = self.store.state.ring_weekly_count
            else:
                progress.finish_count += 1
            if is_ring_quest and ring_mode:
                finish_count = (
                    self.store.state.ring_daily_count
                    if ring_mode == "daily"
                    else self.store.state.ring_weekly_count
                )
                maximum = 20 if ring_mode == "daily" else 100
                self.store.state.ring_quest_modes.pop(definition.quest_id, None)
                if finish_count < maximum:
                    next_definition = self._choose_ring_definition(
                        previous_quest_id=definition.quest_id,
                    )
                    if next_definition is None:
                        next_definition = definition
                    next_progress = OriginalQuestProgress(
                        state=int(QuestState.ACTIVE),
                        finish_count=finish_count,
                    )
                    self.store.state.original_quests[next_definition.quest_id] = next_progress
                    self.store.state.ring_quest_modes[next_definition.quest_id] = ring_mode
                    self.store.state.ring_active_mode = ring_mode
                    self._refresh_original_quest_progress(next_definition, next_progress)
                    next_ring_quest_id = next_definition.quest_id
                elif not self.store.state.ring_quest_modes:
                    self.store.state.ring_active_mode = ""
            self.store.state.money += (
                definition.reward_money * reward_multiplier + family_gold
            )
            self._add_zq(definition.reward_zq * reward_multiplier)
            for item_id, count in reward_specs:
                reward_updates.append(self._add_inventory_item(item_id, count))
            self.store.save()
        for item, removed in inventory_updates:
            inventory_type = InventoryType.BAG if item.slot > 0 else InventoryType.EQUIPPED
            if removed:
                self._send_inventory_clear(item.slot, inventory_type)
            else:
                self._send_inventory_update(item, from_drop=0)
        for item, created in reward_updates:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._grant_experience(
            definition.reward_exp * reward_multiplier + family_experience
        )
        updates = {StatType.MONEY: self.store.state.money, StatType.ZQ: self.character.zq}
        self._send_stats(updates)
        if is_family_quest:
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:20:"
                f"{self.store.state.progression.family_contribution}"
            )
            self._send_system_chat(
                f"家族任务完成，本次获得金币{family_gold}、经验{family_experience}、"
                f"家族贡献{family_contribution}。"
            )
        newly_started_quests = self._start_automatic_original_quests()
        if next_ring_quest_id:
            # SHOW_STATUS_INFO creates the native 8001/8002 wrapper and binds the
            # already-open ring window to that QuestInfoData instance.  Updating
            # it in place keeps the window and tracker on the same rotated target.
            # Sending STARTED_LIST here would rebuild the tracker with a different
            # instance and leave the open window displaying the previous target.
            self._send_original_quest_started_notification(next_ring_quest_id)
            next_definition = GAME_DATA_CATALOG.get_quest_definition(
                next_ring_quest_id
            )
            next_progress = self.store.state.original_quests.get(next_ring_quest_id)
            if next_definition is not None and next_progress is not None:
                self._send_original_quest_full_progress(
                    next_definition,
                    next_progress,
                )
            self._send_original_can_start_quest_list()
        else:
            self._send_original_quest_lists()
        for quest_id in newly_started_quests:
            self._send_original_quest_started_notification(quest_id)
        self._send_npc_quest_status()
        self._trigger_editor_events("完成任务", {"quest_id": definition.quest_id})
        if definition.quest_id == 1003:
            self._send_tutorial_once("quest-search-npc:1003", BeginUiEffect.SEARCH_NPC)
        return True

    def _original_quest_progress_summary(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
    ) -> str:
        """Build a concise readable fallback when authored stop dialogue is absent."""
        return "，".join(
            f"{objective.kind.value}:{progress.progress.get(objective.progress_key, 0)}/"
            f"{self._quest_objective_count(definition, progress, objective)}"
            for objective in definition.objectives
        )

    def _original_quest_progress_data(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
        kinds: tuple[QuestObjectiveKind, ...] | None = None,
    ) -> dict[str, Any]:
        """Build the nested AMF object used by the captured Nya quest packets."""
        selected_kinds = kinds or tuple(
            dict.fromkeys(objective.kind for objective in definition.objectives)
        )
        data: dict[str, Any] = {}
        for kind in selected_kinds:
            related = [
                objective
                for objective in definition.objectives
                if objective.kind == kind
            ]
            if kind == QuestObjectiveKind.LEVEL:
                maximum_index = max((objective.index for objective in related), default=0)
                values = [0] * (maximum_index + 1)
                for objective in related:
                    values[objective.index] = progress.progress.get(
                        objective.progress_key, 0
                    )
                data[kind.value] = values
                continue
            data[kind.value] = {
                objective.progress_key: {
                    "curr": progress.progress.get(objective.progress_key, 0),
                    "count": self._quest_objective_count(
                        definition, progress, objective
                    ),
                }
                for objective in related
            }
        return data

    def _original_quest_loop_fields(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
    ) -> tuple[int, dict[str, Any] | None]:
        """Return the loop counter and dynamic payload required by QuestStatusInfo."""
        if definition.quest_id == 8101 or definition.quest_type == "banghui":
            run = min(self.store.state.progression.family_quest_count + 1, 5)
            family_money = max(10, self.character.level // 2) * run
            gold = max(1_000, self.character.level * 500) * run
            experience = max(1_000, self.character.level * 1_000) * run
            objective = definition.objectives[0]
            return run, {
                "check": {
                    objective.kind.value: objective.count,
                    "info": {"level": run},
                },
                "act": {
                    "info": {"level": run},
                    "exp": experience,
                    "money": gold,
                    "bang_money": family_money,
                },
                "actEx": {},
                "npc": definition.end_npc_id,
            }
        if definition.quest_type == "loop":
            maximum = (
                100
                if self._ring_mode_for_quest_id(definition.quest_id) == "weekly"
                else 20
            )
            check: dict[str, Any] = {
                "info": {"level": max(1, min(5, progress.difficulty_level))}
            }
            for objective in definition.objectives:
                if objective.kind == QuestObjectiveKind.LEVEL:
                    check[objective.kind.value] = objective.count
                    continue
                group = check.setdefault(objective.kind.value, {})
                row = {
                    "id": objective.target_id,
                    "count": self._quest_objective_count(
                        definition, progress, objective
                    ),
                }
                if objective.map_id:
                    row["map"] = objective.map_id
                if objective.source_monster_id:
                    row["mob"] = objective.source_monster_id
                if objective.turn_in_npc_id:
                    row["npc"] = objective.turn_in_npc_id
                group[str(objective.index)] = row
            multiplier = max(
                1,
                min(
                    10
                    if self._ring_mode_for_quest_id(definition.quest_id) == "weekly"
                    else 5,
                    progress.rich_degree,
                ),
            )
            act: dict[str, Any] = {
                "info": {"level": multiplier},
                "exp": definition.reward_exp * multiplier,
                "money": definition.reward_money * multiplier,
                "zq": definition.reward_zq * multiplier,
            }
            rewards = [
                reward
                for reward in definition.item_rewards
                if reward.job in (0, self.character.job)
            ]
            if rewards:
                act["item"] = {
                    str(index): {
                        "id": reward.item_id,
                        "count": reward.count * multiplier,
                        "job": reward.job,
                    }
                    for index, reward in enumerate(rewards)
                }
            return min(progress.finish_count + 1, maximum), {
                "check": check,
                "act": act,
                "actEx": {},
                "npc": definition.end_npc_id,
                "daily_cooldown": {
                    "remain_seconds": max(
                        0, progress.refresh_available_at - int(time.time())
                    )
                },
            }
        if definition.quest_id == 8100 or definition.quest_type == "mixin":
            return min(progress.finish_count + 1, 3), self._mixin_dynamic_data(progress)
        return 0, None

    def _send_original_quest_single_progress(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
        objective: QuestObjective,
    ) -> None:
        """Send action 1 using QuestProcessor.actionSingleProgressUpdate field order."""
        current = progress.progress.get(objective.progress_key, 0)
        data = (
            f"{objective.progress_key}&{current}&"
            f"{self._quest_objective_count(definition, progress, objective)}"
        )
        self.send_text(
            f"{op(ServerOpcode.QUEST_INFO_UPDATE)}:"
            f"{op(QuestListUpdateAction.SINGLE_PROGRESS)}:"
            f"{self._client_original_quest_id(definition.quest_id)}:"
            f"{objective.index}:{objective.kind.value}:{data}"
        )

    def _send_original_quest_full_progress(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
        flash_status: int | None = None,
        kinds: tuple[QuestObjectiveKind, ...] | None = None,
    ) -> None:
        """Send action 2 with the exact nested object observed in Nya captures."""
        if flash_status is None:
            flash_status = (
                2
                if QuestState(progress.state) == QuestState.READY_TO_COMPLETE
                else 1
            )
        selected_kinds = kinds or tuple(
            dict.fromkeys(objective.kind for objective in definition.objectives)
        )
        if self.wire_mode == "original":
            client_quest_id = self._client_original_quest_id(definition.quest_id)
            body = bytearray(
                struct.pack(
                    "<BiB",
                    op(QuestListUpdateAction.ALL_PROGRESS),
                    client_quest_id,
                    flash_status,
                )
            )
            body.extend(
                build_original_object_buffer(
                    self._original_quest_progress_data(
                        definition,
                        progress,
                        selected_kinds,
                    )
                )
            )
            loop_id, dynamic_data = self._original_quest_loop_fields(
                definition, progress
            )
            body.extend(struct.pack("<h", loop_id))
            if loop_id > 0:
                body.extend(build_original_object_buffer(dynamic_data or {}))
                body.extend(struct.pack("<h", progress.finish_count))
            self.send_original_packet(ServerOpcode.QUEST_INFO_UPDATE, bytes(body))
            return
        loop_id, dynamic_data = self._original_quest_loop_fields(definition, progress)
        dynamic = (
            base64.b64encode(json.dumps(dynamic_data, ensure_ascii=False).encode("utf-8")).decode("ascii")
            if dynamic_data else "-"
        )
        for kind in selected_kinds:
            related = [objective for objective in definition.objectives if objective.kind == kind]
            data = "@".join(
                f"{objective.progress_key}&{progress.progress.get(objective.progress_key, 0)}&"
                f"{self._quest_objective_count(definition, progress, objective)}"
                for objective in related
            ) or "-"
            self.send_text(
                f"{op(ServerOpcode.QUEST_INFO_UPDATE)}:"
                f"{op(QuestListUpdateAction.ALL_PROGRESS)}:"
                f"{self._client_original_quest_id(definition.quest_id)}:"
                f"{flash_status}:{kind.value}:{data}:{loop_id}:{dynamic}:{progress.finish_count}"
            )

    def _encode_original_quest_status(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
    ) -> str:
        """Encode one QuestStatusInfo.decode1 entry for the started quest list."""
        kind = definition.objectives[0].kind
        related = [objective for objective in definition.objectives if objective.kind == kind]
        data = "!".join(
            f"{objective.progress_key}+{progress.progress.get(objective.progress_key, 0)}+"
            f"{self._quest_objective_count(definition, progress, objective)}"
            for objective in related
        ) or "-"
        flash_status = 2 if QuestState(progress.state) == QuestState.READY_TO_COMPLETE else 1
        loop_id, dynamic_data = self._original_quest_loop_fields(definition, progress)
        dynamic = (
            base64.b64encode(json.dumps(dynamic_data, ensure_ascii=False).encode("utf-8")).decode("ascii")
            if dynamic_data else "-"
        )
        return (
            f"{self._client_original_quest_id(definition.quest_id)}&"
            f"{flash_status}&{kind.value}&{data}&{loop_id}&{dynamic}&{progress.finish_count}"
        )

    def _send_original_started_quest_list(self) -> None:
        """Publish active quests using the captured action-3 AMF layout."""
        entries: list[tuple[OriginalQuestDefinition, OriginalQuestProgress]] = []
        for quest_id, progress in sorted(self.store.state.original_quests.items()):
            if QuestState(progress.state) not in (
                QuestState.ACTIVE,
                QuestState.READY_TO_COMPLETE,
            ):
                continue
            definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
            if definition is not None:
                entries.append((definition, progress))
        if self.wire_mode == "original":
            body = bytearray(
                struct.pack(
                    "<BH",
                    op(QuestListUpdateAction.STARTED_LIST),
                    len(entries),
                )
            )
            for definition, progress in entries:
                flash_status = (
                    2
                    if QuestState(progress.state) == QuestState.READY_TO_COMPLETE
                    else 1
                )
                body.extend(
                    struct.pack(
                        "<iB",
                        self._client_original_quest_id(definition.quest_id),
                        flash_status,
                    )
                )
                body.extend(
                    build_original_object_buffer(
                        self._original_quest_progress_data(definition, progress)
                    )
                )
                loop_id, dynamic_data = self._original_quest_loop_fields(
                    definition, progress
                )
                body.extend(struct.pack("<h", loop_id))
                if loop_id > 0:
                    body.extend(build_original_object_buffer(dynamic_data or {}))
                    body.extend(struct.pack("<h", progress.finish_count))
            self.send_original_packet(ServerOpcode.QUEST_INFO_UPDATE, bytes(body))
            return
        encoded = [
            self._encode_original_quest_status(definition, progress)
            for definition, progress in entries
        ]
        self.send_text(
            f"{op(ServerOpcode.QUEST_INFO_UPDATE)}:"
            f"{op(QuestListUpdateAction.STARTED_LIST)}:{'@'.join(encoded) or '-'}"
        )

    def _send_original_can_start_quest_list(self) -> None:
        """Publish every currently eligible authored quest."""
        self._refresh_ring_quest_periods()
        active_daily_ring = bool(self._active_ring_template_id("daily"))
        active_weekly_ring = bool(self._active_ring_template_id("weekly"))
        quest_ids = [
            quest_id
            for quest_id in GAME_DATA_CATALOG.quest_ids
            if (definition := GAME_DATA_CATALOG.get_quest_definition(quest_id))
            is not None
            and not (8003 <= quest_id <= 8022)
            and not (
                quest_id in {8001, 8002}
                and (
                    (
                        quest_id == 8001
                        and (
                            active_daily_ring
                            or self.store.state.ring_daily_count >= 20
                        )
                    )
                    or (
                        quest_id == 8002
                        and (
                            active_weekly_ring
                            or self.store.state.ring_weekly_count >= 100
                        )
                    )
                )
            )
            and self._can_start_original_quest(definition)
        ]
        if self.wire_mode == "original":
            body = bytearray(
                struct.pack(
                    "<BH",
                    op(QuestListUpdateAction.CAN_START_LIST),
                    len(quest_ids),
                )
            )
            for quest_id in quest_ids:
                body.extend(struct.pack("<i", quest_id))
            self.send_original_packet(ServerOpcode.QUEST_INFO_UPDATE, bytes(body))
            return
        self.send_text(
            f"{op(ServerOpcode.QUEST_INFO_UPDATE)}:"
            f"{op(QuestListUpdateAction.CAN_START_LIST)}:"
            f"{'@'.join(str(quest_id) for quest_id in quest_ids) or '-'}"
        )

    def _send_original_quest_lists(self) -> None:
        """Refresh both original started and can-start lists after each state transition."""
        self._send_original_started_quest_list()
        self._send_original_can_start_quest_list()
        if self.wire_mode != "original":
            for quest_id, progress in sorted(self.store.state.original_quests.items()):
                if QuestState(progress.state) not in (
                    QuestState.ACTIVE,
                    QuestState.READY_TO_COMPLETE,
                ):
                    continue
                definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
                if definition is not None:
                    self._send_original_quest_full_progress(definition, progress)

    def _handle_quest_npc_talk(self) -> None:
        """Drive the accept-progress-turn-in loop from repeated guide conversations."""
        with self.store.lock:
            quest = self.store.state.quest
            state = QuestState(quest.state)
            if state == QuestState.NOT_STARTED:
                quest.state = int(QuestState.ACTIVE)
                quest.kills = 0
                message = "任务已接受：击败木叶森林里任意一只怪物，然后回来找我。"
                self.store.save()
            elif state == QuestState.ACTIVE:
                message = f"训练进度：{quest.kills}/{self.QUEST_TARGET_KILLS}。"
            elif state == QuestState.READY_TO_COMPLETE:
                self._complete_quest()
                message = (
                    f"任务完成！获得经验{self.QUEST_REWARD_EXP}、金币{self.QUEST_REWARD_MONEY}"
                    f"和药水{self.QUEST_REWARD_ITEM_COUNT}个。"
                )
            else:
                message = "训练任务已经完成，继续在本地图自由战斗吧。"
        self._send_npc_dialog(message, self.QUEST_NPC_TEMPLATE_ID)
        self._send_npc_quest_status()

    def _complete_quest(self) -> None:
        """Grant the fixed quest rewards and persist them exactly once."""
        quest = self.store.state.quest
        if QuestState(quest.state) != QuestState.READY_TO_COMPLETE:
            return
        if not self._has_inventory_capacity(
            [(self.QUEST_REWARD_ITEM_ID, self.QUEST_REWARD_ITEM_COUNT)]
        ):
            self._send_system_chat("背包空间不足，无法领取任务奖励。")
            return
        quest.state = int(QuestState.COMPLETED)
        self.store.state.money += self.QUEST_REWARD_MONEY
        item, created = self._add_inventory_item(
            self.QUEST_REWARD_ITEM_ID,
            self.QUEST_REWARD_ITEM_COUNT,
        )
        self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._grant_experience(self.QUEST_REWARD_EXP)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self.send_text(f"{op(ServerOpcode.SHOW_QUEST_COMPLETION)}:{self.QUEST_ID}")

    def _handle_ring_quest_action(
        self,
        definition: OriginalQuestDefinition,
        progress: OriginalQuestProgress,
        action: QuestAction,
    ) -> bool:
        """Handle the native loop-task difficulty, reward-star, and instant-complete buttons."""
        if definition.quest_type not in {"loop", "banghui"} or QuestState(progress.state) not in (
            QuestState.ACTIVE,
            QuestState.READY_TO_COMPLETE,
        ):
            return False
        ring_mode = self._ring_mode_for_quest_id(definition.quest_id)
        if action == QuestAction.DECREASE_REQUIREMENT:
            changes: list[tuple[InventoryItem, bool]] = []
            with self.store.lock:
                if progress.difficulty_level <= 1:
                    self._send_native_server_message("任务难度已经是最低等级。", 16)
                    return True
                consumed = self._consume_ring_adjust_material()
                if consumed is None:
                    return True
                changes = consumed
                progress.difficulty_level -= 1
                if QuestState(progress.state) == QuestState.ACTIVE:
                    self._refresh_original_quest_progress(definition, progress)
                self.store.save()
            self._send_inventory_changes(changes)
            self._send_original_quest_full_progress(definition, progress)
            if QuestState(progress.state) == QuestState.READY_TO_COMPLETE:
                self._send_original_quest_completion_notification(definition.quest_id)
            return True
        if action == QuestAction.INCREASE_REWARD_LEVEL:
            # 周试炼窗 `DailyQuestWindow.as:205` 上限 10 星，靠背包里的乾坤密卷提升；
            # 日环窗 `RefreshDailyQuestWindow.as:81/:143` 上限 5 星，是「刷新奖励」——
            # 倒计时没走完时才收 10 元宝/点券，走完那一支免费。
            is_weekly = ring_mode == "weekly"
            cap = 10 if is_weekly else 5
            changes = []
            with self.store.lock:
                if progress.rich_degree >= cap:
                    self._send_native_server_message(
                        f"任务奖励已经提升到{cap}星。",
                        16,
                    )
                    return True
                if is_weekly:
                    consumed = self._consume_ring_adjust_material()
                    if consumed is None:
                        return True
                    changes = consumed
                else:
                    free_refresh = progress.refresh_available_at <= int(time.time())
                    if not free_refresh and not self._spend_ring_currency(10):
                        return True
                    progress.refresh_available_at = int(time.time()) + 600
                progress.rich_degree += 1
                self.store.save()
            self._send_inventory_changes(changes)
            self._send_original_quest_full_progress(definition, progress)
            return True
        if action == QuestAction.COMPLETE_LOOP:
            with self.store.lock:
                if not self._spend_ring_currency(5):
                    return True
                for objective in definition.objectives:
                    progress.progress[objective.progress_key] = self._quest_objective_count(
                        definition, progress, objective
                    )
                progress.state = int(QuestState.READY_TO_COMPLETE)
                self.store.save()
            self._send_original_quest_full_progress(definition, progress, flash_status=2)
            self._complete_original_quest(definition, definition.end_npc_id)
            return True
        return False

    def handle_quest_action(self, read_str: str) -> None:
        """Support explicit Flash quest buttons in addition to the quick NPC state machine."""
        fields = self._request_fields(read_str, ClientOpcode.QUEST_ACTION)
        if len(fields) < 2:
            return
        action_value = self._safe_int(fields[0], -1)
        quest_id = self._safe_int(fields[1], -1)
        if quest_id in {8001, 8002}:
            expected_mode = "daily" if quest_id == 8001 else "weekly"
            quest_id = self._active_ring_template_id(expected_mode) or quest_id
        try:
            action = QuestAction(action_value)
        except ValueError:
            return
        if quest_id != self.QUEST_ID:
            definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
            if definition is None:
                return
            progress = self.store.state.original_quests.get(quest_id)
            active_npc = (
                self.npcs.get(self.active_npc_object_id)
                if self.active_npc_object_id is not None
                else None
            )
            if progress is not None and self._handle_ring_quest_action(
                definition, progress, action
            ):
                return
            if (
                action == QuestAction.START
                and active_npc is not None
                and active_npc.template_id == definition.start_npc_id
            ):
                self._handle_original_quest_npc(
                    active_npc,
                    selected_quest_id=definition.quest_id,
                )
            elif (
                action == QuestAction.COMPLETE
                and progress is not None
                and QuestState(progress.state) == QuestState.READY_TO_COMPLETE
                and active_npc is not None
                and active_npc.template_id == definition.end_npc_id
            ):
                self._handle_original_quest_npc(
                    active_npc,
                    selected_quest_id=definition.quest_id,
                )
            elif (
                action == QuestAction.FORFEIT
                and progress is not None
                and QuestState(progress.state) in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
            ):
                with self.store.lock:
                    progress.state = int(QuestState.NOT_STARTED)
                    progress.progress.clear()
                    if 8003 <= definition.quest_id <= 8022:
                        self.store.state.ring_quest_modes.pop(
                            definition.quest_id,
                            None,
                        )
                        if not self.store.state.ring_quest_modes:
                            self.store.state.ring_active_mode = ""
                    self.store.save()
                self._send_original_quest_lists()
                self._send_npc_quest_status()
            return
        with self.store.lock:
            quest = self.store.state.quest
            state = QuestState(quest.state)
            if action == QuestAction.START and state == QuestState.NOT_STARTED:
                quest.state = int(QuestState.ACTIVE)
                quest.kills = 0
                self.store.save()
            elif action == QuestAction.COMPLETE and state == QuestState.READY_TO_COMPLETE:
                self._complete_quest()
            elif action == QuestAction.FORFEIT and state in (
                QuestState.ACTIVE,
                QuestState.READY_TO_COMPLETE,
            ):
                quest.state = int(QuestState.NOT_STARTED)
                quest.kills = 0
                self.store.save()
        self._send_npc_quest_status()

    def handle_quest_info(self, read_str: str) -> None:
        """Return original started/can-start quest lists in QuestProcessor's text format."""
        fields = self._request_fields(read_str, ClientOpcode.QUEST_INFO)
        request_type = self._safe_int(fields[0], 0) if fields else 0
        if request_type == 1:
            self._send_original_started_quest_list()
        elif request_type == 2:
            self._send_original_can_start_quest_list()

    def _send_authored_quest_dialog(
        self,
        dialogue: str,
        npc_template_id: int,
    ) -> None:
        """Split GameData's `NPC text @ player reply` into the native two-pane fields."""
        npc_text, separator, player_text = dialogue.partition("@")
        # A few authoritative Nya quest lines omit the player half entirely.
        # NPC_TALK_EX treats "-" as no selectable reply, so the client cannot
        # send the final continue packet and the deferred quest transition stalls.
        reply = player_text.strip() if separator and player_text.strip() else "\u7ee7\u7eed"
        self._send_npc_dialog(
            npc_text.strip(),
            npc_template_id,
            player_text=reply,
        )

    def _send_npc_quest_status(self) -> None:
        """Update local and original quest markers for every NPC on the current map."""
        priority = {
            NpcQuestStatus.NONE: 0,
            NpcQuestStatus.IN_PROGRESS: 1,
            NpcQuestStatus.CAN_START: 2,
            NpcQuestStatus.CAN_COMPLETE: 3,
        }
        local_status_by_state = {
            QuestState.NOT_STARTED: NpcQuestStatus.CAN_START,
            QuestState.ACTIVE: NpcQuestStatus.IN_PROGRESS,
            QuestState.READY_TO_COMPLETE: NpcQuestStatus.CAN_COMPLETE,
            QuestState.COMPLETED: NpcQuestStatus.NONE,
        }
        escort_definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        escort_start_npc_id = (
            escort_definition.start_npc_id if escort_definition is not None else 23
        )
        escort_end_npc_id = (
            escort_definition.end_npc_id if escort_definition is not None else 75
        )
        escort = self.store.state.original_quests.get(8100)
        for npc in self.npcs.values():
            status = NpcQuestStatus.NONE
            if npc.object_id == self.QUEST_NPC_OBJECT_ID:
                status = local_status_by_state[QuestState(self.store.state.quest.state)]
            elif npc.template_id == 27 and self.character.level >= 20:
                active_ring = next(
                    (
                        progress
                        for quest_id, progress in self.store.state.original_quests.items()
                        if 8003 <= quest_id <= 8022
                        and QuestState(progress.state)
                        in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
                    ),
                    None,
                )
                status = (
                    NpcQuestStatus.IN_PROGRESS
                    if active_ring is not None
                    else NpcQuestStatus.CAN_START
                )
            elif npc.template_id == escort_start_npc_id and self.character.level >= 30:
                escort_state = (
                    QuestState(escort.state)
                    if escort is not None
                    else QuestState.NOT_STARTED
                )
                if escort_state in (
                    QuestState.NOT_STARTED,
                    QuestState.COMPLETED,
                ):
                    status = NpcQuestStatus.CAN_START
                elif escort_start_npc_id == escort_end_npc_id:
                    status = (
                        NpcQuestStatus.CAN_COMPLETE
                        if escort_state == QuestState.READY_TO_COMPLETE
                        else NpcQuestStatus.IN_PROGRESS
                    )
            elif (
                npc.template_id == escort_end_npc_id
                and escort is not None
                and QuestState(escort.state)
                in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
            ):
                status = (
                    NpcQuestStatus.CAN_COMPLETE
                    if QuestState(escort.state) == QuestState.READY_TO_COMPLETE
                    else NpcQuestStatus.IN_PROGRESS
                )
            for definition in GAME_DATA_CATALOG.quests_for_npc(npc.template_id):
                # Keep private ring templates from producing gray markers, but
                # expose a real completion marker at the authored receiver.
                if 8003 <= definition.quest_id <= 8022:
                    progress = self.store.state.original_quests.get(
                        definition.quest_id
                    )
                    if (
                        not self._ring_mode_for_quest_id(definition.quest_id)
                        or progress is None
                        or definition.end_npc_id != npc.template_id
                        or QuestState(progress.state)
                        != QuestState.READY_TO_COMPLETE
                    ):
                        continue
                    candidate = NpcQuestStatus.CAN_COMPLETE
                    if priority[candidate] > priority[status]:
                        status = candidate
                    continue
                progress = self.store.state.original_quests.get(definition.quest_id)
                candidate = NpcQuestStatus.NONE
                if (
                    progress is not None
                    and QuestState(progress.state) == QuestState.READY_TO_COMPLETE
                    and definition.end_npc_id == npc.template_id
                ):
                    candidate = NpcQuestStatus.CAN_COMPLETE
                elif self._can_start_original_quest(definition) and (
                    definition.start_npc_id == npc.template_id
                    or (
                        npc.object_id == self.QUEST_NPC_OBJECT_ID
                        and definition.start_npc_id == 0
                    )
                ):
                    candidate = NpcQuestStatus.CAN_START
                elif (
                    progress is not None
                    and QuestState(progress.state) == QuestState.ACTIVE
                    and definition.end_npc_id == npc.template_id
                ):
                    candidate = NpcQuestStatus.IN_PROGRESS
                if priority[candidate] > priority[status]:
                    status = candidate
            self.send_text(
                f"{op(ServerOpcode.UPDATE_NPC_QUEST_STATUS)}:{npc.object_id}:{op(status)}"
            )

    @staticmethod
    def _request_fields(read_str: str, opcode: ClientOpcode) -> list[str]:
        """Remove the leading opcode and trailing millisecond timestamp from readStr."""
        if not read_str:
            return []
        fields = read_str.split(":")
        if fields and fields[0] == str(op(opcode)):
            fields = fields[1:]
        if fields and fields[-1].isdigit() and len(fields[-1]) >= 10:
            fields = fields[:-1]
        return fields

    def _send_original_achievement_text(self, fields: list[str]) -> bool:
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == 0 and len(fields) >= 6:
            rows = [row.split("&") for row in fields[5].split("@") if row and row != "-"]
            body.extend(
                struct.pack(
                    "<4i",
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                    len(rows),
                )
            )
            for values in rows:
                values.extend(["0", "0"])
                body.extend(struct.pack("<ii", self._safe_int(values[0], 0), self._safe_int(values[1], 0)))
        elif action == 1:
            rows = [row.split("&") for row in (fields[2].split("@") if len(fields) > 2 else []) if row and row != "-"]
            body.extend(struct.pack("<i", len(rows)))
            for values in rows:
                values.extend(["0", "0"])
                body.extend(struct.pack("<ii", self._safe_int(values[0], 0), self._safe_int(values[1], 0)))
        elif action == 3 and len(fields) >= 4:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            body.extend(self._original_utf(fields[3]))
        elif action == 4 and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif action == 2 and len(fields) >= 6:
            body.extend(struct.pack("<ii?i", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0), fields[4].lower() in {"1", "true"}, self._safe_int(fields[5], 0)))
        else:
            return False
        self.send_original_packet(ServerOpcode.CHENG_JIU, bytes(body))
        return True

    def _quest_progress_value_from_text(
        self,
        kind: str,
        encoded: str,
        row_separator: str,
        field_separator: str,
    ) -> Any:
        """Decode the legacy text bridge into Nya's captured AMF progress value."""
        rows: list[tuple[str, int, int]] = []
        for row in encoded.split(row_separator) if encoded != "-" else ():
            values = row.split(field_separator)
            if len(values) < 3:
                continue
            rows.append(
                (
                    values[0],
                    self._safe_int(values[1], 0),
                    self._safe_int(values[2], 0),
                )
            )
        if kind in {QuestObjectiveKind.LEVEL.value, "charge"}:
            maximum_index = max(
                (self._safe_int(key, 0) for key, _, _ in rows),
                default=0,
            )
            result = [0] * (maximum_index + 1)
            for key, current, _ in rows:
                result[self._safe_int(key, 0)] = current
            return result
        return {
            key: {"curr": current, "count": count}
            for key, current, count in rows
        }

    def _send_original_quest_text(self, fields: list[str]) -> bool:
        """Encode all QuestProcessor list and progress response actions."""
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == op(QuestListUpdateAction.CAN_START_LIST):
            rows = [
                self._safe_int(value, 0)
                for value in (fields[2].split("@") if len(fields) > 2 else [])
                if value and value != "-"
            ]
            body.extend(struct.pack("<H", len(rows)))
            for quest_id in rows:
                body.extend(struct.pack("<i", quest_id))
        elif action == op(QuestListUpdateAction.STARTED_LIST):
            rows = [row for row in (fields[2].split("@") if len(fields) > 2 else []) if row and row != "-"]
            body.extend(struct.pack("<H", len(rows)))
            for row in rows:
                values = row.split("&")
                values.extend(["0", "-", "0"])
                kind = values[2]
                progress = {
                    kind: self._quest_progress_value_from_text(
                        kind,
                        values[3],
                        "!",
                        "+",
                    )
                }
                body.extend(struct.pack("<iB", self._safe_int(values[0], 0), self._safe_int(values[1], 0) & 0xFF))
                body.extend(build_original_object_buffer(progress))
                loop_id = self._safe_int(values[4], 0)
                body.extend(struct.pack("<h", loop_id))
                if loop_id > 0:
                    body.extend(build_original_object_buffer({}))
                    body.extend(struct.pack("<h", self._safe_int(values[6], 0)))
        elif action == op(QuestListUpdateAction.SINGLE_PROGRESS) and len(fields) >= 6:
            body.extend(struct.pack("<ii", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0)))
            body.extend(self._original_utf(fields[4]))
            body.extend(
                build_original_object_buffer(
                    self._quest_progress_value_from_text(
                        fields[4],
                        fields[5],
                        "@",
                        "&",
                    )
                )
            )
        elif action == op(QuestListUpdateAction.ALL_PROGRESS) and len(fields) >= 6:
            body.extend(struct.pack("<iB", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0) & 0xFF))
            body.extend(
                build_original_object_buffer(
                    {
                        fields[4]: self._quest_progress_value_from_text(
                            fields[4],
                            fields[5],
                            "@",
                            "&",
                        )
                    }
                )
            )
            body.extend(struct.pack("<h", 0))
        else:
            return False
        self.send_original_packet(ServerOpcode.QUEST_INFO_UPDATE, bytes(body))
        return True
