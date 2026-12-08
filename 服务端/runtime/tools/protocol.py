"""The wire protocol of the original client: opcode tables, the XOR and AMF3 packet codec, and the movement packets.

Every function here is pure (bytes and text in, bytes and text out) and touches no session or game data, so the server, the Godot client's connection
script, the robots and the tests can all use the one definition. A movement's status byte is made in `movement_status` and nowhere else."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
from typing import Any, Callable


XOR_KEY = "nehc6666123.."


PLAYER_MOVEMENT_ACTION_STAND = 1


PLAYER_MOVEMENT_ACTION_MIN = 1


PLAYER_MOVEMENT_ACTION_MAX = 14


# The unpacked desktop client substitutes every request payload byte before it
# reaches the socket. Opcodes and framing stay plain; only packet[4:-2] uses
# this inverse table (CodecUtil.DECODE_BOX in the original MainLib).
ORIGINAL_CLIENT_DECODE_BOX = (
    129, 42, 50, 142, 236, 83, 234, 106, 63, 119, 145, 107, 10, 97, 122, 200,
    154, 82, 17, 90, 159, 191, 76, 218, 103, 217, 187, 77, 134, 15, 174, 29,
    32, 189, 5, 78, 183, 75, 151, 102, 115, 44, 65, 137, 9, 152, 149, 143,
    172, 216, 138, 221, 86, 147, 204, 64, 235, 185, 179, 220, 35, 28, 205, 46,
    210, 4, 228, 168, 112, 49, 41, 8, 128, 136, 104, 25, 212, 62, 224, 93,
    153, 91, 251, 30, 239, 252, 140, 114, 37, 55, 120, 169, 26, 11, 87, 18,
    141, 135, 215, 139, 248, 23, 180, 79, 111, 99, 240, 253, 19, 175, 184, 242,
    247, 67, 226, 81, 123, 165, 2, 38, 47, 186, 196, 161, 95, 171, 12, 176,
    52, 238, 227, 98, 158, 0, 105, 108, 126, 113, 167, 162, 22, 225, 198, 74,
    40, 188, 94, 208, 31, 202, 34, 68, 132, 190, 13, 245, 156, 214, 230, 7,
    124, 197, 16, 249, 27, 48, 73, 237, 166, 117, 207, 219, 71, 118, 3, 110,
    193, 133, 223, 181, 72, 246, 201, 211, 157, 84, 70, 24, 243, 231, 85, 160,
    80, 255, 206, 131, 130, 229, 192, 109, 1, 121, 182, 56, 148, 92, 232, 164,
    213, 101, 209, 244, 69, 178, 6, 54, 163, 39, 33, 58, 254, 60, 53, 203,
    57, 88, 21, 96, 61, 195, 155, 51, 66, 250, 127, 14, 241, 116, 36, 144,
    146, 199, 45, 43, 194, 100, 150, 177, 170, 233, 173, 89, 222, 59, 20, 125,
)


def decode_original_client_payload(payload: bytes) -> bytes:
    """Undo CodecUtil.encodeBuffer for one original-client request body."""
    return bytes(ORIGINAL_CLIENT_DECODE_BOX[value] for value in payload)


def movement_status(action: int, facing: int = 0) -> int:
    """Pack an action/facing pair into the native MovementStatus byte: (action << 1) | facing, facing 0 = right, 1 = left."""
    normalized_action = int(action)
    if not PLAYER_MOVEMENT_ACTION_MIN <= normalized_action <= PLAYER_MOVEMENT_ACTION_MAX:
        normalized_action = PLAYER_MOVEMENT_ACTION_STAND
    return (normalized_action << 1) | (1 if int(facing) else 0)


def split_movement_status(status: int) -> tuple[int, int]:
    """The client's reading of a MovementStatus byte: (action, facing)."""
    return (int(status) & 0xFF) >> 1, int(status) & 1


