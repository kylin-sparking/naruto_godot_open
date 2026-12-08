"""What the server's session class stands on: the constants and records the session reads, the single-player state, the multiplayer hub (who is on which map and line)
and the helpers around them.

Moved out of fake_flash_server.py unchanged, so the session's own file holds the session and the sockets and nothing else; the parts of the session split off
by domain (session_*.py) import from here instead of from the server module, which keeps the imports free of cycles."""
from __future__ import annotations

import binascii
import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import struct
import sys
import threading
import time
import zlib
from dataclasses import asdict, dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any
from multiplayer_backend import ACCOUNT_SERVICE, AccountService
from editor_runtime_config import RuntimeConfig
from game_data_catalog import DEFAULT_FOOTHOLD, DEFAULT_MAP_ID, EDITOR_PROJECT_PATH, EDITOR_RUNTIME, EquipmentAttribute, EquipmentPosition, FAMILY_SKILL_REQUIREMENTS, FLYING_RAIJIN_INSTANT_SKILL_ID, FLYING_RAIJIN_MARK_SKILL_ID, GAME_DATA_CATALOG, GameDataCatalog, ItemId, MULTI_SHADOW_CLONE_SKILL_ID, MonsterState, NORMAL_SKILL_REQUIREMENTS, PROJECT_ROOT, PROJECT_SPECIAL_SKILL_BALANCE, SHADOW_CLONE_SKILL_ID, SHINRA_TENSEI_SKILL_ID, _project_special_skill_upgrade_count, op
from protocol import ServerOpcode, encode_amf3_value
from game_rules import EXP_BY_LEVEL, InventoryItem, PetPosition, PetState, PetTemplateId, SkillState


SERVER_PORT = int(os.environ.get("NARUTO_SERVER_PORT", "18684"))


NATIVE_LOGIN_PORT = int(os.environ.get("NARUTO_NATIVE_LOGIN_PORT", str(SERVER_PORT)))


CHANNEL_PORT = int(os.environ.get("NARUTO_CHANNEL_PORT", str(SERVER_PORT)))


CLIENT_VERSION = 79


LEGACY_RATION_PILL_ITEM_ID = 16_000_133


RATION_PILL_RANDOM_ATTRIBUTE_GAIN = 5


WELCOME_ANNOUNCEMENT_REPEAT_SECONDS = 5 * 60


# A large-area hit can create one money packet plus several item packets for
# every defeated monster.  Keep the authoritative drops immediately, but
# publish only a small batch per server tick so Flash/Ruffle never has to parse
# an unbounded burst in one frame.
DROP_PUBLICATION_BATCH_SIZE = 6


# MainLib's ordinary ItemCodec count is an unsigned short.  Keep this limit
# close to the protocol constants so every persistence and packet path shares
# the same hard ceiling, even when a legacy save has a malformed count.
NATIVE_ITEM_QUANTITY_MAX = 0xFFFF


THUNDER_FIREBALL_SKILL_ID = 9_029


FLYING_RAIJIN_INSTANT_CHAIN_WINDOW_SECONDS = 5.0


SHADOW_CLONE_SKILL_IDS = frozenset(
    {SHADOW_CLONE_SKILL_ID, MULTI_SHADOW_CLONE_SKILL_ID}
)


KONOHA_EVENT_RESTRICTED_SKILL_IDS = frozenset(
    {
        SHINRA_TENSEI_SKILL_ID,
        SHADOW_CLONE_SKILL_ID,
        MULTI_SHADOW_CLONE_SKILL_ID,
        4_007,  # 秽土转生
        4_008,  # 尸鬼封尽
        4_012,  # 轮回天生
        THUNDER_FIREBALL_SKILL_ID,
    }
)


KONOHA_ALWAYS_FORBIDDEN_SKILL_IDS = frozenset(
    {
        4_010,  # 地爆天星
        4_011,  # 外道魔像
    }
)


KONOHA_LOCATION_RESTRICTED_SKILL_IDS = (
    KONOHA_EVENT_RESTRICTED_SKILL_IDS | KONOHA_ALWAYS_FORBIDDEN_SKILL_IDS
)


SHADOW_CLONE_CHARACTER_TYPE = -9_030


PLAYER_MOVEMENT_FLAG_CLIMBING = 1


PLAYER_MOVEMENT_FLAG_GROUNDED = 2


PLAYER_MOVEMENT_ACTION_WALK = 3


PLAYER_MOVEMENT_ACTION_LADDER = 4


PLAYER_MOVEMENT_ACTION_ROPE = 5


PLAYER_MOVEMENT_ACTION_SIT0 = 7


# 原版 `MovementAction` 表（`Action.as:6`）：7 = sit0（正面单人打坐）、8 = sit1（侧身双修）。
# 以前这里只有 SIT0 ⇒ 服务端那道"移动就断坐"的兜底判断没法把双修那档排除掉。
PLAYER_MOVEMENT_ACTION_SIT1 = 8


PLAYER_MOVEMENT_ACTION_ATTACK = 11


YATA_MIRROR_ITEM_IDS = frozenset({65_000_001, 65_000_002})


# Element ids match the million-prefix of the authored profession skills.
YATA_RESISTANCE_NAMES = {1: "火", 2: "水", 3: "雷", 4: "风"}


YATA_RESISTANCE_CYCLE = (2, 1, 4, 3)


KUSANAGI_SWORD_ITEM_ID = 17_100_001


KUSANAGI_SHARINGAN_FACE_ID = 10_000_097


KUSANAGI_SHARINGAN_REQUIRED_STAGE = 9


# 十拳剑「改变外观」的脸表 / 颜色表。
# 出处：Nya 2.0.8 工程 `tools/start_nya_208_isolated.py` 的
# `NYA208_LING_QI_FACES` / `NYA208_LING_QI_COLORS`（那边注释写明后者逐值抄自
# `UIConfig.lingQiColorData`）。2.2.3 的 AS3 只读表、表本身不在客户端包里。
# 颜色行 = (id, redMul, greenMul, blueMul, alphaMul, rOff, gOff, bOff, aOff)。
# ⚠ alphaMul 原版在 `CharacterSprite` 里**没有用**：ColorTransform 第 4 参硬写 1，
#   alpha 由 `reanderLingQi` 的 0.7 决定；表里的 0.7 只是作者期数值。
LING_QI_FACES: tuple[tuple[int, int, str], ...] = (
    (10_000_038, 6, "须佐之男·炎"),
    (10_000_067, 6, "须佐之男·十拳剑"),
    (10_000_074, 7, "须佐之男·完全体"),
    (10_000_075, 8, "须佐之男·双刃"),
)


LING_QI_COLORS: tuple[tuple[int, float, float, float, float, int, int, int, int], ...] = (
    (0, 1, 1, 1, 0.7, 0, 0, 0, 0),
    (1, 1.18, 0.82, 0.82, 0.7, 42, 0, 0, 0),
    (2, 1.22, 0.74, 0.68, 0.7, 58, 8, 4, 0),
    (3, 1.2, 0.92, 0.72, 0.7, 54, 24, 0, 0),
    (4, 1.18, 1.02, 0.66, 0.7, 52, 30, 0, 0),
    (5, 1.14, 1.1, 0.72, 0.7, 46, 34, 4, 0),
    (6, 1.08, 1.18, 0.76, 0.7, 26, 46, 8, 0),
    (7, 1.16, 1.16, 1.16, 0.7, 26, 26, 26, 0),
    (8, 0.7, 0.7, 0.7, 0.7, 0, 0, 0, 0),
    (9, 0.82, 0.96, 1.18, 0.7, 0, 18, 60, 0),
    (10, 0.76, 1.08, 1.08, 0.7, 0, 34, 34, 0),
    (11, 0.86, 1.14, 1, 0.7, 0, 42, 18, 0),
    (12, 0.68, 0.9, 1.22, 0.7, 0, 28, 60, 0),
    (13, 0.78, 0.82, 1.18, 0.7, 12, 20, 58, 0),
    (14, 1.06, 0.84, 1.18, 0.7, 28, 0, 52, 0),
    (15, 1.1, 0.78, 1.14, 0.7, 36, 0, 60, 0),
    (16, 1.18, 0.8, 1.02, 0.7, 50, 0, 28, 0),
    (17, 1.2, 0.88, 1.1, 0.7, 54, 24, 42, 0),
    (18, 1.16, 0.72, 0.9, 0.7, 52, 8, 32, 0),
    (19, 1.18, 0.86, 0.82, 0.7, 48, 18, 12, 0),
    (20, 0.86, 1.14, 0.86, 0.7, 16, 48, 16, 0),
    (21, 0.8, 1.2, 0.7, 0.7, 18, 56, 0, 0),
    (22, 0.72, 1.12, 0.78, 0.7, 0, 42, 16, 0),
    (23, 0.68, 1.18, 0.84, 0.7, 0, 54, 26, 0),
    (24, 0.66, 1.1, 1.06, 0.7, 0, 44, 36, 0),
    (25, 0.68, 1.02, 1.18, 0.7, 0, 34, 56, 0),
    (26, 0.72, 0.98, 1.16, 0.7, 0, 26, 50, 0),
    (27, 0.84, 0.9, 1.12, 0.7, 10, 18, 46, 0),
    (28, 1.08, 1.08, 1.08, 0.7, 20, 20, 24, 0),
    (29, 0.84, 0.84, 0.84, 0.7, 12, 12, 12, 0),
    (30, 1.12, 1.06, 0.88, 0.7, 38, 24, 8, 0),
    (31, 1.08, 0.92, 0.74, 0.7, 42, 18, 0, 0),
    (32, 1, 0.88, 0.68, 0.7, 36, 14, 0, 0),
)


def project_shadow_clone_attribute_ratio_bp(skill_id: int, level: int) -> int:
    balance = PROJECT_SPECIAL_SKILL_BALANCE[skill_id]
    return min(
        10_000,
        balance["attribute_ratio_bp"]
        + balance["attribute_ratio_bp_per_upgrade"]
        * _project_special_skill_upgrade_count(level),
    )


IZANAGI_DURATION_MS = 15_000


IZANAGI_INVINCIBLE_MS = 5_000


SHIKI_FUJIN_MARK_DURATION_MS = 30_000


EDO_TENSEI_CONTROL_SECONDS = 30.0


EDO_TENSEI_PROMPT_SECONDS = 8.0


SAVE_PATH = Path(
    os.environ.get(
        "NARUTO_SAVE_PATH",
        str(PROJECT_ROOT / "save" / "singleplayer.json"),
    )
)


NYA208_RUNTIME_CATALOG_PATH = PROJECT_ROOT / "tools" / "nya_208_runtime_catalogs.json"


LOG_DIR = PROJECT_ROOT / "logs"


UNHANDLED_OPCODE_LOG = LOG_DIR / "ui_opcode_log.jsonl"


POLICY_REQUEST = b"<policy-file-request/>"


POLICY_RESPONSE = (
    b'<?xml version="1.0"?>\r\n'
    b'<!DOCTYPE cross-domain-policy SYSTEM "http://www.adobe.com/xml/dtds/cross-domain-policy.dtd">\r\n'
    b"<cross-domain-policy>\r\n"
    b'    <allow-access-from domain="*" to-ports="*" secure="false"/>\r\n'
    b"</cross-domain-policy>\0"
)


MAX_CLIENT_PACKET_SIZE = 1024 * 1024


PACKET_TRACE_ENABLED = os.environ.get("NARUTO_PACKET_TRACE") == "1"


UNHANDLED_OPCODE_COOLDOWN_SECONDS = 30.0


_UNHANDLED_OPCODE_LAST_SEEN: dict[tuple[int | None, str], float] = {}


_UNHANDLED_OPCODE_LOG_LOCK = threading.Lock()


_SAVE_PATH_LOCKS: dict[str, threading.RLock] = {}


_SAVE_PATH_WRITE_LOCKS: dict[str, threading.Lock] = {}


_SAVE_PATH_LOCKS_GUARD = threading.Lock()


def _save_path_lock(path: Path) -> threading.RLock:
    """Share one reentrant lock across every live store for the same save file."""
    key = os.path.normcase(str(path.resolve()))
    with _SAVE_PATH_LOCKS_GUARD:
        return _SAVE_PATH_LOCKS.setdefault(key, threading.RLock())


def _save_path_write_lock(path: Path) -> threading.Lock:
    """Serialize atomic replacements without keeping live character state locked."""
    key = os.path.normcase(str(path.resolve()))
    with _SAVE_PATH_LOCKS_GUARD:
        return _SAVE_PATH_WRITE_LOCKS.setdefault(key, threading.Lock())


