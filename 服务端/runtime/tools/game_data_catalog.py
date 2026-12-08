"""The game's numbers and definitions: `GameDataCatalog` (read from GameData.dat and the editor overlay) and what it is made of.

Moved out of the server module unchanged; the server imports every name back, so `server.NAME` keeps working."""
from __future__ import annotations

import os
import queue
import random
import re
import struct
import zlib
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any
from editor_runtime_config import BALANCE_DEFAULTS, RuntimeConfig, deep_merge as runtime_deep_merge


DEFAULT_SCHEDULED_MONSTER_EVENT_SECONDS = 2 * 60 * 60


SHINRA_TENSEI_SKILL_ID = 4_009


SHINRA_TENSEI_FIXED_COOLDOWN_MS = 5_000


SHADOW_CLONE_SKILL_ID = 9_030


MULTI_SHADOW_CLONE_SKILL_ID = 9_031


FLYING_RAIJIN_INSTANT_SKILL_ID = 9_032


FLYING_RAIJIN_MARK_SKILL_ID = 9_033


# These four rows are Nya-project additions. Values are deliberately kept in a
# separate table so they cannot be mistaken for authoritative 2.1.1 balance.
PROJECT_SPECIAL_SKILL_BALANCE: dict[int, dict[str, int]] = {
    SHADOW_CLONE_SKILL_ID: {
        "cooldown_ms": 60_000,
        "max_mp_percent": 20,
        "zq_cost": 300,
        "duration_ms": 30_000,
        "clone_count": 1,
        "attribute_ratio_bp": 1_000,
        "attribute_ratio_bp_per_upgrade": 20,
        "cost_reduction_bp_per_upgrade": 10,
    },
    MULTI_SHADOW_CLONE_SKILL_ID: {
        "cooldown_ms": 120_000,
        "max_mp_percent": 35,
        "zq_cost": 900,
        "duration_ms": 30_000,
        "clone_count": 3,
        "attribute_ratio_bp": 1_000,
        "attribute_ratio_bp_per_upgrade": 20,
        "cost_reduction_bp_per_upgrade": 10,
    },
    FLYING_RAIJIN_INSTANT_SKILL_ID: {
        "cooldown_ms": 20_000,
        "max_mp_percent": 5,
        "zq_cost": 300,
        "cooldown_reduction_ms_per_upgrade": 100,
        "cost_reduction_bp_per_upgrade": 10,
    },
    FLYING_RAIJIN_MARK_SKILL_ID: {
        "cooldown_ms": 45_000,
        "max_mp_percent": 5,
        "zq_cost": 500,
        "duration_ms": 60_000,
        "cooldown_reduction_ms_per_upgrade": 100,
        "cost_reduction_bp_per_upgrade": 10,
    },
}


def _project_special_skill_upgrade_count(level: int) -> int:
    """Level one is the authored baseline; growth starts with level two."""
    return max(0, int(level) - 1)


def project_special_skill_cost_scale_bp(skill_id: int, level: int) -> int:
    """Return the remaining resource-cost ratio in basis points."""
    balance = PROJECT_SPECIAL_SKILL_BALANCE.get(skill_id)
    if balance is None:
        return 10_000
    reduction = balance.get("cost_reduction_bp_per_upgrade", 0)
    return max(
        0,
        10_000 - reduction * _project_special_skill_upgrade_count(level),
    )