def _protocol_int(value: Any, default: int = 0) -> int:
    """Integer-like text field to int; anything else is `default`."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


MOVE_PLAYER_ABSOLUTE_FORMAT = "<BiBBhhhhHBHH"


def move_player_body(fields: list[str]) -> bytes | None:
    """The binary MOVE_PLAYER body for a text `MOVE_PLAYER:command:charId:..` packet, or None for a command the native client has no form for.

    Command 1 is a plain position; command 0 becomes one absolute movement fragment. Text field 10 is the RAW action id and the optional
    field 13 the facing (0 right, 1 left; without it the sign of the x velocity decides): the status byte is made here and only here.
    """
    command = _protocol_int(fields[1])
    character_id = _protocol_int(fields[2])
    if command == 1:
        return struct.pack("<Bihh", command, character_id, _protocol_int(fields[5]), _protocol_int(fields[6]))
    if command != 0:
        return None
    action = _protocol_int(fields[10], PLAYER_MOVEMENT_ACTION_STAND) if len(fields) > 10 else PLAYER_MOVEMENT_ACTION_STAND
    velocity_x = _protocol_int(fields[7]) if len(fields) > 7 else 0
    facing = _protocol_int(fields[13]) if len(fields) > 13 else (1 if velocity_x < 0 else 0)
    return struct.pack(
        MOVE_PLAYER_ABSOLUTE_FORMAT,
        command,
        character_id,
        1,
        0,
        _protocol_int(fields[5]),
        _protocol_int(fields[6]),
        velocity_x,
        _protocol_int(fields[8]) if len(fields) > 8 else 0,
        _protocol_int(fields[9]) & 0xFFFF if len(fields) > 9 else 0,
        movement_status(action, facing) & 0xFF,
        _protocol_int(fields[11]) & 0xFFFF if len(fields) > 11 else 0,
        _protocol_int(fields[12]) & 0xFFFF if len(fields) > 12 else 0,
    )


def unpack_move_player_body(body: bytes) -> dict[str, int]:
    """What the native client reads back out of a command 0 MOVE_PLAYER body (the inverse of `move_player_body`)."""
    (command, character_id, _, _, x, y, velocity_x, velocity_y, flag, status, duration_ms, foothold) = struct.unpack(
        MOVE_PLAYER_ABSOLUTE_FORMAT, body
    )
    action, facing = split_movement_status(status)
    return {
        "command": command, "characterId": character_id, "x": x, "y": y, "velocityX": velocity_x, "velocityY": velocity_y,
        "flag": flag, "action": action, "facing": facing, "durationMs": duration_ms, "foothold": foothold,
    }


MOVEMENT_FRAGMENT_SIZES = {0: 16, 1: 8, 2: 10, 3: 14}      # absolute, relative, teleport, jump-down: bytes each fragment of a MovementList takes


_MOVEMENT_STATE_OFFSETS = {0: 11, 1: 5, 2: 9, 3: 11}        # where in the fragment its MovementStatus byte is


def decode_movement_list(payload: bytes, start_x: int, start_y: int) -> tuple[tuple[int, ...], int]:
    """The last point of a client MovementList (after its 4-byte tick): ((x, y, status, 0, 0, 0, 0, 0, type), end offset in `payload`)."""
    if len(payload) < 5:
        raise ValueError("truncated original movement")
    offset = 4
    count = payload[offset]
    offset += 1
    last_x, last_y = start_x, start_y
    last_state = 0
    last_type = 0
    for _ in range(count):
        movement_type = payload[offset]
        last_type = movement_type
        size = MOVEMENT_FRAGMENT_SIZES.get(movement_type)
        if size is None:
            raise ValueError(f"unsupported movement type {movement_type}")
        if offset + size > len(payload):
            raise ValueError("truncated movement fragment")
        last_x, last_y = struct.unpack_from("<hh", payload, offset + 1)
        last_state = payload[offset + _MOVEMENT_STATE_OFFSETS[movement_type]]
        offset += size
    return (last_x, last_y, last_state, 0, 0, 0, 0, 0, last_type), offset


class Amf3Reader:
    """Minimal AMF3 reader for the dynamic objects sent by this Flash client."""

    def __init__(self, data: bytes):
        """Keep packet bytes and a cursor for incremental AMF3 reads."""
        self.data = data
        self.pos = 0
        self.string_refs: list[str] = []
        self.object_refs: list[Any] = []
        self.trait_refs: list[Any] = []

    def read_value(self) -> Any:
        """Read one AMF3 value and return the equivalent Python value."""
        marker = self._read_u8()
        if marker in (0x00, 0x01):
            return None
        if marker == 0x02:
            return False
        if marker == 0x03:
            return True
        if marker == 0x04:
            value = self._read_u29()
            return value - 0x20000000 if value & 0x10000000 else value
        if marker == 0x05:
            return struct.unpack(">d", self._read(8))[0]
        if marker == 0x06:
            return self._read_string()
        if marker == 0x08:
            return self._read_date()
        if marker == 0x09:
            return self._read_array()
        if marker == 0x0A:
            return self._read_object()
        if marker == 0x0C:
            return self._read_byte_array()
        raise ValueError(f"Unsupported AMF3 marker: 0x{marker:02x}")

    def _read_date(self) -> datetime:
        """Read an inline AMF3 Date as a local naive datetime."""
        header = self._read_u29()
        if not header & 1:
            return self.object_refs[header >> 1]
        value = datetime.fromtimestamp(struct.unpack(">d", self._read(8))[0] / 1000.0)
        self.object_refs.append(value)
        return value

    def _read_byte_array(self) -> bytes:
        """Read an AMF3 byte array used for compressed GameData.dat sections."""
        header = self._read_u29()
        if not header & 1:
            return self.object_refs[header >> 1]
        value = self._read(header >> 1)
        self.object_refs.append(value)
        return value

    def _read_array(self) -> list[Any]:
        """Read a dense AMF3 array while skipping associative entries."""
        header = self._read_u29()
        if not header & 1:
            return self.object_refs[header >> 1]
        dense_count = header >> 1
        while self._read_string():
            self.read_value()
        items = [self.read_value() for _ in range(dense_count)]
        self.object_refs.append(items)
        return items

    def _read_object(self) -> dict[str, Any]:
        """Read a dynamic AMF3 object into a dictionary."""
        trait_info = self._read_u29()
        if not trait_info & 1:
            return self.object_refs[trait_info >> 1]
        if not trait_info & 2:
            trait = self.trait_refs[trait_info >> 2]
            sealed_names = trait["sealed_names"]
            is_dynamic = trait["dynamic"]
        else:
            is_dynamic = bool(trait_info & 0x08)
            sealed_count = trait_info >> 4
            self._read_string()
            sealed_names = [self._read_string() for _ in range(sealed_count)]
            self.trait_refs.append({"sealed_names": sealed_names, "dynamic": is_dynamic})

        obj: dict[str, Any] = {}
        self.object_refs.append(obj)
        for name in sealed_names:
            obj[name] = self.read_value()
        if is_dynamic:
            while True:
                name = self._read_string()
                if not name:
                    break
                obj[name] = self.read_value()
        return obj

    def _read_string(self) -> str:
        """Read an AMF3 UTF-8 string, including simple string references."""
        header = self._read_u29()
        if not header & 1:
            return self.string_refs[header >> 1]
        length = header >> 1
        if length == 0:
            return ""
        value = self._read(length).decode("utf-8", errors="replace")
        self.string_refs.append(value)
        return value

    def _read_u29(self) -> int:
        """Read an AMF3 variable-length unsigned 29-bit integer."""
        value = 0
        for index in range(4):
            byte = self._read_u8()
            if index == 3:
                return (value << 8) | byte
            value = (value << 7) | (byte & 0x7F)
            if not byte & 0x80:
                return value
        return value

    def _read_u8(self) -> int:
        """Read one unsigned byte from the current cursor."""
        return self._read(1)[0]

    def _read(self, size: int) -> bytes:
        """Read an exact number of bytes or raise when the packet is truncated."""
        if self.pos + size > len(self.data):
            raise ValueError("Truncated AMF3 packet")
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk


class ClientOpcode(IntEnum):
    """Client-to-server operation codes used by the single-player loop."""

    HELLO = 1
    SERVERSTATUS_REQUEST = 5
    LOGIN_PASSWORD = 6
    CHARLIST_REQUEST = 9
    CHAR_SELECT = 10
    PLAYER_LOGGEDIN = 11
    CREATE_CHAR = 17
    GENERATE_CHAR_NAME = 1028
    PONG = 19
    CHANGE_MAP = 33
    CHANGE_CHANNEL = 34
    MOVE_PLAYER = 36
    MOB_ATTACK = 39
    CLOSE_RANGE_ATTACK = 40
    RANGED_ATTACK = 41
    MAGIC_ATTACK = 42
    TAKE_DAMAGE = 44
    CHAT = 45
    NPC_TALK = 54
    NPC_TALK_MORE = 56
    NPC_TALK_MORE_EX = 57
    NPC_SHOP = 58
    STORAGE = 59
    ITEM_SORT = 66
    ITEM_MOVE = 68
    USE_ITEM = 69
    TUTOR = 77
    MONEY_SELL = 2315
    CHAR_INFO_REQUEST = 94
    REWASH_AP = 83
    PET_ACTION = 95
    DISTRIBUTE_AP = 84
    DISTRIBUTE_AUTO_AP = 85
    HEAL_OVER_TIME = 86
    QUEST_ACTION = 104
    PARTY_OPERATION = 120
    FRIENDLIST = 127
    CHANGE_KEYMAP = 131
    MOVE_LIFE = 183
    CASH_MONEY = 431
    CASH_CATEGORY = 432
    CASH_SEARCH = 1075
    CASH_SHOPPING = 1081
    CASH_CATEGORY_EXTEND = 1084
    CASH_STORAGE_EXTEND = 1085
    CASH_ITEM_INFO = 1086
    ITEM_PICKUP = 198
    QUEST_INFO = 443
    COPY_ACTION = 819
    XIULIAN_ACTION = 820
    BAO_XIANG_ACTION = 1826
    PLAYER_INTERACTION = 119
    MAKE_ALIVE = 1281
    CHAR_SEARCH = 1282
    CHAR_CONFIG = 1283
    BIGUAN = 1284
    USER_BALANCE = 1285
    FUDAI = 1286
    MAI = 1287
    STALL_ACTION = 1296
    PLAYER_ATTACK = 1328
    PLAYER_DAMAGE = 1329
    OPEN_PVP_ACTION = 1792
    SKILL_CHANGE = 1330
    ITEM_SPLIT = 1332
    GIFT = 1344
    CHENG_JIU = 1345
    PAI_HANG = 1346
    PORTAL_PANEL = 1349
    WANG_LIST = 1351
    CAN_JUAN_ACTION = 1352
    HUO_DONG_PANEL = 1353
    PVE_ACTION = 1572
    CARD_ACTION = 1392
    BANGHUI = 1552
    CHAT_MESSAGE = 1536
    STOP_AGGRO = 1376
    PET_ATTACK = 1312
    COUPLE_ATTACK = 1313
    LIANZHAN = 1291
    SECOND_LEVEL_PASSWORD = 2309
    ITEM_CHANGE = 1040
    AN_QI = 1817
    HANG_ACTION = 1808
    HUODONG_ACTION = 1809
    MOB_SKILL = 1812
    CZHUODONG = 1814
    MAP_FLAG_ACTION = 1815
    XIUXING = 1816
    VIP = 1818
    EXCHANGE_ACTION = 1820
    XIELUNYAN_ACTION = 1821
    BUFF_HECHENG = 1822
    SPIRIT_ACTION = 1823
    WAR_PANEL_ACTION = 1825
    WAR_3V3_PANEL_ACTION = 1840
    WAR_3V3_FLAG_OCCUPATION = 1841
    WAR_3V3_LEAVE = 1845
    ROU_QUAN = 2307
    PK_ACTION = 2306
    WAR_WORLDCUP = 2312
    LUN_HUI_YAN = 2313
    JIE_YIN = 2318
    MUYE_BATTLE = 2323
    HUO_YUE = 2326
    LOCAL_PK_ACTION = 2327
    WORLD_BOSS = 2341
    TOWER_ACTION = 1830
    BOUNTY_ACTION = 2344
    HOKAGE_COLLECTION = 2342
    # Nya 2.1.1's authored 3v3 "Ninja Bond Battle" protocol.  The older
    # WAR_3V3_* opcodes above are still used by the legacy registration flow.
    NINJA_3V3_ACTION = 2343
    CHANGE_NAMES = 2330
    MIXIN = 2325
    LING = 2081
    RENJU = 2082
    MOVETO_NPCMAP = 4027
    HERO_ACTION = 1828
    AUCTION_ACTION = 6667
    # Keep the routed opcode explicit for the static Nya migration auditor.
    # The module-level constant remains the single protocol value used by the
    # handler and packet parser.
    EDO_TENSEI_CONTROL = 7_778
    AUTO_SELL_CONFIG = 7_779
    NEWS = 7_780
    EFFECT_SWITCH = 7_781


class ServerOpcode(IntEnum):
    """Server-to-client operation codes used by the local game loop."""

    NEWS = 7_780
    EFFECT_SWITCH = 7_781
    LOGIN_STATUS = 0
    HELLO = 1
    SERVERLIST = 9
    CHARLIST = 10
    SERVER_IP = 11
    ADD_NEW_CHAR_ENTRY = 17
    UPDATE_CHAR_SKILL_LEVEL = 1348
    GENERATED_CHAR_NAME = 1028
    CHANGE_CHANNEL = 19
    UPDATE_SERVER_INFO = 1568
    BACK_CHANNEL = 21
    MODIFY_INVENTORY_ITEM = 32
    UPDATE_STATS = 34
    GIVE_BUFF = 35
    CANCEL_BUFF = 36
    UPDATE_SKILLS = 39
    SHOW_STATUS_INFO = 42
    SHOW_QUEST_COMPLETION = 51
    CHAR_INFO = 58
    PARTY_OPERATION = 59
    FRIENDLIST = 61
    SERVERMESSAGE = 65
    TUTOR = 77
    MONEY_SELL = 2315
    PET_ACTION = 173
    COOLDOWN = 236
    ITEM_COOLDOWN = 237
    CASH_MONEY = 1073
    CASH_CATEGORY = 1074
    CASH_SEARCH = 1075
    CASH_ITEM_INFO = 1079
    CASH_CATEGORY_CAPACITY = 1084
    CASH_STORAGE_CAPACITY = 1085
    BEGIN_UI_EFFECT = 1026
    EQUIPMENT_INLAY_INFO = 1043
    STONE_MERGE_RESPONSE = 1042
    WARP_TO_MAP = 129
    WARP_CHAR_INFO = 132
    SPAWN_PLAYER = 162
    REMOVE_PLAYER_FROM_MAP = 163
    CHATTEXT = 164
    MOB_ATTACK = 184
    MOVE_PLAYER = 187
    DAMAGE_PLAYER = 194
    UPDATE_CHAR_LOOK = 199
    GIVE_FOREIGN_BUFF = 201
    CANCEL_FOREIGN_BUFF = 202
    UPDATE_PARTYMEMBER_STATS = 203
    SPAWN_MONSTER = 238
    KILL_MONSTER = 239
    SPAWN_MONSTER_CONTROL = 240
    MOVE_MONSTER = 241
    DAMAGE_MONSTER = 243
    APPLY_MONSTER_STATUS = 244
    CANCEL_MONSTER_STATUS = 245
    SHOW_MONSTER_HP = 252
    SPAWN_NPC = 260
    DROP_ITEM_FROM_MAPOBJECT = 272
    REMOVE_ITEM_FROM_MAP = 273
    REMOVE_DROP_ITEM_OWNER = 1049
    OPEN_SECRET_SHOP = 324
    CONFIRM_SHOP_TRANSACTION = 327
    NPC_TALK_EX = 328
    OPEN_NPC_SHOP = 326
    OPEN_STORAGE = 330
    PLAYER_INTERACTION = 335
    COPY_ACTION = 817
    QUEST_INFO_UPDATE = 444
    UPDATE_NPC_QUEST_STATUS = 513
    WASH_PLUS_VALUE_RESULT = 1819
    WASH_SPECIAL_ATTR_RESULT = 2068
    WASH_MYTH_ATTRIBUTE_RESULT = 2069
    PLAYER_DEAD_BOX = 1281
    CHAR_SEARCH = 1282
    CHAR_CONFIG = 1283
    TARGET_INFO = 1284
    BIGUAN_INFO = 1286
    HEAL_STATE = 1288
    FUDAI = 1289
    AUTO_CONSUME = 1292
    DOUBLE_REWARD = 1293
    ATTRIBUTE_ITEM_EFFECT = 1294
    STALL_ACTION = 1296
    PLAYER_ATTACK = 1328
    PLAYER_DAMAGE_PLAYER = 1329
    PLAYER_HP = 1330
    UPDATE_FOREIGN_STATS = 1810
    SYSTEM_BUF_ACTION = 1811
    HUODONG_ACTION = 1809
    FLY_NOTICE = 2320
    CZHUODONG = 1814
    OPEN_PVP_ACTION = 1792
    SHOW_NPC_PANEL = 1332
    GIFT_INFO = 1344
    HERO_ACTION = 1828
    BAO_XIANG_ACTION = 1826
    CHENG_JIU = 1345
    PAI_HANG = 1346
    PET_INFO = 1347
    PORTAL_PANEL = 1349
    WANG_LIST = 1351
    CAN_JUAN_ACTION = 1352
    HUO_DONG_PANEL = 1353
    XIULIAN_ACTION = 1354
    PVE_ACTION = 1572
    CARD_ACTION = 1392
    BANGHUI = 1552
    EQUIP_PICKUP = 1569
    CHANGE_WEATHER = 1570
    CHAT_MESSAGE = 1536
    PET_ATTACK = 1312
    COUPLE_ATTACK = 1313
    SKILL_BACK = 1829
    MAI = 1290
    LIANZHAN = 1291
    BAG_INFO = 2051
    EQUIPPED_INFO = 2052
    EQUIPPED_KUNCHONG = 2054
    EQUIPMENT_FORGE_STRENGTH_RESULT = 2064
    EQUIPMENT_FORGE_ADDITIVE_RESULT = 2065
    KUNCHONG_STRENGTH_RESULT = 2066
    AN_QI = 1817
    VIP = 1818
    MOB_SKILL = 1812
    SKILL_CHANGE_TMP = 1813
    MAP_FLAG_ACTION = 1815
    XIUXING = 1816
    EXCHANGE_ACTION = 1820
    BUFF_HECHENG = 1822
    SPIRIT_ACTION = 1823
    WAR_PANEL_ACTION = 1825
    WAR_3V3_PANEL_ACTION = 1840
    WAR_3V3_FLAG_OCCUPATION = 1841
    WAR_3V3_STATICS_DURING = 1842
    WAR_3V3_STATICS_END = 1843
    WAR_3V3_START_INFO = 1844
    WAR_3V3_COUNT_DOWN = 1845
    WAR_3V3_SOMEONE_LEAVE_MATCHING = 1846
    XIELUNYAN_ACTION = 1821
    ROU_QUAN = 2307
    PK_ACTION = 2306
    WAR_WORLDCUP = 2312
    LUN_HUI_YAN = 2313
    SECOND_LEVEL_PASSWORD = 2309
    BANGHUI_BOSS = 2314
    HUI_ZHANG_STONE_MERGE_RES = 2317
    MUYE_BATTLE = 2323
    HUO_YUE = 2326
    LOCAL_PK_ACTION = 2327
    JIE_YIN = 2318
    WORLD_BOSS = 2341
    TOWER_ACTION = 1830
    BOUNTY_ACTION = 2344
    HOKAGE_COLLECTION = 2342
    NINJA_3V3_ACTION = 2343
    CHANGE_NAMES = 2330
    MIXIN = 2325
    LING = 2081
    RENJU = 2082
    AUCTION_ACTION = 6667
    CHANGE_CHANNEL_FRAME = 44333
    EXIT_BATTLE = 55333


def xor_crypt(text: str) -> str:
    """Apply the same reversible XOR transform used by the Flash client."""
    return "".join(
        chr(ord(char) ^ ord(XOR_KEY[index % len(XOR_KEY)]))
        for index, char in enumerate(text)
    )


def encode_u29(value: int) -> bytes:
    """Encode an AMF3 unsigned 29-bit integer."""
    if value < 0x80:
        return bytes([value])
    if value < 0x4000:
        return bytes([((value >> 7) & 0x7F) | 0x80, value & 0x7F])
    if value < 0x200000:
        return bytes(
            [
                ((value >> 14) & 0x7F) | 0x80,
                ((value >> 7) & 0x7F) | 0x80,
                value & 0x7F,
            ]
        )
    return bytes(
        [
            ((value >> 22) & 0x7F) | 0x80,
            ((value >> 15) & 0x7F) | 0x80,
            ((value >> 8) & 0x7F) | 0x80,
            value & 0xFF,
        ]
    )


def build_amf3_string_packet(text: str) -> bytes:
    """Serialize encrypted text as a length-prefixed AMF3 string packet."""
    encrypted = xor_crypt(text)
    encoded = encrypted.encode("utf-8")
    payload = b"\x06" + encode_u29((len(encoded) << 1) | 1) + encoded
    return len(payload).to_bytes(4, "big") + payload


def _encode_amf3_inline_string(value: str) -> bytes:
    """Encode one inline AMF3 UTF-8 string without its value marker."""
    encoded = value.encode("utf-8")
    return encode_u29((len(encoded) << 1) | 1) + encoded


def encode_amf3_value(value: Any) -> bytes:
    """Encode the small dynamic-object subset used by original protocol buffers."""
    if value is None:
        return b"\x01"
    if value is False:
        return b"\x02"
    if value is True:
        return b"\x03"
    if isinstance(value, datetime):
        return b"\x08\x01" + struct.pack(">d", value.timestamp() * 1000.0)
    if isinstance(value, int):
        if -(1 << 28) <= value < (1 << 28):
            return b"\x04" + encode_u29(value & 0x1FFFFFFF)
        return b"\x05" + struct.pack(">d", float(value))
    if isinstance(value, float):
        return b"\x05" + struct.pack(">d", value)
    if isinstance(value, str):
        return b"\x06" + _encode_amf3_inline_string(value)
    if isinstance(value, bytes):
        return b"\x0c" + encode_u29((len(value) << 1) | 1) + value
    if isinstance(value, (list, tuple)):
        return b"".join(
            (
                b"\x09",
                encode_u29((len(value) << 1) | 1),
                b"\x01",
                *(encode_amf3_value(entry) for entry in value),
            )
        )
    if isinstance(value, dict):
        members: list[bytes] = [b"\x0a\x0b\x01"]
        for key, entry in value.items():
            members.append(_encode_amf3_inline_string(str(key)))
            members.append(encode_amf3_value(entry))
        members.append(b"\x01")
        return b"".join(members)
    raise TypeError(f"unsupported AMF3 value type: {type(value).__name__}")


class OriginalPacketReader:
    """Read the little-endian scalar and AMF fields used by the unpacked client."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos

    def _read(self, size: int) -> bytes:
        if size < 0 or self.pos + size > len(self.data):
            raise ValueError("truncated original packet")
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def byte(self, signed: bool = False) -> int:
        return int.from_bytes(self._read(1), "little", signed=signed)

    def boolean(self) -> bool:
        return self.byte() != 0

    def short(self, signed: bool = True) -> int:
        return int.from_bytes(self._read(2), "little", signed=signed)

    def integer(self, signed: bool = True) -> int:
        return int.from_bytes(self._read(4), "little", signed=signed)

    def double(self) -> float:
        return struct.unpack("<d", self._read(8))[0]

    def float(self) -> float:
        return struct.unpack("<f", self._read(4))[0]

    def utf(self) -> str:
        size = self.short(signed=False)
        return self._read(size).decode("utf-8")

    def object_buffer(self) -> Any:
        size = self.short(signed=False)
        if size == 0:
            return None
        return Amf3Reader(zlib.decompress(self._read(size))).read_value()