def _load_nya208_runtime_catalogs() -> dict[str, Any]:
    """Load immutable plaintext catalogs generated from the archived Nya captures."""
    try:
        payload = json.loads(NYA208_RUNTIME_CATALOG_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {"exchange": [], "merchants": []}
    return payload if isinstance(payload, dict) else {"exchange": [], "merchants": []}


NYA208_RUNTIME_CATALOGS = _load_nya208_runtime_catalogs()


NYA208_EXCHANGE_CATALOG = tuple(
    row for row in NYA208_RUNTIME_CATALOGS.get("exchange", ()) if isinstance(row, dict)
)


NYA208_MERCHANT_CATALOG = {
    int(shop["npc_id"]): shop
    for shop in NYA208_RUNTIME_CATALOGS.get("merchants", ())
    if isinstance(shop, dict) and int(shop.get("npc_id", 0)) > 0
}


NYA208_CHARM_REWARDS = (
    (1, 500, ((16000181, 1, 1),)),
    (2, 1000, ((16000182, 1, 1), (16000183, 5, 1))),
    (3, 4000, ((1210533, 1, 1),)),
)


NYA208_CHARM_COLORS = (
    (101, 60000, "熔岩橙", 0xF4511E, 0xFF8A50, 0xFF8A50),
    (102, 60000, "鎏金黄", 0xF9A825, 0xFFD54F, 0xFFD54F),
    (103, 60000, "柠檬青", 0xC0CA33, 0xDCE775, 0xDCE775),
    (104, 60000, "翡翠绿", 0x43A047, 0x69F0AE, 0x69F0AE),
    (105, 60000, "薄荷绿", 0x00897B, 0x4DB6AC, 0x4DB6AC),
    (106, 60000, "松石青", 0x26A69A, 0x80CBC4, 0x80CBC4),
    (107, 60000, "海湾青", 0x00838F, 0x4DD0E1, 0x4DD0E1),
    (108, 60000, "天穹蓝", 0x1E88E5, 0x64B5F6, 0x64B5F6),
    (109, 60000, "宝石蓝", 0x3949AB, 0x7986CB, 0x7986CB),
    (110, 60000, "暮光蓝", 0x5E35B1, 0x9575CD, 0x9575CD),
    (111, 60000, "紫罗兰", 0x8E24AA, 0xBA68C8, 0xBA68C8),
    (112, 60000, "玫瑰紫", 0xD81B60, 0xF06292, 0xF06292),
    (113, 60000, "桃花粉", 0xEC407A, 0xFF80AB, 0xFF80AB),
    (114, 60000, "珊瑚粉", 0xFF7043, 0xFFAB91, 0xFFAB91),
    (115, 60000, "琥珀棕", 0x8D6E63, 0xBCAAA4, 0xBCAAA4),
    (116, 60000, "青柠绿", 0x7CB342, 0xAED581, 0xAED581),
    (117, 60000, "冰川蓝", 0x039BE5, 0x81D4FA, 0x81D4FA),
    (118, 60000, "皇家蓝", 0x283593, 0x5C6BC0, 0x5C6BC0),
    (119, 60000, "霓虹紫", 0x7B1FA2, 0xCE93D8, 0xCE93D8),
    (120, 60000, "樱莓红", 0xC2185B, 0xF48FB1, 0xF48FB1),
)


# Captured from the live Nya CZHUODONG payload on 2026-07-24. Keep these
# tables literal so the activity window and awarded items cannot drift.
# ⚠️ 只有**奖励物品**还是照抄线上的：门槛数字本轮按用户口径从「累计充值元宝」改成
#    「累计击杀BOSS数」（登记：真值/窗口/开心有礼.md ④ ＋ 编年史 §3.304）。
#    这不是换单位——原九档是 0/100/300/500/1000/3000/5000/10000/300000 元宝，
#    原样读成"只BOSS"就是最后一档要杀 30 万只、永远够不着，所以整排重排成
#    1/2/3/5/8/12/20/30/50（累计）与 2/4/8/16（额度），物品一条没动。
FIRST_DAY_GIFT_ITEM_ID = 11_010_041


LIMITED_ACTIVITY_BOSS_TOTAL = (
    (1, ((11_010_057, 1, 1), (11_010_076, 1, 1), (11_000_397, 1, 1))),
    (2, ((11_010_079, 12, 1), (16_000_002, 4, 1))),
    (3, ((15_003_041, 3, 1), (15_003_042, 3, 1), (15_003_043, 3, 1), (15_003_044, 3, 1))),
    (5, ((16_000_018, 200, 1), (11_020_012, 5, 1))),
    (8, ((11_020_006, 2, 1), (15_026_004, 1, 1), (11_010_072, 99, 1))),
    (12, ((1_210_494, 1, 1), (15_028_002, 100, 1), (16_000_035, 5, 1))),
    (20, ((11_010_002, 3, 1), (11_010_014, 3, 1), (15_009_005, 5, 1))),
    (30, ((1_210_326, 1, 1), (16_000_009, 10, 1), (11_010_113, 39, 1))),
    (50, ((16_000_108, 1, 1), (16_000_555, 1, 1))),
)


LIMITED_ACTIVITY_BOSS_EACH = (
    (2, ((16_000_002, 1, 0), (15_009_004, 4, 1))),
    (4, ((11_010_115, 6, 1), (16_000_035, 2, 1), (15_009_005, 5, 1), (11_000_490, 2, 1))),
    (8, ((16_000_169, 1, 0),)),
    (16, ((16_000_170, 1, 0), (16_000_117, 50, 0), (16_000_120, 50, 0))),
)


NYA_CAPTURED_NEW_SERVER_REWARDS = {
    # 6000057 原版是「免费10点券」——送的 `11000160` 本身就是一枚「10点券」礼包，
    # 换成点券礼包等于没换。本轮按用户口径改成送一件真物品（修炼灵符（小）），
    # 数额归零、页面也不再显示点券（登记：真值/窗口/开心有礼.md ④ ＋ 编年史 §3.304）。
    6_000_057: ("EACH", 0, ((15_012_001, 1, 1),)),
    6_000_058: ("RANK", 0, ((15_009_005, 1, 1),)),
}


def editor_shop_override(entity_type: str, entity_id: int | str) -> dict[str, Any]:
    """Read one atomically-written live override through the shared hot-reload cache."""
    runtime = (
        EDITOR_RUNTIME
        if EDITOR_RUNTIME.path == Path(EDITOR_PROJECT_PATH)
        else RuntimeConfig(Path(EDITOR_PROJECT_PATH))
    )
    return runtime.override(entity_type, entity_id)


CASH_SHOP_OVERRIDE_FIELDS = frozenset({
    "orig_price", "now_price", "is_discount", "is_time_limited",
    "time_begin", "time_end", "is_count_limited", "total_count",
    "sell_count", "is_new", "is_hot", "is_lijin", "expire_days",
    "is_package",
})


def cash_shop_row_override(row: dict[str, Any]) -> dict[str, Any] | None:
    """Apply the editor's per-`sn` override to one captured mall row.

    Only the captured 16-field numeric schema may be patched; `hidden` removes
    the row from every category. Unknown keys are ignored so a stale editor
    payload can never inject arbitrary fields into the client packet.
    """
    override = editor_shop_override("cash_shop", int(row.get("sn", 0)))
    if not override:
        return row
    if override.get("hidden") is True:
        return None
    merged = dict(row)
    for key in CASH_SHOP_OVERRIDE_FIELDS:
        if key not in override:
            continue
        try:
            merged[key] = int(override[key])
        except (TypeError, ValueError):
            continue
    return merged


class SaveVersion(IntEnum):
    """Schema versions used by the atomic single-player JSON save."""

    LEGACY_MOCK = 1
    PLAYABLE_STARTER = 2
    FIRST_BATCH_SYSTEMS = 3
    ORIGINAL_QUESTS = 4
    COMBAT_AND_PET = 5
    OFFLINE_PROGRESSION = 6
    CULTIVATION_TABS = 7
    EQUIPMENT_FORGE_AND_PET_ADVANCE = 8
    GEM_AND_COMPLETE_PET_GROWTH = 9
    UNIFIED_GROWTH_ATTRIBUTES = 10
    PET_SOUL_FUSION = 11
    CHARACTER_SETTINGS = 12
    OFFLINE_CULTIVATION = 13
    ORIGINAL_ACHIEVEMENTS_AND_RANKING = 14
    SINGLE_PLAYER_FAMILY = 15
    MULTI_CURRENCY_AND_LOOT = 16
    TIMED_ITEM_EFFECTS = 17
    DELAYED_MAI_EXPLOSION = 18
    FAMILY_BOSS_SCHEDULE = 19
    NEW_PLAYER_MODEL_AND_REVIVE = 20
    PERSISTENT_FUDAI = 21
    CARD_COLLECTION = 22
    ORIGINAL_GUIDES_AND_MAP_FLAGS = 23
    PERSISTENT_MAI_COUNTDOWN = 24
    SHARINGAN_AND_LINGQI = 25
    DAILY_ACTIVITY_AND_COPY_RESULTS = 26
    LOCAL_PK_MATCHES = 27
    PVE_TRIALS = 28
    ARENA_RANKING = 29
    SPIRIT_GROWTH = 30
    DEFAULT_SHORTCUTS = 31
    NPC_GAMEPLAY = 32
    XIUXING_EVENTS = 33
    NYA_FORMAL_REWARDS_AND_BINDING = 34
    DAILY_GIFT_AND_SHORT_MEDITATION = 35
    RING_QUEST_PERIODS = 36
    AUTHORITATIVE_RUNTIME_STATE = 37
    PET_TRADE_PROVENANCE = 38
    ORIGINAL_SKILL_MASTERY = 39
    ORIGINAL_SKILL_MASTERY_CAP = 40
    AUTHORED_COMBAT_AND_CULTIVATION = 41


SAVE_VERSION = int(SaveVersion.AUTHORED_COMBAT_AND_CULTIVATION)


# 数据/原版杂项.json：QuestLoop.itemid = 16000005（乾坤密卷）。周试炼「改变任务」的
# EnlargeWindow 要求背包里至少有 1 个，确认后由服务端扣掉 —— 客户端只做持有检查。
RING_ADJUST_ITEM_ID = 16_000_005


RING_ADJUST_ITEM_COUNT = 1


MIN_CULTIVATION_LEVEL = 70


SINGLE_PLAYER_STARTING_MONEY = 30_000_000


## `MPromptWindow` 打探材料：乾坤密卷（`ImgUtil.getImg(Etc,"FindEnemy").itemid`）。
FIND_ENEMY_ITEM_ID = 16_000_005


BOND_SKILL_LEVELS = ((3_303, 30), (3_304, 40), (3_305, 50), (3_306, 60))


COMMON_PROBABILITY_SKILL_IDS = frozenset(
    {
        1_002_001,
        1_002_002,
        1_002_003,
        1_003_001,
        1_003_002,
        1_003_003,
    }
)


NON_UPGRADABLE_BOND_SKILL_IDS = frozenset(range(3_301, 3_307))


# `Job0.as:338-368 isWorldSkill`：吃 40（add_world_skill_level）的 18 条世界忍术。
WORLD_SKILL_IDS = frozenset({
    3_000, 3_001, 3_002, 3_003, 3_006, 3_007, 2_000, 2_001, 2_004,
    2_003, 2_002, 3_004, 2_010, 2_011, 2_014, 2_013, 2_012, 3_005,
})


# `Job0.as:293-299 isJobSkill`：吃 39（add_job_skill_level）的六个被动 +
# 四职业各三条普攻 + 六条概率技。
JOB_SKILL_IDS = frozenset({
    1_000, 1_001, 1_002, 1_003, 1_004, 1_005,
    1_001_001, 1_001_002, 1_001_003, 2_001_001, 2_001_002, 2_001_003,
    3_001_001, 3_001_002, 3_001_003, 4_001_001, 4_001_002, 4_001_003,
    1_002_001, 1_002_002, 1_002_003, 1_003_001, 1_003_002, 1_003_003,
})


class CharacterFaceId(IntEnum):
    """Character body resources present in GameData.dat and swf/Char."""

    NAKED_MALE = 1
    NAKED_FEMALE = 2
    DEFAULT_NINJA = 300


class NpcTemplateId(IntEnum):
    """NPC resources present in GameData.dat and swf/Npc."""

    QUEST_GIVER = 1
    GUIDE = 2


class PetSoulFusionSelection(IntEnum):
    """Button indexes sent by PetRongHunTab.requestRongHun."""

    THREE_TAILS = 2
    FOUR_TAILS = 3
    EIGHT_TAILS = 7
    NINE_TAILS = 8

    def target_pet_id(self) -> PetTemplateId:
        """Resolve the Flash tab button index to its original tail-beast template."""
        return {
            PetSoulFusionSelection.THREE_TAILS: PetTemplateId.THREE_TAILS,
            PetSoulFusionSelection.FOUR_TAILS: PetTemplateId.FOUR_TAILS,
            PetSoulFusionSelection.EIGHT_TAILS: PetTemplateId.EIGHT_TAILS,
            PetSoulFusionSelection.NINE_TAILS: PetTemplateId.NINE_TAILS,
        }[self]


DEFAULT_FACE_ID = int(CharacterFaceId.NAKED_MALE)


DEFAULT_X = 252


DEFAULT_Y = 204


# 背包每页 90 格（用户 2026-10-31：「一行 10 格」+「格高回到 40、其余版式不动」
#   ⇒ 一屏 9 行；原版是 30 格/页、上限 9 页（270））。有意偏离，页数仍 9 ⇒ 上限 810。
# 仓库不动：仍是原版 30 格/页。
DEFAULT_BAG_CAPACITY = 90


DEFAULT_STORAGE_CAPACITY = 96


DEFAULT_PET_CAPACITY = 4


# 创建家族的金币费用。原版客户端固定收 1000（客户端请求里不带这个字段，
# 所以费用由服务端扣）。多人路径原先漏了这一步。
FAMILY_CREATE_COST = 1000


BAG_PAGE_SIZE = 90


MAX_BAG_CAPACITY = BAG_PAGE_SIZE * 9


# 仓库仍按原版 30 格/页（`_extend_item_capacity(storage=True)` 与 `MAX_STORAGE_CAPACITY` 用它）。
INVENTORY_PAGE_SIZE = 30


# The local Nya rules allow five warehouse expansions beyond the 96-slot base.
MAX_STORAGE_EXPANSIONS = 5


MAX_STORAGE_CAPACITY = (
    DEFAULT_STORAGE_CAPACITY + MAX_STORAGE_EXPANSIONS * INVENTORY_PAGE_SIZE
)


MAX_PET_CAPACITY = 20


MAX_ZQ = 500_000


PUBLIC_LINE_COUNT = 3


def expanded_capacity(current: int, page_size: int, *, maximum: int,
                      page_aligned: bool) -> int:
    """扩充一档之后的容量（`_extend_item_capacity` 的唯一算法，锤直接打这里）。

    背包 `page_aligned=True`：对齐到页边界。旧档 308 是 30/128/100 几代页宽攒出来的尾巴，
    直接 +90 会变 398 ⇒ 第 5 页只画得出 38 个格子。买一页 = 把当前这页补满（308→360）。
    仓库 `page_aligned=False`：原版 96 基数本来就带 6 格尾页，逐档 +30 才是原版
    （96→126→…→246，正好 5 次到 `MAX_STORAGE_CAPACITY`）。
    """
    if page_aligned and current % page_size:
        下一档 = (current // page_size + 1) * page_size
    else:
        下一档 = current + page_size
    return min(maximum, 下一档)


def page_aligned_capacity(value: int, page_size: int, *, minimum: int,
                          maximum: int) -> int:
    """读档时把**存量**容量向上归一到整页（背包专用；仓库不归一）。

    页宽换过 30 → 128 → 100 → 90 几代，老档的 308/128 都是旧页宽攒出来的尾巴：
    308 在第 4 页只占 38 格，标题「(已用/总)」写 /308，玩家按「4 页 x 90」一算就是错的
    （2026-10-31 用户第二次报「背包的总格子数还是错的」）。读档时补满当前页：
    308 → 360、128 → 180，封顶 `MAX_BAG_CAPACITY`（810）。
    """
    value = max(minimum, min(maximum, int(value)))
    return min(maximum, (value + page_size - 1) // page_size * page_size)


class PetRequestAction(IntEnum):
    """PET_ACTION request values emitted by the original PetProcessor."""

    CREATE = 0
    CALL_OUT = 1
    CALL_BACK = 2
    RENAME = 3
    FEED = 4
    RELEASE = 5
    REWASH_APTITUDE = 6
    CHANGE_SAVVY = 7
    LEARN_SKILL = 8
    MOVE = 9
    ATTACK_OUT = 13
    ATTACK_BACK = 14
    PUT_EQUIPMENT = 15
    TAKE_OFF_EQUIPMENT = 16
    EVOLUTION_UP = 17
    STRENGTH_POTENTIAL = 18
    EXTEND_LIMIT = 19
    CATCH = 21
    SOUL_FUSION = 22


class PetResponseAction(IntEnum):
    """PET_ACTION response values consumed by the original PetProcessor."""

    INITIAL_LIST = 0
    CREATE = 1
    UPDATE = 2
    DELETE = 3
    SHOW = 4
    ATTACH = 5
    UNSHOW = 6
    MOVE = 7
    LEVEL_UP = 8
    UPDATE_STATS = 10
    UPDATE_NAME = 11
    UPDATE_SKILL = 12
    UPDATE_EQUIPMENT = 13
    REMOVE_EQUIPMENT = 14
    EVOLUTION_UP = 15
    UPDATE_SKILL_LIST = 17
    EVOLUTION_RESULT = 19


class HealAction(IntEnum):
    """HEAL_OVER_TIME actions emitted by the original HealProcessor."""

    START = 1
    STOP = 2
    DOUBLE_INVITE = 3
    DOUBLE_ACCEPT = 4
    DOUBLE_DENY = 5
    CHANGE_XINFA = 6
    QUERY_XINFA = 7


class HealState(IntEnum):
    """HEAL_STATE values consumed by the original HealHandler."""

    STOPPED = 0
    SINGLE = 1
    DOUBLE = 2


class ReviveMode(IntEnum):
    """MAKE_ALIVE modes sent by the original revive window."""

    RETURN_TO_MAP = 0
    IN_PLACE = 1


class MonsterControlMode(IntEnum):
    """Monster-control modes decoded by the original Flash client."""

    PASSIVE = 1
    AGGRESSIVE = 2


class MonsterControlPayloadType(IntEnum):
    """Payload discriminators accepted by SPAWN_MONSTER_CONTROL."""

    FULL_MONSTER = 2


class MonsterRemovalAnimation(IntEnum):
    """KILL_MONSTER animation flags consumed by MonsterHandler.removeMonster."""

    IMMEDIATE = 0
    PLAY_DEATH = 1


class InventoryType(IntEnum):
    """Inventory destinations understood by the Flash inventory manager."""

    EQUIPPED = 0
    BAG = 1
    SHEN_QI = 2
    LING_QI = 3
    REN_JU = 6


class InventorySortContainer(IntEnum):
    """Containers accepted by the original ITEM_SORT request."""

    BAG = 0
    STORAGE = 1


class NpcMenuAction(IntEnum):
    """Single-player guide menu values sent through NPC_TALK_MORE_EX."""

    LEAVE = -1
    QUEST = 0
    SHOP = 1
    STORAGE = 2
    TELEPORT = 3
    ORIGINAL_QUEST = 4
    PROGRESSION = 5
    SOLO_TRIAL = 6
    ACHIEVEMENTS = 7
    CARD_COLLECTION = 8
    ITEM_EXCHANGE = 9
    JOB_TRANSFER = 10
    PVE = 11
    COPY = 12
    BADGE = 13
    TREASURE = 14
    COOKING = 15
    ESCORT = 16
    JADE = 17
    WAR = 18
    ARTIFACT_WAR = 19
    CHUNIN_EXAM = 20
    JOB_FIRE = 21
    JOB_WATER = 22
    JOB_THUNDER = 23
    JOB_WIND = 24
    TOTSUKA_EXCHANGE = 25
    WASH_POINT = 26
    ARTIFACT_INFO = 27
    RENJU_EXCHANGE = 28
    JOB_EQUIPMENT_CONVERT = 29
    ELITE_COPY = 30
    TRANSFORM_CARD_SWAP = 31
    TRANSFORM_CARD_SPECIAL_SWAP = 32


class NpcTalkCommandType(IntEnum):
    """Original extended NPC dialogue command types."""

    CLOSE = -1
    NEXT = 1
    MENU = 2
    SELECTION = 3


class BeginUiEffect(IntEnum):
    """Original client guide effects sent through FLASH_EFFECT (1026)."""

    SEARCH_NPC = 1
    NPC_SHOP = 6


class CombatBuffType(IntEnum):
    """CocoBuffStatType values used by the original skill Buff protocol."""

    SLOW = 0
    RECOVERY = 1
    SEDUCE = 2
    DARKSIGHT = 5
    INVINCIBLE = 6
    SEAL = 7
    STUN = 8
    POISON = 9
    LOSE_MP = 10
    LOSE_EQ_ATK = 12
    LOSE_EQ_DEF = 13
    ADD_ATK = 14
    ADD_DEF = 15
    ADD_BSK = 16
    ADD_AVD = 17
    ADD_ATK_SPEED = 18
    REDUCE_ATK = 19
    REDUCE_DEF = 20
    REDUCE_BSK = 21
    REDUCE_AVD = 22
    REDUCE_ATK_SPEED = 23
    ATK_BUFF = 24
    LOSE_JUMP = 27
    # Nya has no named enum for the reveal state, but applyBuff still renders
    # the skill icon for unused type 28 and expires it by duration.
    LIGHT_SIGHT = 28
    FIX_SLOW = 60
    YUE_DU = 61
    PET_ADD_ATK = 44
    PET_ADD_DEF = 45
    PET_ADD_BSK = 46
    PET_ADD_AVD = 47
    PET_ADD_ATK_SPEED = 48
    PET_CURE_HP_BUFF = 55
    PET_CURE_MP_BUFF = 56
    COUPLE_PROTECT = 62
    IGNORE_DEF = 63
    DAMAGE_REFLECT = 64
    DAMAGE_REDUCE = 65
    TIAN_ZHAO = 66
    REDUCE_AVD_ADD_MAXHP = 67
    REDUCE_DEF_ADD_ATK = 68


COMBAT_BUFF_TYPE_BY_EFFECT = {
    "dark_sight": CombatBuffType.DARKSIGHT,
    "invincible": CombatBuffType.INVINCIBLE,
    "add_atk": CombatBuffType.ADD_ATK,
    "add_def": CombatBuffType.ADD_DEF,
    "add_bsk": CombatBuffType.ADD_BSK,
    "add_avd": CombatBuffType.ADD_AVD,
    "add_atk_speed": CombatBuffType.ADD_ATK_SPEED,
    "couple_protect": CombatBuffType.COUPLE_PROTECT,
    "ignore_def": CombatBuffType.IGNORE_DEF,
    "damage_reflect": CombatBuffType.DAMAGE_REFLECT,
    "damage_reduce": CombatBuffType.DAMAGE_REDUCE,
    "reduce_avd_add_maxhp": CombatBuffType.REDUCE_AVD_ADD_MAXHP,
    "reduce_def_add_atk": CombatBuffType.REDUCE_DEF_ADD_ATK,
}


COMBAT_DEBUFF_TYPE_BY_EFFECT = {
    "edo_control": CombatBuffType.SEDUCE,
    "shiki_fujin_mark": CombatBuffType.SEAL,
    "stun": CombatBuffType.STUN,
    "poison": CombatBuffType.POISON,
    "lose_mp": CombatBuffType.LOSE_MP,
    "lose_eq_atk": CombatBuffType.LOSE_EQ_ATK,
    "lose_eq_def": CombatBuffType.LOSE_EQ_DEF,
    "reduce_bsk": CombatBuffType.REDUCE_BSK,
    "reduce_avd": CombatBuffType.REDUCE_AVD,
    "reduce_atk_speed": CombatBuffType.REDUCE_ATK_SPEED,
    "atk_buff": CombatBuffType.ATK_BUFF,
    "lose_jump": CombatBuffType.LOSE_JUMP,
    "slow": CombatBuffType.SLOW,
    "fix_slow": CombatBuffType.FIX_SLOW,
    "yue_du": CombatBuffType.YUE_DU,
    "tian_zhao": CombatBuffType.TIAN_ZHAO,
    "pet_ignore_def": CombatBuffType.IGNORE_DEF,
    "pet_damage_reflect": CombatBuffType.DAMAGE_REFLECT,
}


PLAYER_PERIODIC_DAMAGE_EFFECTS = frozenset({"poison", "tian_zhao", "atk_buff"})


PLAYER_PERIODIC_RECOVERY_EFFECTS = frozenset(
    {"pet_cure_hp_buff", "pet_cure_mp_buff"}
)


PET_MONSTER_DEBUFF_EFFECTS = {
    "pet_reduce_bsk": "reduce_bsk",
    "pet_slow": "slow",
    "pet_reduce_atk": "lose_eq_atk",
    "pet_stun": "stun",
    "pet_reduce_def": "lose_eq_def",
    "pet_reduce_avd": "reduce_avd",
    "pet_reduce_atk_speed": "reduce_atk_speed",
    "pet_lose_mp": "lose_mp",
    "pet_poison": "poison",
    "PET_INVINCIBLE_STUN": "stun",
    "PET_INVINCIBLE_IGNORE_DEF": "pet_ignore_def",
    "PET_INVINCIBLE_DAMAGE_REFLECT": "pet_damage_reflect",
}


DIRECT_CAST_SKILL_IDS = frozenset(
    {
        4_006,
        4_007,
        4_008,
        4_010,
        4_011,
        4_012,
        SHADOW_CLONE_SKILL_ID,
        MULTI_SHADOW_CLONE_SKILL_ID,
        FLYING_RAIJIN_INSTANT_SKILL_ID,
        FLYING_RAIJIN_MARK_SKILL_ID,
    }
)


PVP_DIRECT_DAMAGE_SKILL_IDS = frozenset({4_008, 4_010, 4_011})


NON_DAMAGE_SKILL_EFFECTS = frozenset(
    {
        "cure_hp",
        "light_sight",
        "move",
        "move_to_couple",
        "move_to_couple_attack",
    }
)


PET_OWNER_BUFF_TYPE_BY_EFFECT = {
    "pet_add_atk": CombatBuffType.PET_ADD_ATK,
    "pet_add_def": CombatBuffType.PET_ADD_DEF,
    "pet_add_bsk": CombatBuffType.PET_ADD_BSK,
    "pet_add_avd": CombatBuffType.PET_ADD_AVD,
    "pet_add_atk_speed": CombatBuffType.PET_ADD_ATK_SPEED,
    "pet_cure_hp_buff": CombatBuffType.PET_CURE_HP_BUFF,
    "pet_cure_mp_buff": CombatBuffType.PET_CURE_MP_BUFF,
}


class ShopAction(IntEnum):
    """Original NPC_SHOP request actions used by the local store."""

    BUY = 0
    SELL = 1
    SELL_ALL_NORMAL_EQUIPMENT = 4
    ONE_KEY_SELL_EQUIPMENT = 5


class ShopConfirmCode(IntEnum):
    """Result codes decoded by the original ShopConfirmInfo client class."""

    BUY_SUCCESS = 0
    RECHARGE_SUCCESS = 1
    INVENTORY_FULL = 3
    SLOT_FULL = 4
    NO_ENOUGH_MONEY = 5
    SELL_SUCCESS = 8
    SHOP_ERROR = 32


## 原版商城目录 —— **从抓包里读**，不是重建。
##
## ⚠️⚠️ 这一段的来历很重要，别再走回头路：
##   2026-09-26 我先按"GameData 分区 → 分类"重建了一版商城货架（XiaoHao→常用、BuffWuPin→药品…），
##   还自己造了一张运营表填价格与促销。**方向是错的** —— 用户一看就发现"跟原版不一样"。
##   真表其实**一直在仓库里**：`tools/nya_208_cash_catalog.json`，是**原版 2.0.8 商城目录的抓包**，
##   8 个分类共 **116 件**，每件带真 sn / 真原价 / 真现价 / 真打折 / 新品 / 热卖 / 礼金 / 限购 / 已售。
##   它此前**只有 `tools/start_nya_208_isolated.py`（原版 Flash 客户端的启动器）在读**，
##   而夹具与 Godot 客户端走的是本文件 —— 本文件没读它，于是两边货架完全不是一回事：
##
##     | 分类 | 抓包 | 我重建的 |
##     | 0 常用类 | 19 | 13 |
##     | 1 药品类 | 11 | 21 |
##     | 2 通灵类 | 13 | 209 |
##     | 3 装备类 | 18 | 632 |
##     | 4 宝石类 | 43 | 430 |
##     | 5 羁绊类 | 18 | 24 |
##     | 6 活动类 | 45 | 940 |
##     | 7 福利类 | 14 | 0 |
##     | 合计 | **116** | 2269 |
##
##   顺带纠正一条更早的错误结论："客户端 GameData 里没有商城表"是对的，
##   但由此推出"原版没有这张表 / 福利类是诚实的空"**是错的** —— 抓包侧有。
##   **"客户端静态表里没有" ≠ "原版没有"。**
##
## 文件格式（`开发工具/解原版商城抓包.py` 解得出，全解见 `.scratch/_原版商城抓包_全解.txt`）：
##   顶层 `{"0".."7": <base64>}`；每段解出来是 `<ii` 的 `(total, count)` +
##   `count` 条**定长 43 字节**的记录，字段序就是 `CashItemInfo.as:52-70` 的 decode。
NYA208_CASH_ROW_STRUCT = struct.Struct("<iii bb ii b ii bbb ii b")


NYA208_CASH_CATALOG_PATH = Path(__file__).with_name("nya_208_cash_catalog.json")


## 抓包是 2.0.8 的；这几件是 2.1.1 的 GameData 才有的，抓包里没有，
## 由原版启动器以同样的 CashItemInfo 结构显式补进来（`start_nya_208_isolated.py:66`）。
## 抄过来是为了"跟原版客户端看到的完全一致"。
NYA208_CASH_CATALOG_ADDITIONS: dict[int, tuple[tuple[int, int, int, int], ...]] = {
    3: (
        (4019, 3888, 1888, 16000184),
        (4020, 688, 488, 16000185),
        (4021, 1888, 1399, 16000186),
        (4022, 3888, 2888, 16000187),
        (4023, 888, 688, 16000188),
        (4024, 888, 688, 16000189),
    ),
}


def load_nya208_cash_catalog() -> dict[int, tuple[dict[str, int], ...]]:
    """解 `nya_208_cash_catalog.json` → {分类: (行, ...)}，行里 16 个字段全解出来。

    ⚠️ 原版启动器那份（`start_nya_208_isolated.py:153`）只留了 sn/orig/now/is_lijin/item_id/raw
    六个键，因为它要把 `raw` 字节**原样**发回给 Flash 客户端。我们这边客户端解的是**文本**帧
    （见 `后端连接.gd::_handle_cash_shop_list_text`），所以这里把 16 个字段全解出来、
    自己按字段序重编成文本 —— **值与原版逐字节一致，客户端一行不用改**。
    """
    captured = json.loads(NYA208_CASH_CATALOG_PATH.read_text(encoding="utf-8"))
    目录: dict[int, list[dict[str, int]]] = {}
    for 原始分类, 编码 in captured.items():
        分类 = int(原始分类)
        体 = base64.b64decode(编码)
        总数, 条数 = struct.unpack_from("<ii", 体)
        if 总数 != 条数 or len(体) != 8 + 条数 * NYA208_CASH_ROW_STRUCT.size:
            raise ValueError(f"商城抓包分类 {分类} 结构不符：total={总数} count={条数} bytes={len(体)}")
        行们: list[dict[str, int]] = []
        for i in range(条数):
            起 = 8 + i * NYA208_CASH_ROW_STRUCT.size
            v = NYA208_CASH_ROW_STRUCT.unpack(体[起 : 起 + NYA208_CASH_ROW_STRUCT.size])
            行们.append(
                {
                    "sn": v[0], "orig_price": v[1], "now_price": v[2],
                    "is_discount": v[3], "is_time_limited": v[4],
                    "time_begin": v[5], "time_end": v[6],
                    "is_count_limited": v[7], "total_count": v[8], "sell_count": v[9],
                    "is_new": v[10], "is_hot": v[11], "is_lijin": v[12],
                    "item_id": v[13], "expire_days": v[14], "is_package": v[15],
                }
            )
        目录[分类] = 行们

    已有sn = {行["sn"] for 行们 in 目录.values() for 行 in 行们}
    for 分类, 追加 in NYA208_CASH_CATALOG_ADDITIONS.items():
        行们 = 目录.setdefault(分类, [])
        for sn, 原价, 现价, 物品id in 追加:
            if sn in 已有sn:
                raise ValueError(f"商城抓包追加行 sn 重复：{sn}")
            行们.append(
                {
                    "sn": sn, "orig_price": 原价, "now_price": 现价,
                    "is_discount": 1, "is_time_limited": 0,
                    "time_begin": 0, "time_end": 0,
                    "is_count_limited": 0, "total_count": 0, "sell_count": 0,
                    "is_new": 0, "is_hot": 0, "is_lijin": 0,
                    "item_id": 物品id, "expire_days": 0, "is_package": 0,
                }
            )
    return {分类: tuple(行们) for 分类, 行们 in 目录.items()}


## 进程内解一次。抓包是静态证据，不随存档变。
NYA208_CASH_CATALOG: dict[int, tuple[dict[str, int], ...]] = load_nya208_cash_catalog()


class StorageAction(IntEnum):
    """Original STORAGE request/response actions used by the local warehouse."""

    MOVE = 1
    TAKE_ITEM = 2
    STORE_ITEM = 3
    STORE_MONEY = 4
    TAKE_MONEY = 5
    REMOVE_ITEM = 6
    CLOSE = 8


class ItemCodecType(IntEnum):
    """ItemCodec discriminators used by colon-delimited item packets."""

    EQUIPMENT = 1
    ITEM = 2
    PET = 3
    SHEN_QI = 4
    COUPLE_RING = 5
    LING_QI = 6
    REN_JU = 7


class PetSpeedField(str, Enum):
    """Original Pet.info.speed field names used by PetAddValue."""

    ATTACK = "atkSpeed"
    WALK = "wlkSpeed"


class CultivationAttribute(str, Enum):
    """Original growth-system attribute names shared by eyes, fists, seals, and gates."""

    MAX_HP = "maxhp"
    MAX_MP = "maxmp"
    ATTACK = "atk"
    DEFENCE = "def"
    CRITICAL = "bsk"
    EVASION = "avd"
    ATTACK_SPEED = "atkspeed"
    WALK_SPEED = "wlkspeed"
    DAMAGE_REFLECT = "damage_reflect"
    DAMAGE_REDUCE = "damage_reduce"
    ANQI_TRIGGER = "anqi_trigger"
    JOB_SKILL_LEVEL = "job_skill_level"
    WORLD_SKILL_LEVEL = "world_skill_level"


class ForgeResult(IntEnum):
    """Binary result values consumed by the original equipment and pet panels."""

    FAILURE = 0
    SUCCESS = 1


class SkillChangeAction(IntEnum):
    """SKILL_CHANGE actions emitted by the Flash skill window."""

    LEARN = 0
    UPGRADE = 2


class CultivationRequestAction(IntEnum):
    """Shared request actions used by the original cultivation panels."""

    STATUS_OR_TRAIN = 0
    STAGE_UP_OR_AUTO = 1
    SPEED_UP = 2


class CultivationResponseAction(IntEnum):
    """Shared response actions decoded by RouQuan/XieLunYan/LunHuiYan/JieYin."""

    STATUS = 0
    RESULT = 2


class LingQiAction(IntEnum):
    """Original LingEquipProcessor actions for the Totsuka Blade."""

    KAI_GUANG = 0
    LING_HUA = 1
    WASH = 2
    COMBINE = 3
    FACE_LIST = 4
    CHANGE_FACE = 5
    CHANGE_COLOR = 6


class RenJuAction(IntEnum):
    """Original RenJuProcessor actions for exchange and awakening."""

    KAI_GUANG = 0
    COMBINE = 3
    SWITCH_RESISTANCE = 4


class MaiAction(IntEnum):
    """Eight-gates request actions used by MaiProcessor."""

    STATISTICS = 1
    EXPLODE_POINT = 2
    LEVEL_UP = 3
    LEVEL_UP_INFO = 4


class ItemChangeAction(IntEnum):
    """Original ITEM_CHANGE subcommands used by equipment-building panels."""

    MERGE_STONE = 0
    INLAY = 1
    REMOVE_INLAY = 2
    STAGE_UP = 3
    CHANGE_APTITUDE = 4
    STRENGTH = 5
    RESET_STRENGTH = 6
    REPAIR = 7
    RECOVER_BROKEN = 8
    BIND = 9
    MERGE_JADE = 10
    CHANGE_JADE = 11
    SPECIAL_STAGE_UP = 12
    INLAY_JADE = 13
    REMOVE_JADE = 14
    WASH_BORN_ATTRIBUTE = 15
    CARVE = 16
    WASH_PLUS_ATTRIBUTES = 18
    SELECT_PLUS_ATTRIBUTES = 19
    FULL_PLUS_ATTRIBUTE = 20
    FORGE_STRENGTH = 21
    FORGE_ADDITIVE = 22
    CHANGE_TO_ORANGE = 23
    CHANGE_TALE_ATTRIBUTE = 24
    STRENGTH_KUNCHONG = 25
    MERGE_BADGE_STONE = 26
    STAGE_UP_BADGE = 27
    STAGE_UP_120 = 28
    TRANSFORM_CARD_SWAP = 29
    MERGE_STONE_LUCKY = 31
    WASH_SPECIAL_ATTR = 32
    SELECT_SPECIAL_ATTR = 33
    JOB_CONVERT = 34
    WASH_MYTH_ATTRIBUTES = 35
    SELECT_MYTH_ATTRIBUTES = 36
    RESET_MYTH_WUXING = 37
    RESET_MYTH_FORGE = 38
    TRANSFORM_CARD_SPECIAL_SWAP = 39


KUN_CHONG_EQUIPPED_POSITIONS = (
    EquipmentPosition.KUN_CHONG_A,
    EquipmentPosition.KUN_CHONG_B,
    EquipmentPosition.KUN_CHONG_C,
    EquipmentPosition.KUN_CHONG_D,
)


CHARACTER_EQUIPPED_POSITIONS = tuple(
    position
    for position in EquipmentPosition
    if position != EquipmentPosition.KUN_CHONG_BAG
)


class QuestState(IntEnum):
    """Persisted states for the one local quest."""

    NOT_STARTED = 0
    ACTIVE = 1
    READY_TO_COMPLETE = 2
    COMPLETED = 3


class QuestAction(IntEnum):
    """Quest actions sent by the Flash client."""

    START = 1
    COMPLETE = 2
    FORFEIT = 3
    DECREASE_REQUIREMENT = 8
    INCREASE_REWARD_LEVEL = 9
    COMPLETE_LOOP = 10


class QuestListUpdateAction(IntEnum):
    """QUEST_INFO_UPDATE sub-actions decoded by the original QuestProcessor."""

    SINGLE_PROGRESS = 1
    ALL_PROGRESS = 2
    STARTED_LIST = 3
    CAN_START_LIST = 4


class NpcQuestStatus(IntEnum):
    """Quest markers rendered above an NPC by the Flash client."""

    NONE = 0
    CAN_START = 1
    CAN_COMPLETE = 2
    IN_PROGRESS = 3


class InventoryUpdateFlag(IntEnum):
    """Sub-actions of MODIFY_INVENTORY_ITEM."""

    ADD = 0
    UPDATE = 1
    MOVE = 2
    CLEAR = 5
    UPDATE_EQUIP_SLOT = 11
    MOVE_LING_QI = 12
    MOVE_REN_JU = 13


@dataclass
class KeyBindingState:
    """One persisted original-client keyboard binding."""

    action: int
    position: int = 0
    type: int = 0


ORIGINAL_DEFAULT_KEY_BINDINGS = (
    # physical key id, action id, binding type; mirrored from KeyDef.BASE_SHORTCUT_KEYS
    (46, 2, 4),
    (48, 0, 4),
    (47, 1, 4),
    (49, 23, 4),
    (16, 3, 4),
    (20, 8, 4),
    (33, 4, 4),
    (34, 17, 4),
    (24, 22, 4),
    (31, 9, 4),
    (50, 5, 4),
    (18, 6, 4),
    (23, 7, 4),
    (21, 10, 4),
    (30, 12, 4),
    (36, 13, 4),
    (37, 14, 4),
    (32, 15, 4),
    (19, 16, 4),
    (41, 51, 5),
    (44, 50, 5),
    (57, 53, 5),
    (45, 54, 5),
    (35, 55, 5),
    (17, 56, 5),
    (51, 57, 5),
    (90, 70, 7),
    (92, 71, 7),
    (91, 72, 7),
    (93, 73, 7),
    (2, 0, 1),
)


def default_keymap() -> dict[int, KeyBindingState]:
    """Return a fresh copy of the original client's reset-to-default shortcuts."""
    return {
        key_id: KeyBindingState(action=action, type=binding_type)
        for key_id, action, binding_type in ORIGINAL_DEFAULT_KEY_BINDINGS
    }


class DropRemoveAnimation(IntEnum):
    """Map-drop removal animations supported by the Flash client."""

    EXPIRE = 1
    PICKUP = 2


@dataclass
class CharacterState:
    """Persisted local character and login-list data."""

    character_id: int = 8
    name: str = "木叶忍者"
    gender: int = 0
    skin_color: int = 0
    face: int = DEFAULT_FACE_ID
    hair: int = 0
    level: int = 1
    job: int = 300
    hp: int = 500
    max_hp: int = 500
    mp: int = 200
    max_mp: int = 200
    ap_atk: int = 0
    ap_def: int = 0
    ap_dex: int = 0
    ap_phy: int = 0
    remaining_ap: int = 0
    remaining_sp: int = 0
    exp: int = 0
    zq: int = 0
    fame: int = 0
    map_id: int = DEFAULT_MAP_ID
    x: int = DEFAULT_X
    y: int = DEFAULT_Y
    foothold: int = DEFAULT_FOOTHOLD
    vip: bool = False
    shengwang: int = 0
    crime: int = 0
    char_type: int = 0
    ling_face: int = 0
    ling_color: int = 0

    def to_charlist_dict(self) -> dict[str, Any]:
        """Build the JSON-shaped character list payload expected by this client."""
        return {
            "jylx": ServerOpcode.CHARLIST,
            "maxChars": 1,
            "id": self.character_id,
            "name": self.name,
            "gender": self.gender,
            "skinColor": self.skin_color,
            "face": self.face,
            "hair": self.hair,
            "level": self.level,
            "job": self.job,
            "apAtk": self.ap_atk,
            "apDef": self.ap_def,
            "apDex": self.ap_dex,
            "apPhy": self.ap_phy,
            "hp": self.hp,
            "maxHp": self.max_hp,
            "mp": self.mp,
            "maxMp": self.max_mp,
            "remainingAp": self.remaining_ap,
            "remainingSp": self.remaining_sp,
            "experience": float(self.exp),
            "fame": self.fame,
            "mapId": self.map_id,
            "initSpX": self.x,
            "initSpY": self.y,
            "zq": self.zq,
            "vip": self.vip,
            "shengwang": self.shengwang,
            "crime": self.crime,
            "charType": self.char_type,
            "lingFace": self.ling_face,
            "lingColor": self.ling_color,
            "maiListId": 0,
            "maiExplodedCount": 0,
            "myEquipments": None,
            "maskedEquipments": None,
            "lingEquip": 0,
        }


def level_attribute_point_total(level: int) -> int:
    """Return distributable points earned from level-ups under the Nya rules."""
    reached_level = max(1, int(level))
    regular_levels = max(0, min(reached_level, 69) - 1)
    advanced_levels = max(0, reached_level - 69)
    return regular_levels * 5 + advanced_levels * 10


def migrate_level_attribute_rules(
    character: CharacterState,
    character_config: dict[str, Any],
) -> bool:
    """Remove legacy automatic stats and grant the new point budget exactly once."""
    migration_key = "_levelAttributePointsV220"
    if character_config.get(migration_key):
        return False

    level_growth = max(0, int(character.level) - 1)
    values = [
        int(character.ap_atk),
        int(character.ap_def),
        int(character.ap_dex),
        int(character.ap_phy),
    ]
    if level_growth > 0 and all(value >= level_growth for value in values):
        values = [value - level_growth for value in values]
        (
            character.ap_atk,
            character.ap_def,
            character.ap_dex,
            character.ap_phy,
        ) = values

    spent_points = sum(values)
    old_level_budget = level_growth * 4
    existing_total = max(0, int(character.remaining_ap)) + spent_points
    extra_points = max(0, existing_total - old_level_budget)
    new_level_budget = level_attribute_point_total(character.level)
    character.remaining_ap = max(0, new_level_budget - spent_points) + extra_points
    character_config[migration_key] = True
    return True


def equipment_plus_attribute_count(aptitude: int, rng: Any) -> int:
    """附加属性**条数** —— `min(6, 品质 + 2)`：白3 / 绿4 / 蓝5 / 紫6。

    ⚠️ 2026-10-09 改（紫装池子，Nya V2.6 参考）：原实现按档**随机**
    （品级1 0~1 条、品级2 2~3、品级3 4~5、品级4 及以上 6）。参考的真实存档里 4 阶 22 件**全是 6 条**、
    5 阶 12 件也全是 6 条，一件随机的都没有。
    ⚠️ **2026-10-27 色名纠正（数值一档没动）**：`CocoEquip.as` 的常量名是 WHITE=1 / BLUE=2 /
    GREEN=3 / PURPLE=4，但**显示颜色**由 `EqpData.as:31` 的 `APTITUDE_COLORS` 决定 ——
    下标 2 = `#0dff19` **绿**、下标 3 = `#009cbf` **蓝**；图标映射 `EquipAptitudeUtil.as:74-77`
    把品级 2 发 `EquipAptitudeGreenF`（绿框）。⇒ 常量名是历史错位，**显示顺序
    白1 < 绿2 < 蓝3 < 紫4**。旧文档写"白3/蓝4/绿5/紫6"把 2/3 的**颜色名**叫反了
    （§3.94 起沿用了常量名）；本轮照用户报修改成显示色名。
    `rng` 参数只为不动两个调用点行号而保留，**未使用**。
    """
    return min(6, max(0, int(aptitude) + 2))


def badge_aptitude_for_item_id(item_id: int) -> int:
    """尾兽徽章的品质**只由尾数决定**（用户 2026-10-28 报修口径）。

    一尾~二尾 白(1)、三尾~四尾 绿(2)、五尾~六尾 蓝(3)、七尾~八尾 紫(4)、
    九尾~十尾 橙(5)。id 编号**差一格**：`数据/物品.json` 里 `01410001` 是
    无尾的「尾兽徽章」（打造底胚）、`01410002` = 一尾 … `01410011` = 十尾，
    所以 尾数 = item_id - 1_410_001 ∈ 0..10。品质档位照 `CocoEquip.as` 1..5。
    非徽章 id 返回 0（调用方据此**不改**任何东西）。
    """
    tails = int(item_id) - 1_410_001
    if tails < 0 or tails > 10:
        return 0
    return max(1, (tails + 1) // 2)


STACK_LIMIT_RAISE_TO = {99: 9999, 999: 9999}


def _item_stack_limit(item_id: int) -> int:
    """Return the stack limit actually enforced: authored value, then the registered raise,
    then the native wire ceiling."""
    try:
        normalized_item_id = max(0, int(item_id))
    except (TypeError, ValueError):
        normalized_item_id = 0
    catalog = globals().get("GAME_DATA_CATALOG")
    definition = (
        catalog.get_item_definition(normalized_item_id)
        if catalog is not None
        else None
    )
    try:
        authored_limit = int(definition.stack_max) if definition is not None else NATIVE_ITEM_QUANTITY_MAX
    except (AttributeError, TypeError, ValueError):
        authored_limit = NATIVE_ITEM_QUANTITY_MAX
    authored_limit = max(1, min(NATIVE_ITEM_QUANTITY_MAX, authored_limit))
    return STACK_LIMIT_RAISE_TO.get(authored_limit, authored_limit)


def _safe_item_quantity(item_id: int, raw_quantity: Any, default: int = 1) -> int:
    """Coerce one persisted/requested item count into a native-safe integer."""
    try:
        quantity = int(raw_quantity)
    except (TypeError, ValueError, OverflowError):
        quantity = int(default)
    return max(0, min(_item_stack_limit(item_id), quantity))


# Exact Nya 2.0.8 instance-only traits decoded from original-server CHAR_INFO
# captures. Fixed card attributes come from the packaged backup GameData below.
NYA208_CAPTURED_TRANSFORM_CARD_ATTRIBUTES = {
    1_210_438: (
        ((8, 200), (9, 150), (4, 5_000), (5, 3_000), (6, 1_200),
         (7, 2_000), (1, 18_000), (25, 25)),
        ((4, 1), (1, 4), (2, 1), (4, 1), (1, 4_000)),
    ),
    1_210_440: (
        ((4, 5_000), (5, 1_000), (7, 400), (6, 200), (9, 65),
         (1, 500), (2, 8_000)),
        ((7, 1), (5, 1), (4, 2), (6, 2), (6, 200)),
    ),
    1_210_478: (
        ((7, 1_000),),
        ((1, 3), (5, 1), (6, 1), (2, 1), (4, 500)),
    ),
    1_210_531: (
        ((4, 666), (5, 666), (9, 15)),
        ((4, 1), (2, 2), (1, 1), (1, 1), (1, 2_000)),
    ),
}


def apply_nya208_transform_card_profile(item: InventoryItem) -> bool:
    """Apply factory traits without erasing player reforges or special washes."""
    before = (
        item.aptitude,
        item.max_endure,
        item.endure,
        item.base_attr_type,
        item.base_attr_value,
        item.born_attr_value,
        item.strength_value,
        tuple(tuple(values) for values in item.plus_attributes),
        tuple(tuple(values) for values in item.special_attributes),
        item.special_level,
        item.special_effect_type,
        item.afterimage_flag,
    )
    captured = NYA208_CAPTURED_TRANSFORM_CARD_ATTRIBUTES.get(item.item_id)
    captured_attributes, special_attributes_default = captured or ((), ())
    plus_attributes = TRANSFORM_CARD_GAME_DATA_CATALOG.get_equipment_template_attributes(
        item.item_id
    )
    if not plus_attributes:
        plus_attributes = [list(values) for values in captured_attributes]
    item.aptitude = 1
    item.max_endure = 100
    item.endure = 100
    item.base_attr_type = int(EquipmentAttribute.ATTACK_SPEED)
    item.base_attr_value = 10
    item.strength_value = 0
    if item.reforge_time <= 0:
        item.plus_attributes = [list(values) for values in plus_attributes]
        item.born_attr_value = 0
    if (
        not item.special_attributes
        and item.special_level == 0
        and item.special_effect_type == 0
        and item.afterimage_flag == 0
    ):
        item.special_attributes = [
            list(values) for values in special_attributes_default
        ]
        item.special_level = len(item.special_attributes)
    after = (
        item.aptitude,
        item.max_endure,
        item.endure,
        item.base_attr_type,
        item.base_attr_value,
        item.born_attr_value,
        item.strength_value,
        tuple(tuple(values) for values in item.plus_attributes),
        tuple(tuple(values) for values in item.special_attributes),
        item.special_level,
        item.special_effect_type,
        item.afterimage_flag,
    )
    return before != after


@dataclass
class SpiritState:
    """One persisted 毅志 spirit in a positive bag or negative equipped slot."""

    item_id: int
    color: int
    slot: int
    experience: int = 0
    level: int = 1


# ⚠️ 2026-10-23 意志测试补给（用户令「完成后在背包里放适量供意志道具测试的道具」）：
#    新档（`spirit_items` 空）自动灌一批**各色**意志 + 面板两件候选，覆盖全部可测交互：
#    灰色卖出/当副件、绿蓝穿戴与吞噬、黄件（不许穿 / 双黄不许融）、身上那件（吞身上/脱下）。
#    想还原"零库存"：把 SPIRIT_TEST_SUPPLY 改 False，或把两张表清空。
#    id/color 取自 `数据/意志.json` 的 items 与 `SpiritColor`（灰1 绿2 蓝3 紫4 粉5 黄6 红7 淡粉8）。
SPIRIT_TEST_SUPPLY = True


SPIRIT_TEST_BAG: list[dict[str, int]] = [
    {"item_id": 101, "color": 1, "slot": 1, "level": 1},    # 灰  吊车尾
    {"item_id": 201, "color": 2, "slot": 2, "level": 3},    # 绿  凝神
    {"item_id": 301, "color": 3, "slot": 3, "level": 5},    # 蓝  强悍
    {"item_id": 203, "color": 2, "slot": 4, "level": 7},    # 绿  引导
    {"item_id": 601, "color": 6, "slot": 5, "level": 2},    # 黄  羁绊（测"不许穿/双黄不许融"）
]


SPIRIT_TEST_EQUIPPED: list[dict[str, int]] = [
    {"item_id": 202, "color": 2, "slot": -1, "level": 4},   # 绿  憨厚（身上一件）
]


SPIRIT_TEST_PANEL: list[int] = [201, 301]                    # 面板两件候选（拾取/卖出用）


def _spirit_test_supply() -> list["SpiritState"]:
    """新档意志补给；关掉就是空表。slot==0（升级槽）不存档 ⇒ 不补给。"""
    if not SPIRIT_TEST_SUPPLY:
        return []
    return [
        SpiritState(
            item_id=row["item_id"],
            color=row["color"],
            slot=row["slot"],
            level=max(1, min(20, row.get("level", 1))),
        )
        for row in SPIRIT_TEST_BAG + SPIRIT_TEST_EQUIPPED
    ]


@dataclass
class OfflineProgressionState:
    """Unified persisted state for local cultivation, exploration, trials, and achievements."""

    stages: dict[str, int] = field(default_factory=dict)
    stage_progress: dict[str, int] = field(default_factory=dict)
    visited_maps: list[int] = field(default_factory=list)
    total_monster_kills: int = 0
    boss_weekly_kills: int = 0
    lianzhan_best: int = 0
    lianzhan_count: int = 0
    lianzhan_stage: int = 0
    lianzhan_buff_expires_at: int = 0
    pve_progress: int = 0
    pve_points: int = 0
    wu_gong_progress: int = 0
    flower_sent: int = 0
    local_pk_points: int = 0
    local_pk_day_key: str = ""
    local_pk_battles: int = 0
    local_pk_wins: int = 0
    local_pk_win_streak: int = 0
    local_pk_lose_streak: int = 0
    local_pk_best_win_streak: int = 0
    local_pk_best_win_streak_today: int = 0
    local_pk_claimed_prizes: list[int] = field(default_factory=list)
    lunhui_pvp_soul_claimed: bool = False
    arena_day_key: str = ""
    arena_used_count: int = 0
    arena_max_count: int = 15
    arena_cooldown_until: int = 0
    arena_win_streak: int = 0
    arena_rank: int = 1000
    arena_rank_reward_day_key: str = ""
    # Display-only effect selections; they never alter authored attributes.
    effect_xielunyan_stage: int = 0
    effect_skill_jingjie: int = -1
    arena_return_map_id: int = 0
    arena_return_x: int = 0
    arena_return_y: int = 0
    arena_reports: list[dict[str, Any]] = field(default_factory=list)
    tower_season_key: str = ""
    tower_day_key: str = ""
    tower_max_level: int = 0
    tower_attempts_used: int = 0
    tower_purchased_attempts: int = 0
    tower_records: dict[str, int] = field(default_factory=dict)
    tower_claimed_milestones: list[int] = field(default_factory=list)
    tower_active_level: int = 0
    tower_active_started_at: int = 0
    tower_active_spawn_at: int = 0
    tower_return_map_id: int = 0
    tower_return_x: int = 0
    tower_return_y: int = 0
    fb_use_time_short: int = 0
    claimed_achievements: list[str] = field(default_factory=list)
    notified_achievements: list[str] = field(default_factory=list)
    rewarded_achievements: list[str] = field(default_factory=list)
    online_week_key: str = ""
    online_week_seconds: int = 0
    online_last_week_minutes: int = 0
    online_last_week_reward: int = 0
    online_last_week_claimed: bool = True
    first_login_online_seconds: int = 0
    first_login_claimed_gifts: list[int] = field(default_factory=list)
    weekly_login_week_key: str = ""
    weekly_login_dates: list[str] = field(default_factory=list)
    weekly_login_claimed_days: list[int] = field(default_factory=list)
    level_gift_claimed_levels: list[int] = field(default_factory=list)
    claimed_activation_gift_codes: list[str] = field(default_factory=list)
    may7_gift_claimed: bool = False
    hero_day_key: str = ""
    hero_enter_counts: dict[int, int] = field(default_factory=dict)
    everyday_gift_last_claim_date: str = ""
    everyday_gift_accumulate_days: int = 0
    meditation_experience_remainder: int = 0
    meditation_chakra_remainder: int = 0
    exchange_counts: dict[str, int] = field(default_factory=dict)
    mystery_shop_refresh_at: int = 0
    mystery_shop_item_ids: list[int] = field(default_factory=list)
    mystery_shop_bought_ids: list[int] = field(default_factory=list)
    trial_active: bool = False
    trial_kills: int = 0
    trial_best: int = 0
    trial_return_map: int = DEFAULT_MAP_ID
    biguan_seconds: int = 0
    biguan_updated_at: int = field(default_factory=lambda: int(time.time()))
    xiuxing_day_key: str = ""
    xiuxing_index: int = 0
    xiuxing_cooldown_until: int = 0
    xiuxing_problem_id: int = 0
    xiuxing_xianfa_index: int = 0
    xiuxing_yueli_index: int = 0
    active_achievement_title: str = ""
    family_joined: bool = False
    family_contribution: int = 0
    family_weekly_contribution: int = 0
    family_fund: int = 0
    family_flag_level: int = 1
    family_flag_name: str = "木叶旗帜"
    family_flag_style: int = 1000
    family_boss_time_indices: list[int] = field(default_factory=list)
    family_boss_set_count: int = 0
    family_boss_week_key: str = ""
    family_quest_day_key: str = ""
    family_quest_count: int = 0
    mai_shared_exp: int = 0
    mai_shared_exp_count: int = 0
    activity_day_key: str = ""
    activity_counts: list[int] = field(default_factory=lambda: [0] * 15)
    activity_score: int = 0
    activity_claimed_level: int = -1
    activity_online_seconds: int = 0
    activity_online_updated_at: int = field(default_factory=lambda: int(time.time()))
    world_boss_damage: int = 0
    world_boss_claimed_levels: list[int] = field(default_factory=list)
    world_boss_kills: int = 0
    world_boss_kill_reward_claimed: bool = False
    world_boss_round_key: str = ""
    artifact_war_wins: int = 0
    war_battle_kills_total: int = 0
    war_battle_wins: int = 0
    war_3v3_week_key: str = ""
    war_3v3_points_weekly: int = 0
    war_3v3_wins: int = 0
    chunin_wins: int = 0
    chunin_losses: int = 0
    spirit_items: list[SpiritState] = field(default_factory=list)
    spirit_panel_items: list[int] = field(default_factory=list)
    spirit_panel_obtained_at: list[int] = field(default_factory=list)
    spirit_pack_limit: int = 5
    spirit_npc_status: list[int] = field(default_factory=lambda: [1, 0, 0, 0, 0])
    spirit_special_count: int = 0


@dataclass
class QuestProgress:
    """Persisted progress for the local kill quest."""

    state: int = int(QuestState.NOT_STARTED)
    kills: int = 0


@dataclass
class OriginalQuestProgress:
    """Persisted state and per-objective counters for one original GameData quest."""

    state: int = int(QuestState.NOT_STARTED)
    progress: dict[str, int] = field(default_factory=dict)
    finish_count: int = 0
    difficulty_level: int = 5
    rich_degree: int = 1
    refresh_available_at: int = 0


# The normal Fudai pool is the intersection observed in the production capture.
# Keep it explicit until another captured session proves additional rewards.
CAPTURED_FUDAI_REWARD_POOL = (
    3_000_002, 3_000_003, 3_000_006,
    4_000_002, 4_000_003, 4_000_004, 4_000_005, 4_000_006,
    15_001_001,
    15_002_001, 15_002_002, 15_002_003,
    15_003_001, 15_003_002, 15_003_003, 15_003_004,
    15_004_001, 15_004_002,
    15_007_001,
    16_000_001, 16_000_002, 16_000_003, 16_000_004, 16_000_005,
    16_000_009, 16_000_010, 16_000_011, 16_000_012,
    16_000_014, 16_000_015, 16_000_016, 16_000_018,
)


KUN_CHONG_ITEM_IDS = tuple(range(1_310_001, 1_310_007))


AUTO_SELL_COOKING_INGREDIENT_RANGE = range(16_010_001, 16_010_013)


AUTO_SELL_PROTECTED_SKILL_BOOKS = frozenset({
    6_000_057, 6_000_058, 6_000_059, 6_000_060, 6_000_061, 6_000_062,
    6_000_063, 6_000_070, 6_000_129, 6_000_130, 6_000_131, 6_000_132,
    6_000_133,
})


AUTO_SELL_JOB_CODE_BY_MASK = {0x01: 100, 0x02: 200, 0x04: 300, 0x08: 400}


AUTO_SELL_CHECK_INTERVAL_SECONDS = 5.0


KUN_CHONG_SIX_BASE_ATTRIBUTES: dict[int, tuple[tuple[int, int], ...]] = {
    1_310_001: ((1, 130), (2, 12), (4, 30), (5, 20), (6, 10), (7, 28)),
    1_310_002: ((1, 120), (2, 10), (4, 26), (5, 18), (6, 9), (7, 26)),
    1_310_003: ((7, 28), (1, 110), (2, 10), (4, 24), (5, 16), (6, 9)),
    1_310_004: ((6, 10), (1, 100), (2, 10), (4, 22), (5, 15), (7, 24)),
    1_310_005: ((1, 130), (2, 14), (4, 28), (5, 18), (6, 10), (7, 25)),
    1_310_006: ((4, 30), (1, 120), (2, 12), (5, 18), (6, 10), (7, 26)),
}


# Production opcode 2341 exposes these exact reward rows. Keep the table immutable
# until another capture proves a different rotation or claim contract.
CAPTURED_WORLD_BOSS_DAMAGE_REWARDS = (
    (100, ((15_009_005, 1), (15_036_001, 1), (16_000_035, 1))),
    (100_000, ((15_026_003, 1), (15_012_005, 1), (11_020_012, 2))),
    (1_000_000, ((16_000_106, 1), (11_020_006, 2), (16_000_036, 2))),
    (5_000_000, ((11_010_038, 1), (11_010_103, 1), (11_010_099, 1))),
    (9_999_999, ((11_010_054, 1), (15_029_001, 1), (11_020_016, 1))),
)


CAPTURED_WORLD_BOSS_KILL_REWARD = (
    (1_210_469, 1),
    (11_000_353, 1),
    (15_026_007, 1),
    (15_012_010, 1),
)


# Rates use parts per million. High-value combat progression is Boss-only by
# default; zero remains editable so the web editor cannot silently restore it to
# ordinary or affixed elite monsters.
NORMAL_RARE_DROP_RATE_LIMITS_PPM = {
    "skill": (0, 500),
    "rouquan": (0, 500),
    "fragment": (0, 500),
    "spirit": (10_000, 30_000),
    "card": (1_000, 5_000),
    "food": (0, 1_000_000),
}


NORMAL_RARE_DROP_RATE_FIELDS = {
    "skill": "skillBookRatePerMillion",
    "rouquan": "rouquanBookRatePerMillion",
    "fragment": "fragmentRatePerMillion",
    "spirit": "spiritRatePerMillion",
    "card": "cardRatePerMillion",
    "food": "foodMaterialRatePerMillion",
}


@dataclass
class FudaiTransaction:
    """One consumed Fudai whose captured reward is still pending."""

    item_id: int
    type_id: int
    candidates: list[int]
    selected_index: int = -1
    mode: str = "fudai"
    source_slot: int = 0
    candidate_aptitudes: list[int] = field(default_factory=list)
    candidate_strengths: list[int] = field(default_factory=list)


# 亲热天堂3（`Box.baoxiang[4]`）的装备池 —— **用户点名（2026-10-31）**：
# 「亲热天堂3奖励池要加入高星强化紫装，6~9星」。
# 原表四档紫装是 3/5/7/10 星（权重 40000/20000/4000/1000，紫装合计 65000）；本服映射成
# 6/7/8/9 星、全紫，权重按同一条递增阶梯放大（80000/40000/12000/2000，合计 134000
# = 原 `zhuangbei` 全表之和）⇒ 装备在候选里的占比仍是 134000/(836000+134000)≈13.8%
# （与原表一致），但抽到的装备**一定是紫装（aptitude 4）、一定是 6~9 星**。
# 类型 2/3 不在表里 ⇒ 亲热天堂1/2 的池子不变。
TREASURE_EQUIPMENT_TABLES: dict[int, tuple[tuple[int, int, int], ...]] = {
    4: ((4, 6, 80_000), (4, 7, 40_000), (4, 8, 12_000), (4, 9, 2_000)),
}


@dataclass
class PersistedMaiExplosion:
    """One Eight Gates attempt whose deadline must survive reconnecting."""

    due_at: float
    list_id: int
    mai_id: int
    point_id: int
    point_count: int
    succeeded: bool
    last_point: bool
    map_id: int
    x: int
    y: int


def default_character_config() -> dict[str, Any]:
    """Return the original client's effective first-run settings."""
    return {
        "isCollectMoney": True,
        "isCollectCaiLiao": True,
        "banghuiAutoAcceptMember": True,
        "autoUseChongWuEpDrug": False,
        "troopAutoAcceptInvite": False,
        "autoUseEpDrug": False,
        "autoDaZuo": True,
        "forbidFamilyInvite": False,
        "autoReplyHp": True,
        "isCollectDrug": True,
        "autoChongwuSkillId": 101,
        "autoChongWuSkillType": 0,
        "banghuiAutoAcceptInvite": True,
        "autoShouhu": True,
        "collectProfession": 0,
        "auotReplyHpType": 0,
        "collectLevelType": 0,
        "forbidWhisper": False,
        "forbidAddFriend": False,
        "autoZaiSheng": True,
        "banghuiAutoEnterFlagWindow": False,
        "autoZhanYiEffect": True,
        "auotReplyMpType": 0,
        "troopAutoAcceptApply": False,
        "forbidTradeInvite": False,
        "autoSkillType": 0,
        "autoZhangXian": True,
        "autoAvoidBoss": False,
        "auotReplyHpValue": 70,
        "autoUseZhenQiDrug": False,
        "closeCommitQuest": False,
        "autoBattleRange": 20,
        "autoChongWuEat": True,
        "autoWulinEffect": True,
        "autoReply": False,
        "forbidTroopInvite": False,
        "autoBattleTime": 240,
        "collectLevel": -1,
        "isCollectQuestion": True,
        "auotReplyMpValue": 50,
        "autoSkillId": 0,
        "autoCollect": True,
        "autoReplyMp": True,
        "isCollectOthers": True,
        "collectQuality": 0,
        "hideCharAnimation": False,
        "hideCharName": False,
        "hideOthersSkillEffect": False,
        "forbidEarthQuake": False,
        "forbidHeartBreak": False,
        "hideQuestTrackPane": False,
        "hideTroopInfoPane": False,
        "forbidMapBackgoundMusic": True,
        "forbidActionVoice": False,
        "bgmVolume": 0,
        "sfxVolume": 1,
        "isCloseLingQiTeXiao": False,
        "simplifiedChinese": True,
    }


CHAR_CONFIG_FIELDS = (
    "isCollectMoney", "isCollectCaiLiao", "banghuiAutoAcceptMember",
    "autoUseChongWuEpDrug", "troopAutoAcceptInvite", "autoUseEpDrug",
    "autoDaZuo", "forbidFamilyInvite", "autoReplyHp", "isCollectDrug",
    "autoChongwuSkillId", "autoChongWuSkillType", "banghuiAutoAcceptInvite",
    "autoShouhu", "collectProfession", "auotReplyHpType", "collectLevelType",
    "forbidWhisper", "forbidAddFriend", "autoZaiSheng",
    "banghuiAutoEnterFlagWindow", "autoZhanYiEffect", "auotReplyMpType",
    "troopAutoAcceptApply", "forbidTradeInvite", "autoSkillType",
    "autoZhangXian", "autoAvoidBoss", "auotReplyHpValue",
    "autoUseZhenQiDrug", "closeCommitQuest", "autoBattleRange",
    "autoChongWuEat", "autoWulinEffect", "autoReply", "forbidTroopInvite",
    "autoBattleTime", "collectLevel", "isCollectQuestion", "auotReplyMpValue",
    "autoSkillId", "autoCollect", "autoReplyMp", "isCollectOthers",
    "collectQuality",
)


CHAR_CONFIG_EXTENDED_FIELDS = (
    "hideCharAnimation", "hideCharName", "hideOthersSkillEffect",
    "forbidEarthQuake", "forbidHeartBreak", "hideQuestTrackPane",
    "hideTroopInfoPane", "forbidMapBackgoundMusic", "forbidActionVoice",
    "bgmVolume", "sfxVolume", "isCloseLingQiTeXiao", "simplifiedChinese",
)


SECOND_LEVEL_PASSWORD_ATTEMPTS = 5


SECOND_LEVEL_PASSWORD_ITERATIONS = 310_000


def _hash_second_level_secret(secret: str) -> str:
    """Return a self-contained PBKDF2 credential for a local security secret."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        secret.encode("utf-8"),
        salt,
        SECOND_LEVEL_PASSWORD_ITERATIONS,
    )
    return "$".join(
        (
            "pbkdf2_sha256",
            str(SECOND_LEVEL_PASSWORD_ITERATIONS),
            base64.urlsafe_b64encode(salt).decode("ascii"),
            base64.urlsafe_b64encode(digest).decode("ascii"),
        )
    )


def _verify_second_level_secret(secret: str, encoded: str) -> bool:
    """Verify one second-level password or security answer in constant time."""
    try:
        algorithm, raw_iterations, raw_salt, raw_digest = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(raw_iterations)
        if iterations < 100_000 or iterations > 1_000_000:
            return False
        salt = base64.urlsafe_b64decode(raw_salt.encode("ascii"))
        expected = base64.urlsafe_b64decode(raw_digest.encode("ascii"))
    except (TypeError, ValueError, binascii.Error):
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256",
        secret.encode("utf-8"),
        salt,
        iterations,
    )
    return hmac.compare_digest(actual, expected)


@dataclass
class SecondLevelPasswordState:
    """Persistent second-level password state without plaintext secrets."""

    password_hash: str = ""
    contact_configured: bool = False
    question1: str = ""
    answer1_hash: str = ""
    question2: str = ""
    answer2_hash: str = ""
    questions_confirmed: bool = False
    update_attempts_remaining: int = SECOND_LEVEL_PASSWORD_ATTEMPTS
    delete_attempts_remaining: int = SECOND_LEVEL_PASSWORD_ATTEMPTS

    @property
    def configured(self) -> bool:
        return bool(
            self.password_hash
            and self.question1
            and self.answer1_hash
            and self.question2
            and self.answer2_hash
            and self.questions_confirmed
        )


def _load_fudai_transaction(raw: Any) -> "FudaiTransaction | None":
    """Rebuild one persisted 福袋/宝箱 transaction — the two shapes are identical."""
    if not isinstance(raw, dict):
        return None
    mode = str(raw.get("mode") or "fudai")
    type_id = int(raw.get("type_id") or 1)
    candidates = [
        int(item_id)
        for item_id in (raw.get("candidates") or [])
        if (
            (
                int(item_id) in KUN_CHONG_ITEM_IDS
                if type_id == 6
                else int(item_id) in CAPTURED_FUDAI_REWARD_POOL
            )
            if mode == "fudai"
            else GAME_DATA_CATALOG.get_item_definition(int(item_id)) is not None
        )
    ]
    selected_index = int(raw.get("selected_index", -1))
    if len(candidates) != 16 or not -1 <= selected_index < len(candidates):
        return None
    candidate_aptitudes = [
        min(4, max(0, int(value)))
        for value in (raw.get("candidate_aptitudes") or [])
    ]
    candidate_strengths = [
        min(19, max(0, int(value)))
        for value in (raw.get("candidate_strengths") or [])
    ]
    if len(candidate_aptitudes) != len(candidates):
        candidate_aptitudes = [0] * len(candidates)
    if len(candidate_strengths) != len(candidates):
        candidate_strengths = [0] * len(candidates)
    return FudaiTransaction(
        item_id=int(raw.get("item_id") or 0),
        type_id=type_id,
        candidates=candidates,
        selected_index=selected_index,
        mode=mode,
        source_slot=max(0, int(raw.get("source_slot") or 0)),
        candidate_aptitudes=candidate_aptitudes,
        candidate_strengths=candidate_strengths,
    )


@dataclass
class SinglePlayerState:
    """All state that survives closing and reopening the Flash client."""

    version: int = SAVE_VERSION
    character: CharacterState = field(default_factory=CharacterState)
    inventory: dict[int, InventoryItem] = field(default_factory=dict)
    storage: dict[int, InventoryItem] = field(default_factory=dict)
    bag_capacity: int = DEFAULT_BAG_CAPACITY
    storage_capacity: int = DEFAULT_STORAGE_CAPACITY
    pet_capacity: int = DEFAULT_PET_CAPACITY
    skills: dict[int, SkillState] = field(default_factory=dict)
    pets: dict[int, PetState] = field(default_factory=dict)
    progression: OfflineProgressionState = field(default_factory=OfflineProgressionState)
    quest: QuestProgress = field(default_factory=QuestProgress)
    original_quests: dict[int, OriginalQuestProgress] = field(default_factory=dict)
    keymap: dict[int, KeyBindingState] = field(default_factory=default_keymap)
    character_config: dict[str, Any] = field(default_factory=default_character_config)
    second_level_password: SecondLevelPasswordState = field(
        default_factory=SecondLevelPasswordState
    )
    money: int = 0
    bound_money: int = 0
    cash_money: int = 0
    coupon_money: int = 0
    pending_money_sell_reports: list[dict[str, int | bool]] = field(
        default_factory=list
    )
    # ⚠️ 下面四个**存档键名**保留 `recharge_ / first_charge_` 前缀：键名一改，旧存档里那几项
    #    就解析成默认值 —— 已领记录归零等于让玩家**再领一份**礼包。语义已经不是充值了
    #    （本轮按用户口径偏离原版，登记在 真值/窗口/开心有礼.md ④ 与编年史 §3.304）：
    #      recharge_total            → 只剩 VIP 等级读它，福利窗三页一律不再读
    #      first_charge_claimed      → 「首杀礼包」领过没有（原版 = 首充礼包）
    #      limited_recharge_*_claims → 限时大奖「累计/额度」两排的已领下标（门槛 = BOSS 击杀数）
    #    `first_gift_day_key` 已在 2026-10-31 退休：首日礼包的「建号当天」条件改成「击杀 ≥1 只 BOSS」，
    #    旧档里那份日期键解析时被丢弃即可，不影响 `first_charge_claimed`（已领记录照旧生效）。
    recharge_total: int = 0
    first_charge_claimed: bool = False
    activity_boss_kills: int = 0
    limited_recharge_total_claims: list[int] = field(default_factory=list)
    limited_recharge_each_claims: list[int] = field(default_factory=list)
    new_server_claimed_ids: list[int] = field(default_factory=list)
    storage_money: int = 0
    vip_item_id: int = 0
    vip_expires_at: int = 0
    vip_sweep_pending: list[dict[str, Any]] = field(default_factory=list)
    vip_pve_sweep_week_key: str = ""
    active_item_effects: dict[int, int] = field(default_factory=dict)
    auto_consume_effects: dict[int, dict[str, int]] = field(default_factory=dict)
    item_cooldowns: dict[int, int] = field(default_factory=dict)
    skill_cooldowns: dict[int, int] = field(default_factory=dict)
    pvp_mode: int = 1
    yata_resistance_element: int = 2
    active_skill_buffs: dict[int, dict[str, int | float]] = field(default_factory=dict)
    # 成就福袋（`SuccessWindow`，动作 1/2/3）与亲热天堂（`TreasureBoxWindow`，动作 17/18/19/20）
    # 是两扇独立的窗、两条独立的交易 —— 各自占一个槽。合成一个槽时，一条没领的福袋交易会把
    # 「显示宝贝」永久卡成静默无反应（用户 2026-10-31 报的正是这个）。
    fudai_transaction: FudaiTransaction | None = None
    baoxiang_transaction: FudaiTransaction | None = None
    pending_mai_explosion: PersistedMaiExplosion | None = None
    card_submissions: dict[str, dict[int, int]] = field(default_factory=dict)
    card_claimed_nodes: list[str] = field(default_factory=list)
    transform_card_collection: list[int] = field(default_factory=list)
    transform_card_storage: dict[int, InventoryItem] = field(default_factory=dict)
    charm_claimed_reward_ids: list[int] = field(default_factory=list)
    charm_name_color_reward_id: int = 0
    charm_text_color_reward_id: int = 0
    shown_tutorials: list[str] = field(default_factory=list)
    gm_notifications: list[dict[str, Any]] = field(default_factory=list)
    ring_daily_day_key: str = ""
    ring_daily_count: int = 0
    ring_week_key: str = ""
    ring_weekly_count: int = 0
    ring_active_mode: str = ""
    ring_quest_modes: dict[int, str] = field(default_factory=dict)

    @classmethod
    def default(cls) -> "SinglePlayerState":
        """Create an untouched level-one character at GameData's original start map."""
        # 「首杀礼包」的条件是 `activity_boss_kills >= 1`，新角色从 0 起步、杀掉第一只 BOSS 后即可领。
        return cls()

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SinglePlayerState":
        """Load a save payload while filling fields added by later versions."""
        save_version = int(payload.get("version") or 1)
        defaults = asdict(CharacterState())
        defaults.update(payload.get("character") or {})
        character = CharacterState(**{key: defaults[key] for key in CharacterState.__dataclass_fields__})
        # Older GM builds allowed values that exceeded native protocol fields.
        # Normalize them during every load so an already affected character can
        # log in again without needing a separate repair utility first.
        character.level = max(1, min(len(EXP_BY_LEVEL) - 1, int(character.level)))
        character.zq = max(0, min(MAX_ZQ, int(character.zq)))
        for field_name in ("ap_atk", "ap_def", "ap_dex", "ap_phy", "remaining_ap"):
            setattr(
                character,
                field_name,
                max(0, min(0xFFFF, int(getattr(character, field_name, 0)))),
            )
        if save_version < op(SaveVersion.PLAYABLE_STARTER):
            # ponytail: version 1 was a fixed level-80 mock; reset it once so leveling is playable.
            character.level = 1
            character.exp = 0
            character.zq = 10_000
        if save_version < op(SaveVersion.CULTIVATION_TABS):
            # The original client hides several cultivation tabs below level 70.
            character.level = max(character.level, MIN_CULTIVATION_LEVEL)
        inventory: dict[int, InventoryItem] = {}
        for raw_slot, raw_item in (payload.get("inventory") or {}).items():
            if not isinstance(raw_item, dict):
                continue
            try:
                slot = int(raw_slot)
                item_data = dict(raw_item)
                item_data["slot"] = slot
                # Older GM grants could persist a larger value and make the
                # next login fail while rebuilding the native inventory packet.
                item_id = max(0, int(item_data.get("item_id", 0)))
                item_data["quantity"] = _safe_item_quantity(
                    item_id, item_data.get("quantity", 1) or 0, default=1
                )
                inventory[slot] = InventoryItem(**item_data)
            except (TypeError, ValueError, OverflowError):
                # One malformed slot must not discard an otherwise recoverable
                # character save or leave the login socket half-initialized.
                continue
        storage: dict[int, InventoryItem] = {}
        for raw_slot, raw_item in (payload.get("storage") or {}).items():
            if not isinstance(raw_item, dict):
                continue
            try:
                slot = int(raw_slot)
                item_data = dict(raw_item)
                item_data["slot"] = slot
                item_id = max(0, int(item_data.get("item_id", 0)))
                item_data["quantity"] = _safe_item_quantity(
                    item_id, item_data.get("quantity", 1) or 0, default=1
                )
                storage[slot] = InventoryItem(**item_data)
            except (TypeError, ValueError, OverflowError):
                continue
        if save_version < op(SaveVersion.PLAYABLE_STARTER):
            cls._migrate_starter_items(inventory)
        skills: dict[int, SkillState] = {}
        for raw_skill_id, raw_skill in (payload.get("skills") or {}).items():
            try:
                skill_id = int(raw_skill_id)
                skill_data = dict(raw_skill) if isinstance(raw_skill, dict) else {}
                definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
                if definition is None or not (
                    skill_id < 10_000
                    or skill_id in COMMON_PROBABILITY_SKILL_IDS
                    or skill_id // 10_000 == int(character.job)
                ):
                    continue
                skill_data["skill_id"] = skill_id
                skill_data["level"] = max(
                    1,
                    min(
                        len(EXP_BY_LEVEL) - 1,
                        int(skill_data.get("level", 1) or 1),
                    ),
                )
                skill_data["master_level"] = max(
                    0,
                    min(2_147_483_647, int(skill_data.get("master_level", 0) or 0)),
                )
                skills[skill_id] = SkillState(**skill_data)
            except (TypeError, ValueError, OverflowError):
                continue
        if save_version < op(SaveVersion.ORIGINAL_SKILL_MASTERY):
            for skill in skills.values():
                row_index = skill.level - 2
                if not 0 <= row_index < len(NORMAL_SKILL_REQUIREMENTS):
                    continue
                if skill.skill_id // 100 in {31, 32}:
                    required_mastery = FAMILY_SKILL_REQUIREMENTS[row_index][0]
                else:
                    required_mastery = NORMAL_SKILL_REQUIREMENTS[row_index][1]
                skill.master_level = max(skill.master_level, required_mastery)
        if save_version < op(SaveVersion.ORIGINAL_SKILL_MASTERY_CAP):
            for skill in skills.values():
                row_index = skill.level - 1
                if not 0 <= row_index < len(NORMAL_SKILL_REQUIREMENTS):
                    skill.master_level = max(0, skill.master_level)
                    continue
                if skill.skill_id // 100 in {31, 32}:
                    mastery_cap = FAMILY_SKILL_REQUIREMENTS[row_index][0]
                else:
                    mastery_cap = NORMAL_SKILL_REQUIREMENTS[row_index][1]
                skill.master_level = max(0, min(skill.master_level, mastery_cap))
        pets: dict[int, PetState] = {}
        for raw_unique_id, raw_pet in (payload.get("pets") or {}).items():
            unique_id = int(raw_unique_id)
            pet_data = dict(raw_pet) if isinstance(raw_pet, dict) else {}
            pet_data["unique_id"] = unique_id
            legacy_active = bool(pet_data.pop("active", True))
            if "position" not in pet_data:
                pet_data["position"] = int(
                    PetPosition.ATTACHED if legacy_active else PetPosition.BAG
                )
            raw_pet_skills = pet_data.pop("skills", None)
            legacy_skill_id = int(pet_data.pop("skill_id", 0) or 0)
            legacy_skill_level = int(pet_data.pop("skill_level", 1) or 1)
            pet_skills: dict[int, SkillState] = {}
            if isinstance(raw_pet_skills, dict):
                for raw_skill_id, raw_skill in raw_pet_skills.items():
                    skill_id = int(raw_skill_id)
                    skill_data = dict(raw_skill) if isinstance(raw_skill, dict) else {}
                    skill_data["skill_id"] = skill_id
                    pet_skills[skill_id] = SkillState(**skill_data)
            if not pet_skills and legacy_skill_id > 0:
                pet_skills[legacy_skill_id] = SkillState(legacy_skill_id, legacy_skill_level)
            raw_pet_equipment = pet_data.pop("equipment", None)
            pet_equipment: dict[int, InventoryItem] = {}
            if isinstance(raw_pet_equipment, dict):
                for raw_position, raw_item in raw_pet_equipment.items():
                    position = int(raw_position)
                    item_data = dict(raw_item) if isinstance(raw_item, dict) else {}
                    item_data["slot"] = position
                    pet_equipment[position] = InventoryItem(**item_data)
            allowed_fields = PetState.__dataclass_fields__
            pet = PetState(**{key: value for key, value in pet_data.items() if key in allowed_fields})
            pet.skills = pet_skills or {
                GAME_DATA_CATALOG.get_pet_default_skill(pet.item_id): SkillState(
                    GAME_DATA_CATALOG.get_pet_default_skill(pet.item_id)
                )
            }
            pet.skills.pop(0, None)
            pet.equipment = pet_equipment
            # The original PetAptitude enum only accepts 1..4; repair early mock values.
            pet.aptitude = min(4, max(1, pet.aptitude))
            if save_version < op(SaveVersion.PET_TRADE_PROVENANCE):
                # Older saves inherited can_trade=False for every source. Only
                # the fixed starter companion is inherently account-bound.
                pet.can_trade = not (
                    pet.unique_id == 90_001
                    and pet.item_id == int(PetTemplateId.STARTER_DOG)
                )
            if save_version < op(SaveVersion.GEM_AND_COMPLETE_PET_GROWTH):
                # Older saves did not persist caps; seed them from the original aptitude table.
                minimum, _ = GAME_DATA_CATALOG.get_pet_potential_bounds(
                    pet.item_id, pet.aptitude
                )
                pet.potential_total_atk = minimum
                pet.potential_total_def = minimum
                pet.potential_total_dex = minimum
                pet.potential_total_str = minimum
            pets[unique_id] = pet
        if not pets and save_version < op(SaveVersion.PLAYABLE_STARTER):
            starter_pet = PetState()
            pets[starter_pet.unique_id] = starter_pet
        if save_version < op(SaveVersion.PET_SOUL_FUSION):
            # PetRongHunTab blocks the request client-side unless the selected pet is outstanding.
            fusion_pet_ids = {int(value.target_pet_id()) for value in PetSoulFusionSelection}
            for pet in pets.values():
                if pet.item_id not in fusion_pet_ids:
                    pet.aptitude = 4
        raw_progression = payload.get("progression") or {}
        stages = {
            str(key): int(value)
            for key, value in (raw_progression.get("stages") or {}).items()
        }
        stage_progress = {
            str(key): int(value)
            for key, value in (raw_progression.get("stage_progress") or {}).items()
        }
        # A previous runtime wrote reincarnation-eye items to an internal
        # "轮回眼" key while every native panel and combat calculation reads
        # "轮眼". Merge that split state without discarding either side.
        for suffix in ("", ":祝福"):
            legacy_key = f"轮回眼{suffix}"
            canonical_key = f"轮眼{suffix}"
            if legacy_key in stages:
                stages[canonical_key] = max(
                    stages.get(canonical_key, 0), stages.pop(legacy_key)
                )
            if legacy_key in stage_progress:
                stage_progress[canonical_key] = max(
                    stage_progress.get(canonical_key, 0),
                    stage_progress.pop(legacy_key),
                )
        progression = OfflineProgressionState(
            stages=stages,
            stage_progress=stage_progress,
            visited_maps=[int(value) for value in (raw_progression.get("visited_maps") or [])],
            total_monster_kills=max(0, int(raw_progression.get("total_monster_kills") or 0)),
            boss_weekly_kills=max(0, int(raw_progression.get("boss_weekly_kills") or 0)),
            lianzhan_best=max(0, int(raw_progression.get("lianzhan_best") or 0)),
            lianzhan_count=max(0, min(899, int(raw_progression.get("lianzhan_count") or 0))),
            lianzhan_stage=max(0, min(8, int(raw_progression.get("lianzhan_stage") or 0))),
            lianzhan_buff_expires_at=max(0, int(raw_progression.get("lianzhan_buff_expires_at") or 0)),
            pve_progress=max(0, int(raw_progression.get("pve_progress") or 0)),
            pve_points=max(
                0,
                int(
                    raw_progression.get("pve_points")
                    or raw_progression.get("pve_progress")
                    or 0
                ),
            ),
            wu_gong_progress=max(0, int(raw_progression.get("wu_gong_progress") or 0)),
            flower_sent=max(0, int(raw_progression.get("flower_sent") or 0)),
            local_pk_points=max(0, int(raw_progression.get("local_pk_points") or 0)),
            local_pk_day_key=str(raw_progression.get("local_pk_day_key") or ""),
            local_pk_battles=max(
                0, int(raw_progression.get("local_pk_battles") or 0)
            ),
            local_pk_wins=max(
                0, int(raw_progression.get("local_pk_wins") or 0)
            ),
            local_pk_win_streak=max(
                0, int(raw_progression.get("local_pk_win_streak") or 0)
            ),
            local_pk_lose_streak=max(
                0, int(raw_progression.get("local_pk_lose_streak") or 0)
            ),
            local_pk_best_win_streak=max(
                0, int(raw_progression.get("local_pk_best_win_streak") or 0)
            ),
            local_pk_best_win_streak_today=max(
                0,
                int(
                    raw_progression.get("local_pk_best_win_streak_today")
                    or raw_progression.get("local_pk_best_win_streak")
                    or 0
                ),
            ),
            local_pk_claimed_prizes=sorted(
                {
                    int(value)
                    for value in (
                        raw_progression.get("local_pk_claimed_prizes") or []
                    )
                    if 0 <= int(value) <= 9
                }
            ),
            lunhui_pvp_soul_claimed=bool(
                raw_progression.get("lunhui_pvp_soul_claimed")
            ),
            arena_day_key=str(raw_progression.get("arena_day_key") or ""),
            arena_used_count=max(
                0, int(raw_progression.get("arena_used_count") or 0)
            ),
            arena_max_count=max(
                15, int(raw_progression.get("arena_max_count") or 15)
            ),
            arena_cooldown_until=max(
                0, int(raw_progression.get("arena_cooldown_until") or 0)
            ),
            arena_win_streak=max(
                0, int(raw_progression.get("arena_win_streak") or 0)
            ),
            arena_rank=max(
                1, min(1000, int(raw_progression.get("arena_rank") or 1000))
            ),
            arena_rank_reward_day_key=str(
                raw_progression.get("arena_rank_reward_day_key") or ""
            ),
            effect_xielunyan_stage=max(
                0, int(raw_progression.get("effect_xielunyan_stage") or 0)
            ),
            effect_skill_jingjie=int(
                raw_progression.get("effect_skill_jingjie")
                if raw_progression.get("effect_skill_jingjie") is not None
                else -1
            ),
            arena_return_map_id=max(
                0, int(raw_progression.get("arena_return_map_id") or 0)
            ),
            arena_return_x=int(raw_progression.get("arena_return_x") or 0),
            arena_return_y=int(raw_progression.get("arena_return_y") or 0),
            arena_reports=[
                {
                    "challenger": int(value.get("challenger") or 0),
                    "winnerId": int(value.get("winnerId") or 0),
                    "winnerName": str(value.get("winnerName") or "")[:12],
                    "loserId": int(value.get("loserId") or 0),
                    "loserName": str(value.get("loserName") or "")[:12],
                    "timeStamp": max(0, int(value.get("timeStamp") or 0)),
                    "timeIntv": max(0, int(value.get("timeIntv") or 0)),
                    "resultPkLevel": max(
                        1, min(1000, int(value.get("resultPkLevel") or 1000))
                    ),
                }
                for value in (raw_progression.get("arena_reports") or [])
                if isinstance(value, dict)
            ][-5:],
            tower_season_key=str(raw_progression.get("tower_season_key") or ""),
            tower_day_key=str(raw_progression.get("tower_day_key") or ""),
            tower_max_level=max(
                0, min(60, int(raw_progression.get("tower_max_level") or 0))
            ),
            tower_attempts_used=max(
                0, int(raw_progression.get("tower_attempts_used") or 0)
            ),
            tower_purchased_attempts=max(
                0, int(raw_progression.get("tower_purchased_attempts") or 0)
            ),
            tower_records={
                str(max(1, min(60, int(level)))): max(1, int(milliseconds))
                for level, milliseconds in (
                    raw_progression.get("tower_records") or {}
                ).items()
                if str(level).lstrip("-").isdigit()
                and str(milliseconds).lstrip("-").isdigit()
            },
            tower_claimed_milestones=sorted(
                {
                    int(value)
                    for value in (
                        raw_progression.get("tower_claimed_milestones") or []
                    )
                    if int(value) in {5, 10, 20, 30, 40, 50, 60}
                }
            ),
            tower_active_level=max(
                0, min(60, int(raw_progression.get("tower_active_level") or 0))
            ),
            tower_active_started_at=max(
                0, int(raw_progression.get("tower_active_started_at") or 0)
            ),
            tower_active_spawn_at=max(
                0, int(raw_progression.get("tower_active_spawn_at") or 0)
            ),
            tower_return_map_id=max(
                0, int(raw_progression.get("tower_return_map_id") or 0)
            ),
            tower_return_x=int(raw_progression.get("tower_return_x") or 0),
            tower_return_y=int(raw_progression.get("tower_return_y") or 0),
            fb_use_time_short=max(0, int(raw_progression.get("fb_use_time_short") or 0)),
            claimed_achievements=[str(value) for value in (raw_progression.get("claimed_achievements") or [])],
            notified_achievements=[
                str(value)
                for value in (raw_progression.get("notified_achievements") or [])
            ],
            rewarded_achievements=[
                str(value)
                for value in (raw_progression.get("rewarded_achievements") or [])
            ],
            online_week_key=str(raw_progression.get("online_week_key") or ""),
            online_week_seconds=max(
                0, int(raw_progression.get("online_week_seconds") or 0)
            ),
            online_last_week_minutes=max(
                0, int(raw_progression.get("online_last_week_minutes") or 0)
            ),
            online_last_week_reward=max(
                0, int(raw_progression.get("online_last_week_reward") or 0)
            ),
            online_last_week_claimed=bool(
                raw_progression.get("online_last_week_claimed", True)
            ),
            first_login_online_seconds=max(
                0, int(raw_progression.get("first_login_online_seconds") or 0)
            ),
            first_login_claimed_gifts=sorted(
                {
                    int(value)
                    for value in (
                        raw_progression.get("first_login_claimed_gifts") or []
                    )
                    if 0 <= int(value) < 7
                }
            ),
            weekly_login_week_key=str(
                raw_progression.get("weekly_login_week_key") or ""
            ),
            weekly_login_dates=sorted(
                {
                    str(value)
                    for value in (raw_progression.get("weekly_login_dates") or [])
                    if str(value)
                }
            )[-7:],
            weekly_login_claimed_days=sorted(
                {
                    int(value)
                    for value in (
                        raw_progression.get("weekly_login_claimed_days") or []
                    )
                    if int(value) in {2, 4, 7}
                }
            ),
            level_gift_claimed_levels=sorted(
                {
                    int(value)
                    for value in (
                        raw_progression.get("level_gift_claimed_levels") or []
                    )
                    if 5 <= int(value) <= 100 and int(value) % 5 == 0
                }
            ),
            claimed_activation_gift_codes=sorted(
                {
                    str(value)
                    for value in (
                        raw_progression.get("claimed_activation_gift_codes") or []
                    )
                    if str(value) in {"01001", "01002"}
                }
            ),
            may7_gift_claimed=bool(raw_progression.get("may7_gift_claimed")),
            hero_day_key=str(raw_progression.get("hero_day_key") or ""),
            hero_enter_counts={
                int(key): max(0, int(value))
                for key, value in (raw_progression.get("hero_enter_counts") or {}).items()
            },
            everyday_gift_last_claim_date=str(
                raw_progression.get("everyday_gift_last_claim_date") or ""
            ),
            everyday_gift_accumulate_days=max(
                0,
                min(7, int(raw_progression.get("everyday_gift_accumulate_days") or 0)),
            ),
            meditation_experience_remainder=max(
                0,
                min(59, int(raw_progression.get("meditation_experience_remainder") or 0)),
            ),
            meditation_chakra_remainder=max(
                0,
                min(59, int(raw_progression.get("meditation_chakra_remainder") or 0)),
            ),
            exchange_counts={
                str(key): max(0, int(value or 0))
                for key, value in (raw_progression.get("exchange_counts") or {}).items()
            },
            mystery_shop_refresh_at=max(
                0, int(raw_progression.get("mystery_shop_refresh_at") or 0)
            ),
            mystery_shop_item_ids=[
                int(value)
                for value in (raw_progression.get("mystery_shop_item_ids") or [])
                if int(value or 0) > 0
            ][:5],
            mystery_shop_bought_ids=[
                int(value)
                for value in (raw_progression.get("mystery_shop_bought_ids") or [])
                if int(value or 0) > 0
            ][:5],
            trial_active=bool(raw_progression.get("trial_active")),
            trial_kills=max(0, int(raw_progression.get("trial_kills") or 0)),
            trial_best=max(0, int(raw_progression.get("trial_best") or 0)),
            trial_return_map=int(raw_progression.get("trial_return_map") or DEFAULT_MAP_ID),
            biguan_seconds=max(0, int(raw_progression.get("biguan_seconds") or 0)),
            biguan_updated_at=max(
                0,
                int(
                    raw_progression["biguan_updated_at"]
                    if "biguan_updated_at" in raw_progression
                    else time.time()
                ),
            ),
            xiuxing_day_key=str(raw_progression.get("xiuxing_day_key") or ""),
            xiuxing_index=max(
                0, min(10, int(raw_progression.get("xiuxing_index") or 0))
            ),
            xiuxing_cooldown_until=max(
                0, int(raw_progression.get("xiuxing_cooldown_until") or 0)
            ),
            xiuxing_problem_id=max(
                0, int(raw_progression.get("xiuxing_problem_id") or 0)
            ),
            xiuxing_xianfa_index=max(
                0,
                min(10, int(raw_progression.get("xiuxing_xianfa_index") or 0)),
            ),
            xiuxing_yueli_index=max(
                0,
                min(3, int(raw_progression.get("xiuxing_yueli_index") or 0)),
            ),
            active_achievement_title=str(
                raw_progression.get("active_achievement_title") or ""
            ),
            family_joined=bool(raw_progression.get("family_joined")),
            family_contribution=max(
                0, int(raw_progression.get("family_contribution") or 0)
            ),
            family_weekly_contribution=max(
                0, int(raw_progression.get("family_weekly_contribution") or 0)
            ),
            family_fund=max(0, int(raw_progression.get("family_fund") or 0)),
            family_flag_level=max(
                1, int(raw_progression.get("family_flag_level") or 1)
            ),
            family_flag_name=str(
                raw_progression.get("family_flag_name") or "木叶旗帜"
            )[:12],
            family_flag_style=max(
                1000, int(raw_progression.get("family_flag_style") or 1000)
            ),
            family_boss_time_indices=sorted(
                {
                    int(value)
                    for value in (raw_progression.get("family_boss_time_indices") or [])
                    if 0 <= int(value) <= 6
                }
            )[:2],
            family_boss_set_count=max(
                0, int(raw_progression.get("family_boss_set_count") or 0)
            ),
            family_boss_week_key=str(
                raw_progression.get("family_boss_week_key") or ""
            ),
            family_quest_day_key=str(
                raw_progression.get("family_quest_day_key") or ""
            ),
            family_quest_count=max(
                0, min(5, int(raw_progression.get("family_quest_count") or 0))
            ),
            mai_shared_exp=max(0, int(raw_progression.get("mai_shared_exp") or 0)),
            mai_shared_exp_count=max(
                0,
                int(raw_progression.get("mai_shared_exp_count") or 0),
            ),
            activity_day_key=str(
                raw_progression.get("activity_day_key") or ""
            ),
            activity_counts=(
                [
                    max(0, int(value or 0))
                    for value in (raw_progression.get("activity_counts") or [])
                ][:15]
                + [0] * 15
            )[:15],
            activity_score=max(
                0, min(150, int(raw_progression.get("activity_score") or 0))
            ),
            activity_claimed_level=max(
                -1,
                min(7, int(raw_progression.get("activity_claimed_level", -1))),
            ),
            activity_online_seconds=max(
                0, int(raw_progression.get("activity_online_seconds") or 0)
            ),
            activity_online_updated_at=max(
                1,
                int(raw_progression.get("activity_online_updated_at") or time.time()),
            ),
            world_boss_damage=max(
                0, int(raw_progression.get("world_boss_damage") or 0)
            ),
            world_boss_claimed_levels=sorted(
                {
                    int(value)
                    for value in (
                        raw_progression.get("world_boss_claimed_levels") or []
                    )
                    if 0 <= int(value) < len(CAPTURED_WORLD_BOSS_DAMAGE_REWARDS)
                }
            ),
            world_boss_kills=max(
                0, int(raw_progression.get("world_boss_kills") or 0)
            ),
            world_boss_kill_reward_claimed=bool(
                raw_progression.get("world_boss_kill_reward_claimed")
            ),
            world_boss_round_key=str(
                raw_progression.get("world_boss_round_key") or ""
            ),
            artifact_war_wins=max(
                0, int(raw_progression.get("artifact_war_wins") or 0)
            ),
            war_battle_kills_total=max(
                0, int(raw_progression.get("war_battle_kills_total") or 0)
            ),
            war_battle_wins=max(
                0, int(raw_progression.get("war_battle_wins") or 0)
            ),
            war_3v3_week_key=str(raw_progression.get("war_3v3_week_key") or ""),
            war_3v3_points_weekly=max(
                0, int(raw_progression.get("war_3v3_points_weekly") or 0)
            ),
            war_3v3_wins=max(
                0, int(raw_progression.get("war_3v3_wins") or 0)
            ),
            chunin_wins=max(0, int(raw_progression.get("chunin_wins") or 0)),
            chunin_losses=max(0, int(raw_progression.get("chunin_losses") or 0)),
            spirit_items=(
                # 2026-10-23 新档灌测试补给（用户令：背包里放适量供测试的意志道具）。
                # 判据用 raw（存档原文）而不是归一化后的列表 ⇒ 老档有件就不灌、只补不降。
                _spirit_test_supply()
                if SPIRIT_TEST_SUPPLY and not raw_progression.get("spirit_items")
                else [
                    SpiritState(
                        item_id=max(1, int(value.get("item_id") or 1)),
                        color=max(1, min(8, int(value.get("color") or 1))),
                        slot=int(value.get("slot") or 0),
                        experience=max(0, int(value.get("experience") or 0)),
                        level=max(1, min(20, int(value.get("level") or 1))),
                    )
                    for value in (raw_progression.get("spirit_items") or [])
                    if isinstance(value, dict) and int(value.get("slot") or 0) != 0
                ]
            ),
            spirit_panel_items=(
                list(SPIRIT_TEST_PANEL)
                if SPIRIT_TEST_SUPPLY and not raw_progression.get("spirit_items")
                else [
                    int(value)
                    for value in (raw_progression.get("spirit_panel_items") or [])
                    if int(value or 0) > 0
                ][:20]
            ),
            spirit_panel_obtained_at=[
                max(0, int(value or 0))
                for value in (
                    raw_progression.get("spirit_panel_obtained_at") or []
                )
            ][:20],
            spirit_pack_limit=max(
                5, min(30, int(raw_progression.get("spirit_pack_limit") or 5))
            ),
            spirit_npc_status=(
                [
                    max(0, min(2, int(value or 0)))
                    for value in (
                        raw_progression.get("spirit_npc_status")
                        or [1, 0, 0, 0, 0]
                    )
                ][:5]
                + [0] * 5
            )[:5],
            spirit_special_count=max(
                0, min(20, int(raw_progression.get("spirit_special_count") or 0))
            ),
        )
        if len(progression.spirit_panel_obtained_at) > len(
            progression.spirit_panel_items
        ):
            progression.spirit_panel_obtained_at = (
                progression.spirit_panel_obtained_at[
                    : len(progression.spirit_panel_items)
                ]
            )
        elif len(progression.spirit_panel_obtained_at) < len(
            progression.spirit_panel_items
        ):
            progression.spirit_panel_obtained_at.extend(
                [int(time.time())]
                * (
                    len(progression.spirit_panel_items)
                    - len(progression.spirit_panel_obtained_at)
                )
            )
        if not any(progression.spirit_npc_status):
            progression.spirit_npc_status[0] = 1
        if save_version < op(SaveVersion.SHARINGAN_AND_LINGQI):
            # Older builds exposed a full bar without ever consuming spirit items.
            # Start the current stage at zero now that progress is authoritative.
            progression.stage_progress["写轮眼"] = 0
            progression.stage_progress["写轮眼:祝福"] = 0
            for item in inventory.values():
                if item.item_id // 1_000_000 == 20 and item.plus_attributes == [
                    [op(EquipmentAttribute.ATTACK), 600]
                ]:
                    item.plus_attributes = []
        if save_version < op(SaveVersion.UNIFIED_GROWTH_ATTRIBUTES):
            cls._rollback_legacy_cultivation_deltas(character, progression)
        quest_data = {"state": int(QuestState.NOT_STARTED), "kills": 0}
        quest_data.update(payload.get("quest") or {})
        original_quests: dict[int, OriginalQuestProgress] = {}
        for raw_quest_id, raw_progress in (payload.get("original_quests") or {}).items():
            quest_id = int(raw_quest_id)
            progress_data = dict(raw_progress) if isinstance(raw_progress, dict) else {}
            progress_data["progress"] = {
                str(key): int(value)
                for key, value in (progress_data.get("progress") or {}).items()
            }
            progress_data["difficulty_level"] = max(
                1, min(5, int(progress_data.get("difficulty_level") or 5))
            )
            progress_data["rich_degree"] = max(
                1, min(10, int(progress_data.get("rich_degree") or 1))
            )
            progress_data["refresh_available_at"] = max(
                0, int(progress_data.get("refresh_available_at") or 0)
            )
            original_quests[quest_id] = OriginalQuestProgress(**progress_data)
        keymap = {
            int(raw_key): KeyBindingState(**raw_binding)
            for raw_key, raw_binding in (payload.get("keymap") or {}).items()
            if isinstance(raw_binding, dict)
        }
        if save_version < op(SaveVersion.DEFAULT_SHORTCUTS) and not keymap:
            keymap = default_keymap()
        character_config = default_character_config()
        raw_character_config = payload.get("character_config")
        if isinstance(raw_character_config, dict):
            character_config.update(
                {
                    str(key): value
                    for key, value in raw_character_config.items()
                    if isinstance(value, (bool, int, float, str))
                }
            )
        for threshold_name, default_value in (
            ("auotReplyHpValue", 70),
            ("auotReplyMpValue", 50),
        ):
            try:
                threshold_value = int(float(character_config.get(threshold_name, default_value)))
            except (TypeError, ValueError):
                threshold_value = default_value
            character_config[threshold_name] = max(1, min(99, threshold_value))
        loaded_money = (
            max(10_000_000, int(payload.get("money") or 0))
            if save_version < op(SaveVersion.EQUIPMENT_FORGE_AND_PET_ADVANCE)
            else int(payload.get("money") or 0)
        )
        if save_version < op(SaveVersion.PET_SOUL_FUSION):
            # Give old local saves enough gold for one original 30-million fusion attempt.
            loaded_money = max(SINGLE_PLAYER_STARTING_MONEY, loaded_money)
        # Older local saves exposed every balance through the copper field. Preserve copper
        # exactly, but seed separate offline-only balances so spending one currency cannot
        # silently change another.
        bound_money = max(0, int(payload.get("bound_money") or 0))
        cash_money = max(0, int(payload.get("cash_money") or 0))
        coupon_money = max(0, int(payload.get("coupon_money") or 0))
        if save_version < op(SaveVersion.MULTI_CURRENCY_AND_LOOT):
            cash_money = max(cash_money, 10_000)
            coupon_money = max(coupon_money, 10_000)
        fudai_transaction = _load_fudai_transaction(payload.get("fudai_transaction"))
        baoxiang_transaction = _load_fudai_transaction(payload.get("baoxiang_transaction"))
        # 更早的存档只有一个 `fudai_transaction` 槽，两类交易混着放；按 `mode` 搬回各自的槽。
        if (
            baoxiang_transaction is None
            and fudai_transaction is not None
            and fudai_transaction.mode == "treasure"
        ):
            baoxiang_transaction = fudai_transaction
            fudai_transaction = None
        pending_mai_explosion = None
        raw_mai_explosion = payload.get("pending_mai_explosion")
        if isinstance(raw_mai_explosion, dict):
            try:
                candidate = PersistedMaiExplosion(
                    due_at=float(raw_mai_explosion.get("due_at") or 0),
                    list_id=int(raw_mai_explosion.get("list_id") or 0),
                    mai_id=int(raw_mai_explosion.get("mai_id") or 0),
                    point_id=int(raw_mai_explosion.get("point_id") or 0),
                    point_count=max(0, int(raw_mai_explosion.get("point_count") or 0)),
                    succeeded=bool(raw_mai_explosion.get("succeeded")),
                    last_point=bool(raw_mai_explosion.get("last_point")),
                    map_id=int(raw_mai_explosion.get("map_id") or character.map_id),
                    x=int(raw_mai_explosion.get("x") or 0),
                    y=int(raw_mai_explosion.get("y") or 0),
                )
                if (
                    candidate.due_at > 0
                    and 0 <= candidate.list_id <= GAME_DATA_CATALOG.mai_max_list_id()
                ):
                    pending_mai_explosion = candidate
            except (TypeError, ValueError):
                pending_mai_explosion = None
        card_submissions: dict[str, dict[int, int]] = {}
        for raw_node_key, raw_counts in (payload.get("card_submissions") or {}).items():
            if not isinstance(raw_counts, dict):
                continue
            node_key = str(raw_node_key)
            card_submissions[node_key] = {
                int(item_id): max(0, int(count or 0))
                for item_id, count in raw_counts.items()
                if str(item_id).isdigit()
            }
        card_claimed_nodes = sorted(
            {
                str(node_key)
                for node_key in (payload.get("card_claimed_nodes") or [])
                if isinstance(node_key, (str, int))
            }
        )
        transform_card_collection = sorted(
            {
                int(item_id)
                for item_id in (payload.get("transform_card_collection") or [])
                if str(item_id).isdigit() and int(item_id) > 0
            }
        )
        transform_card_storage: dict[int, InventoryItem] = {}
        for raw_item_id, raw_item in (payload.get("transform_card_storage") or {}).items():
            if not isinstance(raw_item, dict):
                continue
            try:
                item_id = int(raw_item_id)
                item_data = dict(raw_item)
                item_data["item_id"] = item_id
                item_data["slot"] = 0
                item_data["quantity"] = _safe_item_quantity(
                    item_id, item_data.get("quantity", 1) or 0, default=1
                )
                transform_card_storage[item_id] = InventoryItem(**item_data)
            except (TypeError, ValueError):
                continue
        charm_claimed_reward_ids = sorted(
            {
                int(value)
                for value in (payload.get("charm_claimed_reward_ids") or [])
                if int(value) in {1, 2, 3}
            }
        )
        valid_charm_color_ids = set(range(101, 121))
        charm_name_color_reward_id = int(
            payload.get("charm_name_color_reward_id") or 0
        )
        charm_text_color_reward_id = int(
            payload.get("charm_text_color_reward_id") or 0
        )
        if charm_name_color_reward_id not in valid_charm_color_ids:
            charm_name_color_reward_id = 0
        if charm_text_color_reward_id not in valid_charm_color_ids:
            charm_text_color_reward_id = 0
        shown_tutorials = sorted(
            {
                str(tutorial)
                for tutorial in (payload.get("shown_tutorials") or [])
                if isinstance(tutorial, (str, int))
            }
        )
        raw_second_level = payload.get("second_level_password")
        second_level_password = SecondLevelPasswordState()
        if isinstance(raw_second_level, dict):
            second_level_password = SecondLevelPasswordState(
                password_hash=str(raw_second_level.get("password_hash") or ""),
                contact_configured=bool(
                    raw_second_level.get("contact_configured")
                ),
                question1=str(raw_second_level.get("question1") or "")[:80],
                answer1_hash=str(raw_second_level.get("answer1_hash") or ""),
                question2=str(raw_second_level.get("question2") or "")[:80],
                answer2_hash=str(raw_second_level.get("answer2_hash") or ""),
                questions_confirmed=bool(
                    raw_second_level.get("questions_confirmed")
                ),
                update_attempts_remaining=max(
                    0,
                    min(
                        SECOND_LEVEL_PASSWORD_ATTEMPTS,
                        int(
                            raw_second_level.get("update_attempts_remaining")
                            if raw_second_level.get("update_attempts_remaining")
                            is not None
                            else SECOND_LEVEL_PASSWORD_ATTEMPTS
                        ),
                    ),
                ),
                delete_attempts_remaining=max(
                    0,
                    min(
                        SECOND_LEVEL_PASSWORD_ATTEMPTS,
                        int(
                            raw_second_level.get("delete_attempts_remaining")
                            if raw_second_level.get("delete_attempts_remaining")
                            is not None
                            else SECOND_LEVEL_PASSWORD_ATTEMPTS
                        ),
                    ),
                ),
            )
        return cls(
            version=SAVE_VERSION,
            character=character,
            inventory=inventory,
            storage=storage,
            bag_capacity=page_aligned_capacity(
                max(
                    DEFAULT_BAG_CAPACITY,
                    min(MAX_BAG_CAPACITY, int(payload.get("bag_capacity") or DEFAULT_BAG_CAPACITY)),
                    max((slot for slot in inventory if slot > 0), default=0),
                ),
                BAG_PAGE_SIZE,
                minimum=DEFAULT_BAG_CAPACITY,
                maximum=MAX_BAG_CAPACITY,
            ),
            storage_capacity=max(
                DEFAULT_STORAGE_CAPACITY,
                min(
                    MAX_STORAGE_CAPACITY,
                    int(payload.get("storage_capacity") or DEFAULT_STORAGE_CAPACITY),
                ),
                max((slot for slot in storage if slot > 0), default=0),
            ),
            pet_capacity=max(
                DEFAULT_PET_CAPACITY,
                min(MAX_PET_CAPACITY, int(payload.get("pet_capacity") or DEFAULT_PET_CAPACITY)),
                min(MAX_PET_CAPACITY, len(pets)),
            ),
            skills=skills,
            pets=pets,
            progression=progression,
            quest=QuestProgress(**quest_data),
            original_quests=original_quests,
            keymap=keymap,
            character_config=character_config,
            second_level_password=second_level_password,
            money=loaded_money,
            bound_money=bound_money,
            cash_money=cash_money,
            coupon_money=coupon_money,
            pending_money_sell_reports=[
                {
                    "is_jingbi": bool(value.get("is_jingbi", False)),
                    "quantity": max(0, int(value.get("quantity", 0))),
                    "value": max(0, int(value.get("value", 0))),
                    "succ": bool(value.get("succ", True)),
                }
                for value in (payload.get("pending_money_sell_reports") or [])
                if isinstance(value, dict)
            ][-20:],
            # Premium-currency balance is not a recharge record. Older saves
            # without this field therefore start at zero instead of inheriting
            # whatever balance happened to be in the account.
            recharge_total=max(0, int(payload.get("recharge_total") or 0)),
            first_charge_claimed=bool(payload.get("first_charge_claimed")),
            activity_boss_kills=max(0, int(payload.get("activity_boss_kills") or 0)),
            limited_recharge_total_claims=sorted(
                {
                    int(value)
                    for value in (payload.get("limited_recharge_total_claims") or [])
                    if 0 <= int(value) < 9
                }
            ),
            limited_recharge_each_claims=sorted(
                {
                    int(value)
                    for value in (payload.get("limited_recharge_each_claims") or [])
                    if 0 <= int(value) < 4
                }
            ),
            new_server_claimed_ids=sorted(
                {
                    int(value)
                    for value in (payload.get("new_server_claimed_ids") or [])
                    if int(value) in {6_000_057, 6_000_058}
                }
            ),
            storage_money=max(0, int(payload.get("storage_money") or 0)),
            vip_item_id=max(0, int(payload.get("vip_item_id") or 0)),
            vip_expires_at=max(0, int(payload.get("vip_expires_at") or 0)),
            vip_sweep_pending=cls._sanitize_vip_sweep_pending(
                payload.get("vip_sweep_pending")
            ),
            vip_pve_sweep_week_key=str(
                payload.get("vip_pve_sweep_week_key") or ""
            )[:16],
            active_item_effects={
                int(item_id): max(0, int(expires_at or 0))
                for item_id, expires_at in (payload.get("active_item_effects") or {}).items()
                if str(item_id).isdigit()
            },
            auto_consume_effects={
                int(item_id): {
                    "remaining": max(0, int(effect.get("remaining") or 0)),
                    "total": max(
                        max(0, int(effect.get("remaining") or 0)),
                        int(effect.get("total") or 0),
                    ),
                }
                for item_id, effect in (payload.get("auto_consume_effects") or {}).items()
                if str(item_id).isdigit()
                and isinstance(effect, dict)
                and int(effect.get("remaining") or 0) > 0
            },
            item_cooldowns={
                int(item_id): max(0, int(expires_at or 0))
                for item_id, expires_at in (payload.get("item_cooldowns") or {}).items()
                if str(item_id).lstrip("-").isdigit()
            },
            skill_cooldowns={
                int(skill_id): max(0, int(expires_at or 0))
                for skill_id, expires_at in (payload.get("skill_cooldowns") or {}).items()
                if str(skill_id).isdigit()
            },
            pvp_mode=max(1, min(4, int(payload.get("pvp_mode") or 1))),
            yata_resistance_element=(
                int(payload.get("yata_resistance_element") or 2)
                if int(payload.get("yata_resistance_element") or 2)
                in YATA_RESISTANCE_NAMES
                else 2
            ),
            active_skill_buffs={
                int(buff_type): dict(buff)
                for buff_type, buff in (payload.get("active_skill_buffs") or {}).items()
                if str(buff_type).isdigit() and isinstance(buff, dict)
            },
            fudai_transaction=fudai_transaction,
            baoxiang_transaction=baoxiang_transaction,
            pending_mai_explosion=pending_mai_explosion,
            card_submissions=card_submissions,
            card_claimed_nodes=card_claimed_nodes,
            transform_card_collection=transform_card_collection,
            transform_card_storage=transform_card_storage,
            charm_claimed_reward_ids=charm_claimed_reward_ids,
            charm_name_color_reward_id=charm_name_color_reward_id,
            charm_text_color_reward_id=charm_text_color_reward_id,
            shown_tutorials=shown_tutorials,
            gm_notifications=cls._sanitize_gm_notifications(
                payload.get("gm_notifications")
            ),
            ring_daily_day_key=str(payload.get("ring_daily_day_key") or ""),
            ring_daily_count=max(0, min(20, int(payload.get("ring_daily_count") or 0))),
            ring_week_key=str(payload.get("ring_week_key") or ""),
            ring_weekly_count=max(0, min(100, int(payload.get("ring_weekly_count") or 0))),
            ring_active_mode=(
                str(payload.get("ring_active_mode") or "")
                if str(payload.get("ring_active_mode") or "") in {"daily", "weekly"}
                else ""
            ),
            ring_quest_modes={
                int(quest_id): str(mode)
                for quest_id, mode in (payload.get("ring_quest_modes") or {}).items()
                if str(quest_id).isdigit()
                and 8003 <= int(quest_id) <= 8022
                and str(mode) in {"daily", "weekly"}
            },
        )

    @staticmethod
    def _sanitize_vip_sweep_pending(raw_pending: Any) -> list[dict[str, Any]]:
        """Keep only unclaimed, GameData-valid elite-sweep rewards from a save."""
        if not isinstance(raw_pending, list):
            return []
        pending: list[dict[str, Any]] = []
        seen_reward_ids: set[int] = set()
        for raw_reward in raw_pending[-100:]:
            if not isinstance(raw_reward, dict):
                continue
            try:
                reward_id = int(raw_reward.get("rewardId") or 0)
                copy_id = int(raw_reward.get("copyId") or 0)
                gold_reward = max(0, int(raw_reward.get("goldReward") or 0))
            except (TypeError, ValueError):
                continue
            if (
                reward_id <= 0
                or reward_id > 2_147_483_647
                or reward_id in seen_reward_ids
                or copy_id <= 0
                or not bool(raw_reward.get("canClaim", True))
            ):
                continue
            items: list[dict[str, Any]] = []
            for raw_item in raw_reward.get("items") or []:
                if not isinstance(raw_item, dict):
                    continue
                try:
                    item_id = int(raw_item.get("itemId") or 0)
                    count = max(1, min(9_999, int(raw_item.get("count") or 1)))
                    aptitude = max(
                        1,
                        min(5, int(raw_item.get("aptitude") or 2)),
                    )
                except (TypeError, ValueError):
                    continue
                if GAME_DATA_CATALOG.get_item_definition(item_id) is None:
                    continue
                items.append(
                    {
                        "itemId": item_id,
                        "count": count,
                        "aptitude": aptitude,
                        "canTrade": bool(raw_item.get("canTrade", True)),
                    }
                )
                if len(items) >= 15:
                    break
            seen_reward_ids.add(reward_id)
            pending.append(
                {
                    "chapterName": str(
                        raw_reward.get("chapterName") or "精英副本"
                    )[:80],
                    "items": items,
                    "goldReward": gold_reward,
                    "rewardId": reward_id,
                    "copyId": copy_id,
                    "canClaim": True,
                }
            )
        return pending

    @staticmethod
    def _sanitize_gm_notifications(raw_notifications: Any) -> list[dict[str, Any]]:
        """Keep a bounded, display-only history of GM grants and adjustments."""
        if not isinstance(raw_notifications, list):
            return []
        notifications: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for raw_notification in raw_notifications[-100:]:
            if not isinstance(raw_notification, dict):
                continue
            notification_id = str(raw_notification.get("id") or "").strip()[:80]
            if not notification_id or notification_id in seen_ids:
                continue
            seen_ids.add(notification_id)
            notifications.append(
                {
                    "id": notification_id,
                    "kind": str(raw_notification.get("kind") or "notice")[:24],
                    "title": str(raw_notification.get("title") or "GM通知")[:80],
                    "body": str(raw_notification.get("body") or "")[:500],
                    "createdAt": max(
                        0, int(raw_notification.get("createdAt") or 0)
                    ),
                    "readAt": max(0, int(raw_notification.get("readAt") or 0)),
                }
            )
        return notifications

    @staticmethod
    def _migrate_starter_items(inventory: dict[int, InventoryItem]) -> None:
        """Replace the incompatible mock weapon and add the books needed by the skill window."""
        for item in inventory.values():
            if item.item_id == 1_010_042:
                item.item_id = int(ItemId.STARTER_GLOVES)
        next_unique_id = max((item.unique_id for item in inventory.values()), default=0) + 1
        for item_id in (
            ItemId.RAIKIRI_BOOK,
            ItemId.LIGHTNING_BALL_BOOK,
            ItemId.CHIDORI_STREAM_BOOK,
        ):
            if any(item.item_id == int(item_id) for item in inventory.values()):
                continue
            slot = next(slot for slot in range(1, 97) if slot not in inventory)
            inventory[slot] = InventoryItem(
                item_id=int(item_id),
                slot=slot,
                unique_id=next_unique_id,
            )
            next_unique_id += 1

    @staticmethod
    def _rollback_legacy_cultivation_deltas(
        character: CharacterState,
        progression: OfflineProgressionState,
    ) -> None:
        """Remove old stage-up mutations before bonuses become derived from saved stages."""
        systems = (
            ("结印", "JieYin", 12),
            ("柔拳", "RouQuan", 8),
            (
                "写轮眼",
                "XieLunYan",
                GAME_DATA_CATALOG.cultivation_max_stage("XieLunYan"),
            ),
            ("轮眼", "LunHuiYan", 8),
        )
        for state_key, config_name, maximum_stage in systems:
            stage = min(max(1, progression.stages.get(state_key, 1)), maximum_stage)
            if stage <= 1:
                continue
            first = cultivation_attributes_from_catalog(config_name, 1)
            current = cultivation_attributes_from_catalog(config_name, stage)
            for attribute_name, current_value in current.items():
                delta = max(0, current_value - first.get(attribute_name, 0))
                if attribute_name == CultivationAttribute.MAX_HP.value:
                    character.max_hp = max(1, character.max_hp - delta)
                    character.hp = min(character.hp, character.max_hp)
                elif attribute_name == CultivationAttribute.MAX_MP.value:
                    character.max_mp = max(1, character.max_mp - delta)
                    character.mp = min(character.mp, character.max_mp)
                elif attribute_name == CultivationAttribute.ATTACK.value:
                    character.ap_atk = max(1, character.ap_atk - delta)
                elif attribute_name == CultivationAttribute.DEFENCE.value:
                    character.ap_def = max(1, character.ap_def - delta)

    def normalize_item_quantities(self) -> bool:
        """Clamp every persisted item before JSON or native packet serialization."""
        changed = False
        containers = (
            self.inventory,
            self.storage,
            self.transform_card_storage,
        )
        for container in containers:
            for item in container.values():
                if not isinstance(item, InventoryItem):
                    continue
                safe_quantity = _safe_item_quantity(item.item_id, item.quantity)
                if item.quantity != safe_quantity:
                    item.quantity = safe_quantity
                    changed = True
        return changed

    def to_dict(self) -> dict[str, Any]:
        """Convert the game state to a stable JSON-compatible structure."""
        return {
            "version": self.version,
            "character": asdict(self.character),
            "inventory": {str(slot): asdict(item) for slot, item in sorted(self.inventory.items())},
            "storage": {str(slot): asdict(item) for slot, item in sorted(self.storage.items())},
            "bag_capacity": self.bag_capacity,
            "storage_capacity": self.storage_capacity,
            "pet_capacity": self.pet_capacity,
            "skills": {str(skill_id): asdict(skill) for skill_id, skill in sorted(self.skills.items())},
            "pets": {str(unique_id): asdict(pet) for unique_id, pet in sorted(self.pets.items())},
            "progression": asdict(self.progression),
            "quest": asdict(self.quest),
            "original_quests": {
                str(quest_id): asdict(progress)
                for quest_id, progress in sorted(self.original_quests.items())
            },
            "keymap": {str(key): asdict(binding) for key, binding in sorted(self.keymap.items())},
            "character_config": self.character_config,
            "second_level_password": asdict(self.second_level_password),
            "money": self.money,
            "bound_money": self.bound_money,
            "cash_money": self.cash_money,
            "coupon_money": self.coupon_money,
            "recharge_total": self.recharge_total,
            "first_charge_claimed": self.first_charge_claimed,
            "activity_boss_kills": self.activity_boss_kills,
            "limited_recharge_total_claims": self.limited_recharge_total_claims,
            "limited_recharge_each_claims": self.limited_recharge_each_claims,
            "new_server_claimed_ids": self.new_server_claimed_ids,
            "storage_money": self.storage_money,
            "vip_item_id": self.vip_item_id,
            "vip_expires_at": self.vip_expires_at,
            "vip_sweep_pending": self._sanitize_vip_sweep_pending(
                self.vip_sweep_pending
            ),
            "vip_pve_sweep_week_key": self.vip_pve_sweep_week_key,
            "active_item_effects": {
                str(item_id): expires_at
                for item_id, expires_at in sorted(self.active_item_effects.items())
            },
            "auto_consume_effects": {
                str(item_id): {
                    "remaining": max(0, int(effect.get("remaining") or 0)),
                    "total": max(
                        max(0, int(effect.get("remaining") or 0)),
                        int(effect.get("total") or 0),
                    ),
                }
                for item_id, effect in sorted(self.auto_consume_effects.items())
                if int(effect.get("remaining") or 0) > 0
            },
            "item_cooldowns": {
                str(item_id): expires_at
                for item_id, expires_at in sorted(self.item_cooldowns.items())
            },
            "skill_cooldowns": {
                str(skill_id): expires_at
                for skill_id, expires_at in sorted(self.skill_cooldowns.items())
            },
            "pvp_mode": max(1, min(4, int(self.pvp_mode or 1))),
            "yata_resistance_element": self.yata_resistance_element,
            "active_skill_buffs": {
                str(buff_type): dict(buff)
                for buff_type, buff in sorted(self.active_skill_buffs.items())
            },
            "fudai_transaction": (
                asdict(self.fudai_transaction) if self.fudai_transaction is not None else None
            ),
            "baoxiang_transaction": (
                asdict(self.baoxiang_transaction)
                if self.baoxiang_transaction is not None
                else None
            ),
            "pending_mai_explosion": (
                asdict(self.pending_mai_explosion)
                if self.pending_mai_explosion is not None
                else None
            ),
            "card_submissions": {
                node_key: {
                    str(item_id): count
                    for item_id, count in sorted(counts.items())
                }
                for node_key, counts in sorted(self.card_submissions.items())
            },
            "card_claimed_nodes": sorted(self.card_claimed_nodes),
            "transform_card_collection": sorted(self.transform_card_collection),
            "transform_card_storage": {
                str(item_id): asdict(item)
                for item_id, item in sorted(self.transform_card_storage.items())
            },
            "charm_claimed_reward_ids": sorted(self.charm_claimed_reward_ids),
            "charm_name_color_reward_id": self.charm_name_color_reward_id,
            "charm_text_color_reward_id": self.charm_text_color_reward_id,
            "shown_tutorials": sorted(self.shown_tutorials),
            "gm_notifications": self._sanitize_gm_notifications(
                self.gm_notifications
            ),
            "ring_daily_day_key": self.ring_daily_day_key,
            "ring_daily_count": self.ring_daily_count,
            "ring_week_key": self.ring_week_key,
            "ring_weekly_count": self.ring_weekly_count,
            "ring_active_mode": self.ring_active_mode,
            "ring_quest_modes": {
                str(quest_id): mode
                for quest_id, mode in sorted(self.ring_quest_modes.items())
                if mode in {"daily", "weekly"}
            },
        }


@dataclass
class ShadowCloneState:
    """One transient, server-authored shadow clone owned by a real session."""

    actor_id: int
    skill_id: int
    x: int
    y: int
    foothold: int
    max_hp: int
    hp: int
    attack: int
    defence: int
    critical: int
    evasion: int
    dexterity: int
    attack_speed: int
    walk_speed: int
    expires_at: float
    next_action_at: float
    next_move_at: float = 0.0
    facing_right: bool = True
    skill_cursor: int = 0
    moving: bool = False
    attack_animation_until: float = 0.0


@dataclass
class FlyingRaijinMarkState:
    """Session-only Flying Raijin return point; never persisted across reconnects."""

    map_id: int
    line_id: int
    copy_instance_id: int
    x: int
    y: int
    foothold: int
    expires_at: float


@dataclass
class PendingMaiExplosion:
    """One validated Eight Gates point waiting for the original countdown to finish."""

    due_at: float
    list_id: int
    mai_id: int
    point_id: int
    point_count: int
    succeeded: bool
    last_point: bool
    map_id: int
    x: int
    y: int


@dataclass(frozen=True)
class PlayerHitResult:
    """One server-owned monster hit and the flags consumed by AttackInfo."""

    monster: MonsterState
    damage: int
    critical: bool


@dataclass(frozen=True)
class PendingMonsterHitClaim:
    """One cast-time monster selection retained until its impact packet arrives."""

    skill_id: int
    created_at: float
    expires_at: float
    caster_x: int
    caster_y: int
    target_x: int
    target_y: int
    cast_id: int = 0


@dataclass(frozen=True)
class PendingPveSettlement:
    """One validated player cast waiting for the runtime combat batch."""

    read_str: str
    skill_id: int
    created_at: float
    due_at: float
    cast_id: int = 0


@dataclass(frozen=True)
class PendingPvpHit:
    """One server-authorized PVP impact with cast-time lag-compensation snapshots."""

    skill_id: int
    skill_level: int
    created_at: float
    expires_at: float
    server_settle_at: float
    attacker_x: int
    attacker_y: int
    target_x: int
    target_y: int
    map_id: int
    line_id: int
    copy_instance_id: int


@dataclass(frozen=True)
class PendingMapConfirmation:
    """One short-lived native confirmation before entering a Boss room."""

    request_id: int
    source_map_id: int
    target_map_id: int
    entry_portal_id: str | None
    exact_position: tuple[int, int] | None
    expires_at: float
    use_paper_crane: bool = False
    target_npc_template_id: int = 0
    auto_talk: bool = False


@dataclass
class DropState:
    """Runtime state for a map item waiting to be picked up."""

    object_id: int
    item_id: int
    x: int
    y: int
    is_money: bool = False
    quantity: int = 1
    aptitude: int = 2
    inventory_item: InventoryItem | None = None
    spawned_at: float = field(default_factory=time.monotonic)
    touch_up: bool = False
    owner_character_id: int | None = None
    drop_mode: int = 0
    foothold: int = 0
    persistent: bool = False
    can_trade: bool = True
    scheduled_event_key: str = ""
    owner_release_at: float = 0.0
    lifetime_seconds: float = 0.0


@dataclass
class ChestState:
    """One server-owned treasure chest inside an isolated hidden copy."""

    object_id: int
    type_id: int
    x: int
    y: int
    open: bool = False
    rewards: list[InventoryItem] = field(default_factory=list)


@dataclass
class ArenaOpponentSnapshot:
    """Persisted-character projection and transient arena actor state."""

    character_id: int
    name: str
    job: int
    gender: int
    face: int
    hair: int
    level: int
    rank: int
    attack: int
    defence: int
    dexterity: int
    critical: int
    attack_speed: int
    walk_speed: int
    max_hp: int
    hp: int
    save_path: Path
    in_battle: bool = False
    x: int = 1450
    y: int = 862
    skills: tuple[tuple[int, int], ...] = ()
    skin_color: int = 0
    ling_face: int = 0
    ling_color: int = 0
    equipped_look: tuple[tuple[int, int], ...] = ()
    shenqi_ids: tuple[int, ...] = ()


class InventoryCapacityError(RuntimeError):
    """Raised when an atomic inventory operation has no legal positive bag slot."""


class SinglePlayerStore:
    """Thread-safe JSON persistence using a temporary file and atomic replacement."""

    def __init__(self, path: Path = SAVE_PATH):
        """Load the local save or create a first-run state."""
        self.path = path.resolve()
        self.skill_cooldown_path = self.path.with_name(
            self.path.name + ".skill-cooldowns.json"
        )
        self.lock = _save_path_lock(self.path)
        self._background_lock = threading.Lock()
        self._generation_lock = threading.Lock()
        self._save_generation = 0
        self._last_written_generation = 0
        self._save_requested = False
        self._save_worker: threading.Thread | None = None
        self._cooldown_save_requested = False
        self._cooldown_save_worker: threading.Thread | None = None
        with self.lock:
            self.state = self._load()
            self._load_skill_cooldowns()

    def _load_skill_cooldowns(self) -> None:
        """Overlay the small cast journal so reconnects cannot erase cooldowns."""
        if not self.skill_cooldown_path.exists():
            return
        try:
            with self.skill_cooldown_path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            raw_cooldowns = payload.get("skill_cooldowns") if isinstance(payload, dict) else None
            if not isinstance(raw_cooldowns, dict):
                raise ValueError("skill cooldown journal must be an object")
            now_ms = int(time.time() * 1_000)
            self.state.skill_cooldowns = {
                int(skill_id): int(expires_at)
                for skill_id, expires_at in raw_cooldowns.items()
                if str(skill_id).isdigit() and int(expires_at or 0) > now_ms
            }
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(f"[save] ignored invalid skill cooldown journal: {exc}", flush=True)

    def persist_skill_cooldowns(self) -> None:
        """Atomically persist only cooldown deadlines on the latency-sensitive cast path."""
        with self.lock:
            payload = {
                "skill_cooldowns": {
                    str(skill_id): int(expires_at)
                    for skill_id, expires_at in sorted(
                        self.state.skill_cooldowns.items()
                    )
                }
            }
        self.skill_cooldown_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.skill_cooldown_path.with_name(
            f".{self.skill_cooldown_path.name}.{os.getpid()}."
            f"{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
        )
        with _save_path_write_lock(self.skill_cooldown_path):
            try:
                with temporary_path.open("w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                    handle.flush()
                temporary_path.replace(self.skill_cooldown_path)
            finally:
                temporary_path.unlink(missing_ok=True)

    def request_cooldown_save(self) -> None:
        """Coalesce cooldown journal writes away from the combat handler."""
        with self._background_lock:
            self._cooldown_save_requested = True
            if (
                self._cooldown_save_worker is not None
                and self._cooldown_save_worker.is_alive()
            ):
                return
            self._cooldown_save_worker = threading.Thread(
                target=self._run_cooldown_save_worker,
                name=f"cooldown-save-{self.path.stem}",
                daemon=True,
            )
            self._cooldown_save_worker.start()

    def _run_cooldown_save_worker(self) -> None:
        while True:
            with self._background_lock:
                if not self._cooldown_save_requested:
                    self._cooldown_save_worker = None
                    return
                self._cooldown_save_requested = False
            try:
                self.persist_skill_cooldowns()
            except OSError as exc:
                print(f"[save] background cooldown write failed: {exc}", flush=True)

    def _load(self) -> SinglePlayerState:
        """Read the save file and fall back safely when it is absent or malformed."""
        if not self.path.exists():
            return SinglePlayerState.default()
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if not isinstance(payload, dict):
                raise ValueError("save root must be an object")
            return SinglePlayerState.from_dict(payload)
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(f"[save] ignored invalid save: {exc}", flush=True)
            return SinglePlayerState.default()

    def _snapshot_payload(self) -> tuple[dict[str, Any], int]:
        """Take one coherent state snapshot while holding the character lock briefly."""
        with self.lock:
            self.state.normalize_item_quantities()
            payload = self.state.to_dict()
            with self._generation_lock:
                self._save_generation += 1
                generation = self._save_generation
        return payload, generation

    def _write_payload(
        self,
        payload: dict[str, Any],
        generation: int,
        *,
        pretty: bool,
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.path.with_name(
            f".{self.path.name}.{os.getpid()}.{threading.get_ident()}."
            f"{secrets.token_hex(4)}.tmp"
        )
        with _save_path_write_lock(self.path):
            with self._generation_lock:
                if generation < self._last_written_generation:
                    return
            try:
                with temporary_path.open("w", encoding="utf-8") as handle:
                    json.dump(
                        payload,
                        handle,
                        ensure_ascii=False,
                        indent=2 if pretty else None,
                        separators=None if pretty else (",", ":"),
                    )
                    handle.flush()
                last_error: OSError | None = None
                for attempt in range(5):
                    try:
                        temporary_path.replace(self.path)
                        last_error = None
                        break
                    except PermissionError as exc:
                        last_error = exc
                        if attempt < 4:
                            time.sleep(0.02 * (attempt + 1))
                if last_error is not None:
                    raise last_error
                with self._generation_lock:
                    self._last_written_generation = max(
                        self._last_written_generation,
                        generation,
                    )
            finally:
                temporary_path.unlink(missing_ok=True)

    def save(self) -> None:
        """Snapshot under the state lock, then format and write outside it."""
        payload, generation = self._snapshot_payload()
        self._write_payload(payload, generation, pretty=True)

    def request_save(self) -> None:
        """Queue and coalesce a compact full save for latency-sensitive paths."""
        with self._background_lock:
            self._save_requested = True
            if self._save_worker is not None and self._save_worker.is_alive():
                return
            self._save_worker = threading.Thread(
                target=self._run_save_worker,
                name=f"character-save-{self.path.stem}",
                daemon=True,
            )
            self._save_worker.start()

    def _run_save_worker(self) -> None:
        while True:
            time.sleep(0.08)
            with self._background_lock:
                if not self._save_requested:
                    self._save_worker = None
                    return
                self._save_requested = False
            try:
                payload, generation = self._snapshot_payload()
                self._write_payload(payload, generation, pretty=False)
            except OSError as exc:
                print(f"[save] background character write failed: {exc}", flush=True)

    def flush_background_writes(self) -> None:
        """Wait for queued writes before the final disconnect save."""
        while True:
            with self._background_lock:
                workers = tuple(
                    worker
                    for worker in (self._save_worker, self._cooldown_save_worker)
                    if worker is not None and worker.is_alive()
                )
            if not workers:
                return
            for worker in workers:
                worker.join()


def build_original_object_buffer(value: Any) -> bytes:
    """Match DataUtil.writeObjectAsBuffer: little-endian size plus zlib AMF3."""
    if value is None:
        return b"\x00\x00"
    compressed = zlib.compress(encode_amf3_value(value))
    if len(compressed) > 4 * 1024:
        raise ValueError("Original object buffer exceeds 4 KiB")
    return struct.pack("<H", len(compressed)) + compressed


def _without_protocol_timestamp(read_str: str) -> str:
    """Remove a changing request timestamp so repeated unknown packets share one signature."""
    payload, separator, timestamp = read_str.rpartition(":")
    if separator and timestamp.isdigit() and len(timestamp) >= 10:
        return payload
    return read_str


def _trace_packet(direction: str, payload: str) -> None:
    """Print packet payloads only during an explicitly requested protocol trace."""
    if PACKET_TRACE_ENABLED:
        print(f"[{direction}] {payload[:160]}", flush=True)


def log_unhandled_opcode(address: tuple[str, int], opcode: int | None, read_str: str) -> None:
    """Persist a rate-limited sample of unknown operations without blocking hot packet paths."""
    signature = (opcode, _without_protocol_timestamp(read_str))
    now = time.monotonic()
    with _UNHANDLED_OPCODE_LOG_LOCK:
        last_seen = _UNHANDLED_OPCODE_LAST_SEEN.get(signature, 0.0)
        if now - last_seen < UNHANDLED_OPCODE_COOLDOWN_SECONDS:
            return
        _UNHANDLED_OPCODE_LAST_SEEN[signature] = now
        payload = {
            "time": int(time.time()),
            "remote": f"{address[0]}:{address[1]}",
            "opcode": opcode,
            "readStr": read_str,
        }
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with UNHANDLED_OPCODE_LOG.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
                )
        except OSError as exc:
            print(f"[log] unable to record opcode {opcode}: {exc}", flush=True)


# Every gameplay system, including the native collection album, must resolve
# entries from the same Nya 2.1.1 runtime catalog. The former back_GameData
# branch reintroduced obsolete cards and made the album diverge from items,
# skills, maps, and character models.
TRANSFORM_CARD_GAME_DATA_CATALOG = GAME_DATA_CATALOG


@dataclass
class ChannelTicket:
    """Short-lived authorization passed from the login socket to the game socket."""

    account_id: int
    character_id: int
    line_id: int
    expires_at: float
    native_flash_direct: bool = False
    advertise_host: str = ""


@dataclass
class PartyState:
    """Server-owned party shared by up to six concurrently connected characters."""

    party_id: int
    leader_id: int
    name: str
    member_ids: list[int] = field(default_factory=list)
    invitations: set[int] = field(default_factory=set)
    # 每个成员的展示快照：掉线后 session 没了，但队伍里还留着他（原版不掉线自动退队），
    # 状态包要靠这份快照把他发成 channelIndex=-2 的灰头像行。
    member_info: dict[int, dict] = field(default_factory=dict)


@dataclass
class TradeState:
    """Atomic two-player trade state; inventory changes happen only on final confirm."""

    first_id: int
    second_id: int
    offered_slots: dict[int, dict[int, int]] = field(default_factory=dict)
    offered_money: dict[int, int] = field(default_factory=dict)
    offered_cash_money: dict[int, int] = field(default_factory=dict)
    offered_pets: dict[int, int] = field(default_factory=dict)
    locked: set[int] = field(default_factory=set)
    confirmed: set[int] = field(default_factory=set)

    def partner_id(self, character_id: int) -> int:
        return self.second_id if character_id == self.first_id else self.first_id


@dataclass
class StallListing:
    uid: int
    bag_slot: int = 0
    quantity: int = 1
    point_price: int = 0
    cash_price: int = 0
    item_type: int = int(ItemCodecType.ITEM)
    pet_uid: int = 0
    money_is_gold: bool = False
    money_gold: int = 0
    money_cash: int = 0
    item: InventoryItem | None = None
    pet: PetState | None = None


@dataclass
class StallState:
    owner_id: int
    owner_name: str
    name: str
    listings: dict[int, StallListing] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)


@dataclass
class AuctionLot:
    """One globally persisted auction lot with its item and frozen bid escrow."""

    lot_id: int
    state: int
    seller_id: int
    seller_name: str
    highest_bidder_id: int
    highest_bidder_name: str
    min_bid: int
    current_bid: int
    increment: int
    preview_duration: int
    bid_duration: int
    preview_end_at: int
    bid_end_at: int
    item_name: str
    item_count: int
    item: InventoryItem
    deposit: int = 500


@dataclass
class MoneySellListing:
    """One globally persisted currency-consignment listing."""

    sn: int
    seller_id: int
    seller_name: str
    is_jingbi: bool
    price_index: int
    quantity: int
    value: int
    created_at: int


@dataclass
class BountyEntry:
    """One escrowed underground bounty shared by every player session."""

    bounty_id: int
    publisher_id: int
    publisher_name: str
    target_id: int
    target_name: str
    target_face: int
    gold: int
    yb: int
    required_kills: int
    expire_at: int
    created_at: int
    status: int = 1
    acceptor_id: int = 0
    acceptor_name: str = ""
    kill_count: int = 0
    winner_id: int = 0
    winner_name: str = ""
    claimed: bool = False
    publisher_deposit_yb: int = 500
    publisher_deposit_settled: bool = False
    accepted_at_expiry: bool = False
    completion_message: str = ""
    anonymous: bool = False
    reward_items: list[InventoryItem] = field(default_factory=list)


@dataclass
class ArtifactWarState:
    """Globally unique key/artifact ownership for the Wednesday/Saturday warfield."""

    season_key: str = ""
    phase: str = "closed"
    holder_id: int = 0
    holder_name: str = ""
    held_item_id: int = 0
    ground_drop_id: int = 0
    winner_id: int = 0
    winner_name: str = ""
    ownership_expires_at: int = 0
    settled: bool = False


@dataclass
class WarRelicState:
    """One globally unique cross-server relic and its current carrier."""

    item_id: int
    holder_id: int = 0
    holder_name: str = ""
    channel_id: int = 0
    ground_drop_id: int = 0


@dataclass
class ChuninEntry:
    """One persistent competitor row displayed by the original 32-slot panel."""

    character_id: int
    name: str
    slot: int
    rank: int = 0
    support_count: int = 0
    next_war_time: int = 0
    stage: int = 0
    wins: int = 0
    losses: int = 0
    eliminated: bool = False
    prize_claimed: bool = False
    supported_by: list[int] = field(default_factory=list)


@dataclass
class ChuninTournamentState:
    """Server-authoritative weekly Chunin Exam registration and bracket state."""

    season_key: str = ""
    entries: dict[int, ChuninEntry] = field(default_factory=dict)
    finished_round: int = 0
    champion_id: int = 0
    champion_name: str = ""


@dataclass
class WorldMapState:
    """Authoritative monsters and drops retained while a map has no players."""

    monsters: dict[int, MonsterState] = field(default_factory=dict)
    drops: dict[int, DropState] = field(default_factory=dict)
    chests: dict[int, ChestState] = field(default_factory=dict)
    pending_skill_effects: list["PendingWorldSkillEffect"] = field(default_factory=list)
    scheduled_rounds: dict[str, str] = field(default_factory=dict)
    scheduled_object_ids: dict[str, set[int]] = field(default_factory=dict)


@dataclass
class PendingWorldSkillEffect:
    """One multi-phase skill retained by the shared map rather than a socket session."""

    skill_id: int
    caster_id: int
    skill_level: int
    center_x: int
    center_y: int
    target_ids: tuple[int, ...]
    phase: int
    due_at: float


@dataclass
class War3V3Registration:
    """One three-player party waiting for every member's native confirmation."""

    party_id: int
    inviter_id: int
    member_ids: tuple[int, ...]
    responses: dict[int, bool]
    expires_at: float


@dataclass
class War3V3Match:
    """One isolated six-player battlefield and its authoritative scoreboard."""

    match_id: int
    instance_id: int
    yellow_ids: tuple[int, ...]
    blue_ids: tuple[int, ...]
    started_at: float
    deadline: float
    yellow_flags: int = 0
    blue_flags: int = 0
    occupied_flags: dict[int, int] = field(default_factory=dict)
    ending_notice_sent: bool = False

    @property
    def participant_ids(self) -> tuple[int, ...]:
        return self.yellow_ids + self.blue_ids


def _default_news() -> dict[str, Any]:
    """Return the editable news payload used by the original activity pane."""
    return {
        "title": '<font color="#FF00FF">【Nya火影世界】版本发布公告</font>',
        "subtitle": '<font color="#FFFF00">【欢迎体验】：</font>',
        "entries": [
            '<font color="#00FFFF">PK系统火爆开启：</font>驰骋火影世界，纵横忍界风云！',
            '<font color="#00FFFF">特色火影忍术：</font>炫丽忍术、八门遁甲等玩法等你来战！',
            '<font color="#00FFFF">激情剧情副本：</font>众多特色副本，欢迎挑战！',
        ],
    }


DEFAULT_NEWS = _default_news()


class MultiplayerHub:
    """Thread-safe registry for online sessions, visibility, chat, and top-login."""

    TICKET_SECONDS = 180.0

    def __init__(self, accounts: AccountService = ACCOUNT_SERVICE):
        self.accounts = accounts
        self.lock = threading.RLock()
        self.stall_path = accounts.path.with_name(f"{accounts.path.stem}-stalls.json")
        self.auction_path = accounts.path.with_name(
            f"{accounts.path.stem}-auctions.json"
        )
        self.money_sell_path = accounts.path.with_name(
            f"{accounts.path.stem}-money-sell.json"
        )
        self.bounty_path = accounts.path.with_name(
            f"{accounts.path.stem}-bounties.json"
        )
        self.artifact_war_path = accounts.path.with_name(
            f"{accounts.path.stem}-artifact-war.json"
        )
        self.war_relic_path = accounts.path.with_name(
            f"{accounts.path.stem}-war-relics.json"
        )
        self.chunin_path = accounts.path.with_name(
            f"{accounts.path.stem}-chunin.json"
        )
        self.boss_state_path = accounts.path.with_name(
            f"{accounts.path.stem}-boss-state.json"
        )
        self.redemption_codes_path = accounts.path.with_name(
            f"{accounts.path.stem}-redemption-codes.json"
        )
        self.redemption_codes: dict[str, dict[str, Any]] = self._load_redemption_codes()
        self.news_path = accounts.path.with_name(f"{accounts.path.stem}-news.json")
        self.news: dict[str, Any] = self._load_news()
        self.activity_overrides_path = accounts.path.with_name(
            f"{accounts.path.stem}-activity-overrides.json"
        )
        self.activity_overrides: dict[str, Any] = self._load_activity_overrides()
        self.pending_channels: dict[int, ChannelTicket] = {}
        self.sessions_by_character: dict[int, FakeFlashSession] = {}
        self.sessions_by_account: dict[int, FakeFlashSession] = {}
        # Login, character-selection, and channel sockets can overlap briefly.
        # They must share one state object or an older socket can save a stale
        # full JSON document over activity and achievement progress.
        self.character_stores: dict[Path, SinglePlayerStore] = {}
        self.parties: dict[int, PartyState] = {}
        self.party_by_character: dict[int, int] = {}
        self.next_party_id = 1
        self.trade_invites: dict[int, int] = {}
        self.trades_by_character: dict[int, TradeState] = {}
        self.double_heal_invites: dict[int, int] = {}
        self.bond_invites: dict[int, tuple[int, int]] = {}
        self.family_invites: dict[int, int] = {}
        self.next_drop_by_world: dict[tuple[int, int, int], int] = {}
        self.monster_controllers: dict[tuple[Any, ...], FakeFlashSession] = {}
        self.world_states: dict[tuple[Any, ...], WorldMapState] = {}
        self.stalls: dict[int, StallState] = self._load_stalls()
        self.next_stall_listing_id = 1 + max(
            (
                listing.uid
                for stall in self.stalls.values()
                for listing in stall.listings.values()
            ),
            default=0,
        )
        self.auction_lots: dict[int, AuctionLot] = self._load_auctions()
        self.next_auction_lot_id = 1 + max(self.auction_lots, default=0)
        self.money_sell_listings: dict[int, MoneySellListing] = (
            self._load_money_sell_listings()
        )
        self.next_money_sell_sn = 1 + max(self.money_sell_listings, default=0)
        self.bounties: dict[int, BountyEntry] = self._load_bounties()
        self.next_bounty_id = 1 + max(self.bounties, default=0)
        self.artifact_war = self._load_artifact_war()
        self.war_relics = self._load_war_relics()
        self.chunin = self._load_chunin()
        self.boss_respawns = self._load_boss_respawns()
        self.war_battle_settled_season = ""
        self.next_copy_instance_id = 1
        self.next_transient_player_id = 1_700_000_000
        self.muye_battle_started_at = 0.0
        self.muye_battle_duration = 30 * 60
        self.local_pk_queue: list[int] = []
        self.war_3v3_registrations: dict[int, War3V3Registration] = {}
        self.war_3v3_queue: list[int] = []
        self.war_3v3_matches: dict[int, War3V3Match] = {}
        # Nya's newer 2343 panel has its own party/matching state.  Keep it
        # separate from the legacy 1840 confirmation flow so one client can
        # never receive a packet from the wrong protocol family.
        self.ninja_3v3_queue: dict[int, float] = {}
        self.next_war_3v3_match_id = 1
        self.published_event_notices: set[str] = set()

    def character_store(self, path: Path) -> SinglePlayerStore:
        """Return the process-authoritative store shared by every socket for a character."""
        resolved = path.resolve()
        with self.lock:
            store = self.character_stores.get(resolved)
            if store is None:
                store = SinglePlayerStore(resolved)
                self.character_stores[resolved] = store
            return store

    def issue_channel_ticket(
        self,
        account_id: int,
        character_id: int,
        line_id: int,
        native_flash_direct: bool = False,
        advertise_host: str = "",
    ) -> None:
        with self.lock:
            self.pending_channels[int(character_id)] = ChannelTicket(
                account_id=int(account_id),
                character_id=int(character_id),
                line_id=max(1, min(PUBLIC_LINE_COUNT, int(line_id))),
                expires_at=time.monotonic() + self.TICKET_SECONDS,
                native_flash_direct=bool(native_flash_direct),
                advertise_host=str(advertise_host).strip(),
            )

    def consume_channel_ticket(self, character_id: int) -> ChannelTicket | None:
        with self.lock:
            now = time.monotonic()
            expired = [
                key
                for key, ticket in self.pending_channels.items()
                if ticket.expires_at < now
            ]
            for key in expired:
                self.pending_channels.pop(key, None)
            ticket = self.pending_channels.pop(int(character_id), None)
            return ticket if ticket and ticket.expires_at >= now else None

    def enter_world(self, session: FakeFlashSession) -> None:
        """Register a player, kick an older account session, and sync map visibility."""
        old_session: FakeFlashSession | None = None
        canceled_trade: tuple[TradeState, list[FakeFlashSession]] | None = None
        with self.lock:
            if session.account_id:
                old_session = self.sessions_by_account.get(session.account_id)
            if old_session is not None and old_session is not session:
                canceled_trade = self.cancel_trade(old_session.character.character_id)
            self.sessions_by_character[session.character.character_id] = session
            if session.account_id:
                self.sessions_by_account[session.account_id] = session
            self._bind_world_state_locked(session)
            peers = self._visible_peers_locked(session)
        # 掉线期间队伍名单保留（见 remove_session）；重新进游戏 ⇒ 给全队发一次状态，
        # 让其他人把这一格从灰头像改回在线。
        party = self.party_for(session.character.character_id)
        if party is not None:
            session._broadcast_party_status(party, 7)
        if old_session is not None and old_session is not session:
            old_session.kick("账号已在另一处登录，当前连接已被顶下线。")
        if canceled_trade is not None:
            for participant in canceled_trade[1]:
                participant.send_text(
                    f"{op(ServerOpcode.PLAYER_INTERACTION)}:9:0"
                )
        for peer in peers:
            if not getattr(session, "server_simulated", False):
                session._send_foreign_player(peer)
            if not getattr(peer, "server_simulated", False):
                peer._send_foreign_player(session)
        simulated_module = sys.modules.get("simulated_player_ai")
        if simulated_module is not None:
            simulated_module.notify_real_session_visibility(session)

    def leave_world(self, session: FakeFlashSession) -> bool:
        """Remove this connection and report whether it still owns persistence."""
        ## 人下线/断线时把**对面那位**从双修里放出来（10-17 用户实机报的"一方走了双修不解除，
        ## 另一个角色还挂着"的后半条）。`send_state=False`：自己这条连接已经在拆，不必再发；
        ## 伙伴那一发在 `_stop_healing` 的第二段里，与他自己的 `healing_partner_id` 对得上才发
        ## ⇒ 对面回到单人打坐（SINGLE），不是被一起弹出打坐。
        if session.healing_active or session.healing_partner_id:
            session._stop_healing(send_state=False)
        canceled_trade: tuple[TradeState, list[FakeFlashSession]] | None = None
        local_pk_opponent: FakeFlashSession | None = None
        canceled_war_registration_members: list[FakeFlashSession] = []
        forfeited_war_match: War3V3Match | None = None
        war_match_finisher: FakeFlashSession | None = None
        forfeiting_war_team = session.war_3v3_team
        with self.lock:
            if self.sessions_by_character.get(session.character.character_id) is not session:
                # A newer login already owns this character. The replaced session
                # must not overwrite the new session's save from stale memory.
                return not session.entered_game
            self.local_pk_queue = [
                character_id
                for character_id in self.local_pk_queue
                if character_id != session.character.character_id
            ]
            queued_ninja_party_ids = [
                party_id
                for party_id, _queued_at in self.ninja_3v3_queue.items()
                if (
                    (party := self.parties.get(party_id)) is not None
                    and session.character.character_id in party.member_ids
                )
            ]
            for party_id in queued_ninja_party_ids:
                self.ninja_3v3_queue.pop(party_id, None)
            if session.local_pk_opponent_id:
                local_pk_opponent = self.sessions_by_character.get(
                    session.local_pk_opponent_id
                )
            registration_party_ids = [
                party_id
                for party_id, registration in self.war_3v3_registrations.items()
                if session.character.character_id in registration.member_ids
            ]
            for party_id in registration_party_ids:
                registration = self.war_3v3_registrations.pop(party_id)
                self.war_3v3_queue = [
                    queued_party_id
                    for queued_party_id in self.war_3v3_queue
                    if queued_party_id != party_id
                ]
                canceled_war_registration_members.extend(
                    member
                    for member_id in registration.member_ids
                    if (
                        (member := self.sessions_by_character.get(member_id))
                        is not None
                        and member is not session
                    )
                )
            if session.war_3v3_match_id:
                forfeited_war_match = self.war_3v3_matches.pop(
                    session.war_3v3_match_id,
                    None,
                )
                if forfeited_war_match is not None:
                    war_match_finisher = next(
                        (
                            participant
                            for participant_id in forfeited_war_match.participant_ids
                            if (
                                (
                                    participant := self.sessions_by_character.get(
                                        participant_id
                                    )
                                )
                                is not None
                                and participant is not session
                            )
                        ),
                        None,
                    )
            canceled_trade = self.cancel_trade(session.character.character_id)
            peers = self._visible_peers_locked(session)
            self.sessions_by_character.pop(session.character.character_id, None)
            # 掉线**不自动退队**（原版就是保留名单、头像变灰）。这里立刻重发一次状态：
            # `_party_status_payload` 对没有活会话的队员发 `channelIndex=-2`。
            _离开的队伍 = self.party_for(session.character.character_id)
            if _离开的队伍 is not None:
                _在线 = [
                    member
                    for member in self.party_sessions(_离开的队伍)
                    if member is not session
                ]
                if _在线:
                    _在线[0]._broadcast_party_status(_离开的队伍, 7)
            if session.account_id and self.sessions_by_account.get(session.account_id) is session:
                self.sessions_by_account.pop(session.account_id, None)
            self.trade_invites.pop(session.character.character_id, None)
            self.trade_invites = {
                target_id: source_id
                for target_id, source_id in self.trade_invites.items()
                if source_id != session.character.character_id
            }
            self.double_heal_invites.pop(session.character.character_id, None)
            self.double_heal_invites = {
                target_id: source_id
                for target_id, source_id in self.double_heal_invites.items()
                if source_id != session.character.character_id
            }
            self.bond_invites.pop(session.character.character_id, None)
            self.family_invites.pop(session.character.character_id, None)
        if (
            local_pk_opponent is not None
            and local_pk_opponent.local_pk_opponent_id
            == session.character.character_id
        ):
            local_pk_opponent._finish_local_pk_battle(
                session,
                notify_loser=False,
            )
        if canceled_trade is not None:
            for participant in canceled_trade[1]:
                if participant is not session:
                    participant.send_text(
                        f"{op(ServerOpcode.PLAYER_INTERACTION)}:9:0"
                    )
        for participant in canceled_war_registration_members:
            participant.send_text(
                f"{op(ServerOpcode.WAR_3V3_SOMEONE_LEAVE_MATCHING)}"
            )
        if forfeited_war_match is not None and war_match_finisher is not None:
            forced_result = 2 if forfeiting_war_team == 0 else 1
            war_match_finisher._finish_war_3v3_match(
                forfeited_war_match,
                forced_result=forced_result,
            )
        session._restore_war_3v3_disconnect_location()
        for peer in peers:
            peer.send_text(
                f"{op(ServerOpcode.REMOVE_PLAYER_FROM_MAP)}:"
                f"{session.character.character_id}"
            )
        return True

    def before_map_change(self, session: FakeFlashSession) -> None:
        ## 换图 = 打坐/双修中断。原版客户端在换图时整具角色重建、`nowInHeal` 归零；
        ## 我们这条会话是复用的 ⇒ 不在这里清，换完图他还是"双修态"，对面那具也一直挂着
        ## （10-17 用户实机报的"一方走了双修不解除"另一半）。这里 `send_state=True`：
        ## 他自己还连着，要收一帧 STOPPED 才知道站起来了。
        if session.healing_active or session.healing_partner_id:
            session._stop_healing(send_state=True)
        replacement = self.release_monster_control(session)
        if replacement is not None:
            replacement._send_alive_monster_controls()
        with self.lock:
            peers = self._visible_peers_locked(session)
        for peer in peers:
            peer.send_text(
                f"{op(ServerOpcode.REMOVE_PLAYER_FROM_MAP)}:"
                f"{session.character.character_id}"
            )
            session.send_text(
                f"{op(ServerOpcode.REMOVE_PLAYER_FROM_MAP)}:"
                f"{peer.character.character_id}"
            )

    def after_map_change(self, session: FakeFlashSession) -> None:
        with self.lock:
            self._bind_world_state_locked(session)
            peers = self._visible_peers_locked(session)
        for peer in peers:
            if not getattr(session, "server_simulated", False):
                session._send_foreign_player(peer)
            if not getattr(peer, "server_simulated", False):
                peer._send_foreign_player(session)
        simulated_module = sys.modules.get("simulated_player_ai")
        if simulated_module is not None:
            simulated_module.notify_real_session_visibility(session)

    def visible_peers(self, session: FakeFlashSession) -> list[FakeFlashSession]:
        with self.lock:
            return list(self._visible_peers_locked(session))

    def muye_battle_sessions(self) -> list[FakeFlashSession]:
        """Return every connected participant in the shared Wood Leaf battlefield."""
        with self.lock:
            return [
                session
                for session in self.sessions_by_character.values()
                if session.entered_game and session.muye_battle_team in (1, 2)
            ]

    def _visible_peers_locked(self, session: FakeFlashSession) -> list[FakeFlashSession]:
        return [
            peer
            for peer in self.sessions_by_character.values()
            if peer is not session
            and peer.entered_game
            and (
                peer.line_id == session.line_id
                or (
                    session.war_3v3_match_id > 0
                    and peer.war_3v3_match_id == session.war_3v3_match_id
                )
                or (
                    session.war_battle_active
                    and peer.war_battle_active
                    and peer.war_battle_channel == session.war_battle_channel
                )
                or (
                    session.chunin_active
                    and peer.chunin_active
                    and peer.copy_instance_id == session.copy_instance_id
                )
            )
            and peer.character.map_id == session.character.map_id
            and peer.copy_instance_id == session.copy_instance_id
        ]

    def session_for_character(self, character_id: int) -> FakeFlashSession | None:
        with self.lock:
            return self.sessions_by_character.get(int(character_id))

    def visible_shadow_clone(
        self,
        viewer: FakeFlashSession,
        actor_id: int,
    ) -> tuple[FakeFlashSession, ShadowCloneState] | None:
        """Resolve one transient clone only when its owner is visible to viewer."""
        with self.lock:
            visible_owners = {viewer, *self._visible_peers_locked(viewer)}
            for owner in visible_owners:
                clone = owner.shadow_clones.get(int(actor_id))
                if clone is not None:
                    return owner, clone
        return None

    def session_for_name(self, name: str) -> FakeFlashSession | None:
        normalized = name.strip().casefold()
        with self.lock:
            return next(
                (
                    session
                    for session in self.sessions_by_character.values()
                    if session.character.name.casefold() == normalized
                ),
                None,
            )

    def broadcast_visible(self, source: FakeFlashSession, payload: str) -> None:
        for peer in self.visible_peers(source):
            if (
                getattr(source, "server_simulated", False)
                and getattr(peer, "server_simulated", False)
            ):
                continue
            peer.send_text(payload)

    def broadcast_line(self, source: FakeFlashSession, payload: str) -> None:
        with self.lock:
            peers = [
                peer
                for peer in self.sessions_by_character.values()
                if peer is not source and peer.entered_game and peer.line_id == source.line_id
            ]
        for peer in peers:
            peer.send_text(payload)

    def broadcast_world(self, source: FakeFlashSession, payload: str) -> None:
        with self.lock:
            peers = [
                peer
                for peer in self.sessions_by_character.values()
                if peer is not source and peer.entered_game
            ]
        for peer in peers:
            peer.send_text(payload)

    @staticmethod
    def _monster_world_key(session: FakeFlashSession) -> tuple[Any, ...]:
        map_id = int(session.character.map_id)
        copy_id = int(session.copy_instance_id)
        if session.war_3v3_match_id > 0:
            return ("war3v3", int(session.war_3v3_match_id), map_id, copy_id)
        if session.war_battle_active:
            return ("war", int(session.war_battle_channel), map_id, copy_id)
        if session.chunin_active:
            return ("chunin", copy_id, map_id)
        return ("line", int(session.line_id), map_id, copy_id)

    def _bind_world_state_locked(self, session: FakeFlashSession) -> WorldMapState:
        key = self._monster_world_key(session)
        state = self.world_states.get(key)
        if state is None:
            state = WorldMapState(session.monsters, session.drops, session.chests)
            self._restore_boss_respawns_locked(session, state)
            self.world_states[key] = state
        session.monsters = state.monsters
        session.drops = state.drops
        session.chests = state.chests
        session.world_state = state
        return state

    def bind_world_state(self, session: FakeFlashSession) -> WorldMapState:
        """Attach a session to its persistent line/map/instance entity state."""
        with self.lock:
            return self._bind_world_state_locked(session)

    def monster_controller(
        self,
        session: FakeFlashSession,
    ) -> FakeFlashSession | None:
        """Return the one elected original-client AI driver for a map instance."""
        key = self._monster_world_key(session)
        with self.lock:
            candidates = [
                value
                for value in self.sessions_by_character.values()
                if (
                    value.entered_game
                    and not getattr(value, "server_simulated", False)
                    and not getattr(value, "_nya208_waiting_for_world_ready", False)
                    and self._monster_world_key(value) == key
                )
            ]
            if (
                session.entered_game
                and not getattr(session, "server_simulated", False)
                and not getattr(session, "_nya208_waiting_for_world_ready", False)
                and session not in candidates
            ):
                candidates.append(session)
            controller = self.monster_controllers.get(key)
            if controller not in candidates:
                controller = min(
                    candidates,
                    key=lambda value: int(value.character.character_id),
                    default=None,
                )
                if controller is None:
                    self.monster_controllers.pop(key, None)
                else:
                    self.monster_controllers[key] = controller
            return controller

    def claim_monster_control(self, session: FakeFlashSession) -> bool:
        return self.monster_controller(session) is session

    def monster_world_sessions(
        self,
        session: FakeFlashSession,
    ) -> list[FakeFlashSession]:
        """Return every live player in one authoritative monster-world instance."""
        key = self._monster_world_key(session)
        with self.lock:
            return [
                value
                for value in self.sessions_by_character.values()
                if value.entered_game and self._monster_world_key(value) == key
            ]

    def release_monster_control(
        self,
        session: FakeFlashSession,
    ) -> FakeFlashSession | None:
        """Release one world controller and return the elected online replacement."""
        key = self._monster_world_key(session)
        with self.lock:
            if self.monster_controllers.get(key) is not session:
                return None
            candidates = [
                value
                for value in self.sessions_by_character.values()
                if value is not session
                and value.entered_game
                and not getattr(value, "server_simulated", False)
                and self._monster_world_key(value) == key
            ]
            replacement = min(
                candidates,
                key=lambda value: int(value.character.character_id),
                default=None,
            )
            if replacement is None:
                self.monster_controllers.pop(key, None)
            else:
                self.monster_controllers[key] = replacement
            return replacement

    def allocate_drop_id(self, session: FakeFlashSession) -> int:
        key = (
            session.line_id,
            session.character.map_id,
            session.copy_instance_id,
        )
        with self.lock:
            value = self.next_drop_by_world.get(key, 3001)
            self.next_drop_by_world[key] = value + 1
            return value

    def party_for(self, character_id: int) -> PartyState | None:
        with self.lock:
            party_id = self.party_by_character.get(int(character_id))
            return self.parties.get(party_id) if party_id is not None else None

    def create_party(self, session: FakeFlashSession) -> PartyState:
        character_id = session.character.character_id
        with self.lock:
            existing = self.party_for(character_id)
            if existing is not None:
                return existing
            party = PartyState(
                party_id=self.next_party_id,
                leader_id=character_id,
                name=f"{session.character.name}的小队",
                member_ids=[character_id],
            )
            self.next_party_id += 1
            self.parties[party.party_id] = party
            self.party_by_character[character_id] = party.party_id
            return party

    def invite_to_party(
        self,
        source: FakeFlashSession,
        target: FakeFlashSession,
    ) -> PartyState | None:
        with self.lock:
            party = self.create_party(source)
            if len(party.member_ids) >= 6 or target.character.character_id in self.party_by_character:
                return None
            party.invitations.add(target.character.character_id)
            return party

    def accept_party_invitation(
        self,
        session: FakeFlashSession,
        party_id: int,
    ) -> PartyState | None:
        with self.lock:
            party = self.parties.get(int(party_id))
            character_id = session.character.character_id
            if (
                party is None
                or character_id not in party.invitations
                or len(party.member_ids) >= 6
                or character_id in self.party_by_character
            ):
                return None
            party.invitations.discard(character_id)
            party.member_ids.append(character_id)
            self.party_by_character[character_id] = party.party_id
            return party

    def party_sessions(self, party: PartyState) -> list[FakeFlashSession]:
        with self.lock:
            return [
                self.sessions_by_character[character_id]
                for character_id in party.member_ids
                if character_id in self.sessions_by_character
            ]

    def remove_from_party(
        self,
        character_id: int,
        disband: bool = False,
    ) -> tuple[PartyState | None, list[FakeFlashSession]]:
        with self.lock:
            party = self.party_for(character_id)
            if party is None:
                return None, []
            sessions = self.party_sessions(party)
            if disband or len(party.member_ids) <= 2:
                for member_id in party.member_ids:
                    self.party_by_character.pop(member_id, None)
                self.parties.pop(party.party_id, None)
                return party, sessions
            party.member_ids = [value for value in party.member_ids if value != character_id]
            self.party_by_character.pop(character_id, None)
            if party.leader_id == character_id:
                party.leader_id = party.member_ids[0]
            return party, sessions

    def invite_trade(self, source: FakeFlashSession, target: FakeFlashSession) -> bool:
        with self.lock:
            source_id = source.character.character_id
            target_id = target.character.character_id
            if source_id in self.trades_by_character or target_id in self.trades_by_character:
                return False
            self.trade_invites[target_id] = source_id
            return True

    def accept_trade(
        self,
        target: FakeFlashSession,
        inviter_id: int,
    ) -> tuple[TradeState, FakeFlashSession] | None:
        with self.lock:
            target_id = target.character.character_id
            if self.trade_invites.get(target_id) != int(inviter_id):
                return None
            inviter = self.sessions_by_character.get(int(inviter_id))
            if inviter is None:
                return None
            self.trade_invites.pop(target_id, None)
            trade = TradeState(
                first_id=inviter.character.character_id,
                second_id=target_id,
                offered_slots={inviter.character.character_id: {}, target_id: {}},
                offered_money={inviter.character.character_id: 0, target_id: 0},
                offered_cash_money={
                    inviter.character.character_id: 0,
                    target_id: 0,
                },
            )
            self.trades_by_character[trade.first_id] = trade
            self.trades_by_character[trade.second_id] = trade
            return trade, inviter

    def cancel_trade(self, character_id: int) -> tuple[TradeState, list[FakeFlashSession]] | None:
        with self.lock:
            trade = self.trades_by_character.get(int(character_id))
            if trade is None:
                return None
            sessions = [
                session
                for participant_id in (trade.first_id, trade.second_id)
                if (session := self.sessions_by_character.get(participant_id)) is not None
            ]
            self.trades_by_character.pop(trade.first_id, None)
            self.trades_by_character.pop(trade.second_id, None)
            return trade, sessions

    def stall_for(self, owner_id: int) -> StallState | None:
        with self.lock:
            return self.stalls.get(int(owner_id))

    @staticmethod
    def _stall_pet_from_dict(payload: dict[str, Any]) -> PetState:
        raw = dict(payload)
        raw_skills = raw.pop("skills", {})
        raw_equipment = raw.pop("equipment", {})
        allowed = set(PetState.__dataclass_fields__)
        pet = PetState(**{key: value for key, value in raw.items() if key in allowed})
        pet.skills = {
            int(key): SkillState(**value)
            for key, value in raw_skills.items()
            if isinstance(value, dict)
        }
        pet.equipment = {
            int(key): InventoryItem(**value)
            for key, value in raw_equipment.items()
            if isinstance(value, dict)
        }
        return pet

    def _load_stalls(self) -> dict[int, StallState]:
        try:
            payload = json.loads(self.stall_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        stalls: dict[int, StallState] = {}
        for raw_owner_id, raw_stall in payload.items() if isinstance(payload, dict) else ():
            if not isinstance(raw_stall, dict):
                continue
            listings: dict[int, StallListing] = {}
            for raw_uid, raw_listing in (raw_stall.get("listings") or {}).items():
                if not isinstance(raw_listing, dict):
                    continue
                values = dict(raw_listing)
                raw_item = values.pop("item", None)
                raw_pet = values.pop("pet", None)
                try:
                    listing = StallListing(
                        **{
                            key: value
                            for key, value in values.items()
                            if key in StallListing.__dataclass_fields__
                        }
                    )
                    if isinstance(raw_item, dict):
                        listing.item = InventoryItem(**raw_item)
                    if isinstance(raw_pet, dict):
                        listing.pet = self._stall_pet_from_dict(raw_pet)
                except (TypeError, ValueError):
                    continue
                listings[int(raw_uid)] = listing
            owner_id = int(raw_owner_id)
            stalls[owner_id] = StallState(
                owner_id=owner_id,
                owner_name=str(raw_stall.get("owner_name") or "无名忍者"),
                name=str(raw_stall.get("name") or "玩家摊位"),
                listings=listings,
                logs=[str(value) for value in raw_stall.get("logs") or []][-30:],
            )
        return stalls

    def persist_stalls(self) -> None:
        """Atomically persist escrow so a server restart cannot lose listed assets."""
        with self.lock:
            payload = {
                str(owner_id): asdict(stall)
                for owner_id, stall in self.stalls.items()
            }
            self.stall_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.stall_path.with_name(
                f".{self.stall_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            )
            try:
                temporary.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                temporary.replace(self.stall_path)
            finally:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _load_inventory_item(payload: Any) -> InventoryItem | None:
        if not isinstance(payload, dict):
            return None
        try:
            return InventoryItem(
                **{
                    key: value
                    for key, value in payload.items()
                    if key in InventoryItem.__dataclass_fields__
                }
            )
        except (TypeError, ValueError):
            return None

    def _load_auctions(self) -> dict[int, AuctionLot]:
        try:
            payload = json.loads(self.auction_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        lots: dict[int, AuctionLot] = {}
        rows = payload.get("lots", {}) if isinstance(payload, dict) else {}
        for raw_id, raw_lot in rows.items() if isinstance(rows, dict) else ():
            if not isinstance(raw_lot, dict):
                continue
            item = self._load_inventory_item(raw_lot.get("item"))
            if item is None:
                continue
            values = dict(raw_lot)
            values.pop("item", None)
            try:
                lot = AuctionLot(
                    item=item,
                    **{
                        key: value
                        for key, value in values.items()
                        if key in AuctionLot.__dataclass_fields__
                    },
                )
            except (TypeError, ValueError):
                continue
            lots[int(raw_id)] = lot
        return lots

    def persist_auctions(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.auction_path,
                {"version": 1, "lots": {str(key): asdict(value) for key, value in self.auction_lots.items()}},
            )

    def _load_money_sell_listings(self) -> dict[int, MoneySellListing]:
        try:
            payload = json.loads(self.money_sell_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        rows = payload.get("listings", {}) if isinstance(payload, dict) else {}
        result: dict[int, MoneySellListing] = {}
        for raw_sn, raw_listing in rows.items() if isinstance(rows, dict) else ():
            if not isinstance(raw_listing, dict):
                continue
            try:
                listing = MoneySellListing(
                    **{
                        key: value
                        for key, value in raw_listing.items()
                        if key in MoneySellListing.__dataclass_fields__
                    }
                )
            except (TypeError, ValueError):
                continue
            if listing.sn > 0 and listing.quantity > 0 and listing.value > 0:
                result[int(raw_sn)] = listing
        return result

    def persist_money_sell_listings(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.money_sell_path,
                {
                    "version": 1,
                    "listings": {
                        str(key): asdict(value)
                        for key, value in self.money_sell_listings.items()
                    },
                },
            )

    def _load_bounties(self) -> dict[int, BountyEntry]:
        try:
            payload = json.loads(self.bounty_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        bounties: dict[int, BountyEntry] = {}
        rows = payload.get("bounties", {}) if isinstance(payload, dict) else {}
        for raw_id, raw_entry in rows.items() if isinstance(rows, dict) else ():
            if not isinstance(raw_entry, dict):
                continue
            values = dict(raw_entry)
            raw_items = values.pop("reward_items", [])
            items = [
                item
                for raw_item in raw_items if isinstance(raw_items, list)
                if (item := self._load_inventory_item(raw_item)) is not None
            ]
            try:
                entry = BountyEntry(
                    reward_items=items,
                    **{
                        key: value
                        for key, value in values.items()
                        if key in BountyEntry.__dataclass_fields__
                    },
                )
            except (TypeError, ValueError):
                continue
            bounties[int(raw_id)] = entry
        return bounties

    def persist_bounties(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.bounty_path,
                {"version": 1, "bounties": {str(key): asdict(value) for key, value in self.bounties.items()}},
            )

    def _load_artifact_war(self) -> ArtifactWarState:
        try:
            payload = json.loads(self.artifact_war_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return ArtifactWarState()
        raw = payload.get("state", payload) if isinstance(payload, dict) else {}
        try:
            return ArtifactWarState(
                **{
                    key: value
                    for key, value in raw.items()
                    if key in ArtifactWarState.__dataclass_fields__
                }
            )
        except (TypeError, ValueError):
            return ArtifactWarState()

    def persist_artifact_war(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.artifact_war_path,
                {"version": 1, "state": asdict(self.artifact_war)},
            )

    def _load_war_relics(self) -> dict[int, WarRelicState]:
        try:
            payload = json.loads(self.war_relic_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            payload = {}
        rows = payload.get("relics", {}) if isinstance(payload, dict) else {}
        relics: dict[int, WarRelicState] = {}
        for item_id in (17_200_001, 17_200_002, 17_200_003, 17_200_004):
            raw = rows.get(str(item_id), {}) if isinstance(rows, dict) else {}
            try:
                relics[item_id] = WarRelicState(
                    item_id=item_id,
                    **{
                        key: value
                        for key, value in raw.items()
                        if key in WarRelicState.__dataclass_fields__ and key != "item_id"
                    },
                )
            except (TypeError, ValueError):
                relics[item_id] = WarRelicState(item_id=item_id)
        return relics

    def persist_war_relics(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.war_relic_path,
                {"version": 1, "relics": {str(key): asdict(value) for key, value in self.war_relics.items()}},
            )

    def _load_chunin(self) -> ChuninTournamentState:
        try:
            payload = json.loads(self.chunin_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return ChuninTournamentState()
        raw = payload.get("state", payload) if isinstance(payload, dict) else {}
        entries: dict[int, ChuninEntry] = {}
        for raw_id, raw_entry in (raw.get("entries") or {}).items() if isinstance(raw, dict) else ():
            if not isinstance(raw_entry, dict):
                continue
            try:
                entry = ChuninEntry(
                    **{
                        key: value
                        for key, value in raw_entry.items()
                        if key in ChuninEntry.__dataclass_fields__
                    }
                )
            except (TypeError, ValueError):
                continue
            entries[int(raw_id)] = entry
        return ChuninTournamentState(
            season_key=str(raw.get("season_key") or "") if isinstance(raw, dict) else "",
            entries=entries,
            finished_round=max(0, int(raw.get("finished_round") or 0)) if isinstance(raw, dict) else 0,
            champion_id=max(0, int(raw.get("champion_id") or 0)) if isinstance(raw, dict) else 0,
            champion_name=str(raw.get("champion_name") or "") if isinstance(raw, dict) else "",
        )

    def persist_chunin(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.chunin_path,
                {"version": 1, "state": asdict(self.chunin)},
            )

    def _load_boss_respawns(self) -> dict[str, dict[str, int | float]]:
        """Load absolute wild-Boss respawn deadlines that survive process restarts."""
        try:
            payload = json.loads(self.boss_state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        rows = payload.get("bosses", {}) if isinstance(payload, dict) else {}
        result: dict[str, dict[str, int | float]] = {}
        for raw_key, raw_state in rows.items() if isinstance(rows, dict) else ():
            if not isinstance(raw_state, dict):
                continue
            try:
                template_id = int(raw_state.get("template_id") or 0)
                respawn_at_epoch = float(raw_state.get("respawn_at_epoch") or 0)
            except (TypeError, ValueError):
                continue
            if (
                template_id <= 0
                or respawn_at_epoch <= 0
                or not math.isfinite(respawn_at_epoch)
            ):
                continue
            result[str(raw_key)] = {
                "template_id": template_id,
                "respawn_at_epoch": respawn_at_epoch,
            }
        return result

    @staticmethod
    def _boss_respawn_key(
        session: FakeFlashSession,
        monster: MonsterState,
    ) -> str:
        return ":".join(
            str(value)
            for value in (
                int(session.line_id),
                int(session.character.map_id),
                int(monster.template_id),
                int(monster.spawn_x),
                int(monster.spawn_y),
            )
        )

    @staticmethod
    def _is_persistent_wild_boss(
        session: FakeFlashSession,
        monster: MonsterState,
    ) -> bool:
        if (
            int(session.copy_instance_id) != 0
            or session.active_copy_id is not None
            or session.active_hero_copy_id is not None
        ):
            return False
        return GAME_DATA_CATALOG.get_monster_definition(monster.template_id).boss

    def _persist_boss_respawns_locked(self) -> None:
        self._persist_shared_payload(
            self.boss_state_path,
            {"version": 1, "bosses": self.boss_respawns},
        )

    def persist_boss_respawn(
        self,
        session: FakeFlashSession,
        monster: MonsterState,
        delay_seconds: float,
        *,
        respawn_at_epoch: float | None = None,
    ) -> None:
        """Persist wild-Boss cooldowns using restart-safe wall-clock time."""
        if not self._is_persistent_wild_boss(session, monster):
            return
        deadline = respawn_at_epoch
        if deadline is None and delay_seconds > 0 and math.isfinite(delay_seconds):
            deadline = time.time() + float(delay_seconds)
        if deadline is None or deadline <= time.time() or not math.isfinite(deadline):
            return
        key = self._boss_respawn_key(session, monster)
        with self.lock:
            self.boss_respawns[key] = {
                "template_id": int(monster.template_id),
                "respawn_at_epoch": float(deadline),
            }
            self._persist_boss_respawns_locked()

    def clear_boss_respawn(
        self,
        session: FakeFlashSession,
        monster: MonsterState,
    ) -> None:
        if not self._is_persistent_wild_boss(session, monster):
            return
        key = self._boss_respawn_key(session, monster)
        with self.lock:
            if self.boss_respawns.pop(key, None) is not None:
                self._persist_boss_respawns_locked()

    def _restore_boss_respawns_locked(
        self,
        session: FakeFlashSession,
        state: WorldMapState,
    ) -> None:
        """Reapply unexpired wild-Boss deaths to a newly created map state."""
        if int(session.copy_instance_id) != 0:
            return
        now_epoch = time.time()
        now_monotonic = time.monotonic()
        changed = False
        for monster in state.monsters.values():
            if not self._is_persistent_wild_boss(session, monster):
                continue
            changed = self._restore_boss_respawn_locked(
                session,
                monster,
                now_epoch=now_epoch,
                now_monotonic=now_monotonic,
            ) or changed
        if changed:
            self._persist_boss_respawns_locked()

    def _restore_boss_respawn_locked(
        self,
        session: FakeFlashSession,
        monster: MonsterState,
        *,
        now_epoch: float,
        now_monotonic: float,
    ) -> bool:
        key = self._boss_respawn_key(session, monster)
        persisted = self.boss_respawns.get(key)
        if persisted is None:
            return False
        if int(persisted.get("template_id") or 0) != int(monster.template_id):
            self.boss_respawns.pop(key, None)
            return True
        deadline = float(persisted.get("respawn_at_epoch") or 0)
        if deadline <= now_epoch:
            self.boss_respawns.pop(key, None)
            return True
        monster.hp = 0
        monster.respawn_at = now_monotonic + (deadline - now_epoch)
        monster.target_character_id = 0
        return False

    def restore_boss_respawn(
        self,
        session: FakeFlashSession,
        monster: MonsterState,
    ) -> None:
        """Reapply one persisted death after a scheduled round rebuilds its actor."""
        if not self._is_persistent_wild_boss(session, monster):
            return
        with self.lock:
            changed = self._restore_boss_respawn_locked(
                session,
                monster,
                now_epoch=time.time(),
                now_monotonic=time.monotonic(),
            )
            if changed:
                self._persist_boss_respawns_locked()

    @staticmethod
    def _persist_shared_payload(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}."
            f"{secrets.token_hex(4)}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def next_auction_id(self) -> int:
        with self.lock:
            value = self.next_auction_lot_id
            self.next_auction_lot_id += 1
            return value

    def next_bounty_uid(self) -> int:
        with self.lock:
            value = self.next_bounty_id
            self.next_bounty_id += 1
            return value

    def open_stall(self, session: FakeFlashSession) -> StallState:
        owner_id = session.character.character_id
        changed = False
        with self.lock:
            stall = self.stalls.get(owner_id)
            if stall is None:
                stall = StallState(
                    owner_id=owner_id,
                    owner_name=session.character.name,
                    name=f"{session.character.name}的摊位",
                )
                self.stalls[owner_id] = stall
                changed = True
            else:
                if stall.owner_name != session.character.name:
                    stall.owner_name = session.character.name
                    changed = True
        if changed:
            self.persist_stalls()
        return stall

    def next_stall_uid(self) -> int:
        with self.lock:
            value = self.next_stall_listing_id
            self.next_stall_listing_id += 1
            return value

    def allocate_copy_instance(self) -> int:
        """Return an instance key that isolates one party copy from other parties."""
        with self.lock:
            value = self.next_copy_instance_id
            self.next_copy_instance_id += 1
            return value

    def allocate_transient_player_id(self) -> int:
        """Return a positive actor id that is never registered as an account."""
        with self.lock:
            value = self.next_transient_player_id
            self.next_transient_player_id += 1
            if self.next_transient_player_id >= 2_000_000_000:
                self.next_transient_player_id = 1_700_000_000
            return value


    def _load_redemption_codes(self) -> dict[str, dict[str, Any]]:
        try:
            payload = json.loads(self.redemption_codes_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        codes = payload.get("codes") if isinstance(payload, dict) else None
        return codes if isinstance(codes, dict) else {}

    def persist_redemption_codes(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.redemption_codes_path,
                {"version": 1, "codes": self.redemption_codes},
            )

    def _load_news(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.news_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict) and payload.get("version") == 1:
            return {
                "title": str(payload.get("title") or ""),
                "subtitle": str(payload.get("subtitle") or ""),
                "entries": [str(value) for value in (payload.get("entries") or [])],
            }
        return _default_news()

    def persist_news(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.news_path,
                {"version": 1, **self.news},
            )

    def _load_activity_overrides(self) -> dict[str, Any]:
        try:
            payload = json.loads(
                self.activity_overrides_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        if isinstance(payload, dict) and payload.get("version") == 1:
            overrides = payload.get("overrides")
            return overrides if isinstance(overrides, dict) else {}
        return {}

    def persist_activity_overrides(self) -> None:
        with self.lock:
            self._persist_shared_payload(
                self.activity_overrides_path,
                {"version": 1, "overrides": self.activity_overrides},
            )


def cultivation_attributes_from_catalog(config_name: str, stage: int) -> dict[str, int]:
    """Decode one original stage without requiring a live client session."""
    stage_data = GAME_DATA_CATALOG.get_cultivation_stage(config_name, stage)
    raw_attributes = stage_data.get("attrs")
    if not isinstance(raw_attributes, dict):
        return {}
    attributes: dict[str, int] = {}
    for raw_attribute in raw_attributes.values():
        if not isinstance(raw_attribute, dict):
            continue
        attribute_name = str(raw_attribute.get("type") or "")
        attributes[attribute_name] = GameDataCatalog._as_int(raw_attribute.get("value"), 0)
    return attributes


# 宝石幸运合成的三个真值（原版 `StoneLuckyCompositeWindow.as:31-37` 的常量，逐个对齐）。
LUCKY_STONE_NEED = 3          # `NEED_STONE_NUM`


LUCKY_HELP_ITEM_ID = 16000556  # `LUCKY_HELP_ITEM_ID`（宝石幸运符）


LUCKY_MAX_COUNT = 20          # `LUCKY_MAX_COUNT`（最多 20 张）


DEFAULT_STORE = SinglePlayerStore()