def project_special_skill_zq_cost(skill_id: int, level: int) -> int:
    balance = PROJECT_SPECIAL_SKILL_BALANCE[skill_id]
    base_cost = max(0, balance["zq_cost"])
    return max(0, base_cost * project_special_skill_cost_scale_bp(skill_id, level) // 10_000)


def project_special_skill_cooldown_ms(skill_id: int, level: int) -> int:
    balance = PROJECT_SPECIAL_SKILL_BALANCE[skill_id]
    reduction = balance.get("cooldown_reduction_ms_per_upgrade", 0)
    return max(
        1_000,
        balance["cooldown_ms"]
        - reduction * _project_special_skill_upgrade_count(level),
    )


# Nya 2.1.1 ships these forbidden skills with placeholder combat rows
# (10-second cooldown, no consume, and no authored damage value).  Keep the
# project balance in one auditable table instead of silently treating those
# placeholders as official values.
FORBIDDEN_SKILL_BALANCE: dict[int, dict[str, int]] = {
    4_005: {"cooldown_ms": 180_000, "max_mp_percent": 25, "zq_cost": 500, "damage_percent": 260},
    4_006: {"cooldown_ms": 300_000, "max_mp_percent": 35, "zq_cost": 1_500, "damage_percent": 0},
    4_007: {"cooldown_ms": 300_000, "max_mp_percent": 30, "zq_cost": 1_200, "damage_percent": 0},
    4_008: {"cooldown_ms": 240_000, "max_mp_percent": 25, "zq_cost": 800, "damage_percent": 450},
    4_010: {"cooldown_ms": 180_000, "max_mp_percent": 30, "zq_cost": 1_000, "damage_percent": 360},
    4_011: {"cooldown_ms": 240_000, "max_mp_percent": 35, "zq_cost": 1_200, "damage_percent": 320},
    # Rinne Tensei pays this cost and cooldown once per revived player.
    4_012: {"cooldown_ms": 180_000, "max_mp_percent": 30, "zq_cost": 1_500, "damage_percent": 0},
}


PROJECT_ROOT = Path(__file__).resolve().parents[1]


GAME_DATA_PATH = Path(
    os.environ.get(
        "NARUTO_GAME_DATA_PATH",
        str(
            PROJECT_ROOT
            / "www"
            / "act_web_nya_208_isolated"
            / "dat"
            / "GameData.dat"
        ),
    )
)


EDITOR_PROJECT_PATH = PROJECT_ROOT / "www" / "editor_workspace" / "project.json"


EDITOR_RUNTIME = RuntimeConfig(EDITOR_PROJECT_PATH)


LOCALIZATION_MAP_PATH = PROJECT_ROOT / "www" / "act_web_tiyan" / "localization" / "t2s.txt"


def _load_simplified_translation() -> dict[int, str]:
    """Load the same Traditional-to-Simplified map used by the editor."""
    try:
        lines = LOCALIZATION_MAP_PATH.read_text(encoding="utf-8").replace("\r", "").splitlines()
        if len(lines) >= 2 and len(lines[0]) == len(lines[1]):
            return str.maketrans(dict(zip(lines[0], lines[1])))
    except (OSError, UnicodeError):
        pass
    return {}


SIMPLIFIED_TRANSLATION = _load_simplified_translation()


def _skill_requirement_rows(packed: str) -> tuple[tuple[int, int], ...]:
    """Decode compact copies of the original client's SkillReqTable rows."""
    return tuple(
        tuple(int(value) for value in row.split(","))
        for row in packed.split(";")
    )


# Rows are indexed from skill level 2 through the local character cap (120).
# Normal rows are (coins, chakra essence); family rows are (essence, coins).
NORMAL_SKILL_REQUIREMENTS = _skill_requirement_rows(
    "4,62;9,75;16,88;24,101;31,113;40,126;50,138;81,151;100,163;124,177;187,189;228,202;326,214;386,227;453,239;530,254;616,266;715,279;823,291;943,304;943,316;943,330;1077,342;1224,355;1387,367;1564,380;1756,392;2200,405;2452,418;2721,431;3016,485;3331,498;3672,522;4039,544;4850,574;5299,601;5779,632;6835,663;8030,697;8680,732;10104,770;10876,808;14419,939;16483,990;18758,1042;19982,1096;22603,1153;25473,1214;27007,1278;30280,1344;33840,1412;37704,1485;41889,1560;44107,1639;48806,1720;53868,1807;74721,2228;81652,2339;89056,2454;96950,2574;116340,2921;139608,3505;167529,4206;201035,5047;241242,6056;289490,7267;347388,8720;416866,10000;500239,10000;600287,10000;720344,10000;864413,10000;1037296,10000;1244755,10000;1493706,10000;1792447,10000;2150936,10000;2581123,10000;3097348,10000;3407083,10000;3747791,10000;4122570,10000;4534827,10000;4988310,10000;5487141,10000;6035855,10000;6639441,10000;7303385,10000;8033724,10000;8837096,10000;9720806,10000;10692887,10000;11762176,10000;12938394,10000;14232233,10000;15655456,10000;17221002,10000;18943102,10000;20837412,10000;22921153,10000;25213268,10000;27734594,10000;30508053,10000;33558858,10000;36914743,10000;40606217,10000;44666838,10000;49133521,10000;54046873,10000;56749185,10000;59586644,10000;62565976,10000;65694274,10000;68978987,10000;72427936,10000;76049332,10000;79851798,10000;83844387,10000;88036606,10000"
)


FAMILY_SKILL_REQUIREMENTS = _skill_requirement_rows(
    "500,10000;550,11500;605,13225;665,15208;731,17489;804,20112;884,23128;972,26597;1069,30586;1175,35173;1292,40448;1421,46515;1563,53492;1719,61515;1890,70742;2079,81353;2286,93555;2514,107588;2765,123726;3041,142284;3345,163626;3679,188169;4046,216394;4450,248853;4895,286180;5384,329107;5922,378473;6514,435243;7165,500529;7881,575608;8669,661949;9535,761241;10000,875427;10000,1006741;10000,1157752;10000,1331414;10000,1531126;10000,1760794;10000,2024913;10000,2328649;10000,2677946;10000,3079637;10000,3541582;10000,4072819;10000,4683741;10000,5386302;10000,6194247;10000,7123384;10000,8191891;10000,9420674;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,10000000;10000,20000000;10000,30000000;10000,40000000;10000,50000000;10000,60000000;10000,70000000;10000,80000000;10000,90000000;10000,100000000;10000,110000000;10000,120000000"
)


class MapId(IntEnum):
    """Local map identifiers confirmed from GameData.dat String/Map."""

    KONOHA_VILLAGE = 100_000_000
    FINAL_VALLEY_SHALLOW = 101_010_000
    KONOHA_FOREST = 102_010_000


class MonsterTemplateId(IntEnum):
    """Monster templates used by the original Konoha Forest map."""

    THORN_SNAKE = 1_000_005


class ItemId(IntEnum):
    """Named items used by the local gameplay and protocol checks."""

    SMALL_RAMEN = 3_000_001
    HEALTH_POTION = SMALL_RAMEN
    SMALL_MILK = 4_000_001
    STARTER_GLOVES = 1_020_010
    RAIKIRI_BOOK = 6_000_013
    LIGHTNING_BALL_BOOK = 6_000_014
    CHIDORI_STREAM_BOOK = 6_000_015
    EXPANSION_SCROLL = 16_000_004
    SMALL_COUPON_GIFT = 11_000_101
    TOTSUKA_BLADE = 20_100_001
    OPENED_TOTSUKA_BLADE = 20_200_001
    TOTSUKA_FRAGMENT_1 = 16_000_110
    TOTSUKA_FRAGMENT_2 = 16_000_111
    TOTSUKA_FRAGMENT_3 = 16_000_112
    TOTSUKA_FRAGMENT_4 = 16_000_113
    TOTSUKA_FRAGMENT_5 = 16_000_114
    TOTSUKA_FRAGMENT_6 = 16_000_115
    KAI_GUANG_HAMMER = 16_000_116
    KAI_GUANG_STONE = 16_000_117
    LING_HUA_STONE = 16_000_118
    LING_QI_WASH_STONE = 16_000_120


DEFAULT_MAP_ID = int(MapId.FINAL_VALLEY_SHALLOW)


DEFAULT_FOOTHOLD = 35


class StatType(IntEnum):
    """Flash CocoStatType values used for incremental character updates."""

    LEVEL = 4
    JOB = 5
    HP = 6
    MP = 7
    AP_ATK = 9
    AP_DEF = 10
    AP_DEX = 11
    AP_PHY = 12
    MAX_HP = 13
    MAX_MP = 14
    ATTACK = 16
    DEFENCE = 17
    CRITICAL = 18
    EVASION = 19
    ATTACK_SPEED = 20
    WALK_SPEED = 21
    ZQ = 22
    AVAILABLE_AP = 23
    AVAILABLE_SP = 24
    EXP = 25
    FAME = 26
    MONEY = 27
    MONEY_BIND = 28
    PET_LIMIT = 29
    CASH_BIND = 30
    CRIME = 33
    ANQI_TRIGGER = 35
    ADD_JOB_SKILL_LEVEL = 39
    ADD_WORLD_SKILL_LEVEL = 40
    DAMAGE_REFLECT = 41
    DAMAGE_REDUCE = 42
    IGNORE_DEF = 43


class CashShopCategory(IntEnum):
    """Original ShangCheng.yuanbao tab indexes used by CashShopWindow2.

    ⚠️ **下标就是客户端页签的下标**，两边必须一一对应。
    客户端真值来自 GameData 的 ``String/ShangCheng.yuanbao.tab0..tab7``（8 个），
    荣誉类是客户端**另外追加**的第 9 个面板页签、不走商品请求
    （``CashShopWindow2.as:129-138``），所以服务端这里只有 8 个。

    2026-09-26 补了两处（此前只到 ACTIVITY=6，与客户端对不上）：
      * 缺 ``WELFARE = 7``（福利类）—— 客户端点第 8 个页签发 categoryId=7，
        老代码 ``CashShopCategory(7)`` 直接抛 ValueError，回空列表；
      * 名次也核过：编辑器/夹具那边把 id 7 标成「荣誉类」，**与客户端不一致**。
    """

    COMMON = 0
    MEDICINE = 1
    SUMMONING = 2
    EQUIPMENT = 3
    GEM = 4
    BOND = 5
    ACTIVITY = 6
    WELFARE = 7


class EquipmentPosition(IntEnum):
    """Original negative character-equipment slots."""

    WEAPON = -1
    GLOVES = -2
    CLOTHES = -3
    HEADBAND = -4
    BELT = -5
    SHOES = -6
    HAT = -7
    NECKLACE = -8
    RING = -9
    BRACELET = -10
    BAG = -11
    CLOAK = -12
    SPECIAL = -20
    TRANSFORM = -21
    BADGE = -22
    LING_QI = -23
    REN_JU = -24
    COUPLE_RING = -50
    NINJA_TOOL_SWORD = -100
    NINJA_TOOL_MIRROR = -101
    KUN_CHONG_A = -200
    KUN_CHONG_B = -201
    KUN_CHONG_C = -202
    KUN_CHONG_D = -203
    KUN_CHONG_BAG = -205


class PetEquipmentPosition(IntEnum):
    """Positive equipment slots stored inside one CocoPet."""

    ARMOR = 1
    CLAW = 2
    CHARM = 3
    HELMET = 4
    TRANSFORM = 5


class EquipmentAttribute(IntEnum):
    """CocoEquip base-attribute identifiers."""

    MAX_HP = 1
    MAX_MP = 2
    ATTACK = 4
    DEFENCE = 5
    CRITICAL = 6
    EVASION = 7
    ATTACK_SPEED = 8
    WALK_SPEED = 9
    ATTACK_RATE = 11
    DAMAGE_REFLECT = 12
    DAMAGE_REDUCE = 13
    IGNORE_DEFENCE = 14
    ANQI_TRIGGER = 15
    FIX_ATTACK_RATE = 16
    ANTI_SEAL_PET = 24
    MOB_EXP = 25


class EliteAttribute(IntEnum):
    """SubAttrType identifiers rendered by the client's built-in elite markers."""

    MONEY = 0
    MAX_HP = 1
    ATTACK = 4
    DEFENCE = 5
    CRITICAL = 6
    EVASION = 7
    VIOLENT = 16


EQUIPMENT_POSITION_BY_TYPE = {
    101: EquipmentPosition.WEAPON,
    102: EquipmentPosition.GLOVES,
    103: EquipmentPosition.CLOTHES,
    104: EquipmentPosition.HEADBAND,
    105: EquipmentPosition.BELT,
    106: EquipmentPosition.SHOES,
    107: EquipmentPosition.HAT,
    108: EquipmentPosition.NECKLACE,
    109: EquipmentPosition.RING,
    110: EquipmentPosition.BRACELET,
    111: EquipmentPosition.BAG,
    112: EquipmentPosition.CLOAK,
    120: EquipmentPosition.SPECIAL,
    121: EquipmentPosition.TRANSFORM,
    131: EquipmentPosition.KUN_CHONG_BAG,
    141: EquipmentPosition.BADGE,
    1710: EquipmentPosition.NINJA_TOOL_SWORD,
    1720: EquipmentPosition.NINJA_TOOL_MIRROR,
}


EQUIPMENT_TYPE_NAME_BY_TYPE = {
    **{equipment_type: f"Equip{chr(ord('A') + equipment_type - 101)}" for equipment_type in range(101, 113)},
    120: "EquipS1",
    121: "EquipSZ",
    131: "KunChong",
    141: "HuiZhang",
    1710: "Jian",
    1720: "Jing",
    201: "PetA",
    202: "PetB",
    203: "PetC",
    204: "PetD",
    205: "PetE",
}


EQUIPMENT_ATTRIBUTE_BY_NAME = {
    "maxhp": EquipmentAttribute.MAX_HP,
    "maxmp": EquipmentAttribute.MAX_MP,
    "atk": EquipmentAttribute.ATTACK,
    "def": EquipmentAttribute.DEFENCE,
    "bsk": EquipmentAttribute.CRITICAL,
    "avd": EquipmentAttribute.EVASION,
    "atkspeed": EquipmentAttribute.ATTACK_SPEED,
    "wlkspeed": EquipmentAttribute.WALK_SPEED,
    "atk_rate": EquipmentAttribute.ATTACK_RATE,
    "damage_reflect": EquipmentAttribute.DAMAGE_REFLECT,
    "damage_reduce": EquipmentAttribute.DAMAGE_REDUCE,
    "ignore_def": EquipmentAttribute.IGNORE_DEFENCE,
    "anqi_trigger": EquipmentAttribute.ANQI_TRIGGER,
    "fix_atk_rate": EquipmentAttribute.FIX_ATTACK_RATE,
    "anti_seal_pet": EquipmentAttribute.ANTI_SEAL_PET,
    "mob_exp": EquipmentAttribute.MOB_EXP,
}


class QuestObjectiveKind(str, Enum):
    """Original GameData quest condition keys supported by the local engine."""

    MONSTER = "mob"
    ITEM = "item"
    NPC = "npc"
    PET = "pet"
    EQUIPMENT = "equip"
    USE_ITEM = "useitem"
    LEVEL = "lvmin"


# The old guides identify source monsters but not percentages. The existing
# editable 0.3% card rate controls whether a mapped source produces one card.
# IDs are resolved from the active Nya 2.1.1 GameData, not invented rewards.
GUIDE_CARD_DROP_SOURCE_ITEMS: dict[str, tuple[int, ...]] = {
    "化灵木巢": (12_100_001, 12_100_007, 12_100_016, 12_100_006, 12_100_002),
    "卡多的暴民": (12_100_014,),
    "吞灵土蛊": (12_100_004, 12_100_008, 12_100_020, 12_100_009, 12_100_017),
    "噬灵之蝎": (12_100_019, 12_100_018, 12_100_022, 12_100_023, 12_100_024, 12_100_021),
    "怨念白羊": (12_100_011,),
    "恶灵咒羊": (12_100_012,),
    "残暴刁猴": (12_100_010, 12_100_013),
}


@dataclass(frozen=True)
class QuestObjective:
    """One completion condition decoded from the original quest check phase."""

    kind: QuestObjectiveKind
    index: int
    target_id: int
    count: int
    map_id: int = 0
    source_monster_id: int = 0
    turn_in_npc_id: int = 0

    @property
    def progress_key(self) -> str:
        """Use the same dictionary key selected by QuestInfoData.getConditionData."""
        return str(self.index if self.kind == QuestObjectiveKind.LEVEL else self.target_id)


@dataclass(frozen=True)
class QuestItemReward:
    """One original quest item/equipment reward with an optional job restriction."""

    item_id: int
    count: int
    job: int = 0


@dataclass(frozen=True)
class OriginalQuestDefinition:
    """Playable subset of one original Quest node from GameData.dat."""

    quest_id: int
    name: str
    quest_type: str
    start_npc_id: int
    end_npc_id: int
    min_level: int
    max_level: int
    prerequisite_ids: tuple[int, ...]
    objectives: tuple[QuestObjective, ...]
    reward_exp: int
    reward_money: int
    reward_zq: int
    item_rewards: tuple[QuestItemReward, ...]
    start_dialogues: tuple[str, ...]
    complete_dialogues: tuple[str, ...]
    incomplete_dialogues: tuple[tuple[str, int, str], ...]
    supported: bool


@dataclass(frozen=True)
class AchievementDefinition:
    """One original ChengJiu node and its server-evaluated condition."""

    tab_id: int
    index: int
    condition_type: str
    source_id: int
    target_value: int
    point: int
    title: str
    rewards: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class CardItemRequirement:
    """One card and quantity required by an original collection node."""

    item_id: int
    count: int
    map_id: int
    monster_id: int


@dataclass(frozen=True)
class CardNodeDefinition:
    """One five-card collection set decoded from GameData.dat."""

    level: int
    node_id: int
    name: str
    gain_ap: int
    items: tuple[CardItemRequirement, ...]


@dataclass
class MonsterState:
    """Runtime state for one monster loaded from the current map."""

    object_id: int = 2001
    template_id: int = int(MonsterTemplateId.THORN_SNAKE)
    x: int = 435
    y: int = 441
    foothold: int = DEFAULT_FOOTHOLD
    first_attack: int = 0
    max_hp: int = 300
    hp: int = 300
    experience: int = 25
    respawn_at: float = 0.0
    spawn_x: int = 435
    spawn_y: int = 441
    spawn_foothold: int = DEFAULT_FOOTHOLD
    base_max_hp: int = 300
    base_experience: int = 25
    respawn_seconds: float = 0.0
    elite_affixes: tuple["EliteAffix", ...] = ()
    frenzied: bool = False
    frenzy_attack_multiplier: float = 1.0
    frenzy_defence_multiplier: float = 1.0
    frenzy_speed_multiplier: float = 1.0
    frenzy_chase_distance: int = 0
    attacked_by_mob: bool = False
    target_x: int = 0
    target_y: int = 0
    patrol_left: int = 435
    patrol_right: int = 435
    authored_patrol_left: int | None = None
    authored_patrol_right: int | None = None
    move_sequence: int = 0
    next_move_at: float = 0.0
    next_attack_at: float = 0.0
    facing_right: bool = True
    target_character_id: int = 0
    engaged_character_ids: set[int] = field(default_factory=set)
    returning_home: bool = False
    client_velocity_x: int = 0
    client_velocity_y: int = 0
    client_movement_action: int = 1
    client_foothold: int = DEFAULT_FOOTHOLD
    last_movement_broadcast_at: float = 0.0
    movement_distance_remainder: float = 0.0
    patrol_moving: bool = False
    patrol_phase_until: float = 0.0
    attack_animation_until: float = 0.0
    motion_origin_x: int = 0
    motion_origin_y: int = 0
    motion_destination_x: int = 0
    motion_destination_y: int = 0
    motion_started_at: float = 0.0
    motion_ends_at: float = 0.0
    knockback_until: float = 0.0
    knockback_target_x: int = 0
    knockback_target_y: int = 0
    knockback_report_x: int = 0
    knockback_report_y: int = 0
    knockback_reported: bool = False
    skill_statuses: dict[str, dict[str, int | float]] = field(default_factory=dict)
    immobile: bool = False
    copy_affinity: int = -1
    copy_spawned_at: float = 0.0


@dataclass(frozen=True)
class EliteAffix:
    """One original Mob.info.bianyi enhancement and its client marker."""

    attr_type: int
    value: int
    probability_per_10k: int


@dataclass(frozen=True)
class MonsterAttackDefinition:
    """One authored Mob.info.skill row used by server-owned combat AI."""

    action: int
    skill_id: int
    skill_level: int
    attack_after_ms: int
    probability: int


@dataclass(frozen=True)
class MonsterDefinition:
    """Combat values read from the original Mob section."""

    name: str
    max_hp: int
    experience: int
    level: int
    attack: int
    defence: int
    evasion: int
    critical: int
    fixed_damage: int
    boss: bool
    speed: int
    can_jump: bool
    area_chase: int
    pet_link: int
    pet_aptitude: int
    attacks: tuple[MonsterAttackDefinition, ...]
    elite_candidates: tuple[EliteAffix, ...]


@dataclass(frozen=True)
class EquipmentDefinition:
    """Wear restrictions and original slot for one equipment template."""

    item_id: int
    position: EquipmentPosition | PetEquipmentPosition
    required_level: int
    required_job: int
    stage: int
    next_item_id: int
    type_name: str
    base_attr_type: int
    base_attr_value: int
    max_endure: int
    face: int = 0
    template_attributes: tuple[tuple[int, int], ...] = ()
    additional_attributes: tuple[tuple[int, int], ...] = ()
    holy_attributes: tuple[tuple[int, int, int], ...] = ()
    special_attributes: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class SkillDefinition:
    """Learn, consume, damage, and targeting data read from the original Skill section."""

    skill_id: int
    required_level: int
    book_item_id: int
    mp_costs: dict[int, int]
    cooldown_seconds: dict[int, float]
    cooldown_base: float
    cooldown_per_level: float
    zq_cost_per_level: int
    damage_base: float
    damage_per_level: float
    multi_target: bool
    required_skill_id: int = 0
    required_mai: int = 0
    required_xielunyan: int = 0
    required_family_contribution: int = 0
    target_type: int = 1
    effect_type: str = "attack"
    effect_value_base: float = 0
    effect_value_per_level: float = 0
    effect_duration_base_ms: int = 0
    effect_duration_per_level_ms: int = 0
    trigger_base: float = 100
    trigger_per_level: float = 0
    effect_value2_base: float = 0
    effect_value2_per_level: float = 0
    range_type: int = 0
    range_base: float = 0
    range_per_level: float = 0
    range_max: float = 0
    max_range: float = 0
    fire_local: bool = False
    client_hit_trigger: bool = False
    opposite_skill_id: int = 0
    defence_probability_base: float = 0
    defence_probability_per_level: float = 0
    debuff_transfer_probability: float = 0
    trigger_skill_id: int = 0

    def mp_cost(self, level: int) -> int:
        """Return the exact configured cost, clamping above the available table."""
        if not self.mp_costs:
            return 0
        bounded_level = min(max(1, level), max(self.mp_costs))
        return self.mp_costs.get(bounded_level, 0)

    def damage_percent(self, level: int) -> int:
        """Convert the original additive attack effect into a total damage percentage."""
        forbidden_balance = FORBIDDEN_SKILL_BALANCE.get(self.skill_id)
        if forbidden_balance is not None and forbidden_balance["damage_percent"] > 0:
            return forbidden_balance["damage_percent"]
        # 神罗天征（4009）的 effect.valueBase/valueLevel 是击退效果参数，
        # 不是伤害加成。客户端技能说明单独规定其伤害为 110% + 每级 1%。
        if self.skill_id == 4_009 and self.effect_type == "knock_back":
            return max(25, 110 + max(1, level))
        return max(25, round(100 + self.damage_base + self.damage_per_level * level))

    def cooldown_ms(self, level: int) -> int:
        """Return the original per-level cooldown or its base/level fallback in milliseconds."""
        forbidden_balance = FORBIDDEN_SKILL_BALANCE.get(self.skill_id)
        if forbidden_balance is not None:
            return forbidden_balance["cooldown_ms"]
        project_balance = PROJECT_SPECIAL_SKILL_BALANCE.get(self.skill_id)
        if project_balance is not None:
            return project_special_skill_cooldown_ms(self.skill_id, level)
        if self.skill_id == SHINRA_TENSEI_SKILL_ID:
            return SHINRA_TENSEI_FIXED_COOLDOWN_MS
        seconds = self.cooldown_seconds.get(level)
        if seconds is None:
            seconds = self.cooldown_base + self.cooldown_per_level * level
        return max(0, round(seconds * 1_000))

    def zq_cost(self, level: int) -> int:
        """Return the configured cast-time chakra-essence cost for this level."""
        forbidden_balance = FORBIDDEN_SKILL_BALANCE.get(self.skill_id)
        if forbidden_balance is not None:
            return forbidden_balance["zq_cost"]
        project_balance = PROJECT_SPECIAL_SKILL_BALANCE.get(self.skill_id)
        if project_balance is not None:
            return project_special_skill_zq_cost(self.skill_id, level)
        return max(0, self.zq_cost_per_level * level)

    def effect_value(self, level: int) -> float:
        """Return the authored Buff magnitude for one learned level."""
        return self.effect_value_base + self.effect_value_per_level * level

    def effect_value2(self, level: int) -> float:
        """Return the authored secondary magnitude used by compound effects."""
        return self.effect_value2_base + self.effect_value2_per_level * level

    def effect_range(self, level: int) -> float:
        """Return the authored cast radius/range, including the original cap."""
        value = self.range_base + self.range_per_level * max(1, level)
        if self.range_max > 0:
            value = min(value, self.range_max)
        if self.max_range > 0 and value <= 0:
            value = self.max_range
        if value > 0:
            return min(value, 500.0)
        return {1: 150.0, 2: 350.0, 3: 250.0, 4: 500.0}.get(
            self.range_type,
            350.0,
        )

    def effect_duration_ms(self, level: int) -> int:
        """Return the authored Buff duration for one learned level."""
        return max(
            0,
            round(self.effect_duration_base_ms + self.effect_duration_per_level_ms * level),
        )

    def trigger_percent(self, level: int) -> float:
        """Return the authored trigger chance clamped to a normal percentage."""
        return max(0.0, min(100.0, self.trigger_base + self.trigger_per_level * level))

    def upgrade_requirements(self, next_level: int) -> tuple[int, int]:
        """Return the original coin cost and accumulated mastery requirement."""
        row_index = next_level - 2
        if not 0 <= row_index < len(NORMAL_SKILL_REQUIREMENTS):
            return 0, 0
        if self.skill_id // 100 in {31, 32}:
            mastery, coins = FAMILY_SKILL_REQUIREMENTS[row_index]
            return coins, mastery
        return NORMAL_SKILL_REQUIREMENTS[row_index]


@dataclass(frozen=True)
class PetSkillDefinition:
    """Server-relevant fields shared by every active and passive pet skill."""

    skill_id: int
    target_type: int
    for_player: bool
    effect_type: str
    value_base: float
    value_per_level: float
    duration_base_ms: int
    duration_per_level_ms: int
    trigger_base: float
    trigger_per_level: float

    def value(self, level: int) -> float:
        return self.value_base + self.value_per_level * level

    def duration_ms(self, level: int) -> int:
        return max(0, round(self.duration_base_ms + self.duration_per_level_ms * level))

    def trigger_percent(self, level: int) -> float:
        return max(0.0, min(100.0, self.trigger_base + self.trigger_per_level * level))


@dataclass(frozen=True)
class ItemDefinition:
    """Common item metadata and usable effects decoded from GameData.dat."""

    item_id: int
    section: str
    name: str
    description: str
    price: int
    required_level: int
    stack_max: int
    time_limit: int
    use_type: str
    hp_restore: int
    mp_restore: int
    skill_id: int
    contents: tuple[tuple[int, int], ...]
    money_reward: int
    coupon_reward: int
    use_all: bool
    parameters: dict[str, Any] = field(default_factory=dict, compare=False)
    # `info.preview == 1`：原版先弹 `SelectGiftWindow` 再使用；对 libao/libao_fufei
    # 来说 `params.money.point/cash/cashbind` 是**开启成本**，不是奖励。
    preview: int = 0


@dataclass(frozen=True)
class NpcState:
    """One original NPC placement and its local dialogue text."""

    object_id: int
    template_id: int
    x: int
    y: int
    rx0: int
    rx1: int
    direction: int
    foothold: int
    name: str
    dialogue: str


@dataclass(frozen=True)
class PortalState:
    """One original portal edge read from a map definition."""

    portal_id: str
    portal_type: int
    target_map_id: int
    target_portal_name: str
    name: str
    x: int
    y: int


@dataclass(frozen=True)
class FootholdState:
    """One walkable map segment used by authoritative monster movement."""

    foothold_id: int
    x1: int
    y1: int
    x2: int
    y2: int
    previous_id: int = 0
    next_id: int = 0

    @property
    def left(self) -> int:
        return min(self.x1, self.x2)

    @property
    def right(self) -> int:
        return max(self.x1, self.x2)

    def y_at(self, x: int) -> int:
        if self.x1 == self.x2:
            return min(self.y1, self.y2)
        ratio = (max(self.left, min(self.right, x)) - self.x1) / (self.x2 - self.x1)
        return round(self.y1 + (self.y2 - self.y1) * ratio)


@dataclass(frozen=True)
class LadderRopeState:
    """One authored vertical connector used by Nya's monster path finder."""

    ladder_rope_id: int
    x: int
    y1: int
    y2: int
    is_ladder: bool

    @property
    def top(self) -> int:
        return min(self.y1, self.y2)

    @property
    def bottom(self) -> int:
        return max(self.y1, self.y2)


@dataclass(frozen=True)
class MapItemState:
    """One authored floating or touch-triggered item embedded in a map."""

    placement_index: int
    item_id: int
    x: int
    y: int
    money: int = 0
    persistent: bool = False


@dataclass(frozen=True)
class MapDefinition:
    """Minimal map runtime data extracted from GameData.dat."""

    map_id: int
    name: str
    return_map_id: int
    required_level: int
    portals: dict[str, PortalState]
    footholds: dict[int, FootholdState]
    ladder_ropes: tuple[LadderRopeState, ...]
    npcs: tuple[NpcState, ...]
    monsters: tuple[MonsterState, ...]
    items: tuple[MapItemState, ...]

    def foothold_below(self, x: int, y: int) -> FootholdState | None:
        """Resolve the same nearest walkable floor used for authored spawns."""
        candidates = [
            (floor.y_at(x) - y, floor)
            for floor in self.footholds.values()
            if floor.x1 != floor.x2
            and floor.left <= x <= floor.right
            and floor.y_at(x) >= y - 20
        ]
        if candidates:
            return min(candidates, key=lambda value: value[0])[1]
        overlapping = [
            floor
            for floor in self.footholds.values()
            if floor.x1 != floor.x2 and floor.left <= x <= floor.right
        ]
        return min(overlapping, key=lambda floor: abs(floor.y_at(x) - y), default=None)

    def ground_position(
        self,
        x: int,
        y: int,
        foothold_id: int = 0,
    ) -> tuple[int, int, int]:
        """Project a runtime spawn onto a real walkable foothold in this map."""
        walkable = [floor for floor in self.footholds.values() if floor.x1 != floor.x2]
        floor = self.footholds.get(foothold_id)
        if floor is not None and (floor.x1 == floor.x2 or not floor.left <= x <= floor.right):
            floor = None
        floor = floor or self.foothold_below(x, y)
        if floor is None and walkable:
            floor = min(
                walkable,
                key=lambda candidate: (
                    max(candidate.left - x, 0, x - candidate.right) ** 2
                    + (candidate.y_at(max(candidate.left, min(candidate.right, x))) - y) ** 2
                ),
            )
        if floor is None:
            return x, y, foothold_id
        grounded_x = max(floor.left, min(floor.right, x))
        return grounded_x, floor.y_at(grounded_x), floor.foothold_id

    @staticmethod
    def _ground_transition_x(
        source: FootholdState,
        destination: FootholdState,
    ) -> int:
        endpoints = (
            (source.x1, source.y1, destination.x1, destination.y1),
            (source.x1, source.y1, destination.x2, destination.y2),
            (source.x2, source.y2, destination.x1, destination.y1),
            (source.x2, source.y2, destination.x2, destination.y2),
        )
        closest = min(
            endpoints,
            key=lambda value: (value[0] - value[2]) ** 2 + (value[1] - value[3]) ** 2,
        )
        return closest[0]

    def _monster_path_edges(
        self,
    ) -> dict[int, list[tuple[int, str, int]]]:
        """Build Nya-compatible ground and ladder/rope path connections."""
        edges: dict[int, list[tuple[int, str, int]]] = {
            foothold_id: [] for foothold_id in self.footholds
        }

        def add_edge(source_id: int, destination_id: int, kind: str, x: int) -> None:
            if source_id == destination_id or destination_id not in edges:
                return
            edge = (destination_id, kind, x)
            if edge not in edges[source_id]:
                edges[source_id].append(edge)

        for floor in self.footholds.values():
            if floor.x1 == floor.x2:
                continue
            for neighbor_id in (floor.previous_id, floor.next_id):
                neighbor = self.footholds.get(neighbor_id)
                if neighbor is None or neighbor.x1 == neighbor.x2:
                    continue
                transition_x = self._ground_transition_x(floor, neighbor)
                add_edge(floor.foothold_id, neighbor_id, "ground", transition_x)
                add_edge(
                    neighbor_id,
                    floor.foothold_id,
                    "ground",
                    self._ground_transition_x(neighbor, floor),
                )

        for connector in self.ladder_ropes:
            intersecting: list[tuple[int, int]] = []
            below: list[tuple[int, int]] = []
            for floor in self.footholds.values():
                if floor.x1 == floor.x2 or not floor.left <= connector.x <= floor.right:
                    continue
                floor_y = floor.y_at(connector.x)
                if connector.top - 20 <= floor_y <= connector.bottom:
                    intersecting.append((floor.foothold_id, floor_y))
                elif floor_y > connector.bottom:
                    below.append((floor.foothold_id, floor_y))
            if below:
                intersecting.append(min(below, key=lambda value: value[1]))
            connected = sorted(set(intersecting), key=lambda value: value[1])
            for source_id, _ in connected:
                for destination_id, _ in connected:
                    add_edge(source_id, destination_id, "ladder", connector.x)

        # Several original maps encode stairs as a vertical foothold rather
        # than a LadderRope node.  The old path builder skipped those segments,
        # leaving a boss on one platform with no route to a player on the next
        # platform.  Treat the nearest horizontal floors at the two ends of a
        # vertical segment as the same authored transition.  This preserves
        # server-side floor grounding while allowing the existing teleport
        # fragment to perform the vertical step on the client.
        for connector in self.footholds.values():
            if connector.x1 != connector.x2:
                continue
            connector_top = min(connector.y1, connector.y2)
            connector_bottom = max(connector.y1, connector.y2)
            endpoint_floors: list[tuple[int, int, int]] = []
            for floor in self.footholds.values():
                if floor.x1 == floor.x2 or not floor.left <= connector.x1 <= floor.right:
                    continue
                floor_y = floor.y_at(connector.x1)
                distance_to_top = abs(floor_y - connector_top)
                distance_to_bottom = abs(floor_y - connector_bottom)
                endpoint_floors.append(
                    (floor.foothold_id, floor_y, min(distance_to_top, distance_to_bottom))
                )
            if not endpoint_floors:
                continue
            top_candidates = [
                value for value in endpoint_floors if value[1] <= connector_top + 8
            ]
            bottom_candidates = [
                value for value in endpoint_floors if value[1] >= connector_bottom
            ]
            if not top_candidates or not bottom_candidates:
                continue
            top_floor = max(
                top_candidates,
                key=lambda value: (value[1], -value[2]),
            )
            bottom_floor = min(
                bottom_candidates,
                key=lambda value: (value[1], value[2]),
            )
            if (
                top_floor[0] == bottom_floor[0]
                or abs(top_floor[1] - connector_top) > 64
                or abs(bottom_floor[1] - connector_bottom) > 64
            ):
                continue
            add_edge(top_floor[0], bottom_floor[0], "ladder", connector.x1)
            add_edge(bottom_floor[0], top_floor[0], "ladder", connector.x1)
        return edges

    def monster_path_next_edge(
        self,
        source_foothold_id: int,
        destination_foothold_id: int,
    ) -> tuple[int, str, int] | None:
        """Return the first original path-finder transition toward a target floor."""
        if source_foothold_id == destination_foothold_id:
            return None
        edges = self._monster_path_edges()
        if source_foothold_id not in edges or destination_foothold_id not in edges:
            return None
        queue = [source_foothold_id]
        previous: dict[int, tuple[int, str, int] | None] = {
            source_foothold_id: None
        }
        for current_id in queue:
            for destination_id, kind, transition_x in edges[current_id]:
                if destination_id in previous:
                    continue
                previous[destination_id] = (current_id, kind, transition_x)
                if destination_id == destination_foothold_id:
                    queue.clear()
                    break
                queue.append(destination_id)
        if destination_foothold_id not in previous:
            return None
        cursor = destination_foothold_id
        while True:
            step = previous[cursor]
            if step is None:
                return None
            parent_id, kind, transition_x = step
            if parent_id == source_foothold_id:
                return cursor, kind, transition_x
            cursor = parent_id

    def spawn_portal(self) -> PortalState | None:
        """Return the map's explicit spawn portal, or its first portal as a fallback."""
        for portal in self.portals.values():
            if portal.name == "sp" or portal.portal_type in (-1, 0):
                return portal
        return next(iter(self.portals.values()), None)

    def portal_named(self, name: str) -> PortalState | None:
        """Find the destination portal named by the source map's `tn` field."""
        return next((portal for portal in self.portals.values() if portal.name == name), None)

    def arrival_portal(
        self,
        source_map_id: int,
        source_portal: PortalState,
    ) -> PortalState | None:
        """Resolve only an authored destination or the one known malformed copy exit."""
        named_matches = [
            portal
            for portal in self.portals.values()
            if source_portal.target_portal_name
            and portal.name == source_portal.target_portal_name
        ]
        if len(named_matches) == 1:
            return named_matches[0]

        strict_reverse_matches = [
            portal
            for portal in self.portals.values()
            if portal.target_map_id == source_map_id
            and portal.target_portal_name == source_portal.name
        ]
        if len(strict_reverse_matches) == 1:
            return strict_reverse_matches[0]

        reverse_matches = [
            portal for portal in self.portals.values() if portal.target_map_id == source_map_id
        ]
        if len(reverse_matches) == 1:
            return reverse_matches[0]

        # First Training Ground is the only local map whose authored exit has neither `tn`
        # nor a reverse edge. Its original return destination is Konoha's west gate.
        if (
            source_map_id == 401_000_000
            and self.map_id == 100_000_000
            and not source_portal.target_portal_name
        ):
            return self.portal_named("west01")
        return None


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


class GameDataCatalog:
    """Lazy view of every map, portal, NPC, and monster in local GameData.dat."""

    MAP_SECTION_PREFIX = "Map"
    INVALID_TARGET_MAP_ID = 999_999_999
    NPC_OBJECT_ID_BASE = 100_000
    MONSTER_OBJECT_ID_BASE = 200_000
    PLAYER_VISIBLE_MAP_NAME_OVERRIDES = {
        400_000_900: "通天塔",
    }
    ITEM_SECTION_NAMES = (
        "XiaoHao",
        "BuffWuPin",
        "JiNengShu",
        "JiNengCanJuan",
        "LiBao",
        "CaiLiao",
        "FuZhuWuPin",
        "TeShuWuPin",
        "RenWuWuPin",
        "BaoShi",
        "ZhuangBei",
        "ShenQi",
        "LingQi",
        "HunJie",
        "RenJu",
    )
    PERMANENT_RAIN_MAP_IDS = frozenset(
        {
            109_010_000,
            109_020_000,
            109_040_000,
            110_010_000,
            110_020_000,
            110_040_000,
            112_010_000,
            112_020_000,
            112_030_000,
            112_040_000,
        }
    )
    PERMANENT_FOG_MAP_IDS = frozenset(
        {
            111_010_000,
            111_020_000,
            111_030_000,
            111_040_000,
            112_010_000,
            112_020_000,
            112_030_000,
            112_040_000,
        }
    )
    WEATHER_IMMUNE_MAP_IDS = frozenset(
        {112_010_000, 112_020_000, 112_030_000, 112_040_000}
    )
    INDOOR_MAP_ID_OVERRIDES = frozenset(
        {
            107_010_000,
            107_020_000,
            107_030_000,
            108_010_000,
            108_020_000,
            108_030_000,
            108_040_000,
            110_030_000,
        }
    )
    OUTDOOR_MAP_ID_OVERRIDES = frozenset(
        {
            100_000_000,
            100_010_000,
            100_020_000,
            100_030_000,
            104_010_000,
            106_020_000,
            106_030_000,  # 晓组织巢穴：名称含“巢穴”，但地图本身属于室外区域。
            109_040_000,
            110_040_000,
            111_010_000,
            112_010_000,
            112_020_000,
            112_030_000,
            112_040_000,
            401_000_000,
            401_000_002,
            403_000_000,
            404_000_000,
            407_000_000,
            408_000_000,
            409_000_000,
            501_000_000,
            502_000_000,
            503_000_000,
            504_000_000,
            505_000_000,
            507_000_000,
        }
        | {451_000_000 + stage * 10_000 for stage in range(1, 21)}
    )
    INDOOR_MAP_NAME_MARKERS = (
        "民宅",
        "犬舍",
        "基地",
        "工厂",
        "巢穴",
        "研究所",
        "地窟",
        "洞窟",
        "宫殿",
        "玄廊",
        "回廊",
        "通天塔",
        "魂冢",
    )
    OUTDOOR_MAP_NAME_MARKERS = (
        "村",
        "森林",
        "密林",
        "秘林",
        "密境",
        "边境",
        "玄界",
        "浅滩",
        "溪谷",
        "大桥",
        "岩堆",
        "沙瀑",
        "南门",
        "之渊",
        "之巅",
        "之森",
        "之谷",
        "山脉",
        "圣地",
        "泥沼",
        "大门",
        "高台",
        "雨中小路",
        "演习场",
        "决斗场",
        "抉择",
        "战场",
        "竞技场",
        "考试",
        "水岸",
        "之桥",
        "砂境",
        "之丘",
        "忍传场",
        "守卫木叶",
        "尾兽来袭",
        "试练场",
        "试炼场",
        "波之国",
        "雷之国",
    )

    # ── 天气池（2026-10-27 用户改需求）────────────────────────────────────────
    # 原版**全服只有一条天气**：`Buff.Weather` 的 ratio 是「晴 34、其余九档各 11」（合计 133），
    # 服务端每 5 分钟摇一个全局值、`1570` 发给所有人（`Client.as:3790 onWeatherChange` 也只收一个
    # 类型号）。用户 2026-10-27 要求改成**每张大地图一个池**（木叶多晴、波之国多雨雾，
    # 差别别太大；没有对应大地图的散图各自一个池；副本大多晴天）⇒ **有意偏离原版**，
    # 登记在 **`真值/地图/天气特效.md` ⑧**（权重表与区间）＋ 编年史 **§3.303** ＋ 交接文档 §0 那条，
    # 别再"改回全局一条"。
    #
    # 权重一律写成 **(晴, 雨族, 雪族, 雾族)** 四族、**合计恒 133** —— 与原版同量纲，
    # 晴 = 类型 0，雨族 = 1/2/3，雪族 = 4/5/6，雾族 = 7/8/9，族内**均分**（原版族内三档
    # 的 ratio 本来就都是 11，没差别）。所以任何一张图的概率都能直接和原版比：
    # 原版晴 34/133 ≈ 25.6%，**野外**最高 木叶村 70/133 ≈ 52.6%、最低 雨隐村 10/133 ≈ 7.5%
    # （副本底色 120/133 ≈ 90% 是用户另一条口径「大部分副本统一为晴天」，不受这条区间管）。
    WEATHER_POOL_DEFAULT = (34, 33, 33, 33)
    ## 副本 / 战场 / 竞技场的底色：用户口径「大部分副本地图统一为晴天」⇒ 晴 90%。
    WEATHER_POOL_DUNGEON = (120, 5, 3, 5)
    ## 判"是不是副本"靠**区域号 ≥ 400**，但有两张大地图的图号挂在木叶（区域 100）下面：
    ## 跨服忍界战场 100020000、跨服竞技场 100030000 —— 玩法是跨服 PK，不是野外散步。
    ## 所以这里点名把它们也走副本底色（PK 图别拿天气挡视野），而不是在点名表里给它们
    ## 单独写一档"晴 86/92" —— 那种写法既压不过区域，又让"野外差别不过大"那条门误伤。
    WEATHER_POOL_DUNGEON_BIG_MAPS = frozenset({100_020_000, 100_030_000})
    ## 按**区域**（图号前 3 位）给差别：一张图没进下面的点名表就吃这条。
    WEATHER_POOL_BY_AREA = {
        100: (60, 30, 10, 33),   # 木叶村一族：晴明显多
        101: (40, 36, 10, 47),   # 终结谷浅滩一族：靠水，雨和雾都偏多
        102: (50, 33, 8, 42),    # 木叶森林一族：晴偏多、林间多雾
        103: (45, 36, 14, 38),   # 火之国边境：最接近原版，只把晴抬高一点
        104: (24, 52, 6, 51),    # 波之国：雨 + 雾 ≈ 77%（用户点名）
        105: (55, 27, 18, 33),   # 音隐边境（岩堆 / 沙瀑）：晴多、雪中等
        106: (62, 18, 20, 33),   # 砂之国边境：沙漠里晴最多、雨最少
        107: (70, 24, 12, 27),   # 巢穴 / 艺术研究所一族：室内为主
        108: (72, 27, 10, 24),   # 大蛇丸基地一族：同上
        109: (12, 72, 15, 34),   # 雨隐村：设定就是终年下雨
        110: (20, 52, 14, 47),   # 晓组织基地：阴雨 + 大雾
        111: (33, 24, 40, 36),   # 雷之国：雪山 + 雾
        112: (16, 66, 8, 43),    # 水之国：雨中小路（客户端 B 名单不画动态，只换状态图标）
    }
    ## 按**大地图**点名的差别，键 = 大地图图号（子图号清零）；命中就压过区域。
    WEATHER_POOL_BY_BIG_MAP = {
        100_000_000: (70, 24, 8, 31),    # 木叶村本村：晴 ≈ 53%（用户点名「木叶村晴天概率更大」）
        100_010_000: (64, 27, 10, 32),   # 忍者学校试炼场
        104_010_000: (20, 56, 5, 52),    # 波之国本岛：雨 + 雾 ≈ 81%（用户点名）
        104_020_000: (46, 40, 6, 41),    # 波之国民宅：室内，雨少一点、雾照旧
        104_030_000: (26, 54, 5, 48),    # 波之国大桥：海上
        109_010_000: (10, 76, 14, 33),   # 雨隐村本村
        112_040_000: (12, 70, 6, 45),    # 雨中小路（含子图 112040002）
        406_010_000: (88, 14, 5, 26),    # 迷路森林：副本里的例外，雾多
        410_000_000: (96, 12, 8, 17),    # 秽土转生：阴森
        462_030_000: (60, 22, 6, 45),    # 迷雾水岸：名字就写着雾
        466_100_000: (92, 15, 6, 20),    # 外道（含子图 466100002 Nya修炼场）
    }

    def __init__(self, path: Path = GAME_DATA_PATH):
        """Read GameData indexes and defer compressed maps, mobs, and skills until requested."""
        root = Amf3Reader(path.read_bytes()).read_value()
        if not isinstance(root, dict):
            raise ValueError("GameData.dat root must be an AMF3 object")
        self.raw_maps: dict[int, bytes | dict[str, Any]] = {}
        for section_name, section in root.items():
            if not section_name.startswith(self.MAP_SECTION_PREFIX) or not isinstance(section, dict):
                continue
            for raw_map_id, raw_map in section.items():
                self.raw_maps[int(raw_map_id)] = raw_map
        self.map_names = self._load_names(root, "Map")
        self.mob_names = self._load_names(root, "Mob")
        self.npc_strings = self._load_npc_strings(root)
        self.npc_functions = self._load_npc_functions(root)
        self.raw_mobs = root.get("Mob") if isinstance(root.get("Mob"), dict) else {}
        self.raw_characters = (
            root.get("M_Char") if isinstance(root.get("M_Char"), dict) else {}
        )
        self.raw_npcs = root.get("Npc") if isinstance(root.get("Npc"), dict) else {}
        self.raw_equipment = (
            root.get("ZhuangBei") if isinstance(root.get("ZhuangBei"), dict) else {}
        )
        self.raw_shen_qi = root.get("ShenQi") if isinstance(root.get("ShenQi"), dict) else {}
        self.raw_ling_qi = root.get("LingQi") if isinstance(root.get("LingQi"), dict) else {}
        self.raw_hun_jie = root.get("HunJie") if isinstance(root.get("HunJie"), dict) else {}
        self.raw_ren_ju = root.get("RenJu") if isinstance(root.get("RenJu"), dict) else {}
        self.raw_pets = root.get("Pet") if isinstance(root.get("Pet"), dict) else {}
        self.raw_mai = root.get("Mai") if isinstance(root.get("Mai"), dict) else {}
        self.raw_huodong = (
            root.get("Huodong") if isinstance(root.get("Huodong"), dict) else {}
        )
        self.raw_vip = root.get("Vip") if isinstance(root.get("Vip"), dict) else {}
        raw_banghui = (
            self._decode_section(root.get("BangHui"))
            if root.get("BangHui") is not None
            else {}
        )
        self.raw_banghui = raw_banghui if isinstance(raw_banghui, dict) else {}
        self.raw_skill_sections = root.get("Skill") if isinstance(root.get("Skill"), dict) else {}
        self.raw_quests = root.get("Quest") if isinstance(root.get("Quest"), dict) else {}
        self.raw_achievements = (
            root.get("ChengJiu") if isinstance(root.get("ChengJiu"), dict) else {}
        )
        self.raw_cards = root.get("Card") if isinstance(root.get("Card"), dict) else {}
        raw_gift = self._decode_section(root.get("Gift")) if root.get("Gift") is not None else {}
        self.raw_gift = raw_gift if isinstance(raw_gift, dict) else {}
        raw_xiuxing = (
            self._decode_section(root.get("XiuXing"))
            if root.get("XiuXing") is not None
            else {}
        )
        self.raw_xiuxing = raw_xiuxing if isinstance(raw_xiuxing, dict) else {}
        raw_huoyuedu = (
            self._decode_section(root.get("Huoyuedu"))
            if root.get("Huoyuedu") is not None
            else {}
        )
        self.raw_huoyuedu = raw_huoyuedu if isinstance(raw_huoyuedu, dict) else {}
        raw_muye_battle = (
            self._decode_section(root.get("MuyeBattle"))
            if root.get("MuyeBattle") is not None
            else {}
        )
        self.raw_muye_battle = (
            raw_muye_battle if isinstance(raw_muye_battle, dict) else {}
        )
        raw_local_pk = (
            self._decode_section(root.get("LocalPk"))
            if root.get("LocalPk") is not None
            else {}
        )
        self.raw_local_pk = raw_local_pk if isinstance(raw_local_pk, dict) else {}
        raw_pve = (
            self._decode_section(root.get("Pve"))
            if root.get("Pve") is not None
            else {}
        )
        self.raw_pve = raw_pve if isinstance(raw_pve, dict) else {}
        raw_pk = (
            self._decode_section(root.get("Pk"))
            if root.get("Pk") is not None
            else {}
        )
        self.raw_pk = raw_pk if isinstance(raw_pk, dict) else {}
        raw_spirit = (
            self._decode_section(root.get("Spirit"))
            if root.get("Spirit") is not None
            else {}
        )
        self.raw_spirit = raw_spirit if isinstance(raw_spirit, dict) else {}
        # 2026-10-22：意志表解码结果缓存。`spirit_items()` 旧实现每次调用都
        # `zlib.decompress` + AMF3 全量解码整张表（≈0.5ms/次），而拾取/卖出循环
        # 每件要调两次 ⇒ 一键卖出 20 件白烧 ~20ms，还把上面那场竞态的窗口放大到
        # 毫秒级。raw_spirit 构造后只读，缓存安全。
        self._spirit_items_cache: dict[int, dict[str, Any]] | None = None
        raw_spirit_strings = (
            self._decode_section(root.get("String", {}).get("Spirit"))
            if isinstance(root.get("String"), dict)
            and root.get("String", {}).get("Spirit") is not None
            else {}
        )
        self.spirit_strings = (
            raw_spirit_strings if isinstance(raw_spirit_strings, dict) else {}
        )
        raw_war_3v3 = (
            self._decode_section(root.get("War3V3"))
            if root.get("War3V3") is not None
            else {}
        )
        self.raw_war_3v3 = raw_war_3v3 if isinstance(raw_war_3v3, dict) else {}
        raw_war = (
            self._decode_section(root.get("War"))
            if root.get("War") is not None
            else {}
        )
        self.raw_war = raw_war if isinstance(raw_war, dict) else {}
        raw_war_worldcup = (
            self._decode_section(root.get("WarWorldcup"))
            if root.get("WarWorldcup") is not None
            else {}
        )
        self.raw_war_worldcup = (
            raw_war_worldcup if isinstance(raw_war_worldcup, dict) else {}
        )
        raw_etc = self._decode_section(root.get("Etc")) if root.get("Etc") is not None else {}
        self.raw_etc = raw_etc if isinstance(raw_etc, dict) else {}
        raw_buff_he_cheng = (
            self._decode_section(root.get("BuffHeCheng"))
            if root.get("BuffHeCheng") is not None
            else {}
        )
        self.raw_buff_he_cheng = (
            raw_buff_he_cheng if isinstance(raw_buff_he_cheng, dict) else {}
        )
        raw_buff = self._decode_section(root.get("Buff")) if root.get("Buff") is not None else {}
        self.raw_buff = raw_buff if isinstance(raw_buff, dict) else {}
        raw_weather = (
            self._decode_section(raw_buff.get("Weather"))
            if isinstance(raw_buff, dict) and raw_buff.get("Weather") is not None
            else {}
        )
        self.weather_definitions = raw_weather if isinstance(raw_weather, dict) else {}
        raw_pvp = self._decode_section(root.get("Pvp")) if root.get("Pvp") is not None else {}
        self.raw_pvp = raw_pvp if isinstance(raw_pvp, dict) else {}
        raw_box = root.get("Box") if isinstance(root.get("Box"), dict) else {}
        decoded_baoxiang = (
            self._decode_section(raw_box.get("baoxiang"))
            if raw_box.get("baoxiang") is not None
            else {}
        )
        decoded_fudai = (
            self._decode_section(raw_box.get("fudai"))
            if raw_box.get("fudai") is not None
            else {}
        )
        self.fudai_item_types = {
            self._as_int(definition.get("itemid")): self._as_int(type_id)
            for type_id, definition in decoded_fudai.items()
            if isinstance(definition, dict) and self._as_int(definition.get("itemid")) > 0
        } if isinstance(decoded_fudai, dict) else {}
        self.fudai_equipment_tables: dict[int, tuple[tuple[int, int, int], ...]] = {}
        if isinstance(decoded_fudai, dict):
            for raw_type_id, definition in decoded_fudai.items():
                if not isinstance(definition, dict):
                    continue
                equipment_rows = definition.get("zhuangbei")
                if not isinstance(equipment_rows, dict):
                    continue
                rows = tuple(
                    (
                        min(4, max(1, self._as_int(row.get("aptitude"), 1))),
                        min(19, max(0, self._as_int(row.get("star"), 0))),
                        max(0, self._as_int(row.get("weight"), 0)),
                    )
                    for row in equipment_rows.values()
                    if isinstance(row, dict) and self._as_int(row.get("weight"), 0) > 0
                )
                if rows:
                    self.fudai_equipment_tables[self._as_int(raw_type_id)] = rows
        self.baoxiang_item_types = {
            self._as_int(definition.get("itemid")): self._as_int(type_id)
            for type_id, definition in decoded_baoxiang.items()
            if isinstance(definition, dict) and self._as_int(definition.get("itemid")) > 0
        } if isinstance(decoded_baoxiang, dict) else {}
        self.baoxiang_reward_pools: dict[int, tuple[int, ...]] = {}
        self.baoxiang_reward_tables: dict[int, tuple[tuple[int, int], ...]] = {}
        if isinstance(decoded_baoxiang, dict):
            for raw_type_id, definition in decoded_baoxiang.items():
                if not isinstance(definition, dict):
                    continue
                items = definition.get("items")
                reward_ids = tuple(
                    self._as_int(row.get("itemid"))
                    for row in items.values()
                    if isinstance(row, dict) and self._as_int(row.get("itemid")) > 0
                ) if isinstance(items, dict) else ()
                if reward_ids:
                    type_id = self._as_int(raw_type_id)
                    self.baoxiang_reward_pools[type_id] = reward_ids
                    weighted = tuple(
                        (
                            self._as_int(row.get("itemid")),
                            max(0, self._as_int(row.get("weight"))),
                        )
                        for row in items.values()
                        if isinstance(row, dict)
                        and self._as_int(row.get("itemid")) > 0
                        and self._as_int(row.get("weight")) > 0
                    )
                    if weighted:
                        self.baoxiang_reward_tables[type_id] = weighted
        # `Box.baoxiang[*].zhuangbei` = 装备池的品质/星级/权重三列；`Box.info.zhuangbei`
        # = 池里能出的装备 id（186 件：101~112 角色装 + 201~204 通灵兽装）。
        # 原版 Flash 服务端从未把这两张表接进宝盒流程（候选只从 `items` 抽），
        # 本服按用户点名把 type 4 接上，见 `TREASURE_EQUIPMENT_TABLES`。
        self.baoxiang_equipment_tables: dict[int, tuple[tuple[int, int, int], ...]] = {}
        if isinstance(decoded_baoxiang, dict):
            for raw_type_id, definition in decoded_baoxiang.items():
                if not isinstance(definition, dict):
                    continue
                equipment_rows = definition.get("zhuangbei")
                if not isinstance(equipment_rows, dict):
                    continue
                rows = tuple(
                    (
                        min(5, max(1, self._as_int(row.get("aptitude"), 1))),
                        min(19, max(0, self._as_int(row.get("star"), 0))),
                        max(0, self._as_int(row.get("weight"), 0)),
                    )
                    for row in equipment_rows.values()
                    if isinstance(row, dict) and self._as_int(row.get("weight"), 0) > 0
                )
                if rows:
                    self.baoxiang_equipment_tables[self._as_int(raw_type_id)] = rows
        self.box_equipment_ids: tuple[int, ...] = ()
        raw_box_info = raw_box.get("info")
        if raw_box_info is not None:
            decoded_box_info = self._decode_section(raw_box_info)
            equipment_ids = (
                decoded_box_info.get("zhuangbei")
                if isinstance(decoded_box_info, dict)
                else None
            )
            if isinstance(equipment_ids, dict):
                self.box_equipment_ids = tuple(
                    sorted(
                        {
                            self._as_int(item_id)
                            for item_id in equipment_ids.values()
                            if self._as_int(item_id) > 0
                        }
                    )
                )
        string_root = root.get("String") if isinstance(root.get("String"), dict) else {}
        self.raw_item_sections: dict[str, dict[str, Any]] = {}
        self.item_strings: dict[str, dict[str, Any]] = {}
        for section_name in self.ITEM_SECTION_NAMES:
            raw_items = root.get(section_name)
            if isinstance(raw_items, dict):
                self.raw_item_sections[section_name] = raw_items
            raw_strings = string_root.get(section_name)
            decoded_strings = self._decode_section(raw_strings) if raw_strings is not None else {}
            if isinstance(decoded_strings, dict):
                self.item_strings[section_name] = decoded_strings
        self.cache: dict[int, MapDefinition] = {}
        self.monster_cache: dict[int, MonsterDefinition] = {}
        self.equipment_cache: dict[int, EquipmentDefinition | None] = {}
        self.pet_equipment_cache: dict[int, EquipmentDefinition | None] = {}
        self.stone_cache: dict[int, tuple[int, int, int, int] | None] = {}
        self.stone_progression_cache: dict[int, tuple[int, int, str] | None] = {}
        self.jade_level_cache: dict[int, tuple[int, ...]] = {}
        self.pet_cache: dict[int, dict[str, Any]] = {}
        self.skill_cache: dict[int, SkillDefinition | None] = {}
        self.item_cache: dict[int, ItemDefinition | None] = {}
        self.quest_cache: dict[int, OriginalQuestDefinition | None] = {}
        self.achievement_cache: dict[int, tuple[AchievementDefinition, ...]] = {}
        self.card_cache: dict[tuple[int, int], CardNodeDefinition | None] = {}
        self._card_node_count_cache: int | None = None
        self._transform_card_ids_cache: tuple[int, ...] | None = None
        self._pet_transform_card_ids_cache: tuple[int, ...] | None = None
        self._permanent_transform_card_ids_cache: tuple[int, ...] | None = None
        self._permanent_pet_transform_card_ids_cache: tuple[int, ...] | None = None
        self.quest_npc_index: dict[int, tuple[int, ...]] | None = None
        self.skill_section_cache: dict[str, dict[str, Any]] = {}
        self.cultivation_cache: dict[str, dict[str, Any]] = {}
        self.mai_cache: dict[int, dict[str, Any]] = {}
        self.editor_revision = EDITOR_RUNTIME.revision()
        self._balance_monster_drops_cache: dict[str, Any] = {}
        self._balance_monster_drops_cache_rev = -1
        self._drop_candidates_cache: dict[
            tuple[int, bool], dict[str, tuple[int, ...]]
        ] = {}

    def _refresh_editor_runtime_caches(self) -> None:
        """Invalidate decoded GameData objects whenever the live editor revision changes."""
        revision = EDITOR_RUNTIME.revision()
        if revision == self.editor_revision:
            return
        self.editor_revision = revision
        for cache in (
            self.cache,
            self.monster_cache,
            self.equipment_cache,
            self.pet_equipment_cache,
            self.skill_cache,
            self.item_cache,
            self.quest_cache,
            self.pet_cache,
            self.stone_cache,
            self.stone_progression_cache,
            self.jade_level_cache,
            self.cultivation_cache,
            self.mai_cache,
            self._drop_candidates_cache,
        ):
            cache.clear()
        self._balance_monster_drops_cache = {}
        self._balance_monster_drops_cache_rev = -1
        self.quest_npc_index = None

    def _balance_monster_drops(self) -> dict[str, Any]:
        """Reuse the merged monster-drop rules until the editor revision changes."""
        self._refresh_editor_runtime_caches()
        if self._balance_monster_drops_cache_rev != self.editor_revision:
            config = EDITOR_RUNTIME.entity(
                "balance_rules",
                "monster_drops",
                BALANCE_DEFAULTS["monster_drops"],
            )
            self._balance_monster_drops_cache = (
                config if isinstance(config, dict) else {}
            )
            self._balance_monster_drops_cache_rev = self.editor_revision
        return self._balance_monster_drops_cache

    @staticmethod
    def _editor_overlay(entity_type: str, entity_id: int | str, decoded: Any) -> Any:
        override = EDITOR_RUNTIME.override(entity_type, entity_id)
        return runtime_deep_merge(decoded, override) if override else decoded

    def xiuxing_info(self) -> dict[str, Any]:
        """Return the authored level gate and per-answer cooldown table."""
        raw_info = self.raw_xiuxing.get("info")
        decoded = self._decode_section(raw_info) if raw_info is not None else {}
        return decoded if isinstance(decoded, dict) else {}

    def huodong_config(self, name: str) -> dict[str, Any]:
        """Return one decoded authored activity section."""
        raw_config = self.raw_huodong.get(name)
        decoded = self._decode_section(raw_config) if raw_config is not None else {}
        return decoded if isinstance(decoded, dict) else {}

    @staticmethod
    def _event_clock_values(raw_value: Any) -> tuple[tuple[int, int, int], ...]:
        """Parse the colon/dash separated clock formats used by activity GameData."""
        clocks: list[tuple[int, int, int]] = []
        for raw_clock in str(raw_value or "").split(","):
            values = str(raw_clock).strip().replace("-", ":").split(":")
            if len(values) < 2:
                continue
            try:
                hour, minute = int(values[0]), int(values[1])
                second = int(values[2]) if len(values) > 2 else 0
            except ValueError:
                continue
            if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
                clocks.append((hour, minute, second))
        return tuple(sorted(set(clocks)))

    def scheduled_monster_events(self) -> tuple[dict[str, Any], ...]:
        """Return every current recurring monster event authored in Huodong.monster."""
        raw_events = self.huodong_config("monster")
        if not isinstance(raw_events, dict):
            return ()
        events: list[dict[str, Any]] = []
        duplicate_daily_trials: set[tuple[tuple[int, ...], tuple[int, ...]]] = set()
        for raw_id, raw_event in sorted(
            raw_events.items(), key=lambda entry: self._as_int(entry[0])
        ):
            if not isinstance(raw_event, dict):
                continue
            clocks = self._event_clock_values(raw_event.get("timePoint"))
            maps = tuple(
                self._as_int(value)
                for _, value in sorted(
                    (raw_event.get("maps") or {}).items(),
                    key=lambda entry: self._as_int(entry[0]),
                )
                if self._as_int(value) in self.raw_maps
            ) if isinstance(raw_event.get("maps"), dict) else ()
            mobs = tuple(
                self._as_int(value)
                for _, value in sorted(
                    (raw_event.get("mobs") or {}).items(),
                    key=lambda entry: self._as_int(entry[0]),
                )
                if self._as_int(value) > 0
            ) if isinstance(raw_event.get("mobs"), dict) else ()
            changed = raw_event.get("mobs_change")
            change_initial_template_id = 0
            change_template_id = 0
            change_talk = ""
            change_notice = ""
            if isinstance(changed, dict):
                change_initial_template_id = self._as_int(changed.get("initMobId"))
                change_template_id = self._as_int(changed.get("changedMobId"))
                change_talk = str(changed.get("changeTalk") or "").translate(
                    SIMPLIFIED_TRANSLATION
                )
                change_notice = str(changed.get("changeNotice") or "").translate(
                    SIMPLIFIED_TRANSLATION
                )
            if not mobs and isinstance(changed, dict):
                if change_initial_template_id > 0:
                    mobs = (change_initial_template_id,)
            if not clocks or not maps or not mobs:
                continue
            day = self._as_int(raw_event.get("day"))
            # Three old Naruto trial rows describe the same daily event after
            # historical time changes. The activity panel and public notice both
            # designate 18:30, so keep the earliest authored row only.
            duplicate_key = (mobs, maps)
            if day == 0 and duplicate_key in duplicate_daily_trials:
                continue
            if day == 0:
                duplicate_daily_trials.add(duplicate_key)
            notice = raw_event.get("notice") if isinstance(raw_event.get("notice"), dict) else {}
            events.append(
                {
                    "id": self._as_int(raw_id),
                    "groupId": max(1, self._as_int(raw_event.get("huodongId"), self._as_int(raw_id) + 1)),
                    "mobs": mobs,
                    "maps": maps,
                    "times": clocks,
                    "day": day,
                    # Several authored rows (including Shukaku and Killer Bee)
                    # omit lastTime. Zero previously meant active forever, so
                    # weekly variants accumulated on Konoha across multiple days.
                    # The other timed monster trials in the same section use two
                    # hours, which is the formal fallback for missing durations.
                    "duration": max(
                        1,
                        self._as_int(raw_event.get("lastTime"))
                        or DEFAULT_SCHEDULED_MONSTER_EVENT_SECONDS,
                    ),
                    "channel": max(0, self._as_int(raw_event.get("channel"))),
                    "spawnAll": self._as_int(raw_event.get("spawnAll")) != 0,
                    "spawnCount": max(1, self._as_int(raw_event.get("spawnCount"), 1)),
                    "firstAttack": self._as_int(raw_event.get("firstAttack")),
                    "changeInitialTemplateId": change_initial_template_id,
                    "changeTemplateId": change_template_id,
                    "changeTalk": change_talk,
                    "changeNotice": change_notice,
                    "beginNotice": str(
                        raw_event.get("beginNotice")
                        or notice.get("beginNotice")
                        or ""
                    ).translate(SIMPLIFIED_TRANSLATION),
                    "countdownText": str(notice.get("bossTime") or "").translate(
                        SIMPLIFIED_TRANSLATION
                    ),
                    "killNotice": str(raw_event.get("text") or "").translate(
                        SIMPLIFIED_TRANSLATION
                    ),
                }
            )
        return tuple(events)

    def public_event_notices(self) -> tuple[dict[str, Any], ...]:
        """Flatten recurring daily/weekly public notices from current GameData."""
        config = self.huodong_config("pubnotice")
        notices: list[dict[str, Any]] = []
        for frequency in ("daily", "weekly"):
            section = config.get(frequency) if isinstance(config, dict) else None
            if not isinstance(section, dict):
                continue
            for raw_id, row in sorted(
                section.items(), key=lambda entry: self._as_int(entry[0])
            ):
                if not isinstance(row, dict):
                    continue
                clocks = self._event_clock_values(row.get("timePoint"))
                text = str(row.get("text") or "").translate(SIMPLIFIED_TRANSLATION)
                if clocks and text:
                    notices.append(
                        {
                            "id": f"{frequency}:{raw_id}",
                            "times": clocks,
                            "day": self._as_int(row.get("day")) if frequency == "weekly" else 0,
                            "text": text,
                        }
                    )
        return tuple(notices)

    def vip_config(self, level: int) -> dict[str, Any]:
        """Return one authored VIP threshold row."""
        raw_info = self.raw_vip.get("info")
        info = self._decode_section(raw_info) if raw_info is not None else {}
        config = info.get("config") if isinstance(info, dict) else None
        row = config.get(str(level)) if isinstance(config, dict) else None
        row = dict(row) if isinstance(row, dict) else {}
        override = self._activity_override("vip")
        if isinstance(override, dict) and isinstance(override.get(str(level)), dict):
            row.update(override[str(level)])
        return row

    def _activity_override(self, key: str) -> Any:
        hub = globals().get("DEFAULT_HUB")
        return None if hub is None else hub.activity_overrides.get(key)

    def capacity_expansion_config(self, storage: bool = False) -> tuple[int, tuple[int, ...]]:
        """Return the expansion scroll and authored per-page costs from current GameData."""
        section_name = "CangKuKuoZhan" if storage else "BeibaoKuozhan"
        raw_config = self.raw_etc.get(section_name)
        config = self._decode_section(raw_config) if raw_config is not None else {}
        if not isinstance(config, dict):
            config = {}
        item_id = self._as_int(config.get("itemid")) or int(ItemId.EXPANSION_SCROLL)
        raw_costs = str(config.get("itemCnt") or "2;6;18;54;162;496;1458;4374")
        costs = tuple(
            max(0, self._as_int(value))
            for value in raw_costs.split(";")
            if str(value).strip()
        )
        return item_id, costs

    def activity_countdown_rows(
        self,
        now: datetime | None = None,
    ) -> tuple[tuple[str, int], ...]:
        """Calculate the native countdown rows from authored weekly schedules."""
        current = datetime.now() if now is None else now
        definitions: list[tuple[str, dict[str, Any], str, str]] = []
        muye = self.huodong_config("muye_de_kuizeng")
        definitions.append((
            str(muye.get("openCDDesc") or ""),
            muye,
            str(muye.get("day") or ""),
            str(muye.get("beginTime") or ""),
        ))
        for section_name in ("warfield", "pvp_warfield", "muye_battle"):
            section = self.huodong_config(section_name)
            row = section.get("0") if isinstance(section.get("0"), dict) else {}
            definitions.append((
                str(row.get("openCDDesc") or ""),
                row,
                str(row.get("days") or ""),
                str(row.get("timeBegin") or ""),
            ))
        definitions.append((
            "距家族领域战开启还有",
            {},
            "2,4,6",
            "20:30",
        ))
        raw_war_open = self.raw_war.get("open")
        decoded_war_open = (
            self._decode_section(raw_war_open)
            if raw_war_open is not None
            else {}
        )
        war = decoded_war_open if isinstance(decoded_war_open, dict) else {}
        definitions.append((
            str(war.get("openCDDesc") or ""),
            war,
            str(war.get("days") or ""),
            str(war.get("timeBegin") or ""),
        ))
        rows: list[tuple[str, int]] = []
        for description, config, raw_days, raw_time in definitions:
            if not description or not raw_time:
                continue
            parsed_time = None
            for pattern in ("%H:%M:%S", "%H:%M"):
                try:
                    parsed_time = datetime.strptime(raw_time, pattern).time()
                    break
                except ValueError:
                    continue
            if parsed_time is None:
                continue
            candidates: list[datetime] = []
            for raw_day in raw_days.split(","):
                day_number = self._as_int(raw_day)
                if not 1 <= day_number <= 7:
                    continue
                # GameData uses Sunday=1 while datetime.isoweekday() uses Monday=1.
                target_iso_day = 7 if day_number == 1 else day_number - 1
                day_delta = (target_iso_day - current.isoweekday()) % 7
                candidate = datetime.combine(
                    current.date() + timedelta(days=day_delta),
                    parsed_time,
                )
                if candidate <= current:
                    candidate += timedelta(days=7)
                candidates.append(candidate)
            special_days = config.get("specialDays")
            if isinstance(special_days, dict):
                for raw_special in special_days.values():
                    try:
                        candidate = datetime.strptime(
                            str(raw_special), "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        continue
                    if candidate > current:
                        candidates.append(candidate)
            if candidates:
                rows.append((
                    description.translate(SIMPLIFIED_TRANSLATION),
                    max(1, int((min(candidates) - current).total_seconds())),
                ))

        pubnotice = self.huodong_config("pubnotice")
        daily_notices = (
            pubnotice.get("daily")
            if isinstance(pubnotice.get("daily"), dict)
            else {}
        )
        daily_definitions = (
            ("距大蛇丸分身还有", "24"),
            ("距鸣人的挑战还有", "26"),
            ("距晓组织出现还有", "21"),
        )
        for description, notice_id in daily_definitions:
            notice = daily_notices.get(notice_id)
            if not isinstance(notice, dict):
                continue
            candidates = []
            for raw_time in str(notice.get("timePoint") or "").split(","):
                parsed_time = None
                for pattern in ("%H:%M:%S", "%H:%M"):
                    try:
                        parsed_time = datetime.strptime(raw_time.strip(), pattern).time()
                        break
                    except ValueError:
                        continue
                if parsed_time is None:
                    continue
                candidate = datetime.combine(current.date(), parsed_time)
                if candidate <= current:
                    candidate += timedelta(days=1)
                candidates.append(candidate)
            if candidates:
                rows.append((
                    description,
                    max(1, int((min(candidates) - current).total_seconds())),
                ))

        def seconds_until(
            clocks: tuple[tuple[int, int, int], ...],
            day_number: int = 0,
        ) -> int | None:
            candidates: list[datetime] = []
            for offset in range(0, 8):
                candidate_date = current.date() + timedelta(days=offset)
                game_day = ((candidate_date.weekday() + 1) % 7) + 1
                if day_number and game_day != day_number:
                    continue
                for hour, minute, second in clocks:
                    candidate = datetime.combine(
                        candidate_date,
                        datetime.min.time().replace(
                            hour=hour, minute=minute, second=second
                        ),
                    )
                    if candidate > current:
                        candidates.append(candidate)
            return (
                max(1, int((min(candidates) - current).total_seconds()))
                if candidates
                else None
            )

        boss_times = tuple(
            sorted(
                {
                    clock
                    for boss in self.wang_boss_entries()
                    for clock in boss.get("times", ())
                }
            )
        )
        boss_remaining = seconds_until(boss_times)
        if boss_remaining is not None:
            rows.append(("距世界Boss刷新还有", boss_remaining))

        event_rows: dict[str, int] = {}
        for event in self.scheduled_monster_events():
            description = str(event.get("countdownText") or "").strip()
            remaining = seconds_until(
                tuple(event.get("times") or ()), self._as_int(event.get("day"))
            )
            if description and remaining is not None:
                event_rows[description] = min(
                    remaining, event_rows.get(description, remaining)
                )
        rows.extend(event_rows.items())
        return tuple(rows)

    def xiuxing_problems(self) -> dict[int, dict[str, Any]]:
        """Return every authored cultivation question keyed by its numeric ID."""
        raw_problems = self.raw_xiuxing.get("problems")
        decoded = (
            self._decode_section(raw_problems)
            if raw_problems is not None
            else {}
        )
        if not isinstance(decoded, dict):
            return {}
        return {
            self._as_int(problem_id): problem
            for problem_id, problem in decoded.items()
            if self._as_int(problem_id) > 0 and isinstance(problem, dict)
        }

    def xiuxing_cooldown(self, index: int) -> tuple[int, int]:
        """Return the authored full cooldown seconds and full-clear cash cost."""
        cooldowns = self.xiuxing_info().get("cooldown")
        row = cooldowns.get(str(index)) if isinstance(cooldowns, dict) else None
        if not isinstance(row, dict):
            return 0, 0
        return (
            max(0, self._as_int(row.get("timesec"))),
            max(0, self._as_int(row.get("cash"))),
        )

    def muye_battle_shop(self) -> dict[int, int]:
        """Return the authoritative item-to-fame prices from GameData.MuyeBattle.shop."""
        raw_shop = self.raw_muye_battle.get("shop")
        decoded_shop = self._decode_section(raw_shop) if raw_shop is not None else {}
        if not isinstance(decoded_shop, dict):
            return {}
        prices: dict[int, int] = {}
        for raw_entry in decoded_shop.values():
            if not isinstance(raw_entry, dict):
                continue
            item_id = self._as_int(raw_entry.get("itemId"))
            fame_point = self._as_int(raw_entry.get("famePoint"))
            if (
                item_id > 0
                and fame_point > 0
                and self.get_item_definition(item_id) is not None
            ):
                prices[item_id] = fame_point
        return prices

    def local_pk_common(self) -> dict[str, Any]:
        """Return the decoded LocalPk.common server rules."""
        raw_common = self.raw_local_pk.get("common")
        decoded = self._decode_section(raw_common) if raw_common is not None else {}
        return decoded if isinstance(decoded, dict) else {}

    def local_pk_prizes(self) -> dict[int, tuple[str, int, tuple[tuple[int, int], ...]]]:
        """Return index -> (type, threshold, item rewards) from LocalPk.prize."""
        raw_prizes = self.raw_local_pk.get("prize")
        decoded = self._decode_section(raw_prizes) if raw_prizes is not None else {}
        if not isinstance(decoded, dict):
            return {}
        prizes: dict[int, tuple[str, int, tuple[tuple[int, int], ...]]] = {}
        for raw_index, raw_prize in decoded.items():
            if not isinstance(raw_prize, dict):
                continue
            rewards: list[tuple[int, int]] = []
            for pair in str(raw_prize.get("prizes") or "").split(";"):
                values = pair.split(",")
                if len(values) != 2:
                    continue
                item_id = self._as_int(values[0])
                count = self._as_int(values[1])
                if (
                    item_id > 0
                    and count > 0
                    and self.get_item_definition(item_id) is not None
                ):
                    rewards.append((item_id, count))
            prizes[self._as_int(raw_index)] = (
                str(raw_prize.get("type") or ""),
                self._as_int(raw_prize.get("reqStage")),
                tuple(rewards),
            )
        return prizes

    def pve_common(self) -> dict[str, Any]:
        """Return the authoritative 百炼忍传 entry rules."""
        raw_common = self.raw_pve.get("common")
        common = self._decode_section(raw_common) if raw_common is not None else {}
        return common if isinstance(common, dict) else {}

    def pve_levels(self) -> dict[int, dict[str, Any]]:
        """Return all authored PVE floors keyed by their one-based level."""
        raw_levels = self.raw_pve.get("level")
        levels = self._decode_section(raw_levels) if raw_levels is not None else {}
        if not isinstance(levels, dict):
            return {}
        return {
            self._as_int(raw_level): value
            for raw_level, value in levels.items()
            if self._as_int(raw_level) > 0 and isinstance(value, dict)
        }

    def cooking_cost(self) -> int:
        """Return the exact coin cost authored in GameData.BuffHeCheng.info."""
        info = self.raw_buff_he_cheng.get("info")
        decoded = self._decode_section(info) if info is not None else {}
        return max(0, self._as_int(decoded.get("money"))) if isinstance(decoded, dict) else 0

    def cooking_result(self, first_item_id: int, second_item_id: int) -> int:
        """Resolve two distinct ingredients through the authored cooking node graph."""
        if first_item_id == second_item_id:
            return 0
        raw_recipes = self.raw_buff_he_cheng.get("hecheng")
        recipes = self._decode_section(raw_recipes) if raw_recipes is not None else {}
        if not isinstance(recipes, dict):
            return 0
        raw_ingredients = recipes.get("1")
        raw_results = recipes.get("0")
        ingredients = (
            self._decode_section(raw_ingredients)
            if raw_ingredients is not None
            else {}
        )
        results = self._decode_section(raw_results) if raw_results is not None else {}
        if not isinstance(ingredients, dict) or not isinstance(results, dict):
            return 0
        item_to_nodes = {
            self._as_int(raw_item_id): str(raw_nodes)
            for raw_nodes, raw_item_id in ingredients.items()
            if self._as_int(raw_item_id) > 0 and len(str(raw_nodes)) == 4
        }
        first_nodes = item_to_nodes.get(first_item_id)
        second_nodes = item_to_nodes.get(second_item_id)
        if first_nodes is None or second_nodes is None:
            return 0
        first_parts = {first_nodes[:2], first_nodes[2:]}
        second_parts = {second_nodes[:2], second_nodes[2:]}
        shared = first_parts & second_parts
        remaining = sorted((first_parts | second_parts) - shared)
        keys = ["".join(remaining)] if len(shared) == 1 and len(remaining) == 2 else []
        # Preserve existing recipes; unmatched pairs now yield an authored two-effect dish.
        keys.extend(sorted({"".join(sorted((a, b))) for a in first_parts for b in second_parts if a[0] != b[0]}))
        for key in keys:
            result_id = self._as_int(results.get(key))
            if result_id > 0 and self.get_item_definition(result_id) is not None:
                return result_id
        return 0

    def skill_fragment_recipe(self, item_id: int) -> tuple[int, int] | None:
        """Return the authored skill-book ID and fragment count for one scroll fragment."""
        raw_item = self.raw_item_sections.get("JiNengCanJuan", {}).get(f"{item_id:08d}")
        decoded = self._decode_section(raw_item) if raw_item is not None else {}
        spec = decoded.get("spec") if isinstance(decoded, dict) else {}
        merge = spec.get("merge") if isinstance(spec, dict) else {}
        if not isinstance(merge, dict):
            return None
        book_id = self._as_int(merge.get("bookid"))
        required_count = self._as_int(merge.get("needCnt"))
        if book_id <= 0 or required_count <= 0:
            return None
        return book_id, required_count

    def skill_fragment_composition_config(self) -> tuple[int, int, int]:
        """Return the exact ZQ cost, base chance, and lucky-charm item from GameData."""
        raw_config = self.raw_etc.get("CanJuanHeCheng")
        config = self._decode_section(raw_config) if raw_config is not None else {}
        if not isinstance(config, dict):
            return 0, 0, 0
        return (
            max(0, self._as_int(config.get("needZq"))),
            min(100, max(0, self._as_int(config.get("prob")))),
            max(0, self._as_int(config.get("helpItemId"))),
        )

    def spirit_items(self) -> dict[int, dict[str, Any]]:
        """Return every decoded 毅志 template from GameData.Spirit.items."""
        if self._spirit_items_cache is not None:
            return self._spirit_items_cache
        raw_items = self.raw_spirit.get("items")
        decoded = self._decode_section(raw_items) if raw_items is not None else {}
        if not isinstance(decoded, dict):
            return {}
        self._spirit_items_cache = {
            self._as_int(raw_id): value
            for raw_id, value in decoded.items()
            if self._as_int(raw_id) > 0 and isinstance(value, dict)
        }
        return self._spirit_items_cache

    def spirit_name(self, item_id: int) -> str:
        """Return the localized name used by the client's own Spirit tooltip."""
        value = self.spirit_strings.get(str(item_id), {})
        name = (
            str(value.get("name") or "神秘意志")
            if isinstance(value, dict)
            else "神秘意志"
        )
        return name.translate(SIMPLIFIED_TRANSLATION)

    def spirit_common(self) -> dict[str, Any]:
        """Return the authored gain, level, carry, and expansion rules."""
        raw_common = self.raw_spirit.get("common")
        decoded = self._decode_section(raw_common) if raw_common is not None else {}
        return decoded if isinstance(decoded, dict) else {}

    def spirit_gain_rules(self) -> dict[int, dict[str, Any]]:
        """Return NPC index -> exact normal/special acquisition rules."""
        gain = self.spirit_common().get("gain")
        decoded = self._decode_section(gain) if gain is not None else {}
        if not isinstance(decoded, dict):
            return {}
        return {
            self._as_int(str(raw_key)[3:]): value
            for raw_key, value in decoded.items()
            if str(raw_key).startswith("NPC") and isinstance(value, dict)
        }

    def spirit_pack_extension_cost(self, current_limit: int, target_limit: int) -> int:
        """Mirror the client's cumulative GameData.Spirit.common.extend lookup."""
        extend = self.spirit_common().get("extend")
        decoded = self._decode_section(extend) if extend is not None else {}
        if not isinstance(decoded, dict):
            return 0
        return sum(
            max(0, self._as_int(decoded.get(str(limit - 4))))
            for limit in range(max(5, current_limit), min(30, target_limit))
        )

    def pet_weather_rate(self, weather_type: int, pet_item_id: int) -> int:
        """Return the authored weather percentage for a dog, toad, or snake pet."""
        definition = self.weather_definitions.get(str(max(0, min(9, weather_type))))
        if not isinstance(definition, dict):
            return 0
        rate_field = {1: "dog_rate", 2: "toad_rate", 3: "snake_rate"}.get(
            max(0, pet_item_id) // 100
        )
        return self._as_int(definition.get(rate_field)) if rate_field else 0

    def spirit_equip_limit(self, level: int) -> int:
        """Return the number of unlocked negative equipment slots at a level."""
        carry = self.spirit_common().get("carry")
        decoded = self._decode_section(carry) if carry is not None else {}
        if not isinstance(decoded, dict):
            return 1
        unlocked = 0
        for raw_level, raw_count in decoded.items():
            required = self._as_int(str(raw_level)[5:])
            if required <= level:
                unlocked = max(unlocked, self._as_int(raw_count))
        return max(1, min(8, unlocked))

    def spirit_level_threshold(self, item_id: int, level: int) -> int:
        """Return the cumulative fusion experience required for one authored level."""
        definition = self.spirit_items().get(item_id)
        spec = definition.get("spec") if isinstance(definition, dict) else None
        color = str(spec.get("color") or "") if isinstance(spec, dict) else ""
        level_up = self.spirit_common().get("levelUp")
        decoded = self._decode_section(level_up) if level_up is not None else {}
        row = decoded.get(f"level{max(1, min(20, level))}") if isinstance(decoded, dict) else None
        return max(0, self._as_int(row.get(color))) if isinstance(row, dict) else 0

    def spirit_attribute_values(self, item_id: int, level: int) -> dict[str, int]:
        """Return one equipped spirit's authored attribute at the requested level."""
        definition = self.spirit_items().get(item_id)
        spec = definition.get("spec") if isinstance(definition, dict) else None
        if not isinstance(spec, dict):
            return {}
        attribute_name = str(spec.get("attrType") or "")
        if item_id in {801, 802}:
            # Gold yin/yang Six Paths wills use a stable +3% per level:
            # level 1 is 3%, level 20 is 60%.
            value = 3 * max(1, min(20, level))
            return {attribute_name: value} if attribute_name and value > 0 else {}
        values = spec.get("attrValues")
        value = 0
        if isinstance(values, dict):
            # Some authored spirit tables dip at high levels (for example the
            # gold yin/yang Six Paths wills).  Attribute bonuses must never
            # shrink as the will levels up, so take the cumulative maximum.
            for level_candidate in range(1, max(1, min(20, level)) + 1):
                value = max(
                    value,
                    self._as_int(values.get(f"level{level_candidate}")),
                )
        return {attribute_name: value} if attribute_name and value > 0 else {}

    def war_3v3_rules(self) -> dict[str, Any]:
        """Return the exact map, timers, gain caps, and box reward for 3v3."""
        return {
            str(key): decoded
            for key, raw_value in self.raw_war_3v3.items()
            if isinstance(
                decoded := self._decode_section(raw_value),
                dict,
            )
        }

    def war_rules(self) -> dict[str, Any]:
        """Return every decoded cross-server battlefield rule from GameData.War."""
        return {
            str(key): decoded
            for key, raw_value in self.raw_war.items()
            if isinstance(
                decoded := self._decode_section(raw_value),
                dict,
            )
        }

    def war_worldcup_rules(self) -> dict[str, Any]:
        """Return the original recurring Chunin Exam maps, items, and prizes."""
        return dict(self.raw_war_worldcup)

    def pet_stage(self, pet_id: int) -> int:
        """Return the authored pet tier used by cross-server qualification checks."""
        config = self.get_pet_config(int(pet_id))
        info = config.get("info") if isinstance(config.get("info"), dict) else {}
        return max(0, self._as_int(info.get("jie")))

    def arena_common(self) -> dict[str, Any]:
        """Return the authoritative arena entry, cost, map, and battle rewards."""
        raw_common = self.raw_pk.get("common")
        common = self._decode_section(raw_common) if raw_common is not None else {}
        return common if isinstance(common, dict) else {}

    def arena_rank_prizes(self) -> dict[int, tuple[int, int]]:
        """Return rank -> (coin, experience-point currency) from Pk.paihangPrize."""
        raw_prizes = self.raw_pk.get("paihangPrize")
        prizes = self._decode_section(raw_prizes) if raw_prizes is not None else {}
        if not isinstance(prizes, dict):
            return {}
        return {
            self._as_int(raw_rank): (
                max(0, self._as_int(raw_prize.get("jingbi"))),
                max(0, self._as_int(raw_prize.get("yueli"))),
            )
            for raw_rank, raw_prize in prizes.items()
            if (
                self._as_int(raw_rank) > 0
                and isinstance(raw_prize, dict)
            )
        }

    @property
    def map_ids(self) -> tuple[int, ...]:
        """Return every locally configured map ID in stable numeric order."""
        return tuple(sorted(self.raw_maps))

    @property
    def card_levels(self) -> tuple[int, ...]:
        """Return every authored card-album level in numeric order."""
        return tuple(sorted(self._as_int(level) for level in self.raw_cards))

    @property
    def card_node_count(self) -> int:
        """Return the number of authored collection nodes across every level."""
        if self._card_node_count_cache is None:
            self._card_node_count_cache = sum(
                1
                for level in self.card_levels
                for node_id in range(100)
                if self.get_card_node(level, node_id) is not None
            )
        return self._card_node_count_cache

    @property
    def transform_card_ids(self) -> tuple[int, ...]:
        """Return every authored wearable transform-card item ID."""
        if self._transform_card_ids_cache is None:
            card_ids: list[int] = []
            for raw_item_id in self.raw_equipment:
                item_id = self._as_int(raw_item_id)
                definition = self.get_equipment_definition(item_id)
                if (
                    definition is not None
                    and definition.position == EquipmentPosition.TRANSFORM
                ):
                    card_ids.append(item_id)
            self._transform_card_ids_cache = tuple(sorted(set(card_ids)))
        return self._transform_card_ids_cache

    @property
    def permanent_transform_card_ids(self) -> tuple[int, ...]:
        """Return permanent wearable cards accepted by the collection album."""
        if self._permanent_transform_card_ids_cache is None:
            self._permanent_transform_card_ids_cache = tuple(
                item_id
                for item_id in self.transform_card_ids
                if (
                    (definition := self.get_item_definition(item_id)) is not None
                    and definition.time_limit == 0
                )
            )
        return self._permanent_transform_card_ids_cache

    @property
    def pet_transform_card_ids(self) -> tuple[int, ...]:
        """Return every authored pet transform-card item ID from active GameData."""
        if self._pet_transform_card_ids_cache is None:
            card_ids: set[int] = set()
            for section in self.raw_item_sections.values():
                for raw_item_id in section:
                    item_id = self._as_int(raw_item_id)
                    if item_id // 10_000 == 205:
                        card_ids.add(item_id)
            self._pet_transform_card_ids_cache = tuple(sorted(card_ids))
        return self._pet_transform_card_ids_cache

    @property
    def permanent_pet_transform_card_ids(self) -> tuple[int, ...]:
        """Return permanent pet cards accepted by the collection album."""
        if self._permanent_pet_transform_card_ids_cache is None:
            self._permanent_pet_transform_card_ids_cache = tuple(
                item_id
                for item_id in self.pet_transform_card_ids
                if (
                    (definition := self.get_item_definition(item_id)) is not None
                    and definition.time_limit == 0
                )
            )
        return self._permanent_pet_transform_card_ids_cache

    def get_card_node(self, level: int, node_id: int) -> CardNodeDefinition | None:
        """Decode one original card-album node and its five requirements."""
        cache_key = (level, node_id)
        if cache_key in self.card_cache:
            return self.card_cache[cache_key]
        raw_level = self.raw_cards.get(str(level))
        decoded_level = self._decode_section(raw_level) if raw_level is not None else {}
        raw_node = decoded_level.get(str(node_id)) if isinstance(decoded_level, dict) else None
        if not isinstance(raw_node, dict):
            self.card_cache[cache_key] = None
            return None
        raw_items = raw_node.get("items")
        items: list[CardItemRequirement] = []
        if isinstance(raw_items, dict):
            for _, raw_item in sorted(
                raw_items.items(), key=lambda entry: self._as_int(entry[0])
            ):
                if not isinstance(raw_item, dict):
                    continue
                item_id = self._as_int(raw_item.get("id"))
                count = self._as_int(raw_item.get("count"))
                if item_id > 0 and count > 0:
                    items.append(
                        CardItemRequirement(
                            item_id=item_id,
                            count=count,
                            map_id=self._as_int(raw_item.get("map")),
                            monster_id=self._as_int(raw_item.get("mob")),
                        )
                    )
        if not items:
            self.card_cache[cache_key] = None
            return None
        definition = CardNodeDefinition(
            level=self._as_int(raw_node.get("level"), level),
            node_id=node_id,
            name=str(raw_node.get("name") or ""),
            gain_ap=max(0, self._as_int(raw_node.get("gainAp"))),
            items=tuple(items),
        )
        self.card_cache[cache_key] = definition
        return definition

    def weather_pool_key(self, map_id: int) -> int:
        """这张图吃哪个天气池：**大地图在 ⇒ 它和它所有子图共用一个池**（池号 = 大地图图号，
        子图号清零）；大地图不存在（例如 400000900 这种没有 400000000 的散图）⇒ **它自己就是一个池**。"""
        图 = int(self._as_int(map_id, 0))
        大地图 = 图 // 10000 * 10000
        return 大地图 if 大地图 in self.raw_maps else 图

    def weather_pool_weights(self, map_id: int) -> tuple[int, int, int, int]:
        """(晴, 雨, 雪, 雾) 四族权重：大地图点名 → 区域 → 副本底色 → 原版默认。

        副本 = 区域号 ≥ 400 **或** 在 `WEATHER_POOL_DUNGEON_BIG_MAPS` 里点名
        （跨服战场/竞技场的图号挂在区域 100 下面，只按号段判就把它们当野外观景图了）。
        """
        池 = self.weather_pool_key(map_id)
        点名 = self.WEATHER_POOL_BY_BIG_MAP.get(池)
        if 点名 is not None:
            return 点名
        区域 = 池 // 1_000_000
        if 区域 >= 400 or 池 in self.WEATHER_POOL_DUNGEON_BIG_MAPS:
            return self.WEATHER_POOL_DUNGEON
        区域权重 = self.WEATHER_POOL_BY_AREA.get(区域)
        if 区域权重 is not None:
            return 区域权重
        return self.WEATHER_POOL_DEFAULT

    def weather_family_split(self, 权重: int) -> tuple[int, int, int]:
        """一族三档**均分**（原版雨三档的 ratio 全是 11，本来就没差别），余数给最轻那档
        ⇒ 小雨 ≥ 中雨 ≥ 大雨，不会出现"中雨比小雨还常来"。"""
        值 = max(0, int(self._as_int(权重, 0)))
        底, 余 = divmod(值, 3)
        return (底 + (1 if 余 >= 1 else 0), 底 + (1 if 余 >= 2 else 0), 底)

    def weather_type_weights(self, map_id: int) -> list[tuple[int, int, str]]:
        """摊成逐档 `[(类型, 权重, 公告), ...]`：权重 0 的档不收，**原版 Weather 表里没有的档也不收**
        （表没加载 ⇒ 一档都没有 ⇒ `weather_for_map` 回 `(0, "")`，永远晴，与旧写法同一条兜底口径）。"""
        权重 = self.weather_pool_weights(map_id)
        出: list[tuple[int, int, str]] = []
        for 类型 in range(10):
            raw_definition = self.weather_definitions.get(str(类型))
            if not isinstance(raw_definition, dict):
                continue
            if 类型 == 0:
                档 = 权重[0]
            else:
                族, 档内 = divmod(类型 - 1, 3)
                档 = self.weather_family_split(权重[1 + 族])[档内]
            if 档 <= 0:
                continue
            出.append((类型, 档, str(raw_definition.get("notice") or "")))
        return 出

    def weather_for_map(self, map_id: int, period: int) -> tuple[int, str]:
        """按**这张图所属的池**摇一期天气：同池同图同刻恒等（一个池 = 一张大地图 + 它的子图），
        不同池互不相干 —— 用户 2026-10-27 要的「每个大地图一个天气池」。
        ⚠ 种子是 `"天气池号:期号"` 的**字符串**，不是 `Random(池 * 期)`：两个整数相乘会让
        「池 100 的第 3 期」和「池 300 的第 1 期」撞成同一个流，不同池的概率差别当场被抹平。"""
        加权 = self.weather_type_weights(map_id)
        if not 加权:
            return 0, ""
        总额 = sum(档 for _, 档, _ in 加权)
        摇 = random.Random(
            "%d:%d" % (self.weather_pool_key(map_id), int(self._as_int(period, 0)))
        ).randrange(总额)
        for 类型, 档, 公告 in 加权:
            if 摇 < 档:
                return 类型, 公告
            摇 -= 档
        return 加权[-1][0], 加权[-1][2]

    def is_outdoor_map(self, map_id: int) -> bool:
        """Infer whether weather is visible from the authored map name."""
        if map_id in self.INDOOR_MAP_ID_OVERRIDES:
            return False
        if (
            map_id in self.PERMANENT_RAIN_MAP_IDS
            or map_id in self.PERMANENT_FOG_MAP_IDS
            or map_id in self.OUTDOOR_MAP_ID_OVERRIDES
        ):
            return True
        definition = self.get_map(map_id)
        if definition is None:
            return False
        name = definition.name.strip()
        if not name or name.startswith("地图 "):
            return False
        if any(marker in name for marker in self.INDOOR_MAP_NAME_MARKERS):
            return False
        return any(marker in name for marker in self.OUTDOOR_MAP_NAME_MARKERS)

    def weather_visual_type_for_map(self, weather_type: int, map_id: int) -> int:
        """Return only the client visual type after map-specific filtering."""
        if map_id in self.WEATHER_IMMUNE_MAP_IDS or not self.is_outdoor_map(map_id):
            return 0
        visual_type = max(0, min(9, self._as_int(weather_type, 0)))
        if map_id in self.PERMANENT_RAIN_MAP_IDS and 4 <= visual_type <= 6:
            return 0
        return visual_type

    def wang_boss_entries(self) -> tuple[dict[str, Any], ...]:
        """Build the right-top Boss panel rows from the original BossWang config."""
        raw_config = self._decode_section(self.raw_etc.get("BossWang"))
        raw_bosses = raw_config.get("boss") if isinstance(raw_config, dict) else {}
        default_spawn = raw_config.get("spawn") if isinstance(raw_config, dict) else {}
        default_times = tuple(
            clock
            for _, row in sorted(
                default_spawn.items() if isinstance(default_spawn, dict) else (),
                key=lambda entry: self._as_int(entry[0]),
            )
            if isinstance(row, dict)
            for clock in self._event_clock_values(row.get("time"))
        )
        if not isinstance(raw_bosses, dict):
            return ()
        entries: list[dict[str, Any]] = []
        for raw_index, raw_boss in sorted(
            raw_bosses.items(),
            key=lambda entry: self._as_int(entry[0]),
        ):
            if not isinstance(raw_boss, dict):
                continue
            map_id = self._as_int(raw_boss.get("mapid"))
            mob_id = self._as_int(raw_boss.get("mobid"))
            if map_id not in self.raw_maps or mob_id <= 0:
                continue
            raw_times = raw_boss.get("realSpawnTimes")
            times = tuple(
                clock
                for _, row in sorted(
                    raw_times.items() if isinstance(raw_times, dict) else (),
                    key=lambda entry: self._as_int(entry[0]),
                )
                if isinstance(row, dict)
                for clock in self._event_clock_values(row.get("time"))
            ) or default_times
            # BossWang's legacy x/y fields are the same placeholder for many
            # maps. Prefer the matching boss life entry from map data.
            authored_x = authored_y = None
            map_definition = self.get_map(map_id)
            if map_definition is not None:
                authored = next(
                    (
                        monster
                        for monster in map_definition.monsters
                        if monster.template_id == mob_id
                        and self.get_monster_definition(monster.template_id).boss
                    ),
                    None,
                )
                if authored is not None:
                    authored_x, authored_y = authored.spawn_x, authored.spawn_y
            entries.append(
                {
                    "index": self._as_int(raw_index),
                    "mobId": mob_id,
                    "mapId": map_id,
                    "x": authored_x if authored_x is not None else self._as_int(raw_boss.get("x"), 890),
                    "y": authored_y if authored_y is not None else self._as_int(raw_boss.get("y"), 846),
                    "times": times,
                    "onlyOneChannel": self._as_int(raw_boss.get("onlyOneChannel")) != 0,
                    "alive": True,
                    "nextTime": 0,
                }
            )
        return tuple(entries)

    def paihang_definitions(self) -> tuple[dict[str, Any], ...]:
        """Return PaiHangBang rows keyed by the stable numeric client menu id."""
        cached = self.cache.get("paihang_definitions")
        if cached is not None:
            return cached
        raw_config = self._decode_section(self.raw_etc.get("PaiHangBang"))
        definitions: list[dict[str, Any]] = []
        if isinstance(raw_config, dict):
            for config_key, raw_entry in raw_config.items():
                if not isinstance(raw_entry, dict):
                    continue
                menu_id = self._as_int(config_key, -1)
                if menu_id < 0:
                    continue
                definitions.append(
                    {
                        "menuId": menu_id,
                        "configKey": str(config_key),
                        "name": str(raw_entry.get("name") or ""),
                        "valueType": str(raw_entry.get("valueType") or ""),
                        "showType": self._as_int(raw_entry.get("showType"), 0),
                        "iconLink": str(raw_entry.get("iconLink") or ""),
                        "requiredType": str(
                            (raw_entry.get("req") or {}).get("type") or ""
                        ),
                        "requiredValue": self._as_int(
                            (raw_entry.get("req") or {}).get("value"),
                            0,
                        ),
                    }
                )
        definitions.sort(key=lambda definition: definition["menuId"])
        result = tuple(definitions)
        self.cache["paihang_definitions"] = result
        return result

    def activity_panel_entries(self) -> tuple[dict[str, int | bool], ...]:
        """Return the contiguous original HuoDongAndFuBen rows used by the activity UI."""
        raw_config = self._decode_section(self.raw_etc.get("HuoDongAndFuBen"))
        if not isinstance(raw_config, dict):
            return ()
        entries: list[dict[str, int | bool]] = []
        index = 0
        while True:
            raw_entry = raw_config.get(str(index))
            if not isinstance(raw_entry, dict):
                break
            entries.append(
                {
                    "index": index,
                    "requiredLevel": max(0, self._as_int(raw_entry.get("reqLevel"))),
                    "isDungeon": self._as_int(raw_entry.get("isFuBen")) != 0,
                    "visible": self._as_int(raw_entry.get("show"), 1) != 0,
                    # HuoDongPanelItemInfo.open is activity availability, not
                    # the player's level qualification (reqLevel is separate).
                    "open": True,
                }
            )
            index += 1
        return tuple(entries)

    def huoyuedu_tasks(self) -> tuple[dict[str, Any], ...]:
        """Return the 15 authored daily-activity tasks in client slot order."""
        cached = self.cache.get("huoyuedu_tasks")
        if cached is not None:
            return cached
        raw_tasks = self.raw_huoyuedu.get("taskInfo")
        decoded = self._decode_section(raw_tasks) if raw_tasks is not None else {}
        tasks: list[dict[str, Any]] = []
        if isinstance(decoded, dict):
            for index in range(15):
                raw_task = decoded.get(str(index))
                if not isinstance(raw_task, dict):
                    break
                tasks.append(
                    {
                        "index": index,
                        "name": str(raw_task.get("name") or ""),
                        "description": str(raw_task.get("des") or ""),
                        "requiredCount": max(
                            1, self._as_int(raw_task.get("count"), 1)
                        ),
                    }
                )
        result = tuple(tasks)
        self.cache["huoyuedu_tasks"] = result
        return result

    def huoyuedu_rewards(self) -> tuple[dict[str, int], ...]:
        """Return every GameData-authored activity tier and its exact grant fields."""
        cached = self.cache.get("huoyuedu_rewards")
        if cached is not None:
            return cached
        raw_rewards = self.raw_huoyuedu.get("info")
        decoded = self._decode_section(raw_rewards) if raw_rewards is not None else {}
        rewards: list[dict[str, int]] = []
        if isinstance(decoded, dict):
            for index in range(8):
                raw_reward = decoded.get(str(index))
                if not isinstance(raw_reward, dict):
                    break
                rewards.append(
                    {
                        "index": index,
                        "requiredScore": max(
                            0, self._as_int(raw_reward.get("reqScore"))
                        ),
                        "experienceRate": max(
                            0, self._as_int(raw_reward.get("exp"))
                        ),
                        "coupon": max(
                            0, self._as_int(raw_reward.get("dianjuan"))
                        ),
                        "itemId1": max(
                            0, self._as_int(raw_reward.get("itemId1"))
                        ),
                        "count1": max(
                            0, self._as_int(raw_reward.get("cnt1"))
                        ),
                        "itemId2": max(
                            0, self._as_int(raw_reward.get("itemId2"))
                        ),
                        "count2": max(
                            0, self._as_int(raw_reward.get("cnt2"))
                        ),
                    }
                )
        result = tuple(rewards)
        self.cache["huoyuedu_rewards"] = result
        return result

    def copy_rewards(self, copy_id: int) -> tuple[tuple[int, int], ...]:
        """Return one original FuBen prize table (client ids are one-based here)."""
        cache_key = f"copy_rewards:{copy_id}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached
        raw_copies = self._decode_section(self.raw_etc.get("FuBen"))
        raw_copy = (
            raw_copies.get(str(copy_id - 1))
            if isinstance(raw_copies, dict)
            else None
        )
        raw_prizes = raw_copy.get("prize") if isinstance(raw_copy, dict) else None
        rewards: list[tuple[int, int]] = []
        if isinstance(raw_prizes, dict):
            for _, raw_reward in sorted(
                raw_prizes.items(), key=lambda entry: self._as_int(entry[0])
            ):
                if not isinstance(raw_reward, dict):
                    continue
                item_id = self._as_int(raw_reward.get("itemid"))
                count = max(0, self._as_int(raw_reward.get("quantity")))
                if item_id > 0 and count > 0:
                    rewards.append((item_id, count))
        result = tuple(rewards)
        self.cache[cache_key] = result
        return result

    def visible_copy_ids(self) -> tuple[int, ...]:
        """Return every visible FuBen row plus Nya's synthetic damage-test copy."""
        cached = self.cache.get("visible_copy_ids")
        if cached is not None:
            return cached
        raw_copies = self._decode_section(self.raw_etc.get("FuBen"))
        authored = tuple(
            self._as_int(raw_index) + 1
            for raw_index, raw_copy in sorted(
                raw_copies.items() if isinstance(raw_copies, dict) else (),
                key=lambda entry: self._as_int(entry[0]),
            )
            if isinstance(raw_copy, dict)
        )
        result = authored if 10 in authored else (*authored, 10)
        self.cache["visible_copy_ids"] = result
        return result

    def copy_config(self, copy_id: int) -> dict[str, Any] | None:
        """Return a normalized visible-copy definition from the active GameData."""
        cache_key = f"copy_config:{copy_id}"
        if cache_key in self.cache:
            return self.cache[cache_key]
        raw_copies = self._decode_section(self.raw_etc.get("FuBen"))
        raw_copy = (
            raw_copies.get(str(copy_id - 1))
            if isinstance(raw_copies, dict)
            else None
        )
        if not isinstance(raw_copy, dict):
            self.cache[cache_key] = None
            return None
        raw_maps = raw_copy.get("maps")
        maps: list[dict[str, int | bool]] = []
        if isinstance(raw_maps, dict):
            for raw_index, raw_map in sorted(
                raw_maps.items(), key=lambda entry: self._as_int(entry[0])
            ):
                if not isinstance(raw_map, dict):
                    continue
                map_id = self._as_int(raw_map.get("mapid"))
                if map_id <= 0:
                    continue
                maps.append(
                    {
                        "index": self._as_int(raw_index),
                        "mapId": map_id,
                        "finish": self._as_int(raw_map.get("isFinishMap"), 0) != 0,
                    }
                )
        if not maps:
            self.cache[cache_key] = None
            return None
        enter = raw_copy.get("enter") if isinstance(raw_copy.get("enter"), dict) else {}
        time_requirement = (
            enter.get("timeReq") if isinstance(enter.get("timeReq"), dict) else {}
        )
        days = tuple(
            self._as_int(value, -1)
            for value in str(time_requirement.get("days") or "").split(",")
            if str(value).strip()
        )
        config: dict[str, Any] = {
            "copyId": copy_id,
            "clientId": self._as_int(raw_copy.get("id"), copy_id - 1),
            "name": str(raw_copy.get("name") or "未知副本"),
            "description": str(raw_copy.get("desc") or ""),
            "type": self._as_int(raw_copy.get("type"), 0),
            "requiredLevel": max(1, self._as_int(raw_copy.get("reqLevel"), 1)),
            "teamType": self._as_int(raw_copy.get("teamType"), 3),
            "maps": tuple(maps),
            "mapId": self._as_int(maps[0]["mapId"]),
            "returnMap": max(1, self._as_int(raw_copy.get("returnMap"), 100_000_000)),
            "free": max(0, self._as_int(enter.get("free"), 1)),
            "freeVip": max(0, self._as_int(enter.get("freeVip"), 2)),
            "needItemId": max(0, self._as_int(enter.get("needItemId"), 0)),
            "through": max(0, self._as_int(enter.get("through"), 0)),
            "openDays": days,
            "timeBegin": str(time_requirement.get("timeBegin") or "00:00"),
            "timeEnd": str(time_requirement.get("timeEnd") or "23:59"),
            "raw": raw_copy,
        }
        self.cache[cache_key] = config
        return config

    def hidden_copy_config(self, copy_id: int) -> dict[str, Any] | None:
        """Return one normalized FuBen_Hide row instead of a shared fallback map."""
        cache_key = f"hidden_copy_config:{copy_id}"
        if cache_key in self.cache:
            return self.cache[cache_key]
        raw_copies = self._decode_section(self.raw_etc.get("FuBen_Hide"))
        raw_copy = raw_copies.get(str(copy_id)) if isinstance(raw_copies, dict) else None
        if not isinstance(raw_copy, dict):
            self.cache[cache_key] = None
            return None
        maps = raw_copy.get("maps")
        raw_map = next(
            (
                value
                for _, value in sorted(
                    maps.items() if isinstance(maps, dict) else (),
                    key=lambda entry: self._as_int(entry[0]),
                )
                if isinstance(value, dict) and self._as_int(value.get("mapid")) > 0
            ),
            None,
        )
        if raw_map is None:
            self.cache[cache_key] = None
            return None
        config = {
            "copyId": copy_id,
            "name": str(raw_copy.get("name") or "洞窟寻宝"),
            "type": self._as_int(raw_copy.get("type"), 100),
            "mapId": self._as_int(raw_map.get("mapid")),
            "requiredLevel": max(1, self._as_int(raw_copy.get("reqLevel"), 1)),
            "returnMap": max(1, self._as_int(raw_copy.get("returnMap"), 100_000_000)),
            "raw": raw_copy,
        }
        self.cache[cache_key] = config
        return config

    def hidden_copy_ids(self) -> tuple[int, ...]:
        raw_copies = self._decode_section(self.raw_etc.get("FuBen_Hide"))
        return tuple(
            sorted(
                self._as_int(raw_id)
                for raw_id, raw_copy in (
                    raw_copies.items() if isinstance(raw_copies, dict) else ()
                )
                if isinstance(raw_copy, dict) and self._as_int(raw_id) > 0
            )
        )

    def is_copy_map(self, map_id: int) -> bool:
        """Return whether a map belongs to an authored visible or hidden instance."""
        cache_key = "copy_map_ids"
        cached = self.cache.get(cache_key)
        if cached is None:
            map_ids: set[int] = set()
            for copy_id in self.visible_copy_ids():
                config = self.copy_config(copy_id)
                if config is None:
                    continue
                map_ids.update(
                    self._as_int(row.get("mapId"))
                    for row in config.get("maps", ())
                    if isinstance(row, dict)
                )
            for copy_id in self.hidden_copy_ids():
                config = self.hidden_copy_config(copy_id)
                if config is not None:
                    map_ids.add(self._as_int(config.get("mapId")))
            cached = frozenset(value for value in map_ids if value > 0)
            self.cache[cache_key] = cached
        return int(map_id) in cached

    def copy_entry_config(self, copy_id: int) -> tuple[int, int, int]:
        """Return normal/VIP free attempts and the authored repeat-entry item."""
        cache_key = f"copy_entry:{copy_id}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached
        config = self.copy_config(copy_id)
        result = (
            self._as_int(config.get("free"), 1),
            self._as_int(config.get("freeVip"), 2),
            self._as_int(config.get("needItemId"), 0),
        ) if config is not None else (1, 2, 0)
        self.cache[cache_key] = result
        return result

    def copy_definition(self, copy_id: int) -> tuple[int, int] | None:
        """Resolve a visible FuBen row directly from the active GameData."""
        config = self.copy_config(copy_id)
        if config is None:
            return None
        return self._as_int(config["mapId"]), self._as_int(config["requiredLevel"])

    def escort_copy_plan(
        self,
        character_level: int,
    ) -> tuple[int, tuple[int, int], tuple[int, int]] | None:
        """Return FuBen copy 9's level-matched escort actor and authored path endpoints."""
        raw_copies = self._decode_section(self.raw_etc.get("FuBen"))
        raw_copy = raw_copies.get("8") if isinstance(raw_copies, dict) else None
        mobs = raw_copy.get("mobs") if isinstance(raw_copy, dict) else None
        if not isinstance(mobs, dict):
            return None
        birth = mobs.get("birthPoint")
        target = mobs.get("targetPoint")
        escorts = mobs.get("escortMobs")
        if not isinstance(birth, dict) or not isinstance(target, dict) or not isinstance(escorts, dict):
            return None
        candidates = sorted(
            (
                (self._as_int(row.get("level")), self._as_int(row.get("mobId")))
                for row in escorts.values()
                if isinstance(row, dict) and self._as_int(row.get("mobId")) > 0
            ),
            key=lambda entry: entry[0],
        )
        if not candidates:
            return None
        eligible = [entry for entry in candidates if entry[0] <= character_level]
        _, template_id = eligible[-1] if eligible else candidates[0]
        return (
            template_id,
            (self._as_int(birth.get("x")), self._as_int(birth.get("y"))),
            (self._as_int(target.get("x")), self._as_int(target.get("y"))),
        )

    def copy_wave_plan(
        self,
        copy_id: int,
        character_level: int,
    ) -> tuple[tuple[int, ...], ...]:
        """Build the authored wave composition for every wave-based normal copy."""
        raw_copies = self._decode_section(self.raw_etc.get("FuBen"))
        raw_copy = (
            raw_copies.get(str(copy_id - 1))
            if isinstance(raw_copies, dict)
            else None
        )
        if not isinstance(raw_copy, dict):
            return ()

        def closest_row(rows: Any, level: int) -> Any:
            if not isinstance(rows, dict):
                return None
            candidates = sorted(
                (
                    (self._as_int(str(key).replace("level", ""), -1), value)
                    for key, value in rows.items()
                ),
                key=lambda entry: (abs(entry[0] - level), entry[0]),
            )
            return candidates[0][1] if candidates else None

        raw_mobs = raw_copy.get("mobs")
        if copy_id == 1 and isinstance(raw_mobs, dict):
            common_id = self._as_int(closest_row(raw_mobs.get("common"), character_level))
            boss_id = self._as_int(closest_row(raw_mobs.get("boss"), character_level))
            round_count = max(1, self._as_int(raw_mobs.get("rounds"), 8))
            common_count = max(0, self._as_int(raw_mobs.get("commonCount"), 1_200))
            base_count, remainder = divmod(common_count, round_count)
            return tuple(
                tuple(
                    [common_id] * (base_count + (1 if index < remainder else 0))
                    + ([boss_id] if boss_id > 0 else [])
                )
                for index in range(round_count)
                if common_id > 0 or boss_id > 0
            )

        if copy_id == 7 and isinstance(raw_mobs, dict):
            common_id = self._as_int(closest_row(raw_mobs.get("common"), character_level))
            boss_id = self._as_int(closest_row(raw_mobs.get("boss"), character_level))
            round_count = max(1, self._as_int(raw_mobs.get("rounds"), 3))
            common_count = max(0, self._as_int(raw_mobs.get("commonCount"), 20))
            base_count, remainder = divmod(common_count, round_count)
            plan = []
            for index in range(round_count):
                ids = [common_id] * (base_count + (1 if index < remainder else 0))
                if index == round_count - 1 and boss_id > 0:
                    ids.append(boss_id)
                plan.append(tuple(value for value in ids if value > 0))
            return tuple(plan)

        if copy_id not in (3, 4):
            return ()
        spec = raw_copy.get("spec") if isinstance(raw_copy, dict) else None
        if not isinstance(spec, dict):
            return ()
        rounds = spec.get("rounds")
        mobs = spec.get("mobs")
        common = spec.get("common")
        if not isinstance(rounds, dict) or not isinstance(mobs, dict):
            return ()
        common_levels = mobs.get("common")
        boss_levels = mobs.get("boss")
        if not isinstance(common_levels, dict):
            return ()

        ordered_rounds = [
            value
            for key, value in sorted(
                rounds.items(),
                key=lambda entry: self._as_int(str(entry[0])[5:]),
            )
            if str(key).startswith("round")
        ]
        round_count = len(ordered_rounds)
        if not round_count:
            return ()
        total_count = max(
            round_count,
            self._as_int(common.get("mobCountTotal"), round_count)
            if isinstance(common, dict)
            else round_count,
        )
        base_count, remainder = divmod(total_count, round_count)
        plan: list[tuple[int, ...]] = []
        for index, raw_round in enumerate(ordered_rounds):
            add_level = (
                self._as_int(raw_round.get("addLevel"))
                if isinstance(raw_round, dict)
                else 0
            )
            common_id = self._as_int(
                closest_row(common_levels, character_level + add_level)
            )
            ids = [common_id] * (base_count + (1 if index < remainder else 0))
            if index == round_count - 1:
                raw_bosses = closest_row(
                    boss_levels,
                    character_level + add_level,
                )
                if isinstance(raw_bosses, dict):
                    ids.extend(
                        self._as_int(value)
                        for _, value in sorted(
                            raw_bosses.items(),
                            key=lambda entry: self._as_int(entry[0]),
                        )
                        if self._as_int(value) > 0
                    )
            plan.append(tuple(item_id for item_id in ids if item_id > 0))
        return tuple(plan)

    @property
    def quest_ids(self) -> tuple[int, ...]:
        """Return every original quest ID in stable numeric order."""
        return tuple(sorted(self._as_int(raw_id) for raw_id in self.raw_quests))

    def achievement_definitions(self, tab_id: int) -> tuple[AchievementDefinition, ...]:
        """Return one original ChengJiu tab in the client's contiguous node order."""
        if tab_id in self.achievement_cache:
            return self.achievement_cache[tab_id]
        raw_tab = self.raw_achievements.get(f"Tab{tab_id}")
        tab = self._decode_section(raw_tab) if raw_tab is not None else {}
        definitions: list[AchievementDefinition] = []
        if isinstance(tab, dict):
            index = 1
            while True:
                raw_node = tab.get(f"node{index}")
                if raw_node is None:
                    break
                node = self._decode_section(raw_node)
                condition = node.get("condition") if isinstance(node, dict) else None
                if isinstance(condition, dict):
                    encourage = node.get("encourage")
                    rewards: list[tuple[int, int]] = []
                    if isinstance(encourage, dict):
                        for raw_reward in encourage.values():
                            reward = self._decode_section(raw_reward)
                            if not isinstance(reward, dict):
                                continue
                            item_id = self._as_int(reward.get("itemid"))
                            quantity = max(0, self._as_int(reward.get("quantity")))
                            if item_id > 0 and quantity > 0:
                                rewards.append((item_id, quantity))
                    definitions.append(
                        AchievementDefinition(
                            tab_id=tab_id,
                            index=index,
                            condition_type=str(condition.get("type") or ""),
                            source_id=self._as_int(condition.get("sourceid")),
                            target_value=max(0, self._as_int(condition.get("value"))),
                            point=max(0, self._as_int(node.get("point"))),
                            title=str(node.get("title") or ""),
                            rewards=tuple(rewards),
                        )
                    )
                index += 1
        result = tuple(definitions)
        self.achievement_cache[tab_id] = result
        return result

    @property
    def achievement_tab_ids(self) -> tuple[int, ...]:
        """Return every contiguous original ChengJiu tab ID."""
        tab_ids: list[int] = []
        tab_id = 1
        while f"Tab{tab_id}" in self.raw_achievements:
            tab_ids.append(tab_id)
            tab_id += 1
        return tuple(tab_ids)

    def shop_item_ids_by_section(self) -> dict[str, tuple[int, ...]]:
        """Return every original item/equipment template grouped for the local gold shop."""
        result: dict[str, tuple[int, ...]] = {}
        for section_name, section in self.raw_item_sections.items():
            item_ids = tuple(
                sorted(
                    item_id
                    for raw_item_id in section
                    if (item_id := self._as_int(raw_item_id)) > 0
                    and self.get_item_definition(item_id) is not None
                )
            )
            if item_ids:
                result[section_name] = item_ids
        return result

    def cash_shop_item_ids_by_category(self) -> dict[int, tuple[int, ...]]:
        """Return the authored mall families, excluding quest/material-only rows.

        The old implementation treated every GameData section as mall stock. The
        client separates normal mall families from skill books, fragments, and
        crafting materials, so keep those sections out unless an editor override
        explicitly adds a row.
        """
        # ⚠️ 按枚举长度开桶，别写死 `range(7)` —— 补了 WELFARE=7 之后写死就会漏掉第 8 类
        result: dict[int, list[int]] = {int(c): [] for c in CashShopCategory}
        for section_name, item_ids in self.shop_item_ids_by_section().items():
            if section_name == "XiaoHao":
                category = CashShopCategory.COMMON
            elif section_name == "BuffWuPin":
                category = CashShopCategory.MEDICINE
            elif section_name in {"FuZhuWuPin"}:
                category = CashShopCategory.SUMMONING
            elif section_name == "ZhuangBei":
                category = CashShopCategory.EQUIPMENT
            elif section_name == "BaoShi":
                category = CashShopCategory.GEM
            # ⚠️ 2026-09-26 补：魂戒/羁绊此前没有映射，客户端的「羁绊类」页签永远回 0 条
            elif section_name == "HunJie":
                category = CashShopCategory.BOND
            elif section_name in {"LiBao", "TeShuWuPin", "RenWuWuPin"}:
                category = CashShopCategory.ACTIVITY
            else:
                continue
            result[int(category)].extend(item_ids)
        return {
            category_id: tuple(dict.fromkeys(sorted(item_ids)))
            for category_id, item_ids in result.items()
            if item_ids
        }

    def merchant_item_ids(
        self,
        section_name: str,
        category_prefixes: tuple[int, ...] = (),
        maximum_rows: int = 0,
    ) -> tuple[int, ...]:
        """Return authored, player-facing stock suitable for a normal gold merchant."""
        item_ids = self.shop_item_ids_by_section().get(section_name, ())
        if category_prefixes:
            item_ids = tuple(
                item_id for item_id in item_ids if item_id // 10_000 in category_prefixes
            )
        filtered: list[int] = []
        for item_id in item_ids:
            definition = self.get_item_definition(item_id)
            if definition is None:
                continue
            if section_name == "BuffWuPin":
                # The original medicine shop also sells the authored experience and
                # short attribute-effect items. Their GameData price is sometimes zero;
                # the NPC protocol normalizes those rows to one copper.
                if definition.use_type not in {"xiaohao", "shuxing", "shuangbei"}:
                    continue
            elif definition.price <= 0:
                continue
            filtered.append(item_id)
        if maximum_rows > 0:
            filtered = filtered[:maximum_rows]
        return tuple(filtered)

    def is_equipment_item(self, item_id: int) -> bool:
        """Treat every ZhuangBei template as a CocoEquip, including insect/pet gear."""
        definition = self.get_item_definition(item_id)
        return definition is not None and definition.section == "ZhuangBei"

    def is_special_equipment_item(self, item_id: int) -> bool:
        """Return whether an item uses a dedicated original special-equipment codec."""
        definition = self.get_item_definition(item_id)
        return definition is not None and definition.section in {
            "ShenQi", "HunJie", "LingQi", "RenJu"
        }

    def is_character_equipment_item(self, item_id: int) -> bool:
        """Return whether an item can occupy any persisted character equipment slot."""
        return self.get_equipment_definition(item_id) is not None

    def get_cultivation_config(self, system_name: str) -> dict[str, Any]:
        """Decode one original Etc cultivation configuration and cache it by system name."""
        self._refresh_editor_runtime_caches()
        if system_name in self.cultivation_cache:
            return self.cultivation_cache[system_name]
        raw_config = self.raw_etc.get(system_name)
        decoded = self._decode_section(raw_config) if raw_config is not None else {}
        config = decoded if isinstance(decoded, dict) else {}
        config = self._editor_overlay("system_configs", system_name, config)
        self.cultivation_cache[system_name] = config
        return config

    def get_equipment_system_config(self, section_name: str) -> dict[str, Any]:
        """Return one decoded original EquipSystem section used by the forge window."""
        equip_system = self.get_cultivation_config("EquipSystem")
        section = equip_system.get(section_name)
        return section if isinstance(section, dict) else {}

    def get_family_flag_config(self, level: int) -> dict[str, Any]:
        """Return one authored BangHui.flag level row."""
        flag = self.raw_banghui.get("flag")
        decoded = self._decode_section(flag) if flag is not None else {}
        if not isinstance(decoded, dict):
            return {}
        row = decoded.get(str(int(level)))
        row = self._decode_section(row) if row is not None else {}
        return row if isinstance(row, dict) else {}

    def pvp_open_config(self) -> dict[str, Any]:
        """Return the authored open-world PVP and crime rules."""
        raw_open = self.raw_pvp.get("open")
        decoded = self._decode_section(raw_open) if raw_open is not None else {}
        return decoded if isinstance(decoded, dict) else {}

    def crime_tier_config(self, crime: int) -> dict[str, Any] | None:
        """Resolve the active C/B/A/S crime tier from Buff.PK."""
        raw_pk = self.raw_buff.get("PK")
        pk = self._decode_section(raw_pk) if raw_pk is not None else {}
        if not isinstance(pk, dict):
            return None
        for name in ("crimeS", "crimeA", "crimeB", "crimeC"):
            raw_tier = pk.get(name)
            tier = self._decode_section(raw_tier) if raw_tier is not None else {}
            if not isinstance(tier, dict):
                continue
            begin = self._as_int(tier.get("begin"), -1)
            end = self._as_int(tier.get("end"), -1)
            if crime >= begin and (end < 0 or crime < end):
                return tier
        return None

    def monthly_online_rewards(self) -> tuple[tuple[int, int], ...]:
        """Return GameData's online-hour thresholds and bound-coupon rewards."""
        overrides = self._activity_override("online")
        if isinstance(overrides, list):
            return tuple(
                (max(0, self._as_int(row[0])), max(0, self._as_int(row[1])))
                for row in overrides
                if isinstance(row, (list, tuple)) and len(row) >= 2
                and self._as_int(row[0]) > 0
            )
        raw_monthly = self.raw_gift.get("monthly")
        monthly = self._decode_section(raw_monthly) if raw_monthly is not None else {}
        if not isinstance(monthly, dict):
            return ()
        rows = [
            (
                max(0, self._as_int(row.get("hours"))),
                max(0, self._as_int(row.get("cashbind"))),
            )
            for _, row in sorted(monthly.items(), key=lambda entry: self._as_int(entry[0]))
            if isinstance(row, dict)
        ]
        return tuple((hours, reward) for hours, reward in rows if hours > 0)

    def everyday_gift_rewards(self, day: int) -> tuple[tuple[int, int], ...]:
        """Return one authored day of the native seven-day check-in reward."""
        if not 1 <= day <= 7:
            return ()
        overrides = self._activity_override("everydayGift")
        if isinstance(overrides, dict) and isinstance(overrides.get(str(day)), list):
            return tuple(
                (self._as_int(row[0]), max(0, self._as_int(row[1])))
                for row in overrides[str(day)]
                if isinstance(row, (list, tuple)) and len(row) >= 2
                and self._as_int(row[0]) > 0
            )
        raw_everyday = self.raw_gift.get("everyday")
        everyday = self._decode_section(raw_everyday) if raw_everyday is not None else {}
        if not isinstance(everyday, dict):
            return ()
        raw_day = everyday.get(f"day{day}")
        if not isinstance(raw_day, dict):
            return ()
        rows: list[tuple[int, int]] = []
        for _, raw_item in sorted(
            raw_day.items(),
            key=lambda entry: self._as_int(
                str(entry[0])[4:] if str(entry[0]).startswith("item") else entry[0]
            ),
        ):
            if not isinstance(raw_item, dict):
                continue
            item_id = self._as_int(raw_item.get("itemId"))
            count = max(0, self._as_int(raw_item.get("count")))
            if item_id > 0 and count > 0:
                rows.append((item_id, count))
        return tuple(rows)

    def bind_item_ids(self) -> frozenset[int]:
        """Return item templates authored by GameData as binding on acquisition."""
        raw_items = self.raw_etc.get("BindItems")
        items = self._decode_section(raw_items) if raw_items is not None else {}
        if not isinstance(items, dict):
            return frozenset()
        return frozenset(
            self._as_int(value)
            for value in items.values()
            if self._as_int(value) > 0
        )

    def never_bind_item_ids(self) -> frozenset[int]:
        """Return item templates that the native bind command must reject."""
        raw_items = self.raw_etc.get("NeverBindItems")
        items = self._decode_section(raw_items) if raw_items is not None else {}
        if not isinstance(items, dict):
            return frozenset()
        return frozenset(
            self._as_int(value)
            for value in items.values()
            if self._as_int(value) > 0
        )

    def get_pet_config(self, pet_id: int) -> dict[str, Any]:
        """Decode and cache one original Pet template by its zero-padded identifier."""
        self._refresh_editor_runtime_caches()
        if pet_id in self.pet_cache:
            return self.pet_cache[pet_id]
        raw_pet = self.raw_pets.get(f"{pet_id:08d}")
        decoded = self._decode_section(raw_pet) if raw_pet is not None else {}
        decoded = self._editor_overlay("pets", pet_id, decoded)
        pet_config = decoded if isinstance(decoded, dict) else {}
        self.pet_cache[pet_id] = pet_config
        return pet_config

    def get_pet_evolution_config(self, pet_id: int) -> dict[str, Any]:
        """Return the original material, money, probability, and next-pet evolution row."""
        pet_config = self.get_pet_config(pet_id)
        info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
        evolution = info.get("evolution") if isinstance(info.get("evolution"), dict) else {}
        return evolution

    def get_pet_default_skill(self, pet_id: int) -> int:
        """Read the first original default skill assigned to a pet template."""
        defaults = self.get_pet_default_skills(pet_id)
        return defaults[0] if defaults else 0

    def get_pet_default_skills(self, pet_id: int) -> tuple[int, ...]:
        """Read every original default skill assigned to a pet template in source order."""
        pet_config = self.get_pet_config(pet_id)
        skills = pet_config.get("skills") if isinstance(pet_config.get("skills"), dict) else {}
        defaults = skills.get("default") if isinstance(skills.get("default"), dict) else {}
        skill_ids: list[int] = []
        for skill in defaults.values():
            if isinstance(skill, dict):
                skill_id = self._as_int(skill.get("skillid"))
                if skill_id > 0:
                    skill_ids.append(skill_id)
        return tuple(skill_ids)

    def get_pet_name(self, pet_id: int) -> str:
        """Return the original display name from one pet template."""
        pet_config = self.get_pet_config(pet_id)
        info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
        return str(info.get("name") or "")

    def get_pet_maximum_potential(self, pet_id: int, aptitude: int) -> int:
        """Return the upper potential shown by the original soul-fusion preview."""
        _, maximum = self.get_pet_potential_bounds(pet_id, aptitude)
        return maximum

    def get_pet_growth_config(self, pet_id: int, section_name: str, aptitude: int) -> dict[str, Any]:
        """Return one aptitude-specific original pet growth row."""
        pet_config = self.get_pet_config(pet_id)
        info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
        section = info.get(section_name) if isinstance(info.get(section_name), dict) else {}
        row = section.get(f"apt{min(4, max(1, aptitude))}")
        return row if isinstance(row, dict) else {}

    def get_pet_potential_bounds(self, pet_id: int, aptitude: int) -> tuple[int, int]:
        """Return the original minimum and maximum total potential for one aptitude."""
        pet_config = self.get_pet_config(pet_id)
        info = pet_config.get("info") if isinstance(pet_config.get("info"), dict) else {}
        potential = info.get("potential") if isinstance(info.get("potential"), dict) else {}
        values = potential.get("values") if isinstance(potential.get("values"), dict) else {}
        bounds = values.get(f"apt{min(4, max(1, aptitude))}")
        if not isinstance(bounds, dict):
            return 1, 1
        minimum = max(1, self._as_int(bounds.get("min"), 1))
        return minimum, max(minimum, self._as_int(bounds.get("max"), minimum))

    def get_stone_inlay(self, item_id: int) -> tuple[int, int, int, int] | None:
        """Decode one gem as level, attribute type, skill ID, and attribute value."""
        if item_id in self.stone_cache:
            return self.stone_cache[item_id]
        raw_stone = self.raw_item_sections.get("BaoShi", {}).get(f"{item_id:08d}")
        decoded = self._decode_section(raw_stone) if raw_stone is not None else {}
        inlay = decoded.get("inlay") if isinstance(decoded, dict) else None
        if not isinstance(inlay, dict):
            self.stone_cache[item_id] = None
            return None
        attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(str(inlay.get("type") or "").lower())
        skill_id = self._as_int(inlay.get("skill"))
        if attribute is None and skill_id <= 0:
            self.stone_cache[item_id] = None
            return None
        result = (
            max(1, self._as_int(inlay.get("stoneLevel"), 1)),
            int(attribute) if attribute is not None else -1,
            skill_id,
            (
                max(
                    0,
                    self._as_int(
                        inlay.get("level"),
                        self._as_int(inlay.get("stoneLevel"), 1),
                    ),
                )
                if skill_id > 0
                else max(0, self._as_int(inlay.get("value")))
            ),
        )
        self.stone_cache[item_id] = result
        return result

    def get_stone_progression(self, item_id: int) -> tuple[int, int, str] | None:
        """Return a BaoShi row's level, next template, and authored attribute name."""
        if item_id in self.stone_progression_cache:
            return self.stone_progression_cache[item_id]
        raw_stone = self.raw_item_sections.get("BaoShi", {}).get(f"{item_id:08d}")
        decoded = self._decode_section(raw_stone) if raw_stone is not None else {}
        inlay = decoded.get("inlay") if isinstance(decoded, dict) else None
        if not isinstance(inlay, dict):
            self.stone_progression_cache[item_id] = None
            return None
        result = (
            max(1, self._as_int(inlay.get("stoneLevel"), 1)),
            self._as_int(inlay.get("next")),
            str(inlay.get("type") or inlay.get("skill") or "").lower(),
        )
        self.stone_progression_cache[item_id] = result
        return result

    def jade_items_at_level(self, level: int) -> tuple[int, ...]:
        """List every defined Gouyu family at one level for attribute conversion."""
        if level in self.jade_level_cache:
            return self.jade_level_cache[level]
        result = tuple(
            item_id
            for raw_item_id in self.raw_item_sections.get("BaoShi", {})
            if (item_id := self._as_int(raw_item_id)) // 100_000 == 131
            and (progression := self.get_stone_progression(item_id)) is not None
            and progression[0] == level
            and progression[2]
        )
        self.jade_level_cache[level] = result
        return result

    def get_cultivation_stage(self, system_name: str, stage: int) -> dict[str, Any]:
        """Return one stage object from flat or `stages`-nested original configurations."""
        config = self.get_cultivation_config(system_name)
        stages = config.get("stages") if isinstance(config.get("stages"), dict) else config
        raw_stage = stages.get(f"stage{stage}") if isinstance(stages, dict) else None
        return raw_stage if isinstance(raw_stage, dict) else {}

    def cultivation_max_stage(self, system_name: str) -> int:
        """Return the highest authored `stageN` key in the active GameData."""
        config = self.get_cultivation_config(system_name)
        stages = config.get("stages") if isinstance(config.get("stages"), dict) else config
        values = [
            self._as_int(str(key)[5:])
            for key in stages
            if str(key).startswith("stage") and str(key)[5:].isdigit()
        ] if isinstance(stages, dict) else []
        return max(values, default=1)

    def get_mai_list(self, list_id: int) -> dict[str, Any]:
        """Decode one original Eight Gates list used by the character growth tab."""
        if list_id in self.mai_cache:
            return self.mai_cache[list_id]
        raw_list = self.raw_mai.get(str(list_id))
        decoded = self._decode_section(raw_list) if raw_list is not None else {}
        result = decoded if isinstance(decoded, dict) else {}
        self.mai_cache[list_id] = result
        return result

    def mai_max_list_id(self) -> int:
        """Return the highest numeric Eight Gates list authored by GameData."""
        list_ids = [
            self._as_int(raw_list_id, -1)
            for raw_list_id in self.raw_mai
            if str(raw_list_id).isdigit()
        ]
        return max((list_id for list_id in list_ids if list_id >= 0), default=0)

    def get_mai_info(self) -> dict[str, Any]:
        """Decode Eight Gates helper-item and list-advancement requirements."""
        raw_info = self.raw_mai.get("info")
        decoded = self._decode_section(raw_info) if raw_info is not None else {}
        return decoded if isinstance(decoded, dict) else {}

    def get_mai_levelup(self, next_list_id: int) -> dict[str, Any]:
        """Return the original cost row for advancing into one Eight Gates list."""
        info = self.get_mai_info()
        levelup = info.get("levelup") if isinstance(info.get("levelup"), dict) else {}
        row = levelup.get(str(next_list_id)) if isinstance(levelup, dict) else None
        return row if isinstance(row, dict) else {}

    def cultivation_progress_requirement(self, system_name: str, stage: int) -> int:
        """Read the progress threshold used by the corresponding original Flash panel."""
        stage_config = self.get_cultivation_stage(system_name, stage)
        level_up = stage_config.get("levelUp") if isinstance(stage_config.get("levelUp"), dict) else {}
        stage_up = stage_config.get("stageUp") if isinstance(stage_config.get("stageUp"), dict) else {}
        for key in ("maxItemCnt", "maxJingHun"):
            value = self._as_int(level_up.get(key))
            if value > 0:
                return value
        return max(0, self._as_int(stage_up.get("needPointCnt")))

    def get_quest_definition(self, quest_id: int) -> OriginalQuestDefinition | None:
        """Decode one original main/side quest into the local generic quest model."""
        self._refresh_editor_runtime_caches()
        if quest_id in self.quest_cache:
            return self.quest_cache[quest_id]
        raw_quest = self.raw_quests.get(str(quest_id))
        decoded = self._decode_section(raw_quest) if raw_quest is not None else {}
        decoded = self._editor_overlay("quests", quest_id, decoded)
        if not isinstance(decoded, dict):
            self.quest_cache[quest_id] = None
            return None
        info = decoded.get("info") if isinstance(decoded.get("info"), dict) else {}
        npc = decoded.get("npc") if isinstance(decoded.get("npc"), dict) else {}
        checks = decoded.get("check") if isinstance(decoded.get("check"), dict) else {}
        actions = decoded.get("act") if isinstance(decoded.get("act"), dict) else {}
        sayings = decoded.get("say") if isinstance(decoded.get("say"), dict) else {}
        start_check = checks.get("0") if isinstance(checks.get("0"), dict) else {}
        completion_check = checks.get("1") if isinstance(checks.get("1"), dict) else {}
        completion_action = actions.get("1") if isinstance(actions.get("1"), dict) else {}
        objectives = self._decode_quest_objectives(completion_check)
        if quest_id == 8101 and not objectives:
            # The family task is server-authored in the original game; GameData only
            # carries its shell. A level objective gives the native quest UI a stable
            # progress row while the daily five-run settlement remains authoritative.
            objectives = (
                QuestObjective(
                    QuestObjectiveKind.LEVEL,
                    0,
                    0,
                    max(35, self._as_int(start_check.get("lvmin"), 35)),
                ),
            )
        item_rewards = self._decode_quest_rewards(completion_action)
        prerequisite_ids: list[int] = []
        raw_prerequisites = start_check.get("quest")
        if isinstance(raw_prerequisites, dict):
            for raw_requirement in raw_prerequisites.values():
                if not isinstance(raw_requirement, dict):
                    continue
                required_id = self._as_int(raw_requirement.get("id"))
                if required_id > 0:
                    prerequisite_ids.append(required_id)
        supported_start_keys = {"lvmin", "lvmax", "quest"}
        supported_completion_keys = {kind.value for kind in QuestObjectiveKind}
        quest_type = str(info.get("type") or "")
        definition = OriginalQuestDefinition(
            quest_id=quest_id,
            name=str(info.get("name") or "未命名任务"),
            quest_type=quest_type,
            start_npc_id=self._as_int(npc.get("0")),
            end_npc_id=self._as_int(npc.get("1")),
            min_level=max(0, self._as_int(start_check.get("lvmin"))),
            max_level=max(0, self._as_int(start_check.get("lvmax"))),
            prerequisite_ids=tuple(prerequisite_ids),
            objectives=objectives,
            reward_exp=max(0, self._as_int(completion_action.get("exp"))),
            reward_money=max(0, self._as_int(completion_action.get("money"))),
            reward_zq=max(0, self._as_int(completion_action.get("zq"))),
            item_rewards=item_rewards,
            start_dialogues=self._decode_quest_dialogues(sayings, "0"),
            complete_dialogues=self._decode_quest_dialogues(sayings, "1"),
            incomplete_dialogues=self._decode_quest_incomplete_dialogues(sayings),
            supported=(
                quest_type in {"trunk", "branch", "loop", "banghui"}
                and not (set(start_check) - supported_start_keys)
                and not (set(completion_check) - supported_completion_keys)
                and bool(objectives)
            ) or quest_id == 8101,
        )
        self.quest_cache[quest_id] = definition
        return definition

    def quests_for_npc(self, npc_template_id: int) -> tuple[OriginalQuestDefinition, ...]:
        """Return original quests related to an NPC as giver, receiver, or talk objective."""
        if self.quest_npc_index is None:
            mutable_index: dict[int, list[int]] = {}
            for quest_id in self.quest_ids:
                definition = self.get_quest_definition(quest_id)
                if definition is None or not definition.supported:
                    continue
                related_ids = {definition.start_npc_id, definition.end_npc_id}
                related_ids.update(
                    objective.target_id
                    for objective in definition.objectives
                    if objective.kind == QuestObjectiveKind.NPC
                )
                for related_id in related_ids - {0}:
                    mutable_index.setdefault(related_id, []).append(quest_id)
            self.quest_npc_index = {
                npc_id: tuple(quest_ids) for npc_id, quest_ids in mutable_index.items()
            }
        return tuple(
            definition
            for quest_id in self.quest_npc_index.get(npc_template_id, ())
            if (definition := self.get_quest_definition(quest_id)) is not None
        )

    @classmethod
    def _decode_quest_objectives(
        cls,
        completion_check: dict[str, Any],
    ) -> tuple[QuestObjective, ...]:
        """Convert original completion check groups into typed, countable objectives."""
        objectives: list[QuestObjective] = []
        for kind in QuestObjectiveKind:
            raw_group = completion_check.get(kind.value)
            if kind == QuestObjectiveKind.LEVEL:
                required_level = cls._as_int(raw_group)
                if required_level > 0:
                    objectives.append(QuestObjective(kind, 0, 0, required_level))
                continue
            if not isinstance(raw_group, dict):
                continue
            for raw_index, raw_objective in sorted(
                raw_group.items(),
                key=lambda entry: cls._as_int(entry[0]),
            ):
                if not isinstance(raw_objective, dict):
                    continue
                target_id = cls._as_int(raw_objective.get("id"))
                if target_id <= 0:
                    continue
                objectives.append(
                    QuestObjective(
                        kind=kind,
                        index=cls._as_int(raw_index),
                        target_id=target_id,
                        count=max(1, cls._as_int(raw_objective.get("count"), 1)),
                        map_id=cls._as_int(raw_objective.get("map")),
                        source_monster_id=cls._as_int(raw_objective.get("mob")),
                        turn_in_npc_id=cls._as_int(raw_objective.get("npc")),
                    )
                )
        return tuple(objectives)

    @classmethod
    def _decode_quest_rewards(
        cls,
        completion_action: dict[str, Any],
    ) -> tuple[QuestItemReward, ...]:
        """Flatten item and equipment rewards while retaining their original job filters."""
        rewards: list[QuestItemReward] = []
        for reward_kind in ("item", "equip"):
            raw_rewards = completion_action.get(reward_kind)
            if not isinstance(raw_rewards, dict):
                continue
            for raw_reward in raw_rewards.values():
                if not isinstance(raw_reward, dict):
                    continue
                item_id = cls._as_int(raw_reward.get("id"))
                count = max(1, cls._as_int(raw_reward.get("count"), 1))
                if item_id > 0:
                    rewards.append(
                        QuestItemReward(item_id, count, cls._as_int(raw_reward.get("job")))
                    )
        return tuple(rewards)

    @staticmethod
    def _decode_quest_dialogues(
        sayings: dict[str, Any],
        npc_role: str,
    ) -> tuple[str, ...]:
        """Read every authored dialogue line for the giver (0) or receiver (1)."""
        role_sayings = sayings.get(npc_role)
        if not isinstance(role_sayings, dict):
            return ()
        numbered = (
            (GameDataCatalog._as_int(raw_index, -1), str(value))
            for raw_index, value in role_sayings.items()
            if str(raw_index).isdigit() and isinstance(value, str) and value.strip()
        )
        return tuple(value for _, value in sorted(numbered))

    @staticmethod
    def _decode_quest_incomplete_dialogues(
        sayings: dict[str, Any],
    ) -> tuple[tuple[str, int, str], ...]:
        """Read authored receiver responses for individual unfinished conditions."""
        receiver = sayings.get("1")
        stops = receiver.get("stop") if isinstance(receiver, dict) else None
        if not isinstance(stops, dict):
            return ()
        result: list[tuple[str, int, str]] = []
        for kind, raw_rows in stops.items():
            if not isinstance(raw_rows, dict):
                continue
            for raw_index, value in raw_rows.items():
                if isinstance(value, str) and value.strip():
                    result.append((str(kind), GameDataCatalog._as_int(raw_index), value.strip()))
        return tuple(result)

    def get_map(self, map_id: int) -> MapDefinition | None:
        """Decode and cache the requested map's runtime fields."""
        self._refresh_editor_runtime_caches()
        if map_id in self.cache:
            return self.cache[map_id]
        raw_map = self.raw_maps.get(map_id)
        if raw_map is None:
            return None
        decoded = self._editor_overlay("maps", map_id, self._decode_section(raw_map))
        if not isinstance(decoded, dict):
            return None
        definition = self._build_map(map_id, decoded)
        self.cache[map_id] = definition
        return definition

    def get_monster_definition(self, template_id: int) -> MonsterDefinition:
        """Load original monster HP and experience, with playable fallbacks for missing data."""
        self._refresh_editor_runtime_caches()
        if template_id in self.monster_cache:
            return self.monster_cache[template_id]
        raw_monster = self.raw_mobs.get(str(template_id))
        decoded = self._decode_section(raw_monster) if raw_monster is not None else {}
        decoded = self._editor_overlay("monster_templates", template_id, decoded)
        info = decoded.get("info") if isinstance(decoded, dict) else {}
        if not isinstance(info, dict):
            info = {}
        bianyi = info.get("bianyi") if isinstance(info.get("bianyi"), dict) else {}
        elite_type_by_name = {
            "money": EliteAttribute.MONEY,
            "maxhp": EliteAttribute.MAX_HP,
            "atk": EliteAttribute.ATTACK,
            "def": EliteAttribute.DEFENCE,
            "bsk": EliteAttribute.CRITICAL,
            "avd": EliteAttribute.EVASION,
            "violent": EliteAttribute.VIOLENT,
        }
        elite_candidates: list[EliteAffix] = []
        for raw_affix in bianyi.values():
            if not isinstance(raw_affix, dict):
                continue
            attr_type = elite_type_by_name.get(str(raw_affix.get("type") or "").lower())
            probability = max(0, min(10_000, self._as_int(raw_affix.get("prob100"))))
            value = max(1, self._as_int(raw_affix.get("value"), 1))
            if attr_type is not None and probability:
                elite_candidates.append(EliteAffix(op(attr_type), value, probability))
        attacks: list[MonsterAttackDefinition] = []
        raw_skills = info.get("skill") if isinstance(info.get("skill"), dict) else {}
        for _, raw_skill in sorted(
            raw_skills.items(),
            key=lambda entry: self._as_int(entry[0]),
        ):
            if not isinstance(raw_skill, dict):
                continue
            stance = str(raw_skill.get("stance") or "")
            if stance.startswith("attack") and stance[6:].isdigit():
                action = 29 + max(1, min(10, self._as_int(stance[6:], 1)))
            elif stance.startswith("skill") and stance[5:].isdigit():
                action = 49 + max(1, min(10, self._as_int(stance[5:], 1)))
            else:
                continue
            attacks.append(
                MonsterAttackDefinition(
                    action=action,
                    skill_id=max(0, self._as_int(raw_skill.get("skill"), 8000)),
                    skill_level=max(1, self._as_int(raw_skill.get("level"), 1)),
                    attack_after_ms=max(
                        200,
                        self._as_int(raw_skill.get("attackAfter"), 600),
                    ),
                    probability=max(1, self._as_int(raw_skill.get("skillRate"), 1)),
                )
            )
        if not attacks:
            attacks.append(MonsterAttackDefinition(30, 8000, 1, 600, 100))
        definition = MonsterDefinition(
            name=str(
                decoded.get("name")
                or self.mob_names.get(template_id)
                or "神秘敌人"
            ).translate(SIMPLIFIED_TRANSLATION),
            max_hp=max(1, self._as_int(info.get("maxHP"), 300)),
            experience=max(1, self._as_int(info.get("exp"), 25)),
            level=max(1, self._as_int(info.get("level"), 1)),
            attack=max(1, self._as_int(info.get("atk"), 10)),
            defence=max(0, self._as_int(info.get("def"), 0)),
            evasion=max(0, self._as_int(info.get("eva"), 0)),
            critical=max(0, self._as_int(info.get("bsk"), 0)),
            fixed_damage=max(0, self._as_int(info.get("fixDamage"), 0)),
            boss=bool(self._as_int(info.get("boss"), 0)),
            speed=max(1, self._as_int(info.get("speed"), 100)),
            can_jump=bool(self._as_int(info.get("canJump"), 0)),
            area_chase=max(0, self._as_int(info.get("areaChase"), 0)),
            pet_link=max(0, self._as_int(info.get("petLink"), 0)),
            pet_aptitude=max(1, min(4, self._as_int(info.get("petAptitude"), 1))),
            attacks=tuple(attacks),
            elite_candidates=tuple(elite_candidates),
        )
        self.monster_cache[template_id] = definition
        return definition

    @classmethod
    def _parse_equipment_attributes(cls, raw_attributes: Any) -> tuple[tuple[int, int], ...]:
        """Decode semicolon-delimited GameData attributes into client sub-attribute IDs."""
        parsed: list[tuple[int, int]] = []
        for raw_attribute in str(raw_attributes or "").split(";"):
            attribute_name, separator, raw_value = raw_attribute.partition(":")
            attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(attribute_name.strip().lower())
            if not separator or attribute is None:
                continue
            parsed.append((op(attribute), cls._as_int(raw_value)))
        return tuple(parsed)

    def _get_special_equipment_definition(self, item_id: int) -> EquipmentDefinition | None:
        """Build special-equipment definitions from their dedicated GameData roots."""
        item_family = item_id // 1_000_000
        section: dict[str, Any]
        position: EquipmentPosition
        type_name: str
        if item_family == 17:
            section = self.raw_shen_qi
            position = EQUIPMENT_POSITION_BY_TYPE.get(item_id // 10_000, EquipmentPosition.NINJA_TOOL_SWORD)
            type_name = "ShenQi"
        elif item_family == 19:
            section = self.raw_hun_jie
            position = EquipmentPosition.COUPLE_RING
            type_name = "HunJie"
        elif item_family == 20:
            section = self.raw_ling_qi
            position = EquipmentPosition.LING_QI
            type_name = "LingQi"
        elif item_family == 65:
            section = self.raw_ren_ju
            position = EquipmentPosition.REN_JU
            type_name = "RenJu"
        else:
            return None
        raw_equipment = section.get(f"{item_id:08d}")
        decoded = self._decode_section(raw_equipment) if raw_equipment is not None else {}
        info = decoded.get("info") if isinstance(decoded, dict) else None
        if not isinstance(info, dict):
            return None
        template_attributes = self._parse_equipment_attributes(info.get("baseAttr"))
        additional_attributes = (
            self._parse_equipment_attributes(info.get("addAttr"))
            if item_family in {20, 65}
            else ()
        )
        special_attributes: list[tuple[int, int]] = []
        if item_family in {20, 65}:
            # 灵器与忍具的 specialAttr 都走同一套键名（`RenJuData.getSpecialAttr:103-109`
            # 与 `LingQiData.getSpecialAttr:103-109` 完全同构）；以前只解析灵器 ⇒
            # 开光八咫镜（65000002）的 JOB/WORLD_SKILL_LEVEL 从来没进过统计 39/40。
            special_type_by_name = {
                "JOB_SKILL_LEVEL": op(StatType.ADD_JOB_SKILL_LEVEL),
                "WORLD_SKILL_LEVEL": op(StatType.ADD_WORLD_SKILL_LEVEL),
            }
            for raw_attribute in str(info.get("specialAttr") or "").split(";"):
                attribute_name, separator, raw_value = raw_attribute.partition(":")
                attribute_type = special_type_by_name.get(attribute_name.strip().upper())
                if separator and attribute_type is not None:
                    special_attributes.append((attribute_type, self._as_int(raw_value)))
        holy_type_by_name = {"TRIPLE_BSK": 1, "SEAL_PET": 2, "BRING_HP": 3}
        holy_attributes: list[tuple[int, int, int]] = []
        if item_family == 17:
            for raw_attribute in str(info.get("addAttr") or "").split(";"):
                attribute_name, separator, raw_value = raw_attribute.partition(":")
                holy_type = holy_type_by_name.get(attribute_name.strip().upper())
                if separator and holy_type is not None:
                    holy_attributes.append((holy_type, self._as_int(raw_value), 0))
        primary_type, primary_value = (
            template_attributes[0]
            if template_attributes
            else (op(EquipmentAttribute.ATTACK), 0)
        )
        return EquipmentDefinition(
            item_id=item_id,
            position=position,
            required_level=max(0, self._as_int(info.get("reqLevel"), 0)),
            required_job=self._as_int(info.get("reqJob")),
            stage=max(0, self._as_int(info.get("stage"), 0)),
            next_item_id=0,
            type_name=type_name,
            base_attr_type=primary_type,
            base_attr_value=primary_value,
            max_endure=-1,
            face=self._as_int(info.get("face")),
            template_attributes=template_attributes,
            additional_attributes=additional_attributes,
            holy_attributes=tuple(holy_attributes),
            special_attributes=tuple(special_attributes),
        )

    def get_equipment_definition(self, item_id: int) -> EquipmentDefinition | None:
        """Resolve wearable restrictions plus original stage and base forge attributes."""
        self._refresh_editor_runtime_caches()
        if item_id in self.equipment_cache:
            return self.equipment_cache[item_id]
        special_definition = self._get_special_equipment_definition(item_id)
        if special_definition is not None:
            self.equipment_cache[item_id] = special_definition
            return special_definition
        equipment_type = item_id // 10_000
        position = EQUIPMENT_POSITION_BY_TYPE.get(equipment_type)
        type_name = EQUIPMENT_TYPE_NAME_BY_TYPE.get(equipment_type, "")
        raw_equipment = self.raw_equipment.get(f"{item_id:08d}")
        decoded = self._decode_section(raw_equipment) if raw_equipment is not None else {}
        decoded = self._editor_overlay("equipment", item_id, decoded)
        info = decoded.get("info") if isinstance(decoded, dict) else None
        if position is None or not isinstance(info, dict):
            self.equipment_cache[item_id] = None
            return None
        stage = max(1, self._as_int(info.get("stage"), 1))
        if equipment_type == 131:
            kun_chong = self.get_equipment_system_config("KunChong")
            attributes = kun_chong.get("attr") if isinstance(kun_chong.get("attr"), dict) else {}
            attribute_row = attributes.get(str(item_id)) if isinstance(attributes, dict) else None
            raw_attribute = (
                str(attribute_row.get("attribute") or "")
                if isinstance(attribute_row, dict)
                else ""
            )
            attribute_name, _, raw_values = raw_attribute.partition(":")
            values = [self._as_int(value) for value in raw_values.split(",") if value]
            attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(
                attribute_name.lower(), EquipmentAttribute.ATTACK
            )
            definition = EquipmentDefinition(
                item_id=item_id,
                position=EquipmentPosition.KUN_CHONG_BAG,
                required_level=self._as_int(info.get("reqLevel"), 40),
                required_job=self._as_int(info.get("reqJob")),
                stage=stage,
                next_item_id=0,
                type_name="KunChong",
                base_attr_type=op(attribute),
                base_attr_value=max(
                    1,
                    values[1] if len(values) > 1 else values[0] if values else 1,
                ),
                max_endure=100,
                face=self._as_int(info.get("face")),
            )
            self.equipment_cache[item_id] = definition
            return definition
        basic_config = self.get_equipment_system_config("basic")
        type_config = basic_config.get(type_name) if isinstance(basic_config.get(type_name), dict) else {}
        stage_config = (
            type_config.get(f"stage{stage}")
            if isinstance(type_config.get(f"stage{stage}"), dict)
            else {}
        )
        attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(
            str(type_config.get("type") or "atk").lower(),
            EquipmentAttribute.ATTACK,
        )
        additional_attributes = self._parse_equipment_attributes(info.get("addAttr"))
        definition = EquipmentDefinition(
            item_id=item_id,
            position=position,
            required_level=self._as_int(info.get("reqLevel"), 1),
            required_job=self._as_int(info.get("reqJob")),
            stage=stage,
            next_item_id=self._as_int(info.get("next")),
            type_name=type_name,
            base_attr_type=int(attribute),
            base_attr_value=(
                0
                if position == EquipmentPosition.BADGE
                else max(1, self._as_int(stage_config.get("attribute"), 1))
            ),
            max_endure=self._as_int(stage_config.get("endure"), 100),
            face=self._as_int(info.get("face")),
            additional_attributes=additional_attributes,
        )
        self.equipment_cache[item_id] = definition
        return definition

    def get_equipment_template_attributes(self, item_id: int) -> list[list[int]]:
        """Decode multi-attribute equipment values such as transform-card addAttr rows."""
        raw_equipment = self.raw_equipment.get(f"{item_id:08d}")
        decoded = self._decode_section(raw_equipment) if raw_equipment is not None else {}
        info = decoded.get("info") if isinstance(decoded, dict) else None
        raw_attributes = str(info.get("addAttr") or "") if isinstance(info, dict) else ""
        attributes: list[list[int]] = []
        for raw_attribute in raw_attributes.split(";"):
            name, separator, raw_value = raw_attribute.partition(":")
            attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(name.lower())
            if not separator or attribute is None:
                continue
            attributes.append([op(attribute), self._as_int(raw_value)])
        return attributes

    def get_collection_charm(self, item_id: int) -> int:
        """Return the authored ZhuangBei.info.mlsource value for one collectible."""
        raw_equipment = self.raw_equipment.get(f"{item_id:08d}")
        decoded = self._decode_section(raw_equipment) if raw_equipment is not None else {}
        info = decoded.get("info") if isinstance(decoded, dict) else None
        return max(0, self._as_int(info.get("mlsource"))) if isinstance(info, dict) else 0

    def get_pet_equipment_definition(self, item_id: int) -> EquipmentDefinition | None:
        """Resolve original PetA-PetE equipment without exposing it as character gear."""
        if item_id in self.pet_equipment_cache:
            return self.pet_equipment_cache[item_id]
        equipment_type = item_id // 10_000
        position_value = equipment_type - 200
        try:
            position = PetEquipmentPosition(position_value)
        except ValueError:
            self.pet_equipment_cache[item_id] = None
            return None
        type_name = EQUIPMENT_TYPE_NAME_BY_TYPE.get(equipment_type, "")
        raw_equipment = self.raw_equipment.get(f"{item_id:08d}")
        decoded = self._decode_section(raw_equipment) if raw_equipment is not None else {}
        info = decoded.get("info") if isinstance(decoded, dict) else None
        if not isinstance(info, dict):
            self.pet_equipment_cache[item_id] = None
            return None
        stage = max(1, self._as_int(info.get("stage"), 1))
        basic_config = self.get_equipment_system_config("basic")
        type_config = basic_config.get(type_name) if isinstance(basic_config.get(type_name), dict) else {}
        stage_config = type_config.get(f"stage{stage}") if isinstance(type_config.get(f"stage{stage}"), dict) else {}
        attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(
            str(type_config.get("type") or "atk").lower(), EquipmentAttribute.ATTACK
        )
        definition = EquipmentDefinition(
            item_id=item_id,
            position=position,
            required_level=max(1, self._as_int(info.get("reqLevel"), 1)),
            required_job=0,
            stage=stage,
            next_item_id=self._as_int(info.get("next")),
            type_name=type_name,
            base_attr_type=int(attribute),
            base_attr_value=max(1, self._as_int(stage_config.get("attribute"), 1)),
            max_endure=self._as_int(stage_config.get("endure"), -1),
            face=self._as_int(info.get("face")),
        )
        self.pet_equipment_cache[item_id] = definition
        return definition

    def get_skill_definition(self, skill_id: int) -> SkillDefinition | None:
        """Decode one original player skill for learning and server-side combat validation."""
        self._refresh_editor_runtime_caches()
        if skill_id in self.skill_cache:
            return self.skill_cache[skill_id]
        section_name = f"{skill_id // 10_000:03d}"
        section = self._get_skill_section(section_name)
        raw_skill = (section.get("skill") or {}).get(f"{skill_id:07d}")
        decoded = self._decode_section(raw_skill) if raw_skill is not None else {}
        decoded = self._editor_overlay("skills", skill_id, decoded)
        info = decoded.get("info") if isinstance(decoded, dict) else None
        if not isinstance(info, dict):
            self.skill_cache[skill_id] = None
            return None
        open_info = info.get("open") if isinstance(info.get("open"), dict) else {}
        consume = info.get("consume") if isinstance(info.get("consume"), dict) else {}
        cooldown = info.get("cool_down") if isinstance(info.get("cool_down"), dict) else {}
        attack = info.get("type_attack") if isinstance(info.get("type_attack"), dict) else {}
        effect = attack.get("effect") if isinstance(attack.get("effect"), dict) else {}
        description = info.get("desc") if isinstance(info.get("desc"), dict) else {}
        defence = (
            info.get("type_defence")
            if isinstance(info.get("type_defence"), dict)
            else {}
        )
        trigger = attack.get("trigger") if isinstance(attack.get("trigger"), dict) else {}
        defence_probability_base = max(
            0.0,
            float(defence.get("defProbBase") or 0),
        )
        if defence_probability_base <= 0:
            # A few Nya passives encode their fixed resistance only in the
            # authoritative display name (for example 龙象般若功 ... 50%) and
            # omit type_defence entirely. Preserve that authored fixed value
            # instead of silently treating the matching oppositeSkill as 0%.
            resistance_match = re.search(
                r"抵抗[^%％]*?(\d+(?:\.\d+)?)\s*[%％]",
                str(description.get("name") or ""),
            )
            if resistance_match is not None:
                defence_probability_base = float(resistance_match.group(1))
        transfer_match = re.search(
            r"(\d+(?:\.\d+)?)\s*[%％]\s*转移\s*debuff",
            str(description.get("name") or ""),
            re.IGNORECASE,
        )
        definition = SkillDefinition(
            skill_id=skill_id,
            required_level=max(1, self._as_int(open_info.get("reqLevel"), 1)),
            book_item_id=self._as_int(open_info.get("reqBook"), -1),
            mp_costs={self._as_int(level): self._as_int(value) for level, value in consume.items()},
            cooldown_seconds={
                self._as_int(level): float(value)
                for level, value in cooldown.items()
                if str(level).isdigit()
            },
            cooldown_base=float(cooldown.get("cdBase") or 0),
            cooldown_per_level=float(cooldown.get("cdLevel") or 0),
            zq_cost_per_level=max(0, self._as_int(info.get("consumeZqLevel"))),
            damage_base=float(effect.get("valueBase") or 0),
            damage_per_level=float(effect.get("valueLevel") or 0),
            multi_target=self._as_int(description.get("target"), 1) > 1,
            required_skill_id=max(0, self._as_int(open_info.get("reqSkill"), 0)),
            required_mai=max(0, self._as_int(open_info.get("reqMai"), 0)),
            required_xielunyan=max(
                0,
                self._as_int(open_info.get("reqXielunyan"), 0),
            ),
            required_family_contribution=max(
                0,
                self._as_int(
                    open_info.get("reqBangGong", open_info.get("reqBanggong")),
                    0,
                ),
            ),
            target_type=self._as_int(description.get("target"), 1),
            effect_type=str(effect.get("type") or "attack"),
            effect_value_base=float(effect.get("valueBase") or 0),
            effect_value_per_level=float(effect.get("valueLevel") or 0),
            effect_duration_base_ms=self._as_int(effect.get("timeBase"), 0),
            effect_duration_per_level_ms=self._as_int(effect.get("timeLevel"), 0),
            trigger_base=float(trigger.get("probBase") if "probBase" in trigger else 100),
            trigger_per_level=float(trigger.get("probLevel") or 0),
            effect_value2_base=float(effect.get("value2Base") or 0),
            effect_value2_per_level=float(effect.get("value2Level") or 0),
            range_type=self._as_int(description.get("range"), 0),
            range_base=float(description.get("rangeBase") or 0),
            range_per_level=float(description.get("rangeLevel") or 0),
            range_max=float(description.get("rangeMax") or 0),
            max_range=float(description.get("maxRange") or 0),
            fire_local=bool(self._as_int(info.get("fireLocal"), 0)),
            client_hit_trigger=bool(
                self._as_int(description.get("clientHitTrigger"), 0)
            ),
            opposite_skill_id=max(
                0,
                self._as_int(description.get("oppositeSkill"), 0),
            ),
            defence_probability_base=defence_probability_base,
            defence_probability_per_level=max(
                0.0,
                float(defence.get("defProbLevel") or 0),
            ),
            debuff_transfer_probability=(
                float(transfer_match.group(1))
                if transfer_match is not None
                else 0.0
            ),
            trigger_skill_id=max(0, self._as_int(decoded.get("triggerSkill"), 0)),
        )
        self.skill_cache[skill_id] = definition
        return definition

    def get_pet_skill_definition(self, skill_id: int) -> PetSkillDefinition | None:
        """Decode one pet skill instead of reducing every pet attack to skill 101."""
        raw_skill = self._get_skill_section("PetSkill").get(str(skill_id))
        info = raw_skill.get("info") if isinstance(raw_skill, dict) else None
        if not isinstance(info, dict):
            return None
        attack = info.get("type_attack") if isinstance(info.get("type_attack"), dict) else {}
        effect = attack.get("effect") if isinstance(attack.get("effect"), dict) else {}
        trigger = attack.get("trigger") if isinstance(attack.get("trigger"), dict) else {}
        description = info.get("desc") if isinstance(info.get("desc"), dict) else {}
        client = info.get("client") if isinstance(info.get("client"), dict) else {}
        return PetSkillDefinition(
            skill_id=skill_id,
            target_type=self._as_int(description.get("target"), 0),
            for_player=bool(self._as_int(client.get("forPlayer"), 0)),
            effect_type=str(effect.get("type") or ""),
            value_base=float(effect.get("valueBase") or 0),
            value_per_level=float(effect.get("valueLevel") or 0),
            duration_base_ms=self._as_int(effect.get("timeBase"), 0),
            duration_per_level_ms=self._as_int(effect.get("timeLevel"), 0),
            trigger_base=float(trigger.get("probBase") if "probBase" in trigger else 100),
            trigger_per_level=float(trigger.get("probLevel") or 0),
        )

    def is_xinfa_skill(self, skill_id: int) -> bool:
        """Return whether GameData marks a player skill as a meditation method."""
        section = self._get_skill_section(f"{skill_id // 10_000:03d}")
        skills = section.get("skill") if isinstance(section, dict) else None
        raw_skill = skills.get(f"{skill_id:07d}") if isinstance(skills, dict) else None
        info = raw_skill.get("info") if isinstance(raw_skill, dict) else None
        description = info.get("desc") if isinstance(info, dict) else None
        return bool(
            isinstance(description, dict)
            and self._as_int(description.get("xinfa"), 0) == 1
        )

    def get_item_definition(self, item_id: int) -> ItemDefinition | None:
        """Decode common metadata and effects for any supported original item section."""
        self._refresh_editor_runtime_caches()
        if item_id in self.item_cache:
            return self.item_cache[item_id]
        raw_key = f"{item_id:08d}"
        for section_name, section in self.raw_item_sections.items():
            raw_item = section.get(raw_key)
            if raw_item is None:
                continue
            decoded = self._editor_overlay("items", item_id, self._decode_section(raw_item))
            if section_name == "LiBao":
                decoded = self._editor_overlay("gift_packs", item_id, decoded)
            info = decoded.get("info") if isinstance(decoded, dict) else {}
            spec = decoded.get("spec") if isinstance(decoded, dict) else {}
            if not isinstance(info, dict):
                info = {}
            if not isinstance(spec, dict):
                spec = {}
            text = self.item_strings.get(section_name, {}).get(str(item_id), {})
            if not isinstance(text, dict):
                text = {}
            params = spec.get("params") if isinstance(spec.get("params"), dict) else {}
            money = params.get("money") if isinstance(params.get("money"), dict) else {}
            definition = ItemDefinition(
                item_id=item_id,
                section=section_name,
                name=str(decoded.get("name") or text.get("name") or "未知物品"),
                description=str(decoded.get("description") or text.get("desc") or ""),
                price=max(0, self._as_int(info.get("price"), 0)),
                required_level=max(0, self._as_int(info.get("reqLevel"), 0)),
                stack_max=max(1, self._as_int(info.get("slotMax"), 1)),
                time_limit=max(0, self._as_int(info.get("timeLimit"), 0)),
                use_type=str(spec.get("type") or ""),
                hp_restore=max(0, self._as_int(params.get("hp"), 0)),
                mp_restore=max(0, self._as_int(params.get("mp"), 0)),
                skill_id=max(0, self._as_int(spec.get("skillid"), 0)),
                contents=self._decode_gift_contents(params.get("items")),
                money_reward=max(0, self._as_int(money.get("point"), 0)),
                coupon_reward=max(0, self._as_int(money.get("cashbind"), 0)),
                use_all=self._as_int(info.get("useAll"), 0) == 1,
                parameters=dict(params),
                preview=max(0, self._as_int(info.get("preview"), 0)),
            )
            self.item_cache[item_id] = definition
            return definition
        self.item_cache[item_id] = None
        return None

    @classmethod
    def _decode_gift_contents(cls, raw_items: Any) -> tuple[tuple[int, int], ...]:
        """Flatten common plus job-specific gift entries into deterministic item rewards."""
        if not isinstance(raw_items, dict):
            return ()
        rewards: list[tuple[int, int]] = []
        for job_group in (raw_items.get("0"), raw_items.get("300")):
            if not isinstance(job_group, dict):
                continue
            for raw_reward in job_group.values():
                if not isinstance(raw_reward, dict):
                    continue
                item_id = cls._as_int(raw_reward.get("id"))
                quantity = cls._as_int(raw_reward.get("count"), 1)
                if item_id > 0 and quantity > 0:
                    rewards.append((item_id, quantity))
        return tuple(rewards)

    def drop_candidates(self, monster_level: int, boss: bool) -> tuple[int, ...]:
        """Return level-appropriate original items for the local weighted drop table."""
        candidates: list[int] = []
        preferred_sections = {"XiaoHao", "CaiLiao", "JiNengShu", "ZhuangBei"}
        for section_name, section in self.raw_item_sections.items():
            if section_name not in preferred_sections:
                continue
            for raw_item_id in section:
                item_id = self._as_int(raw_item_id)
                definition = self.get_item_definition(item_id)
                if definition is None or definition.required_level > monster_level:
                    continue
                if section_name == "ZhuangBei" and not boss and len(candidates) % 4:
                    continue
                candidates.append(item_id)
        return tuple(candidates)

    def drop_candidates_by_kind(
        self,
        monster_level: int,
        boss: bool,
    ) -> dict[str, tuple[int, ...]]:
        """Build conservative drop pools from fields that GameData actually authors."""
        self._refresh_editor_runtime_caches()
        cache_key = (max(1, int(monster_level)), bool(boss))
        cached = self._drop_candidates_cache.get(cache_key)
        if cached is not None:
            return cached
        upper_level = monster_level + (5 if boss else 0)

        consumables: list[int] = []
        for raw_item_id in self.raw_item_sections.get("XiaoHao", {}):
            item_id = self._as_int(raw_item_id)
            definition = self.get_item_definition(item_id)
            if (
                definition is not None
                and definition.required_level <= monster_level
                and (definition.hp_restore > 0 or definition.mp_restore > 0)
            ):
                consumables.append(item_id)
        consumable_tier = max(
            (self.get_item_definition(item_id).required_level for item_id in consumables),
            default=-1,
        )
        consumables = [
            item_id
            for item_id in consumables
            if self.get_item_definition(item_id).required_level == consumable_tier
        ]

        equipment: list[int] = []
        for raw_item_id in self.raw_item_sections.get("ZhuangBei", {}):
            item_id = self._as_int(raw_item_id)
            definition = self.get_item_definition(item_id)
            if (
                definition is not None
                and 1_000_000 <= item_id < 1_200_000
                and definition.price > 0
                and definition.required_level <= upper_level
            ):
                equipment.append(item_id)
        equipment_tier = max(
            (self.get_item_definition(item_id).required_level for item_id in equipment),
            default=-1,
        )
        equipment = [
            item_id
            for item_id in equipment
            if self.get_item_definition(item_id).required_level == equipment_tier
        ]

        skills: list[int] = []
        if boss:
            lower_skill_level = max(1, monster_level - 10)
            for raw_item_id in self.raw_item_sections.get("JiNengShu", {}):
                item_id = self._as_int(raw_item_id)
                definition = self.get_item_definition(item_id)
                if (
                    definition is not None
                    and lower_skill_level <= definition.required_level <= upper_level
                ):
                    skills.append(item_id)

        result = {
            "consumable": tuple(sorted(consumables)),
            "equipment": tuple(sorted(equipment)),
            "skill": tuple(sorted(skills)),
        }
        self._drop_candidates_cache[cache_key] = result
        return result

    def normal_rare_drop_candidates(
        self,
        kind: str,
        monster_name: str,
        monster_level: int,
    ) -> tuple[int, ...]:
        """Resolve authored low-rate normal-monster drops by source name and level."""
        simplified_name = monster_name.translate(SIMPLIFIED_TRANSLATION)
        if kind == "spirit":
            candidates: list[int] = []
            for item_id in range(15_022_001, 15_022_013):
                definition = self.get_item_definition(item_id)
                if definition is None:
                    continue
                description = definition.description.translate(SIMPLIFIED_TRANSLATION)
                match = re.search(r"击杀(.+?)有几率获得", description)
                if match and match.group(1).strip() in simplified_name:
                    candidates.append(item_id)
            return tuple(candidates)

        if kind == "rouquan":
            candidates = []
            for item_id in range(15_033_001, 15_033_009):
                definition = self.get_item_definition(item_id)
                if definition is None:
                    continue
                description = definition.description.translate(SIMPLIFIED_TRANSLATION)
                match = re.search(r"击杀(\d+)-(\d+)级怪物", description)
                if (
                    match
                    and int(match.group(1)) <= monster_level <= int(match.group(2))
                ):
                    candidates.append(item_id)
            return tuple(candidates)

        if kind == "card":
            for source_name, item_ids in GUIDE_CARD_DROP_SOURCE_ITEMS.items():
                if source_name not in simplified_name:
                    continue
                return tuple(
                    item_id
                    for item_id in item_ids
                    if self.get_item_definition(item_id) is not None
                )
            return ()

        if kind == "food":
            return tuple(
                item_id
                for item_id in range(16_010_001, 16_010_010)
                if self.get_item_definition(item_id) is not None
            )

        if kind == "skill":
            tiered = []
            for raw_item_id in self.raw_item_sections.get("JiNengShu", {}):
                item_id = self._as_int(raw_item_id)
                definition = self.get_item_definition(item_id)
                if (
                    definition is not None
                    and self._is_ordinary_field_skill_book(item_id)
                    and 0 < definition.required_level <= monster_level
                ):
                    tiered.append((definition.required_level, item_id))
            highest_level = max((level for level, _ in tiered), default=-1)
            return tuple(
                sorted(item_id for level, item_id in tiered if level == highest_level)
            )

        if kind == "fragment":
            tiered = []
            for raw_item_id in self.raw_item_sections.get("JiNengCanJuan", {}):
                item_id = self._as_int(raw_item_id)
                recipe = self.skill_fragment_recipe(item_id)
                book = self.get_item_definition(recipe[0]) if recipe is not None else None
                if (
                    book is not None
                    and self._is_ordinary_field_skill_book(book.item_id)
                    and 0 < book.required_level <= monster_level
                ):
                    tiered.append((book.required_level, item_id))
            highest_level = max((level for level, _ in tiered), default=-1)
            return tuple(
                sorted(item_id for level, item_id in tiered if level == highest_level)
            )

        return ()

    def _is_ordinary_field_skill_book(self, item_id: int) -> bool:
        """Keep advanced and non-core skill books in Boss/event reward pools."""
        definition = self.get_item_definition(item_id)
        if (
            definition is None
            or definition.section != "JiNengShu"
            or not 6_000_000 <= item_id < 7_000_000
        ):
            return False
        raw_item = self.raw_item_sections.get("JiNengShu", {}).get(f"{item_id:08d}")
        decoded = self._decode_section(raw_item) if raw_item is not None else {}
        spec = decoded.get("spec") if isinstance(decoded, dict) else {}
        skill_id = self._as_int(spec.get("skillid")) if isinstance(spec, dict) else 0

        # The client separates profession/world skills from other skills,
        # ultimate forbidden techniques, and special skills. Field monsters
        # only feed the first two families. GameData's 90,000-price books are
        # the authored advanced tier and stay in Boss/event reward pools.
        profession_skill = (
            1_000 <= skill_id <= 1_005
            or any(
                first_skill_id <= skill_id <= first_skill_id + 2
                for first_skill_id in (
                    1_001_001,
                    2_001_001,
                    3_001_001,
                    4_001_001,
                    1_002_001,
                    1_003_001,
                )
            )
        )
        world_skill = 2_000 <= skill_id <= 2_014 or 3_000 <= skill_id <= 3_007
        if not (profession_skill or world_skill) or definition.price >= 90_000:
            return False
        description = definition.description.translate(SIMPLIFIED_TRANSLATION)
        boss_only_markers = (
            "究极奥义",
            "神秘奥义禁术",
            "超级无敌特殊忍术",
        )
        return not any(marker in description for marker in boss_only_markers)

    def is_elite_drop_eligible(self, item_id: int) -> bool:
        """Reject advanced/other/forbidden/special skill rewards from elites."""
        definition = self.get_item_definition(item_id)
        if definition is None:
            # Upstream pool builders validate item existence. This predicate
            # only owns known skill-family exclusions.
            return True
        if definition.section == "JiNengShu":
            return self._is_ordinary_field_skill_book(item_id)
        if definition.section == "JiNengCanJuan":
            recipe = self.skill_fragment_recipe(item_id)
            return recipe is not None and self._is_ordinary_field_skill_book(
                recipe[0]
            )
        return True

    def special_drop_candidates(
        self,
        pool: str,
        monster_template_id: int,
    ) -> tuple[int, ...]:
        """Resolve one designed Boss pool to valid, tier-appropriate GameData items."""
        definition = self.get_monster_definition(monster_template_id)
        if definition is None:
            return ()
        monster_level = max(1, definition.level)

        if pool == "boss_jade_level1":
            return tuple(
                item_id
                for item_id in range(13_100_000, 13_102_400, 100)
                if self.get_item_definition(item_id) is not None
            )

        if pool == "boss_jade_chain":
            if monster_level <= 30:
                item_id = 1_200_010
            elif monster_level <= 50:
                item_id = 1_200_020
            elif monster_level <= 70:
                item_id = 1_200_030
            elif monster_level <= 80:
                item_id = 1_200_040
            elif monster_level <= 100:
                item_id = 1_200_050
            else:
                item_id = 1_200_060
            return (item_id,) if self.get_item_definition(item_id) is not None else ()

        if pool == "boss_world_skill_fragment":
            if monster_level < 65:
                return ()
            tiered: list[tuple[int, int]] = []
            for item_id in range(8_000_001, 8_000_036):
                recipe = self.skill_fragment_recipe(item_id)
                book = self.get_item_definition(recipe[0]) if recipe is not None else None
                if book is not None and 0 < book.required_level <= monster_level:
                    tiered.append((book.required_level, item_id))
            highest_level = max((level for level, _ in tiered), default=-1)
            return tuple(
                item_id
                for level, item_id in tiered
                if level >= max(1, highest_level - 15)
            )

        if pool == "boss_summon_scroll":
            # Repeated IDs are intentional weights inside this already-rare roll.
            if monster_level < 50:
                weighted = (15_005_109,) * 6 + (15_005_110,) * 3 + (15_005_111,)
            elif monster_level < 90:
                weighted = (
                    (15_005_109,) * 4
                    + (15_005_110,) * 3
                    + (15_005_111,) * 2
                    + (15_005_112,)
                )
            elif monster_level < 110:
                weighted = (15_005_112,) * 3 + (15_005_310,)
            else:
                weighted = (15_005_310,) * 3 + (15_005_114,)
            return tuple(
                item_id
                for item_id in weighted
                if self.get_item_definition(item_id) is not None
            )

        if pool == "boss_forging_material":
            # Common upgrade materials dominate; high-value forging tools enter
            # only at the Boss tiers where their associated systems are useful.
            weighted = (
                (16_000_016,) * 6
                + (16_000_018,) * 4
                + (16_000_019,) * 3
                + (16_000_015,) * 3
            )
            if monster_level >= 40:
                weighted += (16_000_033,) * 2
            if monster_level >= 50:
                weighted += (16_000_035,) * 2
            if monster_level >= 60:
                weighted += (15_028_002,)
            if monster_level >= 80:
                weighted += (15_028_001,)
            return tuple(
                item_id
                for item_id in weighted
                if self.get_item_definition(item_id) is not None
            )

        return ()

    def _get_skill_section(self, section_name: str) -> dict[str, Any]:
        """Inflate one job skill group once and cache the resulting object."""
        if section_name in self.skill_section_cache:
            return self.skill_section_cache[section_name]
        raw_section = self.raw_skill_sections.get(section_name)
        decoded = self._decode_section(raw_section) if raw_section is not None else {}
        section = decoded if isinstance(decoded, dict) else {}
        self.skill_section_cache[section_name] = section
        return section

    def find_map(self, query: str) -> int | None:
        """Resolve a numeric ID or a unique map-name fragment for chat teleporting."""
        normalized = query.strip()
        if normalized.isdigit():
            candidate = int(normalized)
            return candidate if candidate in self.raw_maps else None
        matches = [map_id for map_id, name in self.map_names.items() if normalized in name]
        return matches[0] if len(matches) == 1 else None

    def adjacent_map(self, current_map_id: int, step: int) -> int:
        """Cycle through all maps for the `@map next/prev` local command."""
        map_ids = self.map_ids
        try:
            index = map_ids.index(current_map_id)
        except ValueError:
            index = 0
        return map_ids[(index + step) % len(map_ids)]

    def _build_map(self, map_id: int, decoded: dict[str, Any]) -> MapDefinition:
        """Convert original portal/life dictionaries into typed runtime records."""
        raw_info = decoded.get("info") or {}
        return_map_id = self._as_int(raw_info.get("returnMap"), map_id)
        if return_map_id not in self.raw_maps:
            return_map_id = DEFAULT_MAP_ID

        portals: dict[str, PortalState] = {}
        for portal_id, raw_portal in (decoded.get("portal") or {}).items():
            if not isinstance(raw_portal, dict):
                continue
            portals[str(portal_id)] = PortalState(
                portal_id=str(portal_id),
                portal_type=self._as_int(raw_portal.get("pt")),
                target_map_id=self._as_int(
                    raw_portal.get("tm"),
                    self.INVALID_TARGET_MAP_ID,
                ),
                target_portal_name=str(raw_portal.get("tn") or ""),
                name=str(raw_portal.get("pn") or ""),
                x=self._as_int(raw_portal.get("x")),
                y=self._as_int(raw_portal.get("y")),
            )

        footholds: dict[int, FootholdState] = {}

        def collect_footholds(node: Any) -> None:
            if not isinstance(node, dict):
                return
            for raw_id, value in node.items():
                if not isinstance(value, dict):
                    continue
                if all(field in value for field in ("x1", "y1", "x2", "y2")):
                    foothold_id = self._as_int(raw_id, -1)
                    if foothold_id >= 0:
                        footholds[foothold_id] = FootholdState(
                            foothold_id=foothold_id,
                            x1=self._as_int(value.get("x1")),
                            y1=self._as_int(value.get("y1")),
                            x2=self._as_int(value.get("x2")),
                            y2=self._as_int(value.get("y2")),
                            previous_id=self._as_int(value.get("prev")),
                            next_id=self._as_int(value.get("next")),
                        )
                else:
                    collect_footholds(value)

        collect_footholds(decoded.get("foothold") or {})

        ladder_ropes = tuple(
            LadderRopeState(
                ladder_rope_id=self._as_int(raw_id),
                x=self._as_int(raw_connector.get("x")),
                y1=self._as_int(raw_connector.get("y1")),
                y2=self._as_int(raw_connector.get("y2")),
                is_ladder=bool(self._as_int(raw_connector.get("l"))),
            )
            for raw_id, raw_connector in (decoded.get("ladderRope") or {}).items()
            if isinstance(raw_connector, dict)
        )

        map_items = tuple(
            MapItemState(
                placement_index=self._as_int(raw_index),
                item_id=self._as_int(raw_item.get("id")),
                x=self._as_int(raw_item.get("x")),
                y=self._as_int(raw_item.get("y")),
                money=max(0, self._as_int(raw_item.get("money"))),
                persistent=15_037_001
                <= self._as_int(raw_item.get("id"))
                <= 15_037_009,
            )
            for raw_index, raw_item in (decoded.get("item") or {}).items()
            if isinstance(raw_item, dict) and self._as_int(raw_item.get("id")) > 0
        )

        npcs: list[NpcState] = []
        monsters: list[MonsterState] = []
        for life_index, raw_life in (decoded.get("life") or {}).items():
            if not isinstance(raw_life, dict):
                continue
            placement_index = self._as_int(life_index)
            template_id = self._as_int(raw_life.get("id"))
            x = self._as_int(raw_life.get("x"))
            y = self._as_int(raw_life.get("y"))
            foothold = self._as_int(raw_life.get("fh"))
            if raw_life.get("type") == "n":
                name, dialogue = self.npc_strings.get(
                    template_id,
                    ("神秘忍者", "你好，欢迎来到火影世界。"),
                )
                npc_override = EDITOR_RUNTIME.override("npc_templates", template_id)
                name = str(npc_override.get("name") or name)
                dialogue = str(npc_override.get("dialogue") or dialogue)
                if template_id == 76:
                    name = "转职导师"
                    dialogue = "我可以帮助你更换忍术流派。请准备一张转职凭证，并提前留出背包空间。"
                npcs.append(
                    NpcState(
                        object_id=self.NPC_OBJECT_ID_BASE + placement_index,
                        template_id=template_id,
                        x=x,
                        y=y,
                        rx0=self._as_int(raw_life.get("rx0"), x),
                        rx1=self._as_int(raw_life.get("rx1"), x),
                        direction=self._as_int(raw_life.get("f")),
                        foothold=foothold,
                        name=name,
                        dialogue=dialogue,
                    )
                )
            elif raw_life.get("type") == "m":
                monster_definition = self.get_monster_definition(template_id)
                floor = footholds.get(foothold)
                # Boss positions are authored client-facing coordinates.  The
                # original life entry may intentionally place the sprite a few
                # pixels above/below the foothold (and WorldData uses that
                # offset for the boss spawn).  Grounding every monster here
                # silently changes the first spawn and every later respawn.
                # Keep the authored tuple for bosses; ordinary mobs retain the
                # normal foothold grounding used by the movement simulator.
                if floor is not None and not monster_definition.boss:
                    monster_x = max(floor.left, min(floor.right, x))
                    monster_y = floor.y_at(monster_x)
                    patrol_left = floor.left
                    patrol_right = floor.right
                elif floor is not None:
                    monster_x = x
                    monster_y = y
                    patrol_left = floor.left
                    patrol_right = floor.right
                else:
                    monster_x = x
                    monster_y = y
                    patrol_left = min(
                        self._as_int(raw_life.get("rx0"), x),
                        self._as_int(raw_life.get("rx1"), x),
                    )
                    patrol_right = max(
                        self._as_int(raw_life.get("rx0"), x),
                        self._as_int(raw_life.get("rx1"), x),
                    )
                monsters.append(
                    MonsterState(
                        object_id=self.MONSTER_OBJECT_ID_BASE + placement_index,
                        template_id=template_id,
                        x=monster_x,
                        y=monster_y,
                        foothold=foothold,
                        first_attack=self._as_int(raw_life.get("firstAttack")),
                        max_hp=monster_definition.max_hp,
                        hp=monster_definition.max_hp,
                        experience=monster_definition.experience,
                        spawn_x=monster_x,
                        spawn_y=monster_y,
                        spawn_foothold=foothold,
                        base_max_hp=monster_definition.max_hp,
                        base_experience=monster_definition.experience,
                        respawn_seconds=max(0, self._as_int(raw_life.get("mobTime"))),
                        patrol_left=patrol_left,
                        patrol_right=patrol_right,
                    )
                )
        return MapDefinition(
            map_id=map_id,
            name=self.PLAYER_VISIBLE_MAP_NAME_OVERRIDES.get(
                map_id,
                str(decoded.get("name") or self.map_names.get(map_id, "未知区域")),
            ),
            return_map_id=return_map_id,
            required_level=max(0, self._as_int(raw_info.get("reqLevel"), 0)),
            portals=portals,
            footholds=footholds,
            ladder_ropes=ladder_ropes,
            npcs=tuple(npcs),
            monsters=tuple(monsters),
            items=map_items,
        )

    def _load_names(self, root: dict[str, Any], kind: str) -> dict[int, str]:
        """Read one compressed String subsection into an ID-to-name dictionary."""
        strings = root.get("String") or {}
        section = self._decode_section(strings.get(kind)) if isinstance(strings, dict) else {}
        if not isinstance(section, dict):
            return {}
        return {
            int(raw_id): str(
                raw_value.get("mapName")
                or raw_value.get("name")
                or ""
            ).translate(SIMPLIFIED_TRANSLATION)
            for raw_id, raw_value in section.items()
            if isinstance(raw_value, dict)
        }

    def _load_npc_strings(self, root: dict[str, Any]) -> dict[int, tuple[str, str]]:
        """Load original NPC names and prefer their first non-empty authored line."""
        strings = root.get("String") or {}
        section = self._decode_section(strings.get("Npc")) if isinstance(strings, dict) else {}
        if not isinstance(section, dict):
            return {}
        result: dict[int, tuple[str, str]] = {}
        for raw_id, raw_value in section.items():
            if not isinstance(raw_value, dict):
                continue
            name = str(raw_value.get("name") or "神秘忍者")
            dialogue = str(raw_value.get("d0") or raw_value.get("n0") or f"你好，我是{name}。")
            result[int(raw_id)] = (name, dialogue)
        return result

    def _load_npc_functions(self, root: dict[str, Any]) -> dict[int, tuple[str, str]]:
        """Load authored NPC scripts and roles used to expose native service menus."""
        strings = root.get("String") or {}
        section = self._decode_section(strings.get("Npc")) if isinstance(strings, dict) else {}
        if not isinstance(section, dict):
            return {}
        return {
            int(raw_id): (
                str(raw_value.get("scriptName") or ""),
                str(raw_value.get("func") or ""),
            )
            for raw_id, raw_value in section.items()
            if isinstance(raw_value, dict)
        }

    @staticmethod
    def _decode_section(value: Any) -> Any:
        """Inflate the byte-array nodes used by GameData.dat, leaving objects unchanged."""
        if isinstance(value, bytes):
            return Amf3Reader(zlib.decompress(value)).read_value()
        return value

    @staticmethod
    def _as_int(value: Any, default: int = 0) -> int:
        """Normalize AMF integer/double/string values without leaking literals to callers."""
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def op(value: IntEnum) -> int:
    """Return the numeric protocol value for an enum opcode."""
    return int(value)


GAME_DATA_CATALOG = GameDataCatalog()


# Nya ships the tower SWF but some extracted GameData builds omit its Map4 row.
# Restore the authored one-floor arena so the native tower client can enter it.
GAME_DATA_CATALOG.raw_maps.setdefault(
    400_000_900,
    {
        "name": "通天塔",
        "info": {
            "bgm": "6",
            "returnMap": 100_000_000,
            "reqLevel": 10,
        },
        "portal": {
            "0": {
                "pn": "sp",
                "pt": 0,
                "tm": 999_999_999,
                "tn": "",
                "x": 131,
                "y": 968,
            }
        },
        "foothold": {
            "0": {
                "0": {
                    "6": {
                        "x1": 38,
                        "x2": 1973,
                        "y1": 980,
                        "y2": 989,
                        "prev": 0,
                        "next": 0,
                    }
                }
            }
        },
        "ladderRope": {},
        "life": {},
        "item": {},
    },
)