def build_amf3_client_packet(opcode: int, read_str: str) -> bytes:
    """Serialize the dynamic object shape emitted by the original Flash client."""
    encrypted = xor_crypt(read_str)
    return b"".join(
        (
            b"\x0a\x0b\x01",  # dynamic object with an empty class name
            _encode_amf3_inline_string("opCode"),
            b"\x04",
            encode_u29(opcode),
            _encode_amf3_inline_string("readStr"),
            b"\x06",
            _encode_amf3_inline_string(encrypted),
            b"\x01",  # end of dynamic members
        )
    )


def parse_client_packet(data: bytes) -> tuple[int | None, str, int]:
    """Parse one AMF3 client object and report how many stream bytes it consumed."""
    reader = Amf3Reader(data)
    value = reader.read_value()
    if not isinstance(value, dict):
        raise ValueError("AMF3 client packet is not an object")
    opcode_value = value.get("opCode")
    opcode = int(opcode_value) if opcode_value not in (None, "") else None
    encrypted = value.get("readStr") or ""
    read_str = xor_crypt(str(encrypted)) if encrypted else ""
    return opcode, read_str, reader.pos


def parse_client_opcode(data: bytes) -> tuple[int | None, str]:
    """Compatibility wrapper that parses one complete client packet."""
    packet = strip_length_prefix(data)
    opcode, read_str, _ = parse_client_packet(packet)
    return opcode, read_str


def strip_length_prefix(data: bytes) -> bytes:
    """Strip a four-byte big-endian length prefix when the client includes one."""
    if len(data) > 4:
        expected = int.from_bytes(data[:4], "big")
        if expected == len(data) - 4:
            return data[4:]
    return data


def op(value: IntEnum) -> int:
    """Return the numeric protocol value for an enum opcode."""
    return int(value)


# ── What the server says in binary, by opcode ───────────────────────────────────────────────────────────────────────────────────────────
# The server builds most packets as text (`OPCODE:field:field`); the native client wants a binary body for some of them. Each such packet has its own
# encoder, registered here against its opcode, so a new native packet is one function and one registration and the server's send path never changes.

ServerPacketEncoder = Callable[[list[str]], "bytes | None"]


@dataclass(frozen=True)
class RegisteredEncoder:
    encode: ServerPacketEncoder
    min_fields: int            # a packet with fewer text fields than this is left to the caller's own handling


SERVER_PACKET_ENCODERS: dict[int, RegisteredEncoder] = {}


def server_packet(opcode: IntEnum, min_fields: int = 1) -> Callable[[ServerPacketEncoder], ServerPacketEncoder]:
    """Register `encoder(fields) -> body` for one server opcode: the body, or None when this form of the packet has no native equivalent."""
    def register(encoder: ServerPacketEncoder) -> ServerPacketEncoder:
        if int(opcode) in SERVER_PACKET_ENCODERS:
            raise ValueError(f"{opcode.name} already has a binary encoder")
        SERVER_PACKET_ENCODERS[int(opcode)] = RegisteredEncoder(encoder, min_fields)
        return encoder
    return register


def encode_server_packet(opcode: int, fields: list[str]) -> tuple[bool, bytes | None]:
    """(handled, body): handled is False when the opcode has no registered encoder or too few fields; a handled packet with no body is one to drop."""
    registered = SERVER_PACKET_ENCODERS.get(int(opcode))
    if registered is None or len(fields) < registered.min_fields:
        return False, None
    return True, registered.encode(fields)


server_packet(ServerOpcode.MOVE_PLAYER, min_fields=7)(move_player_body)
