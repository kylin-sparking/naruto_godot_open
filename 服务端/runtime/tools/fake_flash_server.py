#!/usr/bin/env python3
"""Standard-library local game server with persistent accounts and multiplayer worlds.

Provenance: copied from the upstream NarutoWorld 2.2.3 local server (Flash remake by
September / 火影开源复刻组). The only local change is a text-mode broadcast in
_broadcast_server_monster_attack. See ../../../NOTICE.md for attribution.
"""

from __future__ import annotations

import binascii
import base64
from collections import deque
import hashlib
import hmac
import html
import json
import math
import os
import queue
import random
import re
import secrets
import select
import socket
import struct
import sys
import threading
import time
import zlib
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from dataclasses import asdict, dataclass, field, replace
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any, Callable, Iterable

from multiplayer_backend import (
    ACCOUNT_SERVICE,
    TUTOR_LEVEL,
    TUTOR_MAX_STUDENTS,
    TUTOR_STUDENT_MIN_LEVEL,
    AccountService,
)
from editor_runtime_config import (
    BALANCE_DEFAULTS,
    FORMULA_DEFAULTS,
    RuntimeConfig,
    WELCOME_ANNOUNCEMENT_DEFAULT,
    conditions_match,
    deep_merge as runtime_deep_merge,
)
from gm_state import GM_STATE, MANUAL_RANK_TYPES
from game_data_catalog import (
    AchievementDefinition,
    Amf3Reader,
    CardItemRequirement,
    CardNodeDefinition,
    CashShopCategory,
    DEFAULT_FOOTHOLD,
    DEFAULT_MAP_ID,
    DEFAULT_SCHEDULED_MONSTER_EVENT_SECONDS,
    EDITOR_PROJECT_PATH,
    EDITOR_RUNTIME,
    EQUIPMENT_ATTRIBUTE_BY_NAME,
    EQUIPMENT_POSITION_BY_TYPE,
    EQUIPMENT_TYPE_NAME_BY_TYPE,
    EliteAffix,
    EliteAttribute,
    EquipmentAttribute,
    EquipmentDefinition,
    EquipmentPosition,
    FAMILY_SKILL_REQUIREMENTS,
    FLYING_RAIJIN_INSTANT_SKILL_ID,
    FLYING_RAIJIN_MARK_SKILL_ID,
    FORBIDDEN_SKILL_BALANCE,
    FootholdState,
    GAME_DATA_CATALOG,
    GAME_DATA_PATH,
    GUIDE_CARD_DROP_SOURCE_ITEMS,
    GameDataCatalog,
    ItemDefinition,
    ItemId,
    LOCALIZATION_MAP_PATH,
    LadderRopeState,
    MULTI_SHADOW_CLONE_SKILL_ID,
    MapDefinition,
    MapId,
    MapItemState,
    MonsterAttackDefinition,
    MonsterDefinition,
    MonsterState,
    MonsterTemplateId,
    NORMAL_SKILL_REQUIREMENTS,
    NpcState,
    OriginalQuestDefinition,
    PROJECT_ROOT,
    PROJECT_SPECIAL_SKILL_BALANCE,
    PetEquipmentPosition,
    PetSkillDefinition,
    PortalState,
    QuestItemReward,
    QuestObjective,
    QuestObjectiveKind,
    SHADOW_CLONE_SKILL_ID,
    SHINRA_TENSEI_FIXED_COOLDOWN_MS,
    SHINRA_TENSEI_SKILL_ID,
    SIMPLIFIED_TRANSLATION,
    SkillDefinition,
    StatType,
    _load_simplified_translation,
    _project_special_skill_upgrade_count,
    _skill_requirement_rows,
    op,
    project_special_skill_cooldown_ms,
    project_special_skill_cost_scale_bp,
    project_special_skill_zq_cost,
)
from protocol import (
    encode_server_packet,
    ClientOpcode,
    MOVEMENT_FRAGMENT_SIZES,
    MOVE_PLAYER_ABSOLUTE_FORMAT,
    ORIGINAL_CLIENT_DECODE_BOX,
    OriginalPacketReader,
    PLAYER_MOVEMENT_ACTION_MAX,
    PLAYER_MOVEMENT_ACTION_MIN,
    PLAYER_MOVEMENT_ACTION_STAND,
    ServerOpcode,
    XOR_KEY,
    _MOVEMENT_STATE_OFFSETS,
    _encode_amf3_inline_string,
    _protocol_int,
    build_amf3_client_packet,
    build_amf3_string_packet,
    decode_movement_list,
    decode_original_client_payload,
    encode_amf3_value,
    encode_u29,
    move_player_body,
    movement_status,
    parse_client_opcode,
    parse_client_packet,
    split_movement_status,
    strip_length_prefix,
    unpack_move_player_body,
    xor_crypt,
)
from game_rules import (
    BLUE_ROSE_ITEM_ID,
    EXP_BY_LEVEL,
    FLOWER_GIFT_OPTIONS,
    InventoryItem,
    PetPosition,
    PetState,
    PetTemplateId,
    RARE_REWARD_ANNOUNCEMENT_MAX_PPM,
    ROSE_ITEM_ID,
    SPECIAL_MOUSE_HITS_TO_KILL,
    SkillState,
    apply_independent_percentage_bonuses,
    defence_skill_probability,
    experience_required_for_level,
    flower_experience,
    gift_reward_probability_ppm,
    increase_skill_mastery,
    is_five_hit_mouse_template,
    is_high_level_skill,
    is_wealth_mouse_family,
    level_attribute_baseline,
    monster_damage_amount,
    monster_hp_percent,
    pet_attack_bonus,
    pet_critical_bonus,
    pet_defence_bonus,
    pet_evolution_success_chance,
    pet_hp_bonus,
    pet_mp_bonus,
    pet_passive_attribute_rate,
    project_special_skill_mp_cost,
    safe_int,
    semantic_monster_drop_probability_ppm,
    should_announce_reward_probability,
    spirit_level_for_experience,
    supports_standard_equipment_forge,
)
from server_support import (
    AUTO_SELL_CHECK_INTERVAL_SECONDS,
    AUTO_SELL_COOKING_INGREDIENT_RANGE,
    AUTO_SELL_JOB_CODE_BY_MASK,
    AUTO_SELL_PROTECTED_SKILL_BOOKS,
    ArenaOpponentSnapshot,
    ArtifactWarState,
    AuctionLot,
    BAG_PAGE_SIZE,
    BOND_SKILL_LEVELS,
    BeginUiEffect,
    BountyEntry,
    CAPTURED_FUDAI_REWARD_POOL,
    CAPTURED_WORLD_BOSS_DAMAGE_REWARDS,
    CAPTURED_WORLD_BOSS_KILL_REWARD,
    CASH_SHOP_OVERRIDE_FIELDS,
    CHANNEL_PORT,
    CHARACTER_EQUIPPED_POSITIONS,
    CHAR_CONFIG_EXTENDED_FIELDS,
    CHAR_CONFIG_FIELDS,
    CLIENT_VERSION,
    COMBAT_BUFF_TYPE_BY_EFFECT,
    COMBAT_DEBUFF_TYPE_BY_EFFECT,
    COMMON_PROBABILITY_SKILL_IDS,
    ChannelTicket,
    CharacterFaceId,
    CharacterState,
    ChestState,
    ChuninEntry,
    ChuninTournamentState,
    CombatBuffType,
    CultivationAttribute,
    CultivationRequestAction,
    CultivationResponseAction,
    DEFAULT_BAG_CAPACITY,
    DEFAULT_FACE_ID,
    DEFAULT_NEWS,
    DEFAULT_PET_CAPACITY,
    DEFAULT_STORAGE_CAPACITY,
    DEFAULT_STORE,
    DEFAULT_X,
    DEFAULT_Y,
    DIRECT_CAST_SKILL_IDS,
    DROP_PUBLICATION_BATCH_SIZE,
    DropRemoveAnimation,
    DropState,
    EDO_TENSEI_CONTROL_SECONDS,
    EDO_TENSEI_PROMPT_SECONDS,
    FAMILY_CREATE_COST,
    FIND_ENEMY_ITEM_ID,
    FIRST_DAY_GIFT_ITEM_ID,
    FLYING_RAIJIN_INSTANT_CHAIN_WINDOW_SECONDS,
    FlyingRaijinMarkState,
    ForgeResult,
    FudaiTransaction,
    HealAction,
    HealState,
    INVENTORY_PAGE_SIZE,
    IZANAGI_DURATION_MS,
    IZANAGI_INVINCIBLE_MS,
    InventoryCapacityError,
    InventorySortContainer,
    InventoryType,
    InventoryUpdateFlag,
    ItemChangeAction,
    ItemCodecType,
    JOB_SKILL_IDS,
    KONOHA_ALWAYS_FORBIDDEN_SKILL_IDS,
    KONOHA_EVENT_RESTRICTED_SKILL_IDS,
    KONOHA_LOCATION_RESTRICTED_SKILL_IDS,
    KUN_CHONG_EQUIPPED_POSITIONS,
    KUN_CHONG_ITEM_IDS,
    KUN_CHONG_SIX_BASE_ATTRIBUTES,
    KUSANAGI_SHARINGAN_FACE_ID,
    KUSANAGI_SHARINGAN_REQUIRED_STAGE,
    KUSANAGI_SWORD_ITEM_ID,
    KeyBindingState,
    LEGACY_RATION_PILL_ITEM_ID,
    LIMITED_ACTIVITY_BOSS_EACH,
    LIMITED_ACTIVITY_BOSS_TOTAL,
    LING_QI_COLORS,
    LING_QI_FACES,
    LOG_DIR,
    LUCKY_HELP_ITEM_ID,
    LUCKY_MAX_COUNT,
    LUCKY_STONE_NEED,
    LingQiAction,
    MAX_BAG_CAPACITY,
    MAX_CLIENT_PACKET_SIZE,
    MAX_PET_CAPACITY,
    MAX_STORAGE_CAPACITY,
    MAX_STORAGE_EXPANSIONS,
    MAX_ZQ,
    MIN_CULTIVATION_LEVEL,
    MaiAction,
    MoneySellListing,
    MonsterControlMode,
    MonsterControlPayloadType,
    MonsterRemovalAnimation,
    MultiplayerHub,
    NATIVE_ITEM_QUANTITY_MAX,
    NATIVE_LOGIN_PORT,
    NON_DAMAGE_SKILL_EFFECTS,
    NON_UPGRADABLE_BOND_SKILL_IDS,
    NORMAL_RARE_DROP_RATE_FIELDS,
    NORMAL_RARE_DROP_RATE_LIMITS_PPM,
    NYA208_CAPTURED_TRANSFORM_CARD_ATTRIBUTES,
    NYA208_CASH_CATALOG,
    NYA208_CASH_CATALOG_ADDITIONS,
    NYA208_CASH_CATALOG_PATH,
    NYA208_CASH_ROW_STRUCT,
    NYA208_CHARM_COLORS,
    NYA208_CHARM_REWARDS,
    NYA208_EXCHANGE_CATALOG,
    NYA208_MERCHANT_CATALOG,
    NYA208_RUNTIME_CATALOGS,
    NYA208_RUNTIME_CATALOG_PATH,
    NYA_CAPTURED_NEW_SERVER_REWARDS,
    NpcMenuAction,
    NpcQuestStatus,
    NpcTalkCommandType,
    NpcTemplateId,
    ORIGINAL_DEFAULT_KEY_BINDINGS,
    OfflineProgressionState,
    OriginalQuestProgress,
    PACKET_TRACE_ENABLED,
    PET_MONSTER_DEBUFF_EFFECTS,
    PET_OWNER_BUFF_TYPE_BY_EFFECT,
    PLAYER_MOVEMENT_ACTION_ATTACK,
    PLAYER_MOVEMENT_ACTION_LADDER,
    PLAYER_MOVEMENT_ACTION_ROPE,
    PLAYER_MOVEMENT_ACTION_SIT0,
    PLAYER_MOVEMENT_ACTION_SIT1,
    PLAYER_MOVEMENT_ACTION_WALK,
    PLAYER_MOVEMENT_FLAG_CLIMBING,
    PLAYER_MOVEMENT_FLAG_GROUNDED,
    PLAYER_PERIODIC_DAMAGE_EFFECTS,
    PLAYER_PERIODIC_RECOVERY_EFFECTS,
    POLICY_REQUEST,
    POLICY_RESPONSE,
    PUBLIC_LINE_COUNT,
    PVP_DIRECT_DAMAGE_SKILL_IDS,
    PartyState,
    PendingMaiExplosion,
    PendingMapConfirmation,
    PendingMonsterHitClaim,
    PendingPveSettlement,
    PendingPvpHit,
    PendingWorldSkillEffect,
    PersistedMaiExplosion,
    PetRequestAction,
    PetResponseAction,
    PetSoulFusionSelection,
    PetSpeedField,
    PlayerHitResult,
    QuestAction,
    QuestListUpdateAction,
    QuestProgress,
    QuestState,
    RATION_PILL_RANDOM_ATTRIBUTE_GAIN,
    RING_ADJUST_ITEM_COUNT,
    RING_ADJUST_ITEM_ID,
    RenJuAction,
    ReviveMode,
    SAVE_PATH,
    SAVE_VERSION,
    SECOND_LEVEL_PASSWORD_ATTEMPTS,
    SECOND_LEVEL_PASSWORD_ITERATIONS,
    SERVER_PORT,
    SHADOW_CLONE_CHARACTER_TYPE,
    SHADOW_CLONE_SKILL_IDS,
    SHIKI_FUJIN_MARK_DURATION_MS,
    SINGLE_PLAYER_STARTING_MONEY,
    SPIRIT_TEST_BAG,
    SPIRIT_TEST_EQUIPPED,
    SPIRIT_TEST_PANEL,
    SPIRIT_TEST_SUPPLY,
    STACK_LIMIT_RAISE_TO,
    SaveVersion,
    SecondLevelPasswordState,
    ShadowCloneState,
    ShopAction,
    ShopConfirmCode,
    SinglePlayerState,
    SinglePlayerStore,
    SkillChangeAction,
    SpiritState,
    StallListing,
    StallState,
    StorageAction,
    THUNDER_FIREBALL_SKILL_ID,
    TRANSFORM_CARD_GAME_DATA_CATALOG,
    TREASURE_EQUIPMENT_TABLES,
    TradeState,
    UNHANDLED_OPCODE_COOLDOWN_SECONDS,
    UNHANDLED_OPCODE_LOG,
    WELCOME_ANNOUNCEMENT_REPEAT_SECONDS,
    WORLD_SKILL_IDS,
    War3V3Match,
    War3V3Registration,
    WarRelicState,
    WorldMapState,
    YATA_MIRROR_ITEM_IDS,
    YATA_RESISTANCE_CYCLE,
    YATA_RESISTANCE_NAMES,
    _SAVE_PATH_LOCKS,
    _SAVE_PATH_LOCKS_GUARD,
    _SAVE_PATH_WRITE_LOCKS,
    _UNHANDLED_OPCODE_LAST_SEEN,
    _UNHANDLED_OPCODE_LOG_LOCK,
    _default_news,
    _hash_second_level_secret,
    _item_stack_limit,
    _load_fudai_transaction,
    _load_nya208_runtime_catalogs,
    _safe_item_quantity,
    _save_path_lock,
    _save_path_write_lock,
    _spirit_test_supply,
    _trace_packet,
    _verify_second_level_secret,
    _without_protocol_timestamp,
    apply_nya208_transform_card_profile,
    badge_aptitude_for_item_id,
    build_original_object_buffer,
    cash_shop_row_override,
    cultivation_attributes_from_catalog,
    default_character_config,
    default_keymap,
    editor_shop_override,
    equipment_plus_attribute_count,
    expanded_capacity,
    level_attribute_point_total,
    load_nya208_cash_catalog,
    log_unhandled_opcode,
    migrate_level_attribute_rules,
    page_aligned_capacity,
    project_shadow_clone_attribute_ratio_bp,
)
from session_movement import MovementMixin
import session_monsters
from session_monsters import MonstersMixin
import session_pets
from session_pets import PetsMixin
import session_quests
from session_quests import QuestsMixin
import session_social
from session_social import SocialMixin
import session_shop
from session_shop import ShopMixin
import session_battles
from session_battles import BattlesMixin
import session_equipment
from session_equipment import EquipmentMixin
import session_combat
from session_combat import CombatMixin
import session_items
from session_items import ItemsMixin


SERVER_HOST = os.environ.get("NARUTO_SERVER_HOST", "127.0.0.1")
FLASH_POLICY_HOST = os.environ.get("NARUTO_FLASH_POLICY_HOST", "127.0.0.1")
FLASH_POLICY_PORT = int(os.environ.get("NARUTO_FLASH_POLICY_PORT", "843"))
ADVERTISE_HOST = os.environ.get("NARUTO_ADVERTISE_HOST", SERVER_HOST)
OFFICIAL_ARTIFACT_WAR_DAYS = "7"
OFFICIAL_ARTIFACT_WAR_ISO_DAYS = frozenset({7})
OFFICIAL_FAMILY_FLAG_RATE_PER_LEVEL = 3
OFFICIAL_FAMILY_FLAG_MAX_RATE = 30
PLAYER_MOVEMENT_ACTION_JUMP = 2
FLYING_RAIJIN_SKILL_IDS = frozenset(
    {FLYING_RAIJIN_INSTANT_SKILL_ID, FLYING_RAIJIN_MARK_SKILL_ID}
)





EDO_TENSEI_REQUEST_OPCODE = 7_778
NYA211_SOURCE_ROOT = (
    PROJECT_ROOT.parent / "Nya-2.1.1-已解包GameData与美术-20260729" / "GameData"
)
NYA211_GAME_DATA_JSON_PATH = Path(
    os.environ.get(
        "NARUTO_NYA211_GAME_DATA_JSON_PATH",
        str(NYA211_SOURCE_ROOT / "GameData-nya-2.1.1-20260728.json"),
    )
)
NYA211_GAME_DATA_AMF_PATH = Path(
    os.environ.get(
        "NARUTO_NYA211_GAME_DATA_AMF_PATH",
        str(NYA211_SOURCE_ROOT / "GameData-nya-2.1.1-20260728.amf3.dat"),
    )
)



















if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")

























class MonsterMoveMode(IntEnum):
    """MOVE_LIFE subcommands sent by client-owned monster AI."""

    MOVE = 0
    ATTACK = 1
    SKILL = 2






















def cash_shop_default_price(definition: Any, category_id: int) -> int:
    """商城一行的**元宝现价** —— 直接查原版抓包目录。

    ⚠️ 三条历史弯路，别再走：
      1. 最早拿 GameData 的 `info.price` 当元宝价 —— 那是**金币价**（CaiLiao 12100040 = 30000 金币），
         量级完全不同；而商城主力那几组（FuZhuWuPin/ZhuangBei/BaoShi/LiBao/TeShuWuPin/HunJie）
         那个字段**全是 0**，于是全兜成"1 元宝"。
      2. 后来改成"我自己造一张运营表" —— **方向更错**，用户一眼看出货架跟原版不是一回事。
      3. 现在：**查 `NYA208_CASH_CATALOG`（原版抓包）**，查不到才退回 1。
         编辑器（`catalog.py::_build_cash_shop`）也调这个函数，所以两边同源。
    """
    item_id = int(getattr(definition, "item_id", 0) or 0)
    for 行 in NYA208_CASH_CATALOG.get(int(category_id), ()):
        if int(行["item_id"]) == item_id:
            return max(1, int(行["now_price"]))
    return 1




































#   ^ 有意偏离原版：用户 2026-10-21 要求「能堆叠的道具数量如果是 99、999 的都改成 9999」。
#   原版这一列的真值是 GameData 的 `info.slotMax`（AS3 读法 `ItemData.as:248 maxCount = info.slotMax`，
#   合并堆叠用它当闸 `DataCenter.as:1159`），分布是 1(775 条装备) / 99(1380) / 999(83) / 5000(2) / 9999(459)。
#   这里**只抬 99 和 999**，1 与 5000 原样保留；9999 仍在 `NATIVE_ITEM_QUANTITY_MAX`(0xFFFF) 内，
#   报文按 `ShopItem.as:39` 的 `readUnsignedShort` 走得动。客户端同口径在 `游戏数据.堆叠上限`，
#   登记表见 `真值/物品/堆叠上限.md`。**两头必须一起改**，否则表现为"买 200 只结算 99"。
































































def detect_lan_ip() -> str:
    """Return the configured endpoint advertised to the Flash client."""
    return ADVERTISE_HOST

































































class FakeFlashSession(ItemsMixin, CombatMixin, EquipmentMixin, BattlesMixin, ShopMixin, SocialMixin, QuestsMixin, PetsMixin, MonstersMixin, MovementMixin):
    """One TCP session implementing the local login and gameplay loop."""

    RANDOM_NAME_SURNAMES = (
        "宇智波", "日向", "漩涡", "旗木", "奈良", "山中", "秋道", "猿飞",
        "油女", "犬冢", "千手", "水无月", "辉夜", "桃地", "药师", "月光",
        "神月", "不知火", "加藤", "夕日",
    )
    RANDOM_NAME_GIVEN_NAMES = (
        "苍", "凛", "岚", "澪", "朔", "隼", "枫", "泉", "雪", "光",
        "莲", "焰", "雷", "风", "空", "月", "星", "雾", "玄", "影",
        "疾风", "青叶", "红莲", "白夜", "飞羽", "鸣海", "千夏", "冬狮",
        "静音", "流火",
    )

    QUEST_ID = 9_000_001
    QUEST_NPC_OBJECT_ID = 190_001
    QUEST_NPC_TEMPLATE_ID = int(NpcTemplateId.QUEST_GIVER)
    QUEST_TARGET_KILLS = 1
    QUEST_REWARD_EXP = 250
    QUEST_REWARD_MONEY = 100
    QUEST_REWARD_ITEM_ID = 3_000_001
    QUEST_REWARD_ITEM_COUNT = 2
    # The original client creates QuestTrackerWindow late in UIMain2.initInGame
    # and does not request the started list again at that point.  On a slow Flash
    # or Ruffle load, a single early bootstrap packet is therefore lost from the
    # visible tracker even though QuestDataManager and the server still own the
    # quest.  Keep a short, bounded replay window across UI construction.
    QUEST_LIST_BOOTSTRAP_REPLAY_ATTEMPTS = 4
    QUEST_LIST_BOOTSTRAP_REPLAY_INTERVAL = 3.5
    FIRST_LOGIN_GIFTS = (
        (120, 15_002_001, 1),
        (300, 15_009_003, 1),
        (420, 15_008_001, 2),
        (600, 16_000_010, 3),
        (720, 16_000_003, 1),
        (900, 16_000_016, 5),
        (1_200, 16_000_012, 1),
    )
    WEEKLY_LOGIN_GIFTS = {
        2: ((15_002_001, 2),),
        4: ((16_000_016, 2), (16_000_017, 1)),
        7: ((15_008_002, 1), (15_008_003, 1)),
    }
    # 原版成长礼包**只由服务端发第一只**（5 级，11000001）。礼包的第 0 格是
    # 下一级的礼包（11000001→11000002→…→11000020），玩家每开一个才会拿到下一个。
    # 旧假服务端按每 5 级各发一只，背包里会堆成 20 个等级礼包 —— 与用户实机
    # 原版行为不符。别再按 `range(5,101,5)` 逐级补发。
    LEVEL_GIFT_FIRST_LEVEL = 5
    LEVEL_GIFT_FIRST_ITEM_ID = 11_000_001
    ACTIVATION_GIFTS = {
        "01001": ((11_000_101, 1),),
        "01002": ((11_000_102, 1),),
    }
    LOCAL_COMPANION_ID = 200_002
    LOCAL_COMPANION_NAME = "测试忍者"
    LOCAL_PARTY_ID = 1
    STORAGE_NPC_TEMPLATE_IDS = {13}
    CARD_COLLECTION_NPC_TEMPLATE_IDS = {29}
    NPC_SERVICE_MENUS = {
        11: (("变身卡与道具兑换", NpcMenuAction.ITEM_EXCHANGE),),
        12: (("跨服忍界大战", NpcMenuAction.WAR),),
        13: (("打开仓库", NpcMenuAction.STORAGE),),
        17: (("中忍考试", NpcMenuAction.CHUNIN_EXAM),),
        18: (("挑战副本", NpcMenuAction.COPY),),
        19: (("勾玉炼制", NpcMenuAction.JADE),),
        20: (("生命料理", NpcMenuAction.COOKING),),
        21: (("亲热天堂", NpcMenuAction.TREASURE),),
        22: (("重置潜能点", NpcMenuAction.WASH_POINT),),
        28: (("百炼忍传", NpcMenuAction.PVE),),
        30: (("神器战场", NpcMenuAction.ARTIFACT_WAR),),
        32: (("徽章打造", NpcMenuAction.BADGE),),
        59: (
            ("灵器介绍", NpcMenuAction.ARTIFACT_INFO),
            ("兑换十拳剑", NpcMenuAction.TOTSUKA_EXCHANGE),
            ("兑换忍具", NpcMenuAction.RENJU_EXCHANGE),
        ),
        76: (
            ("忍者转职", NpcMenuAction.JOB_TRANSFER),
            ("职业装备转换", NpcMenuAction.JOB_EQUIPMENT_CONVERT),
        ),
    }
    NPC_SERVICE_MENUS[11] = (
        *NPC_SERVICE_MENUS[11],
        ("变身卡属性交换", NpcMenuAction.TRANSFORM_CARD_SWAP),
        ("变身卡特殊属性交换", NpcMenuAction.TRANSFORM_CARD_SPECIAL_SWAP),
    )
    NPC_SERVICE_MENUS[18] = (
        *NPC_SERVICE_MENUS[18],
        ("挑战精英副本", NpcMenuAction.ELITE_COPY),
    )
    JOB_TRANSFER_CHOICES = {
        NpcMenuAction.JOB_FIRE: (100, "火遁流"),
        NpcMenuAction.JOB_WATER: (200, "水遁流"),
        NpcMenuAction.JOB_THUNDER: (300, "雷遁流"),
        NpcMenuAction.JOB_WIND: (400, "风遁流"),
    }
    MERCHANT_NPC_TEMPLATE_IDS = {2, 3, 4, 7, 8, 10, 14, 15, 24, 25, 26, 31, 58}
    MERCHANT_ROLE_LAYOUT_TEMPLATE_IDS = {
        "\u6b66\u5668\u5546\u4eba": 31,
        "\u88dd\u5099\u5546\u4eba": 24,
        "\u85e5\u54c1\u5546\u4eba": 14,
        "\u96dc\u8ca8\u5546\u4eba": 25,
        "\u98fe\u54c1\u5546\u4eba": 15,
        "\u9996\u98fe\u5546\u4eba": 15,
        "\u5bf5\u7269\u88dd\u5099\u5e97": 26,
        "\u66f8\u5e97\u8001\u95c6": 58,
    }
    MERCHANT_SHOP_LAYOUT = {
        # (tab label, GameData section, equipment category prefixes, maximum rows)
        14: (("消耗品", "XiaoHao", (), 24), ("恢复与增益", "BuffWuPin", (), 24)),
        15: (("首饰", "ZhuangBei", (108, 109, 110, 120), 40),),
        24: (("防具", "ZhuangBei", (102, 103, 104, 105, 106, 107, 111, 112), 64),),
        25: (
            ("消耗品", "XiaoHao", (), 24),
            ("材料", "CaiLiao", (), 32),
            ("辅助物品", "FuZhuWuPin", (), 32),
        ),
        26: (("通灵兽装备", "ZhuangBei", (201, 202, 203, 204), 32),),
        31: (("武器", "ZhuangBei", (101,), 32),),
        58: (("技能书", "JiNengShu", (), 48), ("技能残卷", "JiNengCanJuan", (), 48)),
    }
    # Exact inventories and prices observed in the archived formal-server captures.
    CAPTURED_MERCHANT_STOCK = {
        2: (("武器", ((1010011, 150), (1010012, 150), (1010013, 150),
                      (1010014, 150), (1020010, 150), (1010021, 500),
                      (1010022, 500), (1010023, 500), (1010024, 500),
                      (1020020, 500))),),
        3: (
            ("火遁", ((1030011, 150), (1040011, 150), (1050011, 150), (1060011, 150),
                     (1030021, 500), (1040021, 500), (1050021, 500), (1060021, 500))),
            ("水遁", ((1030012, 150), (1040012, 150), (1050012, 150), (1060012, 150),
                     (1030022, 500), (1040022, 500), (1050022, 500), (1060022, 500))),
            ("雷遁", ((1030013, 150), (1040013, 150), (1050013, 150), (1060013, 150),
                     (1030023, 500), (1040023, 500), (1050023, 500), (1060023, 500))),
            ("风遁", ((1030014, 150), (1040014, 150), (1050014, 150), (1060014, 150),
                     (1030024, 500), (1040024, 500), (1050024, 500), (1060024, 500))),
        ),
        4: (("药品", ((3000001, 20), (4000001, 20), (3000002, 80), (4000002, 80))),),
        7: (("杂货", ((15006001, 1000), (15015001, 100))),),
        8: (("饰品", tuple((item_id, price) for price, suffix in ((150, 10), (500, 20))
                           for item_id in (1070000 + suffix, 1080000 + suffix,
                                           1090000 + suffix, 1100000 + suffix,
                                           1110000 + suffix, 1120000 + suffix))),),
        10: (("宠物", tuple((item_id, 150) for item_id in
                            (2010010, 2020010, 2030010, 2040010))),),
        14: (
            ("药品", ((3000001, 20), (4000001, 20), (3000002, 80), (4000002, 80),
                     (3000003, 180), (4000003, 180), (3000004, 360), (4000004, 360))),
            ("藏品", ((11010113, 250000), (11010118, 1000000))),
        ),
        15: (("饰品", tuple((item_id, price)
                            for price, suffix in ((150, 10), (500, 20), (3000, 30), (5000, 40))
                            for item_id in (1070000 + suffix, 1080000 + suffix,
                                            1090000 + suffix, 1100000 + suffix,
                                            1110000 + suffix, 1120000 + suffix))),),
        24: tuple(
            (name, tuple((base * 10000 + suffix, price)
                         for price, tier in ((150, 1), (500, 2), (3000, 3), (5000, 4))
                         for base in (103, 104, 105, 106)
                         for suffix in (tier * 10 + element,)))
            for name, element in (("火遁", 1), ("水遁", 2), ("雷遁", 3), ("风遁", 4))
        ),
        25: (("杂货", ((15006001, 1000), (15015001, 100))),),
        26: (("宠物", tuple((base * 10000 + tier * 10, price)
                            for price, tier in ((150, 1), (500, 2), (3000, 3), (5000, 4))
                            for base in (201, 202, 203, 204))),),
        31: (("武器", ((1010011, 150), (1010012, 150), (1010013, 150),
                       (1010014, 150), (1020010, 150), (1010021, 500),
                       (1010022, 500), (1010023, 500), (1010024, 500),
                       (1020020, 500), (1010031, 3000), (1010032, 3000),
                       (1010033, 3000), (1010034, 3000), (1020030, 3000),
                       (1010041, 5000), (1010042, 5000), (1010043, 5000),
                       (1010044, 5000), (1020040, 5000))),),
        58: (
            ("技能", tuple((item_id, 1000) for item_id in
                           (*range(6000001, 6000010), *range(6000013, 6000016)))),
            ("被动", tuple((item_id, 30000) for item_id in range(6000038, 6000044))),
            ("主动", tuple((item_id, 30000) for item_id in range(6000032, 6000036))),
        ),
    }
    NEW_PLAYER_MERCHANT_IDS = {2, 3, 4, 8, 10}
    ATTACK_DAMAGE = 100
    MONSTER_DAMAGE_REDUCTION_BASE = 100
    MONSTER_MIN_DAMAGE = 1
    COMBAT_RATE_SCALE = 1_000
    COMBAT_RATE_CAP = 500
    CRITICAL_DAMAGE_MULTIPLIER = 2
    COOLDOWN_GRACE_SECONDS = 0.05
    # PLAYER_ATTACK is only the cast/animation phase.  Native clients send the
    # authoritative client claim in the later impact packet; settling both
    # phases makes every successful hit remove HP twice.
    PVE_ANNOUNCE_SETTLE_ENABLED = False
    PVE_ASYNC_SETTLE_DELAY_SECONDS = 0.01
    PVE_SETTLEMENT_BATCH_SIZE = 16
    PVE_LATE_IMPACT_SUPPRESS_SECONDS = 3.0
    COMBAT_PACKET_DEDUPE_SECONDS = 0.15
    COMBAT_CAST_WINDOW_SECONDS = 2.5
    COMBAT_SAVE_DELAY_SECONDS = 0.20
    COMBAT_SAVE_MAX_DELAY_SECONDS = 3.0
    PVP_REWIND_WINDOW_SECONDS = 0.75
    PVP_POSITION_HISTORY_SECONDS = 1.25
    PVP_SERVER_SETTLE_SECONDS = 0.20
    PVP_CLIENT_HIT_SETTLE_SECONDS = 0.50
    PLAYER_KNOCKBACK_INPUT_GUARD_SECONDS = 0.75
    ITEM_PUBLIC_COOLDOWN_SECONDS = 0.5
    ITEM_SERVER_COOLDOWN_SECONDS = 1.0
    NORMAL_MONSTER_RESPAWN_SECONDS = 10.0
    ELITE_MONSTER_RESPAWN_SECONDS = 20.0
    BOSS_MONSTER_RESPAWN_SECONDS = 60.0
    MAI_EXPLOSION_DELAY_SECONDS = 10
    MAI_EXPLOSION_RADIUS = 200
    MAI_SHARED_EXP_LEVEL_FACTOR = 10
    MAI_FULL_STAGE_SKILL_BONUSES = {1: 1, 2: 3, 3: 5}
    # Ruffle enumerates the numeric properties in GameData's dynamic `pts`
    # objects by AVM2 hash buckets, not by numeric or AMF insertion order.
    # JingMaiSource assigns the resulting position as the wire pointId.
    MAI_POINT_ORDER_BY_COUNT = {
        17: (4, 6, 0, 2, 12, 14, 8, 10, 5, 7, 16, 1, 3, 13, 15, 9, 11),
        21: (4, 6, 0, 17, 2, 19, 12, 14, 8, 10, 20, 5, 7, 16, 1, 18, 3, 13, 15, 9, 11),
        24: (4, 21, 6, 23, 0, 17, 2, 19, 12, 14, 8, 10, 20, 5, 22, 7, 16, 1, 18, 3, 13, 15, 9, 11),
        25: (4, 21, 6, 23, 0, 17, 2, 19, 12, 14, 8, 10, 20, 5, 22, 7, 16, 1, 18, 3, 13, 15, 24, 9, 11),
        26: (4, 21, 6, 23, 0, 17, 2, 19, 12, 14, 8, 25, 10, 20, 5, 22, 7, 16, 1, 18, 3, 13, 15, 24, 9, 11),
    }; MAI_POINT_ORDER_BY_COUNT = {}  # 停用（2026-10-17）：这张表是"Ruffle 动态属性哈希序"实测，而**用户实机原版里开门第一枚＝头维**（＝配置键序 pts[0]）。停用后 `_mai_client_ordered_points` 走它的兜底 `sorted(points)` ＝按键升序 ✓ 与客户端 数据/经脉.json 的 _客户端点序（已同步改成配置键序）一致。同行行尾写法：本文件 126+ 处行号引用，不许增行。
    SPECIAL_MOUSE_HITS_TO_KILL = SPECIAL_MOUSE_HITS_TO_KILL
    CRITICAL_KILL_DELAY_SECONDS = 0.75
    SOCKET_TICK_SECONDS = 0.05
    ARENA_BATTLE_SECONDS = 15 * 60
    ARENA_COUNTDOWN_SECONDS = 3
    ARENA_COOLDOWN_SECONDS = 10 * 60
    ARENA_RETURN_DELAY_SECONDS = 5
    ARENA_MONSTER_OBJECT_ID_BASE = 1_500_000_000
    ARENA_PLAYER_MONSTER_EXTENSION_MAGIC = 0x4E594131
    OUT_OF_COMBAT_SECONDS = 5.0
    BOSS_TELEPORT_LOCK_SECONDS = 30.0
    PORTAL_TRANSITION_GUARD_SECONDS = 2.0
    PORTAL_STALE_REQUEST_GUARD_SECONDS = 2.0
    PORTAL_DUPLICATE_GUARD_SECONDS = 0.3
    POST_WARP_MOVE_MAX_DELTA_X = 500
    POST_WARP_MOVE_MAX_DELTA_Y = 400
    PORTAL_NEAR_MAX_DELTA_X = 140
    PORTAL_NEAR_MAX_DELTA_Y = 220
    LOST_FOREST_MAP_IDS = frozenset({406_010_000, 406_010_001})
    WEATHER_INTERVAL_SECONDS = 5 * 60
    RECOVERY_INTERVAL_SECONDS = 2.0
    RECOVERY_PERCENT = 5
    MEDITATION_REWARD_INTERVAL_SECONDS = 30.0
    DOUBLE_MEDITATION_INTERVAL_MULTIPLIER = 5.0 / 6.0
    MEDITATION_REWARD_DIVISOR = 60
    DOUBLE_MEDITATION_MOVE_GRACE_SECONDS = 1.5
    MONSTER_MOVE_INTERVAL_SECONDS = 0.10
    MONSTER_MOVE_BROADCAST_RANGE = 900
    MONSTER_EDGE_MARGIN = 128
    MONSTER_MOVE_CATCHUP_MAX_SECONDS = 1.0
    # The native client predicts a continuous walk from velocity. Re-sending the
    # same absolute fragment introduces visible correction even on localhost.
    NYA_MAIN_FRAME_RATE = 36
    MONSTER_BASE_WALK_SPEED = 125
    MONSTER_WALK_SPEED_FACTOR = 1.4
    MONSTER_PATROL_WALK_CHANCE = 55
    MONSTER_PATROL_MOVE_SECONDS = (0.8, 2.5)
    MONSTER_PATROL_REST_SECONDS = (1.2, 3.2)
    MONSTER_ATTACK_INTERVAL_SECONDS = 2.0
    MONSTER_CHASE_DISTANCE = 320
    BOSS_CHASE_DISTANCE = 1_600
    WILD_BOSS_FRENZY_MARKER = EliteAffix(op(EliteAttribute.VIOLENT), 1, 10_000)
    COPY1_MONSTER_CHASE_DISTANCE = 2_500
    # 第一演习场按击杀即时补充，限制同屏普通怪数量以降低 Flash 渲染压力。
    COPY1_MOBS_ON_MAP = 6
    COPY1_PRESENCE_CAP = COPY1_MOBS_ON_MAP
    MONSTER_ATTACK_DISTANCE = 90
    MONSTER_MOVE_STEP = 9
    MONSTER_PATH_JOINT_TOLERANCE = 8
    # 防守怪走到 `lines.portalTo` 多近算"进村/接近鸣人"。沿用旧实现里那个 70px。
    COPY_OBJECTIVE_ESCAPE_DISTANCE = 70
    MAP_DROP_LIFETIME_SECONDS = 60.0
    DATABASE_DROP_OWNER_PROTECTION_SECONDS = 10.0
    DATABASE_DROP_LIFETIME_SECONDS = 60.0
    DERIVED_DROP_OWNER_PROTECTION_SECONDS = 15.0
    DERIVED_DROP_LIFETIME_SECONDS = 120.0
    PLAYER_ATTACK_DISTANCE = 550
    PLAYER_ATTACK_SYNC_TOLERANCE = 160
    REVIVE_PERCENT = 100
    REVIVE_WINDOW_SECONDS = 10
    IN_PLACE_REVIVE_SECONDS = 5
    REVIVE_ITEM_ID = 16_000_010
    FREE_IN_PLACE_REVIVE_BELOW_LEVEL = 31
    PVP_MIN_LEVEL = 45
    BAG_CAPACITY = DEFAULT_BAG_CAPACITY
    JOB_TRANSFER_ITEM_ID = 16_000_182
    STORAGE_CAPACITY = DEFAULT_STORAGE_CAPACITY
    CASH_SHOP_PAGE_SIZE = 20
    MAX_FORGE_ADDITIVE_RATIO = 500
    SPIRIT_PANEL_LIMIT = 20
    SPIRIT_PANEL_EXPIRE_SECONDS = 20 * 60
    SPIRIT_SPECIAL_LIMIT = 20
    SPIRIT_PACK_MAX = 30
    SPIRIT_COLOR_IDS = {
        "gray": 1,
        "green": 2,
        "blue": 3,
        "pueple": 4,
        "pink": 5,
        "yellow": 6,
        "red": 7,
        "lpink": 8,
    }
    # Match YiZhiData.setTextColor() and UIConfig exactly.  A strong-will
    # announcement must use the will's authored quality colour, not the
    # generic rare-item colour.
    SPIRIT_TEXT_COLORS = {
        "gray": "#999999",
        "green": "#00ff00",
        "blue": "#1e90ff",
        "pink": "#ff5498",
        "pueple": "#ba01f9",
        "yellow": "#fff000",
        "red": "#ff0000",
        "lpink": "#ffd700",
    }
    BIGUAN_MAX_SECONDS = 12 * 60 * 60
    BIGUAN_DOUBLE_REWARD_ITEM_ID = 16_000_003
    BIGUAN_EXPERIENCE_PER_LEVEL_MINUTE = 50
    BIGUAN_CHAKRA_LEVEL_MINUTE_DIVISOR = 10
    XIUXING_COUNT = 10
    XIUXING_XIANFA_COUNT = 10
    XIUXING_XIANFA_COST = 10
    XIUXING_XIANFA_GAIN = 2_000
    XIUXING_YUELI_COUNT = 3
    XIUXING_YUELI_COST = 2
    XIUXING_YUELI_GAIN = 50_000
    WORLD_BOSS_MAP_ID = 100_010_000
    WORLD_BOSS_TEMPLATE_ID = 5_400_099
    WORLD_BOSS_OBJECT_ID = 5_499_999
    WORLD_BOSS_POSITION = (890, 846)
    WORLD_BOSS_FOOTHOLD = 1
    WORLD_BOSS_CHANNELS = frozenset({1})
    WORLD_BOSS_RANKING_LIMIT = 20
    WORLD_BOSS_WORSHIP_COST = 1
    WORLD_BOSS_CHECK_INTERVAL_SECONDS = 10
    WORLD_BOSS_ACTIVE_SECONDS = 60 * 60
    WORLD_BOSS_SCHEDULE_TIMES = ((13, 0), (22, 0))
    WORLD_BOSS_BGM_CHOICES = ("19", "20")
    WAVE_MEMORIAL_BOSS_SPECS = (
        (103_030_000, 2_100_002),  # Border Realm: Zabuza
        (104_040_000, 2_100_003),  # Wave Country Secret Forest: Haku
    )
    WAVE_MEMORIAL_MAP_IDS = frozenset((103_030_000, 104_040_000, 104_010_000))
    WAVE_MEMORIAL_SNOW_MAP_IDS = frozenset(
        (104_010_000, 104_020_000, 104_030_000, 104_040_000)
    )
    WAVE_MEMORIAL_BGM_CHOICES = ("36",)
    WAVE_MEMORIAL_DECORATION_MAP_ID = 104_010_000
    WAVE_MEMORIAL_CORPSES = (
        (9_900_001, 2_100_002, 350, 208, 38),
        (9_900_002, 2_100_003, 455, 208, 38),
    )
    # Exact map coordinates observed in the original server's MAP_FLAG_ACTION list.
    MAP_FLAG_LOCATIONS = {
        100_000_000: (2371, 1212, 3),
        101_010_000: (962, 1098, 2),
        102_010_000: (696, 444, 1),
        103_010_000: (1313, 1038, 4),
        104_010_000: (1407, 1147, 1),
        105_010_000: (1011, 826, 2),
        106_010_000: (1553, 1114, 2),
        107_010_000: (1103, 698, 2),
        108_010_000: (955, 1154, 1),
        109_010_000: (1173, 1138, 2),
        110_010_000: (1445, 1075, 2),
        111_010_000: (1438, 985, 1),
        112_010_000: (812, 448, 2),
    }
    COPY_DEFINITIONS = {
        1: (401_000_000, 15),  # 第一演习场
        2: (403_000_000, 25),  # 命运的抉择
        3: (407_000_000, 50),  # 守卫木叶村
        4: (410_000_000, 55),  # 秽土转生
        5: (409_000_000, 70),  # 挑战第七班
        6: (404_000_000, 40),  # 挑战尾兽
        7: (402_000_000, 50),  # 血之羁绊
        8: (406_010_000, 50),  # 迷路森林
        9: (411_000_000, 55),  # 护送鸣人
        10: (466_100_001, 1),  # Nya修炼场（伤害测试）
    }
    HIDDEN_TREASURE_COPY_DEFINITIONS = {
        copy_id: (441_000_000, 40)
        for copy_id in range(10_001, 10_010)
    }
    XIULIAN_COPY_ID = 10
    XIULIAN_CLIENT_COPY_ID = 9
    XIULIAN_MAP_ID = 466_100_001
    COPY_PICKUP_GRACE_SECONDS = 5 * 60
    COPY_NOTICE_POSITION = 2048
    XIULIAN_ALLOWED_MOBS = frozenset((5_400_099, 2_100_022, 2_100_023, 5_600_253))
    XIULIAN_ALLOWED_DURATIONS = frozenset((30, 60, 120))
    XIULIAN_MONSTER_OBJECT_ID = 6_999
    SHOP_TAB_NAMES = {
        "XiaoHao": "消耗品",
        "BuffWuPin": "恢复与Buff",
        "JiNengShu": "技能书",
        "JiNengCanJuan": "技能残卷",
        "LiBao": "礼包",
        "CaiLiao": "材料",
        "FuZhuWuPin": "辅助物品",
        "TeShuWuPin": "特殊物品",
        "RenWuWuPin": "任务物品",
        "BaoShi": "宝石",
        "ZhuangBei": "全部装备",
    }
    CASH_SHOP_PET_KEYWORDS = (
        "通靈", "通灵", "寵物", "宠物", "悟性", "潛能", "潜能",
        "口糧", "口粮", "召喚", "召唤", "捕捉", "靈獸", "灵兽",
    )
    CASH_SHOP_BOND_KEYWORDS = (
        "羈絆", "羁绊", "結婚", "结婚", "婚", "玫瑰", "愛情", "爱情",
        "情人", "夫妻", "婚禮", "婚礼", "同心", "緣", "缘",
    )

    def __init__(
        self,
        conn: socket.socket,
        address: tuple[str, int],
        lan_ip: str,
        store: SinglePlayerStore | None = None,
        hub: MultiplayerHub | None = None,
    ):
        """Create one connection with dispatch, stream, map-object, and drop state."""
        self.conn = conn
        self.address = address
        self.lan_ip = lan_ip
        self.store = store or DEFAULT_STORE
        self.hub = hub
        self.accounts = hub.accounts if hub is not None else ACCOUNT_SERVICE
        self.account_id = 0
        self.account_name = ""
        local_port = self.conn.getsockname()[1]
        self.native_flash_direct = (
            NATIVE_LOGIN_PORT != SERVER_PORT
            and local_port in {NATIVE_LOGIN_PORT, CHANNEL_PORT}
        )
        self.line_id = 1
        self.selected_character_id = self.store.state.character.character_id
        self.kicked = False
        self._normalize_transform_card_attributes()
        self._normalize_transform_card_collection()
        self._normalize_item_binding()
        self._normalize_ling_qi_attributes()
        self._normalize_equipment_inlays()
        self._normalize_badge_attributes()
        self._normalize_special_equipment_strength()
        self._normalize_kun_chong_attributes()
        self._normalize_equipment_forge_eligibility()
        if self.character.zq < 0 or self.character.zq > MAX_ZQ:
            with self.store.lock:
                self.character.zq = max(0, min(MAX_ZQ, self.character.zq))
                self.store.save()
        self.entered_game = False
        self.sent_bootstrap = False
        self.pending_equipment_pickups: set[int] = set()
        self.wire_mode: str | None = None
        self.server_sequence = 1
        self.current_map = GAME_DATA_CATALOG.get_map(self.character.map_id)
        if self.current_map is None:
            self._place_character_at_default_spawn()
        else:
            self._repair_mismatched_default_position()
        self._recover_arena_location()
        self.x = self.character.x
        self.y = self.character.y
        self.direction = 0
        self.player_movement_flag = PLAYER_MOVEMENT_FLAG_GROUNDED
        self.player_movement_action = PLAYER_MOVEMENT_ACTION_STAND
        self.receive_buffer = bytearray()
        self.send_lock = threading.Lock()
        self._async_outbound = isinstance(conn, socket.socket)
        self._outbound_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=4096)
        self._outbound_stop = threading.Event()
        self._transport_closed = False
        self._outbound_sender: threading.Thread | None = None
        self._runtime_stop = threading.Event()
        self._runtime_thread: threading.Thread | None = None
        if self._async_outbound:
            self._outbound_sender = threading.Thread(
                target=self._run_outbound_sender,
                name=f"send-{address[0]}:{address[1]}",
                daemon=True,
            )
            self._outbound_sender.start()
        self.combat_lock = threading.RLock()
        self.npcs: dict[int, NpcState] = {}
        self.monsters: dict[int, MonsterState] = {}
        self.active_npc_object_id: int | None = None
        self.active_quest_dialog_id: int | None = None
        self.active_quest_dialog_action: str | None = None
        self.active_quest_dialog_lines: tuple[str, ...] = ()
        self.active_quest_dialog_index = 0
        self.active_cash_category_id = int(CashShopCategory.COMMON)
        self.drops: dict[int, DropState] = {}
        self.pending_drop_publications: deque[int] = deque()
        self.drop_publication_burst_until = 0.0
        self.next_drop_object_id = 3001
        self.random = random.Random(self.character.character_id)
        random_name_count = len(self.RANDOM_NAME_SURNAMES) * len(
            self.RANDOM_NAME_GIVEN_NAMES
        )
        self._generated_name_cursor = (
            time.time_ns() ^ id(self) ^ self.address[1]
        ) % random_name_count
        self._last_generated_character_name = ""
        self._recent_character_notices: dict[str, float] = {}
        self.healing_active = False
        self.healing_partner_id = 0
        self.second_level_password_unlocked = False
        self.hang_active = False
        self.pending_copy_id: int | None = None
        self.pending_copy_enter_at = 0.0
        self.active_copy_id: int | None = None
        self.copy_instance_id = 0
        self.active_copy_return_map_id: int | None = None
        self.active_copy_return_position: tuple[int, int] | None = None
        self.active_copy_started_at = 0.0
        self.active_copy_kills = 0
        self.active_copy_target_kills = 0
        self.active_copy_finished = False
        self.active_copy_waves: tuple[tuple[int, ...], ...] = ()
        self.active_copy_wave_index = -1
        self.active_copy_failed = False
        self.active_copy_miss_count = 0
        self.active_copy_protect_hp = 0
        self.active_copy_deadline = 0.0
        # Keep a completed instance alive while its drops are being collected.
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
        self._copy1_spawn_cache: dict[str, Any] | None = None
        self._copy1_common_spawn_seq = 0
        self._copy1_boss_spawn_seq = 0
        self._copy1_common_templates: tuple[int, ...] = ()
        self._copy1_boss_templates: tuple[int, ...] = ()
        self._copy1_refill_pending = False
        self.xiulian_selected_mob_id = 5_400_099
        self.xiulian_stay_still = True
        self.xiulian_has_summoned = False
        self.xiulian_running = False
        self.xiulian_started_at = 0.0
        self.xiulian_duration = 60
        self.xiulian_total_damage = 0
        self.xiulian_max_hit = 0
        self.xiulian_character_damage = 0
        self.xiulian_an_qi_damage = 0
        self.xiulian_reflect_damage = 0
        self.xiulian_last_push_at = 0.0
        self.chests: dict[int, ChestState] = {}
        self.active_hero_copy_id: int | None = None
        self.active_hero_map_id = 0
        self.active_hero_boss_id = 0
        self.active_hero_return_map_id: int | None = None
        self.active_hero_return_position: tuple[int, int] | None = None
        self.active_hero_finished = False
        self.active_hero_return_at = 0.0
        self.muye_battle_team = 0
        self.muye_battle_points = 0
        self.muye_battle_kills = 0
        self.muye_battle_combo = 0
        self.muye_battle_best_combo = 0
        persisted_lianzhan = self.store.state.progression
        self.lianzhan_count = max(0, min(899, persisted_lianzhan.lianzhan_count))
        self.lianzhan_stage = max(0, min(8, persisted_lianzhan.lianzhan_stage))
        self.lianzhan_last_kill_at = 0.0
        remaining_lianzhan = max(
            0,
            int(persisted_lianzhan.lianzhan_buff_expires_at) - int(time.time()),
        )
        self.lianzhan_buff_expires_at = time.monotonic() + remaining_lianzhan
        self.muye_battle_return_map_id: int | None = None
        self.muye_battle_return_position: tuple[int, int] | None = None
        self.local_pk_opponent_id = 0
        self.local_pk_return_map_id: int | None = None
        self.local_pk_return_position: tuple[int, int] | None = None
        self.local_pk_return_at = 0.0
        self.local_pk_deadline = 0.0
        self.local_pk_protect_until = 0.0
        self.war_3v3_match_id = 0
        self.war_3v3_team = -1
        self.war_3v3_return_map_id: int | None = None
        self.war_3v3_return_position: tuple[int, int] | None = None
        self.war_3v3_kills = 0
        self.war_3v3_deaths = 0
        self.war_3v3_flags = 0
        self.war_3v3_protect_until = 0.0
        self.war_battle_active = False
        self.war_battle_channel = 0
        self.war_battle_team = -1
        self.war_battle_return_map_id: int | None = None
        self.war_battle_return_position: tuple[int, int] | None = None
        self.war_battle_kills = 0
        self.war_battle_deaths = 0
        self.war_battle_score = 0
        self.war_battle_exp = 0
        self.war_battle_gold = 0
        self.war_battle_essence = 0
        self.war_battle_last_passive_gain_at = 0.0
        self.war_battle_deadline = 0.0
        self.war_battle_protect_until = 0.0
        self.scheduled_warfield_section = ""
        self.scheduled_warfield_return_map_id: int | None = None
        self.scheduled_warfield_return_position: tuple[int, int] | None = None
        self.artifact_war_last_exp_at = 0.0
        self.chunin_active = False
        self.chunin_return_map_id: int | None = None
        self.chunin_return_position: tuple[int, int] | None = None
        self.chunin_opponent_id = 0
        self.chunin_revival_scrolls = 0
        self.chunin_protect_until = 0.0
        self.active_pve_level = 0
        self.active_pve_return_map_id: int | None = None
        self.active_pve_return_position: tuple[int, int] | None = None
        self.active_pve_finished = False
        self.active_pve_map_id = 0
        self.arena_opponent: ArenaOpponentSnapshot | None = None
        self.arena_monster: MonsterState | None = None
        self.arena_return_map_id: int | None = None
        self.arena_return_position: tuple[int, int] | None = None
        self.arena_started_at = 0.0
        self.arena_deadline = 0.0
        self.arena_next_counterattack_at = 0.0
        self.arena_next_move_at = 0.0
        self.arena_skill_cursor = 0
        self.arena_return_at = 0.0
        self.pvp_mode = max(1, min(4, int(self.store.state.pvp_mode or 1)))
        self.pending_pvp_hits: dict[int, list[PendingPvpHit]] = {}
        self.last_combat_target_character_id = 0
        self.last_combat_target_monster_id = 0
        self.pending_edo_prompt: dict[str, Any] | None = None
        self.next_edo_prompt_nonce = secrets.randbelow(1_000_000_000) + 1
        self.pending_skill_revive_kind = ""
        self.pending_skill_revive_controller_id = 0
        self.edo_controlled_until = 0.0
        self.edo_controller_id = 0
        self.edo_preferred_character_id = 0
        self.edo_preferred_monster_id = 0
        self.edo_next_action_at = 0.0
        self.edo_skill_cursor = 0
        self.shadow_clones: dict[int, ShadowCloneState] = {}
        self.flying_raijin_mark: FlyingRaijinMarkState | None = None
        # First Instant cast opens a five-second second-cast window. This is
        # transient session state and is intentionally never persisted.
        self.flying_raijin_instant_chain_until = 0.0
        # A cast's selected monster IDs remain valid through its impact packet.
        # This is the small server-side latency window used by the original
        # client: the effect can arrive before the next movement correction.
        self.pending_monster_hits: dict[int, list[PendingMonsterHitClaim]] = {}
        self.pending_pve_settlements: deque[PendingPveSettlement] = deque()
        self.pending_pve_settlement_cast_ids: set[int] = set()
        self.server_settled_pve_impacts: dict[int, list[float]] = {}
        self.next_monster_cast_id = 1
        self.preconsumed_skill_casts: dict[int, list[float]] = {}
        self.announced_skill_replay_acks: dict[int, float] = {}
        self.recent_combat_packets: dict[tuple[str, bytes], float] = {}
        self.position_history: list[tuple[float, int, int, int, int, int]] = [
            (
                time.monotonic(),
                self.x,
                self.y,
                self.character.map_id,
                self.line_id,
                self.copy_instance_id,
            )
        ]
        self.player_knockback_guard_until = 0.0
        self.player_knockback_origin: tuple[int, int] | None = None
        # Movement prediction is tracked per observer. A player entering midway
        # through a walk receives the current fragment without re-anchoring the
        # same monster for clients that are already predicting it.
        self.monster_motion_signatures: dict[int, tuple[int, int, int, int]] = {}
        self.last_combat_at = 0.0
        self.last_boss_fight_at = 0.0
        self.last_boss_fight_object_id = 0
        self.last_boss_fight_template_id = 0
        self.last_boss_fight_map_id = 0
        self.last_recovery_at = time.monotonic()
        self.last_meditation_reward_at = 0.0
        self.double_meditation_started_at = 0.0
        self.pending_social_replay_at = 0.0
        self.pending_peer_snapshot_at = 0.0
        self.pending_combat_save_at = 0.0
        self.pending_combat_save_started_at = 0.0
        self._auto_sell_next_check_at = time.monotonic() + AUTO_SELL_CHECK_INTERVAL_SECONDS
        self.pending_persistent_status_replay_at = 0.0
        self.visible_system_activity_buffs: set[int] = set()
        self.pending_quest_list_replay_at = 0.0
        self.pending_quest_list_replay_attempts = 0
        self.pending_quest_notifications_at = 0.0
        self.pending_quest_notifications: list[int] = []
        self.pending_tower_hud_replay_at = 0.0
        self.pending_tower_hud_replay_attempts = 0
        self.last_auto_potion_at = 0.0
        self.last_pvp_damage_at = 0.0
        self.death_started_at = 0.0
        self.death_penalty_applied = False
        self.auto_return_revive_at = 0.0
        self.pending_in_place_revive_at = 0.0
        self.death_map_id = 0
        self.death_position: tuple[int, int] | None = None
        self.session_started_at = time.monotonic()
        self.last_crime_decay_at = self.session_started_at
        self.last_activity_online_tick = self.session_started_at
        self.last_online_reward_tick = self.session_started_at
        self.last_online_reward_published_minute = (
            self.store.state.progression.online_week_seconds // 60
        )
        self.last_achievement_refresh_at = 0.0
        self.last_map_change_at = 0.0
        self.pending_walk_speed_refresh_at = 0.0
        self.last_arrival_portal_id: str | None = None
        self.last_departure_map_id: int | None = None
        self.last_departure_portal_id: str | None = None
        self.pending_map_confirmation: PendingMapConfirmation | None = None
        self.next_map_confirmation_id = 1
        self.editor_buffs: dict[str, tuple[float, dict[str, Any]]] = {}
        self.editor_event_cooldowns: dict[str, float] = {}
        self.last_editor_timer_at = 0.0
        self.next_welcome_announcement_at = 0.0
        self.last_scheduled_event_sync_at = 0.0
        self.last_world_boss_music_active: bool | None = None
        self.last_wave_memorial_music_active: bool | None = None
        self.last_scheduled_map_bgm = ""
        self.weather_period = -1
        self.weather_type = -1
        self.pending_weather_refresh_at = 0.0
        self.pending_weather_refresh_attempts = 0
        self.pending_plus_attributes: dict[int, list[list[int]]] = {}
        self.pending_special_attributes: dict[int, list[list[int]]] = {}
        self.pending_special_extra: dict[int, tuple[int, int, int]] = {}
        self.pending_mai_explosion = self._restore_pending_mai_explosion()
        self.pending_monster_kills: dict[int, float] = {}
        self.pending_tutorial_effects: list[tuple[float, BeginUiEffect]] = []
        self.world_state: WorldMapState | None = None
        self._refresh_daily_activity()
        self._prepare_map_objects()
        self.handlers: dict[int, Callable[[str], None]] = {
            op(ClientOpcode.HELLO): self._handle_hello,
            op(ClientOpcode.LOGIN_PASSWORD): self._handle_login,
            op(ClientOpcode.CHARLIST_REQUEST): self._handle_character_list,
            op(ClientOpcode.CHAR_SELECT): self._handle_character_select,
            op(ClientOpcode.CREATE_CHAR): self._handle_create_character,
            op(ClientOpcode.GENERATE_CHAR_NAME): self._handle_generate_character_name,
            op(ClientOpcode.PLAYER_LOGGEDIN): self._handle_player_logged_in,
            op(ClientOpcode.PONG): self._handle_noop,
            op(ClientOpcode.CHANGE_MAP): self._handle_change_map,
            op(ClientOpcode.PORTAL_PANEL): self.handle_portal_panel_confirmation,
            op(ClientOpcode.MOVETO_NPCMAP): self.handle_move_to_npc_map,
            op(ClientOpcode.CHANGE_CHANNEL): self.handle_change_channel,
            op(ClientOpcode.MOVE_PLAYER): self.handle_move,
            op(ClientOpcode.MOB_ATTACK): self.handle_attack,
            op(ClientOpcode.CLOSE_RANGE_ATTACK): self.handle_attack,
            op(ClientOpcode.RANGED_ATTACK): self.handle_attack,
            op(ClientOpcode.MAGIC_ATTACK): self.handle_attack,
            op(ClientOpcode.TAKE_DAMAGE): self.handle_take_damage,
            op(ClientOpcode.CHAT): self.handle_chat,
            op(ClientOpcode.CHAT_MESSAGE): self.handle_chat_message,
            op(ClientOpcode.NPC_TALK): self.handle_npc_talk,
            op(ClientOpcode.NPC_TALK_MORE): self._handle_noop,
            op(ClientOpcode.NPC_TALK_MORE_EX): self.handle_npc_talk_more_ex,
            op(ClientOpcode.NPC_SHOP): self.handle_npc_shop,
            op(ClientOpcode.STORAGE): self.handle_storage,
            op(ClientOpcode.ITEM_SORT): self.handle_item_sort,
            op(ClientOpcode.ITEM_MOVE): self.handle_item_move,
            op(ClientOpcode.USE_ITEM): self.handle_use_item,
            op(ClientOpcode.CHAR_INFO_REQUEST): self.handle_char_info_request,
            op(ClientOpcode.REWASH_AP): self.handle_rewash_ap,
            op(ClientOpcode.MIXIN): self.handle_mixin,
            op(ClientOpcode.PET_ACTION): self.handle_pet_action,
            op(ClientOpcode.HERO_ACTION): self.handle_hero_action,
            op(ClientOpcode.PET_ATTACK): self.handle_pet_attack,
            op(ClientOpcode.DISTRIBUTE_AP): self.handle_distribute_ap,
            op(ClientOpcode.DISTRIBUTE_AUTO_AP): self.handle_distribute_auto_ap,
            op(ClientOpcode.HEAL_OVER_TIME): self.handle_heal_over_time,
            op(ClientOpcode.QUEST_ACTION): self.handle_quest_action,
            op(ClientOpcode.FRIENDLIST): self.handle_friendlist,
            op(ClientOpcode.TUTOR): self.handle_tutor,
            op(ClientOpcode.MONEY_SELL): self.handle_money_sell,
            op(ClientOpcode.PARTY_OPERATION): self.handle_party_operation,
            op(ClientOpcode.PLAYER_INTERACTION): self.handle_player_interaction,
            op(ClientOpcode.CHANGE_KEYMAP): self.handle_change_keymap,
            op(ClientOpcode.MOVE_LIFE): self.handle_monster_move,
            op(ClientOpcode.CASH_MONEY): self.handle_cash_money,
            op(ClientOpcode.CASH_CATEGORY): self.handle_cash_category,
            op(ClientOpcode.CASH_SEARCH): self.handle_cash_search,
            op(ClientOpcode.CASH_SHOPPING): self.handle_cash_shopping,
            op(ClientOpcode.CASH_CATEGORY_EXTEND): self.handle_bag_capacity_extend,
            op(ClientOpcode.CASH_STORAGE_EXTEND): self.handle_storage_capacity_extend,
            op(ClientOpcode.CASH_ITEM_INFO): self.handle_cash_item_info,
            op(ClientOpcode.ITEM_PICKUP): self.handle_item_pickup,
            op(ClientOpcode.QUEST_INFO): self.handle_quest_info,
            op(ClientOpcode.MAKE_ALIVE): self.handle_make_alive,
            op(ClientOpcode.CHAR_SEARCH): self.handle_char_search,
            op(ClientOpcode.CHAR_CONFIG): self.handle_char_config,
            op(ClientOpcode.BIGUAN): self.handle_biguan,
            op(ClientOpcode.USER_BALANCE): self._handle_noop,
            op(ClientOpcode.FUDAI): self.handle_fudai,
            op(ClientOpcode.MAI): self.handle_mai,
            op(ClientOpcode.STALL_ACTION): self.handle_stall_action,
            op(ClientOpcode.AUCTION_ACTION): self.handle_auction_action,
            op(ClientOpcode.TOWER_ACTION): self.handle_tower_action,
            op(ClientOpcode.BOUNTY_ACTION): self.handle_bounty_action,
            op(ClientOpcode.COUPLE_ATTACK): self.handle_couple_attack,
            op(ClientOpcode.PLAYER_ATTACK): self.handle_player_attack_announce,
            op(ClientOpcode.PLAYER_DAMAGE): self.handle_player_damage,
            op(ClientOpcode.OPEN_PVP_ACTION): self.handle_open_pvp_action,
            op(ClientOpcode.SKILL_CHANGE): self.handle_skill_change,
            op(ClientOpcode.ITEM_SPLIT): self.handle_item_split,
            op(ClientOpcode.GIFT): self.handle_gift_query,
            op(ClientOpcode.CHENG_JIU): self.handle_cheng_jiu,
            op(ClientOpcode.PAI_HANG): self.handle_pai_hang,
            op(ClientOpcode.WANG_LIST): self.handle_wang_list,
            op(ClientOpcode.CAN_JUAN_ACTION): self.handle_can_juan_action,
            op(ClientOpcode.HUO_DONG_PANEL): self.handle_huo_dong_panel,
            op(ClientOpcode.PVE_ACTION): self.handle_pve_action,
            op(ClientOpcode.PK_ACTION): self.handle_pk_action,
            op(ClientOpcode.CARD_ACTION): self.handle_card_action,
            op(ClientOpcode.BANGHUI): self.handle_banghui,
            op(ClientOpcode.STOP_AGGRO): self.handle_stop_aggro,
            op(ClientOpcode.COPY_ACTION): self.handle_copy_action,
            op(ClientOpcode.XIULIAN_ACTION): self.handle_xiulian_action,
            op(ClientOpcode.BAO_XIANG_ACTION): self.handle_bao_xiang_action,
            op(ClientOpcode.SECOND_LEVEL_PASSWORD): self.handle_second_level_password,
            op(ClientOpcode.ITEM_CHANGE): self.handle_item_change,
            op(ClientOpcode.AN_QI): self.handle_an_qi,
            op(ClientOpcode.HANG_ACTION): self.handle_hang_action,
            op(ClientOpcode.HUODONG_ACTION): self.handle_huodong_action,
            op(ClientOpcode.MOB_SKILL): self.handle_mob_skill,
            op(ClientOpcode.CZHUODONG): self.handle_czhuodong,
            op(ClientOpcode.MAP_FLAG_ACTION): self.handle_map_flag_action,
            op(ClientOpcode.XIUXING): self.handle_xiuxing,
            op(ClientOpcode.VIP): self.handle_vip,
            op(ClientOpcode.EXCHANGE_ACTION): self.handle_exchange_action,
            op(ClientOpcode.XIELUNYAN_ACTION): self.handle_xielunyan,
            op(ClientOpcode.BUFF_HECHENG): self.handle_buff_he_cheng,
            op(ClientOpcode.SPIRIT_ACTION): self.handle_spirit_action,
            op(ClientOpcode.WAR_PANEL_ACTION): self.handle_war_panel_action,
            op(ClientOpcode.WAR_WORLDCUP): self.handle_war_worldcup,
            op(ClientOpcode.WAR_3V3_PANEL_ACTION): self.handle_war_3v3_panel_action,
            op(ClientOpcode.WAR_3V3_FLAG_OCCUPATION): self.handle_war_3v3_flag_occupation,
            op(ClientOpcode.WAR_3V3_LEAVE): self.handle_war_3v3_leave,
            op(ClientOpcode.NINJA_3V3_ACTION): self.handle_ninja_3v3_action,
            op(ClientOpcode.ROU_QUAN): self.handle_rou_quan,
            op(ClientOpcode.LUN_HUI_YAN): self.handle_lun_hui_yan,
            op(ClientOpcode.JIE_YIN): self.handle_jie_yin,
            op(ClientOpcode.MUYE_BATTLE): self.handle_muye_battle,
            op(ClientOpcode.HUO_YUE): self.handle_huo_yue,
            op(ClientOpcode.LOCAL_PK_ACTION): self.handle_local_pk,
            op(ClientOpcode.WORLD_BOSS): self.handle_world_boss,
            op(ClientOpcode.HOKAGE_COLLECTION): self.handle_hokage_collection,
            op(ClientOpcode.CHANGE_NAMES): self.handle_change_name,
            op(ClientOpcode.LING): self.handle_ling_qi,
            op(ClientOpcode.RENJU): self.handle_renju,
            op(ClientOpcode.EDO_TENSEI_CONTROL): self.handle_edo_tensei_control,
            op(ClientOpcode.AUTO_SELL_CONFIG): self.handle_auto_sell_config,
            op(ClientOpcode.NEWS): self.handle_news,
            op(ClientOpcode.EFFECT_SWITCH): self.handle_effect_switch,
        }

    @property
    def character(self) -> CharacterState:
        """Return the persisted character for concise packet construction."""
        return self.store.state.character

    def run(self) -> None:
        """Read arbitrary TCP chunks and extract every complete AMF3 client object."""
        local_port = self.conn.getsockname()[1]
        print(
            f"[tcp:{local_port}] connected {self.address[0]}:{self.address[1]}",
            flush=True,
        )
        received_bytes = 0
        try:
            if self._async_outbound:
                self._start_runtime_thread()
                self.conn.settimeout(None)
                while True:
                    readable, _, _ = select.select(
                        (self.conn,), (), (), self.SOCKET_TICK_SECONDS
                    )
                    if not readable:
                        continue
                    chunk = self.conn.recv(65536)
                    if not chunk:
                        break
                    received_bytes += len(chunk)
                    self.receive_buffer.extend(chunk)
                    self._drain_receive_buffer()
            else:
                self.conn.settimeout(self.SOCKET_TICK_SECONDS)
                while True:
                    try:
                        chunk = self.conn.recv(65536)
                    except socket.timeout:
                        self._runtime_tick()
                        continue
                    if not chunk:
                        break
                    received_bytes += len(chunk)
                    self.receive_buffer.extend(chunk)
                    self._drain_receive_buffer()
                    self._runtime_tick()
        except (ConnectionError, OSError) as exc:
            print(f"[tcp] closed {self.address}: {exc}", flush=True)
        finally:
            self._runtime_stop.set()
            if self._runtime_thread is not None:
                self._runtime_thread.join(timeout=0.25)
            print(
                f"[tcp:{local_port}] disconnected {self.address[0]}:{self.address[1]} "
                f"received={received_bytes} pending={len(self.receive_buffer)} "
                f"account={self.account_name or '-'}",
                flush=True,
            )
            owns_persistence = True
            self._clear_shadow_clones()
            self._clear_monster_aggro_for_character()
            self.flying_raijin_mark = None
            if self.hub is not None:
                self._release_global_battle_items("disconnect")
                replacement = self.hub.release_monster_control(self)
                if replacement is not None:
                    replacement._send_alive_monster_controls()
                owns_persistence = self.hub.leave_world(self)
            if owns_persistence:
                # Instance monsters and objectives are deliberately transient, but a
                # character must never be persisted inside an orphaned copy map.
                if self.active_copy_id is not None:
                    self.character.map_id = self.active_copy_return_map_id or DEFAULT_MAP_ID
                    if self.active_copy_return_position is not None:
                        self.x, self.y = self.active_copy_return_position
                    self.copy_instance_id = 0
                elif self.active_hero_copy_id is not None:
                    self.character.map_id = self.active_hero_return_map_id or DEFAULT_MAP_ID
                    if self.active_hero_return_position is not None:
                        self.x, self.y = self.active_hero_return_position
                    self.copy_instance_id = 0
                if self.war_battle_return_map_id is not None:
                    self.character.map_id = self.war_battle_return_map_id
                    if self.war_battle_return_position is not None:
                        self.x, self.y = self.war_battle_return_position
                    self.copy_instance_id = 0
                    self.war_battle_active = False
                if self.chunin_return_map_id is not None:
                    self.character.map_id = self.chunin_return_map_id
                    if self.chunin_return_position is not None:
                        self.x, self.y = self.chunin_return_position
                    self.copy_instance_id = 0
                    self.chunin_active = False
                if self.scheduled_warfield_return_map_id is not None:
                    self.character.map_id = self.scheduled_warfield_return_map_id
                    if self.scheduled_warfield_return_position is not None:
                        self.x, self.y = self.scheduled_warfield_return_position
                    self._clear_scheduled_warfield_state()
                if self.arena_return_map_id is not None:
                    if self.arena_opponent is not None:
                        opponent = self.arena_opponent
                        progression = self.store.state.progression
                        report = {
                            "challenger": self.character.character_id,
                            "winnerId": opponent.character_id,
                            "winnerName": opponent.name,
                            "loserId": self.character.character_id,
                            "loserName": self.character.name,
                            "timeStamp": int(time.time()),
                            "timeIntv": max(0, int(time.monotonic() - self.arena_started_at)),
                            "resultPkLevel": progression.arena_rank,
                        }
                        progression.arena_win_streak = 0
                        progression.arena_cooldown_until = int(time.time()) + self.ARENA_COOLDOWN_SECONDS
                        progression.arena_reports.append(report)
                        progression.arena_reports = progression.arena_reports[-5:]
                    self.character.map_id = self.arena_return_map_id
                    if self.arena_return_position is not None:
                        self.x, self.y = self.arena_return_position
                    self.copy_instance_id = 0
                    self.arena_opponent = None
                    progression = self.store.state.progression
                    progression.arena_return_map_id = 0
                    progression.arena_return_x = 0
                    progression.arena_return_y = 0
                if self.entered_game:
                    self._begin_offline_biguan_period()
                self.store.flush_background_writes()
                with self.store.lock:
                    self.character.x = self.x
                    self.character.y = self.y
                    self.store.save()
                if self.account_id:
                    self.accounts.update_character_summary(
                        self.character.character_id,
                        name=self.character.name,
                        job=self.character.job,
                        gender=self.character.gender,
                        face=self._current_character_face(),
                        hair=self.character.hair,
                        level=self.character.level,
                        mapId=self.character.map_id,
                        line=self.line_id,
                    )
            self._transport_closed = True
            self._outbound_stop.set()
            try:
                self._outbound_queue.put_nowait(None)
            except queue.Full:
                pass
            if self._outbound_sender is not None:
                self._outbound_sender.join(timeout=0.25)
            try:
                self.conn.close()
            except OSError:
                pass

    def _run_runtime_loop(self) -> None:
        """Keep the existing cadence while leaving recv/dispatch immediately available."""
        while not self._runtime_stop.is_set():
            if self._runtime_stop.wait(self.SOCKET_TICK_SECONDS):
                return
            try:
                self._runtime_tick()
            except (ConnectionError, OSError):
                return
            except Exception as exc:
                print(
                    f"[runtime-thread] dropped maintenance error "
                    f"account={self.account_name or '-'}: {exc}",
                    flush=True,
                )

    def _enqueue_outbound_locked(self, frame: bytes) -> bool:
        """Queue one ordered frame without blocking gameplay handlers on TCP back-pressure."""
        if self._transport_closed:
            return False
        if not self._async_outbound:
            try:
                self.conn.sendall(frame)
                return True
            except (ConnectionError, OSError):
                self._transport_closed = True
                return False
        try:
            self._outbound_queue.put_nowait(frame)
            return True
        except queue.Full:
            self._transport_closed = True
            self._outbound_stop.set()
            try:
                self.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            print(
                f"[tcp] outbound queue overflow account={self.account_name or '-'}",
                flush=True,
            )
            return False

    def _run_outbound_sender(self) -> None:
        """Drain ordered frames on the only thread allowed to block in sendall()."""
        while not self._outbound_stop.is_set():
            try:
                frame = self._outbound_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if frame is None:
                return
            try:
                self.conn.sendall(frame)
            except (ConnectionError, OSError):
                self._transport_closed = True
                self._outbound_stop.set()
                try:
                    self.conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    def _prefixed_payload_length(self) -> int | None:
        """Recognize an optional sane client-side length prefix without guessing on AMF3."""
        if len(self.receive_buffer) < 4:
            return None
        payload_length = int.from_bytes(self.receive_buffer[:4], "big")
        if 0 < payload_length <= MAX_CLIENT_PACKET_SIZE:
            return payload_length
        return None

    def _parse_and_handle(self, packet: bytes) -> None:
        """Parse one already-framed packet while keeping malformed input non-fatal."""
        # The original client's two-byte sequence eventually exceeds 255, so the
        # packet no longer begins with zero. Once a connection has selected the
        # native protocol, keep that framing for its whole lifetime instead of
        # re-detecting every high-frequency movement packet as AMF3.
        if self.wire_mode == "original" or self._looks_like_original_packet(packet):
            self.wire_mode = "original"
            self._handle_original_packet(packet)
            return
        try:
            self.wire_mode = "amf3"
            opcode, read_str, consumed = parse_client_packet(packet)
            if consumed != len(packet):
                print(f"[recv] ignored {len(packet) - consumed} framed trailing bytes", flush=True)
            self._dispatch(opcode, read_str)
        except (TypeError, ValueError) as exc:
            print(f"[recv] ignored malformed packet: {exc}", flush=True)

    def _apply_native_advertise_host(self, account: dict[str, Any]) -> None:
        """Apply the public IPv4 bound to this native browser launch token."""
        advertise_host = str(account.get("_nativeAdvertiseHost") or "").strip()
        try:
            socket.inet_aton(advertise_host)
        except OSError:
            return
        self.lan_ip = advertise_host

    def _handle_original_login_password(self, payload: bytes) -> None:
        """Bind URL-login credentials to the existing persistent account service."""
        try:
            reader = OriginalPacketReader(payload)
            mode = reader.byte()
            if mode == 2:
                values = reader.object_buffer()
                if not isinstance(values, dict):
                    raise ValueError("missing URL login object")
                username = str(
                    values.get("userName") or values.get("username") or ""
                ).strip()
                password = str(values.get("password") or "")
                requested_line = self._safe_int(
                    values.get("line") or values.get("channelId") or 1,
                    1,
                )
            elif mode == 1:
                username = reader.utf().strip()
                password = reader.utf()
                requested_line = 1
                if reader.remaining >= 4:
                    reader.integer()  # authored server id
            else:
                raise ValueError(f"unsupported original login mode {mode}")
        except (TypeError, ValueError):
            self.send_original_packet(ServerOpcode.LOGIN_STATUS, b"\x0c")
            return

        account = self.accounts.authenticate_game_login(username, password)
        self.native_flash_direct = (
            self.native_flash_direct or password.startswith("launch:")
        )
        if account is None:
            if password.startswith("launch:"):
                self.send_original_packet(ServerOpcode.LOGIN_STATUS, b"\x04")
                return
            try:
                public = self.accounts.register(username, password)
            except ValueError:
                self.send_original_packet(ServerOpcode.LOGIN_STATUS, b"\x04")
                return
            account = self.accounts.account_by_id(int(public["id"]))
        if account is None:
            self.send_original_packet(ServerOpcode.LOGIN_STATUS, b"\x04")
            return

        self._apply_native_advertise_host(account)

        self.account_id = int(account["id"])
        self.account_name = str(account["username"])
        self.line_id = max(1, min(PUBLIC_LINE_COUNT, requested_line))
        characters = list(account.get("characters", []))
        if not characters:
            if getattr(self, "native_character_creation", False):
                self.sent_bootstrap = True
                self.send_original_packet(ServerOpcode.LOGIN_STATUS, b"\x00")
                return
            base_name = username[:12]
            candidate = base_name
            if self.accounts.character_name_exists(candidate):
                suffix = str(self.account_id)
                candidate = f"{base_name[:12 - len(suffix)]}{suffix}"
            try:
                character = self.accounts.create_character(
                    account,
                    candidate,
                    job=self.character.job,
                    gender=self.character.gender,
                    face=self._current_character_face(),
                    hair=self.character.hair,
                )
            except ValueError:
                character = self.accounts.create_character(
                    account,
                    self._next_generated_character_name(),
                    job=self.character.job,
                    gender=self.character.gender,
                    face=self._current_character_face(),
                    hair=self.character.hair,
                )
        else:
            character = characters[0]
        self._bind_character(character)
        self.sent_bootstrap = True
        self.send_original_packet(ServerOpcode.LOGIN_STATUS, b"\x00")
        self.send_original_server_ip()

    def _handle_original_player_logged_in(self, payload: bytes) -> None:
        """Consume the original channel ticket and bind the selected character."""
        character_id = (
            struct.unpack_from("<i", payload)[0]
            if len(payload) >= 4
            else self.selected_character_id
        )
        if self.hub is not None:
            ticket = self.hub.consume_channel_ticket(character_id)
            if ticket is not None:
                owner = self.accounts.character_owner(ticket.character_id)
                if owner is None:
                    self.kick("Character does not exist; please log in again.")
                    return
                self.account_id = ticket.account_id
                self.account_name = str(owner[0]["username"])
                self.line_id = ticket.line_id
                self.native_flash_direct = ticket.native_flash_direct
                if ticket.advertise_host:
                    self.lan_ip = ticket.advertise_host
                self._bind_character(owner[1])
            elif character_id not in (0, self.character.character_id):
                self.kick("Login ticket expired; please log in again.")
                return
        print(
            f"[original] channel login accepted "
            f"{self.account_name or 'legacy'}:{self.character.name}",
            flush=True,
        )
        self.enter_original_game()

    def send_original_server_ip(self) -> None:
        """Return the isolated channel endpoint in the original binary structure."""
        channel_port = CHANNEL_PORT if self.native_flash_direct else SERVER_PORT
        if self.hub is not None and self.account_id:
            self.hub.issue_channel_ticket(
                self.account_id,
                self.character.character_id,
                self.line_id,
                self.native_flash_direct,
                self.lan_ip,
            )
        # Ruffle reaches the game socket through the local WebSocket proxy.  A
        # wildcard bind address is not a routable endpoint and leaves the
        # client stuck after LOGIN_STATUS succeeds.  Native Flash keeps the
        # launch-specific public/LAN address recorded by the HTTP ticket.
        advertised_ip = self.lan_ip if self.native_flash_direct else "127.0.0.1"
        try:
            address = socket.inet_aton(advertised_ip)
        except OSError:
            address = socket.inet_aton("127.0.0.1")
        payload = b"".join(
            (
                address,
                struct.pack("<H", channel_port),
                struct.pack("<i", self.character.character_id),
                struct.pack("<i", 1),
                struct.pack("<i", int(time.time())),
            )
        )
        self.send_original_packet(ServerOpcode.SERVER_IP, payload)

    @staticmethod
    def _original_utf(value: str) -> bytes:
        """Encode the little-endian UTF field used by the original ByteArray client."""
        encoded = value.encode("utf-8")
        if len(encoded) > 0xFFFF:
            raise ValueError("Original protocol UTF field is too large")
        return struct.pack("<H", len(encoded)) + encoded

    def _original_character_stats_payload(self) -> bytes:
        """Serialize CharacterStats in BinaryProtocol.WriteStats field order."""
        character = self.character
        ushort = lambda value: max(0, min(0xFFFF, int(value)))
        base_max_hp = max(
            1,
            self._current_max_hp()
            - self._equipped_attribute_bonus(EquipmentAttribute.MAX_HP),
        )
        base_max_mp = max(
            1,
            self._current_max_mp()
            - self._equipped_attribute_bonus(EquipmentAttribute.MAX_MP),
        )
        return b"".join(
            (
                struct.pack("<i", character.character_id),
                self._original_utf(character.name),
                struct.pack("<BBiiB", character.gender, character.skin_color,
                            self._current_character_face(), character.hair, character.level),
                struct.pack(
                    "<9H",
                    ushort(character.job),
                    ushort(character.ap_atk),
                    ushort(character.ap_def),
                    ushort(character.ap_dex),
                    ushort(character.ap_phy),
                    ushort(character.hp),
                    ushort(base_max_hp),
                    ushort(character.mp),
                    ushort(base_max_mp),
                ),
                struct.pack("<2HdH", ushort(character.remaining_ap),
                            ushort(character.remaining_sp), float(character.exp),
                            ushort(character.fame)),
                struct.pack("<ihhibiiii", character.map_id, 0, 0, character.zq,
                            int(self._has_active_vip()), character.shengwang, character.crime,
                            character.char_type, self._current_ling_face()),
            )
        )

    def _original_update_stats_payload(self) -> bytes:
        """Serialize bootstrap stat rows consumed by CocoStatItemList.decode2."""
        character = self.character
        combat = self._client_base_combat_stats()
        integer_stats = (
            (4, character.level),
            (5, character.job),
            (6, character.hp),
            (7, character.mp),
            (9, character.ap_atk),
            (10, character.ap_def),
            (11, character.ap_dex),
            (12, character.ap_phy),
            (13, combat[StatType.MAX_HP]),
            (14, combat[StatType.MAX_MP]),
            (16, combat[StatType.ATTACK]),
            (17, combat[StatType.DEFENCE]),
            (18, combat[StatType.CRITICAL]),
            (19, combat[StatType.EVASION]),
            (20, combat[StatType.ATTACK_SPEED]),
            (21, combat[StatType.WALK_SPEED]),
            (23, character.remaining_ap),
            (24, character.remaining_sp),
        )
        rows = b"".join(struct.pack("<Bi", stat_type, value) for stat_type, value in integer_stats)
        rows += struct.pack("<Bd", 25, float(character.exp))
        rows += struct.pack("<BiBi", 26, character.fame, 27, self.store.state.money)
        rows += struct.pack(
            "<BiBi",
            39,
            combat[StatType.ADD_JOB_SKILL_LEVEL],
            40,
            combat[StatType.ADD_WORLD_SKILL_LEVEL],
        )
        return struct.pack("<H", 23) + rows

    def _original_character_full_info_payload(self) -> bytes:
        """Serialize CharacterFullInfo.decode for the unpacked desktop client."""
        progression = self.store.state.progression
        special_items = self._original_special_equipment_lists()
        equipped = [
            item
            for item in sorted(
                self.store.state.inventory.values(),
                key=lambda value: value.slot,
            )
            if item.slot < 0
            and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
            and self._inventory_item_section(item) not in {"ShenQi", "HunJie", "LingQi", "RenJu"}
        ]
        achievement_points = sum(
            definition.point for definition in self._gained_achievement_definitions()
        )
        mai_list_id = self._current_mai_list_id()
        role_catalog = tuple(GAME_DATA_CATALOG.permanent_transform_card_ids)
        pet_catalog = tuple(GAME_DATA_CATALOG.permanent_pet_transform_card_ids)
        role_catalog_ids = set(role_catalog)
        pet_catalog_ids = set(pet_catalog)
        collected_ids = set(self.store.state.transform_card_collection)
        role_collected = sorted(
            int(value)
            for value in collected_ids
            if value in role_catalog_ids
        )
        pet_collected = sorted(
            int(value)
            for value in collected_ids
            if value in pet_catalog_ids
        )
        pets = sorted(self.store.state.pets.values(), key=lambda value: value.unique_id)
        spirits = sorted(progression.spirit_items, key=lambda value: value.slot)
        anqi_stage = max(1, progression.stages.get("手里剑", 1))
        anqi_level = min(4, max(1, progression.stages.get("手里剑:等级", 1)))
        anqi_master = max(0, progression.stage_progress.get("手里剑", 0))
        rouquan_stage = max(1, progression.stages.get("柔拳", 1))
        rouquan_progress = max(0, progression.stage_progress.get("柔拳", 0))
        lunhui_stage = max(1, progression.stages.get("轮眼", 1))
        lunhui_progress = max(0, progression.stage_progress.get("轮眼", 0))
        jieyin_stage = max(1, progression.stages.get("结印", 1))
        jieyin_progress = max(0, progression.stage_progress.get("结印", 0))
        body = bytearray()
        body.extend(struct.pack("<i", self.character.character_id))
        body.extend(self._original_utf(self.character.name))
        body.extend(
            struct.pack(
                "<ih",
                self.character.level,
                self.character.job,
            )
        )
        body.extend(struct.pack("<i", self._current_character_face()))
        body.extend(
            self._original_utf(self._current_family_name())
        )
        body.extend(
            self._original_utf(
                self.store.state.progression.active_achievement_title or ""
            )
        )
        body.extend(
            struct.pack(
                "<ii dd 16i",
                self.character.shengwang,
                self.character.crime,
                float(self.character.exp),
                float(self._experience_required_for_level(self.character.level)),
                self.character.zq,
                10,
                self.character.hp,
                self._current_max_hp(),
                self.character.mp,
                self._current_max_mp(),
                self._current_attack(),
                self._current_defence(),
                self._current_critical(),
                self._current_evasion(),
                self._current_attack_speed(),
                self._current_walk_speed(),
                max(
                    (skill.level for skill in self.store.state.skills.values()),
                    default=0,
                ),
                mai_list_id,
                self._mai_completed_gate_count(mai_list_id),
                achievement_points,
            )
        )
        body.extend(self._original_item_list_payload(equipped))
        body.extend(self._original_item_list_payload(special_items["ShenQi"]))
        body.extend(self._original_item_list_payload(special_items["HunJie"]))
        body.extend(struct.pack("<H", len(pets)))
        for pet in pets:
            body.extend(self._original_pet_payload(pet))
        body.extend(self._original_item_list_payload(special_items["LingQi"]))
        body.extend(
            struct.pack(
                "<4i",
                anqi_stage,
                anqi_level,
                anqi_master,
                self._growth_attribute_bonuses()[CultivationAttribute.ANQI_TRIGGER],
            )
        )
        body.extend(struct.pack("<H", len(spirits)))
        for spirit in spirits:
            body.extend(
                struct.pack(
                    "<5i",
                    spirit.slot,
                    spirit.item_id,
                    spirit.color,
                    spirit.experience,
                    spirit.level,
                )
            )
        body.extend(
            struct.pack(
                "<4iH5i",
                rouquan_stage,
                rouquan_progress,
                lunhui_stage,
                lunhui_progress,
                0,
                jieyin_stage,
                jieyin_progress,
                0,
                0,
                0,
            )
        )
        for values in (role_catalog, pet_catalog, role_collected, pet_collected):
            body.extend(struct.pack("<i", len(values)))
            for value in values:
                body.extend(struct.pack("<i", int(value)))
        return bytes(body)

    def _original_character_simple_info_payload(self) -> bytes:
        """Serialize CharacterSimpleInfo.decode with the target's visible equipment."""
        special_items = self._original_special_equipment_lists()
        equipped = [
            item
            for item in sorted(
                self.store.state.inventory.values(),
                key=lambda value: value.slot,
            )
            if item.slot < 0
            and GAME_DATA_CATALOG.is_equipment_item(item.item_id)
            and self._inventory_item_section(item) not in {"ShenQi", "HunJie", "LingQi", "RenJu"}
        ]
        active_pet = next(
            (
                pet
                for pet in self.store.state.pets.values()
                if pet.position != op(PetPosition.BAG)
            ),
            None,
        )
        return b"".join(
            (
                struct.pack(
                    "<4i",
                    self.character.character_id,
                    self._current_character_face(),
                    0,
                    0,
                ),
                self._original_item_list_payload(equipped),
                self._original_item_list_payload(special_items["ShenQi"]),
                self._original_item_list_payload(special_items["HunJie"]),
                struct.pack("<i", active_pet.item_id if active_pet is not None else 0),
                self._original_item_list_payload(special_items["LingQi"]),
                self._original_item_list_payload(special_items["RenJu"]),
            )
        )

    _flower_experience = staticmethod(flower_experience)

    def _original_spawn_player_payload(self) -> bytes:
        """Serialize SpawnPlayerInfo so original clients can see live peers."""
        progression = self.store.state.progression
        mai_list_id = self._current_mai_list_id()
        movement_flag, movement_action = self._foreign_spawn_movement_state()
        # SpawnPlayerInfo stores the packed movement status (action + facing)
        # before the bit flags.  The legacy adapter used to write these two
        # values in the opposite order, so a normal stand action (1) was read
        # as Flags.climbing by the client.
        movement_status = self._movement_status(
            movement_action,
            1 if self.direction else 0,
        )
        body = bytearray(struct.pack("<i", self.character.character_id))
        body.extend(self._original_utf(self.character.name))
        body.extend(struct.pack("<H", self.character.job & 0xFFFF))
        body.extend(
            struct.pack(
                "<BBiBi",
                self.character.gender & 0xFF,
                self.character.skin_color & 0xFF,
                self._current_character_face(),
                mai_list_id & 0xFF,
                self._mai_completed_gate_count(mai_list_id),
            )
        )
        body.extend(self._original_equipped_look_payload())
        body.extend(struct.pack("<H", 0))  # masked equipment
        body.extend(struct.pack("<i", self._current_ling_face()))
        body.extend(struct.pack("<i", 0))  # CharacterLook.lingQiColor
        body.extend(
            struct.pack(
                "<iihhBHi4i",
                0,
                self.character.foothold,
                max(-32768, min(32767, self.x)),
                max(-32768, min(32767, self.y)),
                movement_status,
                movement_flag,
                self.healing_partner_id,
                self.character.level,
                self.character.shengwang,
                self.character.crime,
                0,
            )
        )
        body.extend(
            self._original_utf(self._current_family_name())
        )
        body.extend(
            self._original_utf(
                self.store.state.progression.active_achievement_title or ""
            )
        )
        ranking_titles = self._ranking_title_ids()
        body.extend(struct.pack("<i", len(ranking_titles)))
        for title_id in ranking_titles:
            body.extend(struct.pack("<i", title_id))
        visible_lianzhan_stage = (
            max(0, min(8, self.lianzhan_stage))
            if self.lianzhan_buff_expires_at > time.monotonic()
            else 0
        )
        body.extend(
            struct.pack(
                "<3i",
                max(
                    (skill.level for skill in self.store.state.skills.values()),
                    default=0,
                ),
                visible_lianzhan_stage,
                self.character.char_type,
            )
        )
        return bytes(body)

    def _original_shadow_clone_spawn_payload(
        self,
        clone: ShadowCloneState,
    ) -> bytes:
        """Serialize a transient clone without registering it as an account."""
        progression = self.store.state.progression
        mai_list_id = self._current_mai_list_id()
        body = bytearray(struct.pack("<i", clone.actor_id))
        body.extend(self._original_utf(self.character.name))
        body.extend(struct.pack("<H", self.character.job & 0xFFFF))
        body.extend(
            struct.pack(
                "<BBiBi",
                self.character.gender & 0xFF,
                self.character.skin_color & 0xFF,
                self._current_character_face(),
                mai_list_id & 0xFF,
                self._mai_completed_gate_count(mai_list_id),
            )
        )
        body.extend(self._original_equipped_look_payload())
        body.extend(struct.pack("<H", 0))
        body.extend(struct.pack("<i", self._current_ling_face()))
        body.extend(struct.pack("<i", 0))  # CharacterLook.lingQiColor
        body.extend(
            struct.pack(
                "<iihhBHi4i",
                0,
                clone.foothold,
                max(-32768, min(32767, clone.x)),
                max(-32768, min(32767, clone.y)),
                self._movement_status(
                    PLAYER_MOVEMENT_ACTION_STAND,
                    0 if clone.facing_right else 1,
                ),
                PLAYER_MOVEMENT_FLAG_GROUNDED,
                0,
                self.character.level,
                self.character.shengwang,
                self.character.crime,
                self._account_family_id(),
            )
        )
        body.extend(self._original_utf(self._current_family_name()))
        body.extend(self._original_utf(progression.active_achievement_title or ""))
        ranking_titles = self._ranking_title_ids()
        body.extend(struct.pack("<i", len(ranking_titles)))
        for title_id in ranking_titles:
            body.extend(struct.pack("<i", title_id))
        visible_lianzhan_stage = (
            max(0, min(8, self.lianzhan_stage))
            if self.lianzhan_buff_expires_at > time.monotonic()
            else 0
        )
        body.extend(
            struct.pack(
                "<3i",
                max(
                    (skill.level for skill in self.store.state.skills.values()),
                    default=0,
                ),
                visible_lianzhan_stage,
                SHADOW_CLONE_CHARACTER_TYPE,
            )
        )
        return bytes(body)

    def _finish_game_bootstrap(self) -> None:
        """Initialize every gameplay system shared by formal and native clients."""
        self._begin_online_biguan_period()
        self._refresh_online_reward_week()
        self._refresh_achievement_completion_notices(notify=False)
        self.handle_cash_money("")
        self._send_char_config()
        self._send_friend_list()
        if self.account_id:
            self._send_tutor_relation_list()
            self._send_tutor_data_self()
            tutor_account = self.accounts.account_by_id(self.account_id)
            if (
                tutor_account is not None
                and TUTOR_STUDENT_MIN_LEVEL
                <= self.character.level
                < TUTOR_LEVEL
                and not int(tutor_account.get("tutorAccountId", 0))
            ):
                self._send_tutor_recommendations(want_tutors=True)
            elif (
                tutor_account is not None
                and self.character.level >= TUTOR_LEVEL
                and len(
                    {
                        int(value)
                        for value in tutor_account.get("studentAccountIds", [])
                    }
                )
                < TUTOR_MAX_STUDENTS
            ):
                self._send_tutor_recommendations(want_tutors=False)
        self._send_pending_social()
        self._send_pending_money_sell_reports()
        self.pending_social_replay_at = time.monotonic() + 2.0
        self._send_pet_list()
        self._send_active_pets()
        self._send_cultivation_states()
        self._send_xiuxing_bootstrap()
        self._send_lianzhan_count()
        self._send_lianzhan_stage()
        self._send_shenqi_status()
        self._send_huodong_countdowns()
        self._send_czhuodong_bootstrap()
        self._send_vip_status()
        self._send_first_login_gift_status()
        self._send_everyday_gift_status()
        self._send_activity_panel()
        self._send_active_item_effects()
        self._send_auto_consume_effects()
        self._send_active_skill_buffs()
        self._send_active_skill_cooldowns()
        self._send_spirit_panel_state()
        self._send_pve_status()
        self.send_text(
            f"{op(ServerOpcode.OPEN_PVP_ACTION)}:2:"
            f"{self.character.character_id}:{self.pvp_mode}"
        )
        self._send_system_activity_buffs(force=True)
        self.pending_persistent_status_replay_at = time.monotonic() + 1.25
        self._resume_pending_mai_explosion()
        self._refresh_weather(force=True)
        self._schedule_weather_refresh()
        newly_started_quests = self._start_automatic_original_quests()
        self._send_original_quest_lists()
        if self.wire_mode == "original":
            self.pending_quest_list_replay_at = time.monotonic() + 1.5
            self.pending_quest_list_replay_attempts = (
                self.QUEST_LIST_BOOTSTRAP_REPLAY_ATTEMPTS
            )
        quest_notifications = list(newly_started_quests)
        escort = self.store.state.original_quests.get(8100)
        if (
            self.wire_mode == "original"
            and escort is not None
            and QuestState(escort.state)
            in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
            and 8100 not in quest_notifications
        ):
            # Started-list bootstrap reconstructs the task tracker, but Nya only
            # calls HuSongQuestManager.startHuSongNow from the native start event.
            # Replay it after the list is ready so reconnect restores both escort icons.
            quest_notifications.append(8100)
        if self.wire_mode == "original" and quest_notifications:
            # Nya starts navigation immediately when this notification arrives.
            # Let its asynchronous map construction finish first so the route is
            # not canceled by the same bootstrap that created it.
            self.pending_quest_notifications = quest_notifications
            self.pending_quest_notifications_at = time.monotonic() + 1.5
        else:
            for quest_id in newly_started_quests:
                self._send_original_quest_started_notification(quest_id)
        self._send_npc_quest_status()
        account_family_id = 0
        if self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            account_family_id = int(account.get("familyId", 0)) if account else 0
        if self.store.state.progression.family_joined or account_family_id:
            self._send_family_info()
            family = self._current_family()
            if family is None and self.store.state.progression.family_joined:
                family = {
                    "flagName": self.store.state.progression.family_flag_name,
                    "flagLevel": self.store.state.progression.family_flag_level,
                    "flagStyle": self.store.state.progression.family_flag_style,
                }
            if family is not None:
                self.send_text(
                    f"{op(ServerOpcode.BANGHUI)}:4:{family.get('flagName', '-')}:"
                    f"{family.get('flagLevel', 1)}:{self._family_display_flag_style(family)}"
                )
        if self._is_dead():
            self._send_player_dead_box()
        if self.hub is not None:
            self.hub.enter_world(self)
            self.pending_peer_snapshot_at = time.monotonic() + 1.0
        self._send_family_flag_identity()
        welcome = EDITOR_RUNTIME.text("welcome", WELCOME_ANNOUNCEMENT_DEFAULT)
        if welcome:
            self._send_scrolled_announcement(welcome)
            self.next_welcome_announcement_at = (
                time.monotonic() + self._welcome_announcement_repeat_seconds()
            )
        self._send_active_gm_event_statuses()
        self._trigger_editor_events("登录")
        if self.line_id == 3:
            self.send_text(f"{op(ServerOpcode.MUYE_BATTLE)}:0:0:{30 * 60}")
            _, _, local_pk_remaining = self._local_pk_window()
            if (
                local_pk_remaining > 0
                and self.character.level
                >= self._safe_int(
                    GAME_DATA_CATALOG.local_pk_common().get("reqLevel"),
                    45,
                )
            ):
                self.send_text(
                    f"{op(ServerOpcode.LOCAL_PK_ACTION)}:6:{local_pk_remaining}"
                )

    def enter_original_game(self) -> None:
        """Bootstrap the native client with the same persisted state as the formal client."""
        if self.entered_game:
            return
        self._sync_bond_ring_equipment()
        self.entered_game = True
        self._reset_client_skill_replay_guard()
        if self.hub is not None and self.account_id:
            self._send_server_list()
        self._send_channel_availability()
        # DataCenter.equippedItems starts as null in the unpacked MainLib. Supply
        # the isolated save's real equipment before WARP_CHAR_INFO calculates stats.
        inventory = sorted(self.store.state.inventory.values(), key=lambda item: item.slot)
        equipped = [
            item
            for item in inventory
            if item.slot < 0
            and self._inventory_item_section(item)
            not in {"ShenQi", "HunJie", "LingQi", "RenJu"}
            and item.item_id // 10_000 != 131
        ]
        bag = [item for item in inventory if item.slot > 0]
        self.send_original_packet(
            ServerOpcode.EQUIPPED_INFO,
            self._original_item_list_payload(equipped),
        )
        self._send_effect_switch_state(1, confirm=True)
        self._send_effect_switch_state(2, confirm=True)
        self.send_original_packet(ServerOpcode.WARP_CHAR_INFO, self._original_warp_char_info_payload())
        self.send_original_packet(ServerOpcode.BAG_INFO, self._original_item_list_payload(bag))
        self.send_original_packet(ServerOpcode.WARP_TO_MAP, self._original_warp_to_map_payload())
        if self.hub is not None:
            self.hub.bind_world_state(self)
        self._sync_scheduled_events(publish=False)
        self._send_current_map_objects()
        self._restore_tower_session_after_reconnect()
        self._send_wave_memorial_corpses()
        self._send_current_map_rank()
        self._send_ranking_title_update()
        self._send_local_flag_spawn()
        # Restore the persisted escort panel on reconnect.  The Nya client
        # only renders its escort marker after receiving MIXIN action 1; quest
        # lists alone do not recreate that panel state.
        if self.wire_mode == "original":
            self._send_mixin_state()
        self.send_original_packet(ServerOpcode.UPDATE_STATS, self._original_update_stats_payload())
        self._refresh_skill_gem_levels()
        self._finish_game_bootstrap()
        print(
            f"[original] entered {self.character.map_id} at ({self.x}, {self.y})",
            flush=True,
        )

    def _dispatch(self, opcode: int | None, read_str: str) -> None:
        """Route one decoded operation through the opcode-to-method mapping."""
        _trace_packet("recv", f"opcode={opcode} readStr={read_str[:120]!r}")
        # Gameplay input must never wait behind the full world/quest/activity
        # tick. The socket loop runs one consolidated tick after draining every
        # packet already received, and its timeout keeps idle worlds advancing.
        handler = self.handlers.get(opcode or -1)
        if handler is not None:
            handler(read_str)
            return
        if not self.sent_bootstrap and not self.entered_game:
            self.send_login_bootstrap()
            return
        log_unhandled_opcode(self.address, opcode, read_str)

    def _handle_hello(self, _: str) -> None:
        """Return the fixed client version accepted by the local SWF."""
        self.send_json({"jylx": ServerOpcode.HELLO, "version": CLIENT_VERSION})

    def _handle_login(self, read_str: str) -> None:
        """Validate the page-supplied account and bind its selected character."""
        credentials = self._login_credentials(read_str)
        if credentials is None:
            self.send_json({"jylx": ServerOpcode.LOGIN_STATUS, "loginStatus": 12})
            return
        username, password, requested_character_id, requested_line = credentials
        account = self.accounts.authenticate_game_login(username, password)
        if account is None:
            self.send_json({"jylx": ServerOpcode.LOGIN_STATUS, "loginStatus": 4})
            return
        self._apply_native_advertise_host(account)
        characters = list(account.get("characters", []))
        character = next(
            (
                value
                for value in characters
                if int(value.get("id", 0)) == requested_character_id
            ),
            characters[0] if characters else None,
        )
        self.account_id = int(account["id"])
        self.account_name = str(account["username"])
        self.line_id = max(1, min(PUBLIC_LINE_COUNT, requested_line))
        if character is None:
            self.sent_bootstrap = True
            self.send_json({"jylx": ServerOpcode.LOGIN_STATUS, "loginStatus": 0})
            self._send_server_list()
            self.send_character_list()
            return
        self._bind_character(character)
        self.send_login_bootstrap()

    def _handle_character_list(self, _: str) -> None:
        """Return the one persisted character."""
        self.send_character_list()

    def _handle_character_select(self, read_str: str) -> None:
        """Select the account's sole character; arbitrary role switching is disabled."""
        account = self.accounts.account_by_id(self.account_id) if self.account_id else None
        characters = list(account.get("characters", [])) if account is not None else []
        if characters:
            self._bind_character(characters[0])
        self.send_server_ip()

    def _handle_create_character(self, read_str: str) -> None:
        """Create the sole character selected in the game's native job-selection UI."""
        if not self.account_id:
            return
        payload = self._strip_timestamp(read_str).strip()
        if payload.startswith(f"{op(ClientOpcode.CREATE_CHAR)}:"):
            payload = payload.split(":", 1)[1]
        try:
            values = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            values = {"name": payload}
        if not isinstance(values, dict):
            return
        name = str(values.get("name") or "").strip()
        account = self.accounts.account_by_id(self.account_id)
        if account is None or not name:
            return
        try:
            character = self.accounts.create_character(
                account,
                name,
                self._safe_int(values.get("job"), 300),
                self._safe_int(values.get("gender"), 0),
                self._safe_int(values.get("face"), 0),
                self._safe_int(values.get("hair"), 0),
            )
        except ValueError as exc:
            self._send_system_chat(str(exc))
            return
        self._bind_character(character)
        payload = self.character.to_charlist_dict()
        # 点券（原版 `CharacterWarpInfo.cash_bind` → `DataCenter.bandMoney`，见下）
        payload["cashBind"] = self.store.state.coupon_money
        payload["jylx"] = ServerOpcode.ADD_NEW_CHAR_ENTRY
        payload["charInfo"] = dict(payload)
        payload["maxChars"] = 1
        self.send_json(payload)

    def _next_generated_character_name(self) -> str:
        """Rotate through the full name pool while avoiding visible duplicates."""
        surname_count = len(self.RANDOM_NAME_SURNAMES)
        given_count = len(self.RANDOM_NAME_GIVEN_NAMES)
        pool_size = surname_count * given_count
        for _ in range(pool_size):
            index = self._generated_name_cursor % pool_size
            self._generated_name_cursor += 1
            surname = self.RANDOM_NAME_SURNAMES[index // given_count]
            given_name = self.RANDOM_NAME_GIVEN_NAMES[index % given_count]
            candidate = surname + given_name
            if (
                candidate != self._last_generated_character_name
                and not self.accounts.character_name_exists(candidate)
            ):
                self._last_generated_character_name = candidate
                return candidate
        # The authored pool is deliberately large, but keep the button usable
        # even if a long-running server eventually consumes every combination.
        suffix = max(1, self._generated_name_cursor - pool_size)
        while True:
            candidate = f"木叶忍者{self.account_id}{suffix}"
            suffix += 1
            if not self.accounts.character_name_exists(candidate):
                self._generated_name_cursor = pool_size + suffix
                self._last_generated_character_name = candidate
                return candidate

    def _handle_generate_character_name(self, _: str) -> None:
        """Supply a new unique name on every native random-button request."""
        if not self.account_id:
            return
        self.send_json(
            {
                "jylx": ServerOpcode.GENERATED_CHAR_NAME,
                "charName": self._next_generated_character_name(),
            }
        )

    def _handle_player_logged_in(self, read_str: str) -> None:
        """Consume the login ticket, bind the save, and enter its multiplayer line."""
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_LOGGEDIN)
        character_id = self._safe_int(fields[0], self.selected_character_id) if fields else 0
        if self.hub is not None:
            ticket = self.hub.consume_channel_ticket(character_id)
            if ticket is None:
                self.kick("登录凭据已过期，请重新登录。")
                return
            owner = self.accounts.character_owner(ticket.character_id)
            if owner is None:
                self.kick("角色不存在，请重新登录。")
                return
            self.account_id = ticket.account_id
            self.account_name = str(owner[0]["username"])
            self.line_id = ticket.line_id
            if ticket.advertise_host:
                self.lan_ip = ticket.advertise_host
            self._bind_character(owner[1])
        self.enter_game()

    def _login_credentials(self, read_str: str) -> tuple[str, str, int, int] | None:
        """Decode the JSON emitted by LoginProcessor.loginFromUrl()."""
        payload = self._strip_timestamp(read_str).strip()
        if payload.startswith(f"{op(ClientOpcode.LOGIN_PASSWORD)}:"):
            payload = payload.split(":", 1)[1]
        object_start = payload.find("{")
        if object_start >= 0:
            payload = payload[object_start:]
        try:
            values = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(values, dict):
            return None
        username = str(values.get("userName") or values.get("username") or "").strip()
        password = str(values.get("password") or "")
        character_id = self._safe_int(
            values.get("characterId") or values.get("charId") or 0,
            0,
        )
        line_id = self._safe_int(values.get("line") or values.get("channelId") or 1, 1)
        return username, password, character_id, line_id

    def _bind_character(self, character: dict[str, Any]) -> None:
        """Switch this socket to one account-owned save without mutating other characters."""
        save_path = self.accounts.character_path(character)
        existed = save_path.is_file()
        self.store = (
            self.hub.character_store(save_path)
            if self.hub is not None
            else SinglePlayerStore(save_path)
        )
        saved_character = self.store.state.character
        account_character_id = int(character.get("id", 0) or 0)
        if account_character_id and saved_character.character_id != account_character_id:
            # A legacy/default save can exist at an account-owned path after an
            # interrupted migration.  Keep its inventory/progression, but repair
            # the identity fields before issuing the channel ticket; otherwise
            # the client selects the account character while the ticket is keyed
            # by the stale default id and remains on "正在登录服务器" forever.
            saved_character.character_id = account_character_id
            saved_character.name = str(character.get("name") or saved_character.name)
            saved_character.job = int(character.get("job", saved_character.job) or saved_character.job)
            saved_character.gender = int(
                character.get("gender", saved_character.gender) or saved_character.gender
            )
            saved_character.face = int(
                character.get("face", saved_character.face) or saved_character.face
            )
            saved_character.hair = int(
                character.get("hair", saved_character.hair) or saved_character.hair
            )
            account_level = int(character.get("level", 0) or 0)
            if account_level > saved_character.level:
                saved_character.level = account_level
            account_map_id = int(character.get("mapId", 0) or 0)
            if account_map_id and saved_character.map_id == DEFAULT_MAP_ID:
                saved_character.map_id = account_map_id
            self.store.save()
        created_at = max(0, int(character.get("createdAt", 0) or 0))
        if (
            existed
            and created_at > 0
            and 0 < self.store.state.progression.biguan_updated_at < created_at
        ):
            # A newly allocated character id collided with an orphaned save from
            # an older account database. It cannot own state dated before birth.
            self.store.state = SinglePlayerState.default()
            existed = False
        if not existed:
            self.character.character_id = int(character["id"])
            self.character.name = str(character["name"])
            self.character.job = int(character.get("job", 1))
            self.character.gender = int(character.get("gender", 0))
            self.character.face = int(character.get("face", CharacterFaceId.DEFAULT_NINJA))
            self.character.hair = int(character.get("hair", 0))
            self.store.state.inventory[1] = InventoryItem(
                item_id=op(ItemId.SMALL_RAMEN),
                slot=1,
                quantity=20,
                unique_id=int(time.time_ns() % 9_000_000_000),
            )
            self.store.state.inventory[2] = InventoryItem(
                item_id=op(ItemId.SMALL_MILK),
                slot=2,
                quantity=20,
                unique_id=int((time.time_ns() + 1) % 9_000_000_000),
            )
            self.store.state.inventory[3] = InventoryItem(
                item_id=11_000_001,
                slot=3,
                quantity=1,
                unique_id=int((time.time_ns() + 2) % 9_000_000_000),
            )
            self.character.hp = self._current_max_hp()
            self.character.mp = self._current_max_mp()
            self.store.state.progression.biguan_seconds = 0
            self.store.state.progression.biguan_updated_at = 0
            self.store.save()
        self._normalize_initial_character_state()
        self._normalize_level_attribute_baseline()
        self.selected_character_id = self.character.character_id
        self._normalize_transform_card_attributes()
        self._normalize_transform_card_collection()
        self._normalize_item_binding()
        self._normalize_ling_qi_attributes()
        self._normalize_equipment_inlays()
        self._normalize_badge_attributes()
        self._normalize_special_equipment_strength()
        self._normalize_kun_chong_attributes()
        self._normalize_equipment_forge_eligibility()
        self.pvp_mode = max(1, min(4, int(self.store.state.pvp_mode or 1)))
        self.current_map = GAME_DATA_CATALOG.get_map(self.character.map_id)
        if self.current_map is None:
            self._place_character_at_default_spawn()
        else:
            self._repair_mismatched_default_position()
        self._recover_arena_location()
        self.x = self.character.x
        self.y = self.character.y
        self.random = random.Random(self.character.character_id)
        # Session construction happens before an account socket is rebound to its
        # character save. Restore save-backed runtime state after that switch so
        # bootstrap can resume or settle the selected character's countdown.
        self.pending_mai_explosion = self._restore_pending_mai_explosion()
        self._prepare_map_objects()

    def _place_character_at_map_spawn(self, map_id: int) -> None:
        """Place the character at one map's authored spawn portal."""
        target_map = GAME_DATA_CATALOG.get_map(map_id)
        if target_map is None:
            raise RuntimeError(f"missing map {map_id} in GameData")
        spawn = target_map.spawn_portal()
        if spawn is None:
            raise RuntimeError(f"map {map_id} has no spawn portal")
        floor = target_map.foothold_below(spawn.x, spawn.y)
        self.current_map = target_map
        self.character.map_id = target_map.map_id
        self.character.x = spawn.x
        self.character.y = spawn.y
        self.character.foothold = (
            floor.foothold_id if floor is not None else DEFAULT_FOOTHOLD
        )

    def _place_character_at_default_spawn(self) -> None:
        """Place an invalid-map character at the original new-player spawn."""
        self._place_character_at_map_spawn(DEFAULT_MAP_ID)

    def _normalize_initial_character_state(self) -> None:
        """Repair values produced by older local-server new-character defaults once."""
        changed = False
        config = self.store.state.character_config
        with self.store.lock:
            if (
                self.character.level == 1
                and self.character.remaining_ap == 0
                and self._base_attributes() == (100, 80, 80, 80)
            ):
                self.character.ap_atk = 0
                self.character.ap_def = 0
                self.character.ap_dex = 0
                self.character.ap_phy = 0
                changed = True
            if not config.get("_initialCultivationProgressV57"):
                progression = self.store.state.progression
                for state_key, config_name in (
                    ("柔拳", "RouQuan"),
                    ("轮眼", "LunHuiYan"),
                ):
                    if progression.stages.get(state_key, 1) != 1:
                        continue
                    old_requirement = GAME_DATA_CATALOG.cultivation_progress_requirement(
                        config_name,
                        1,
                    )
                    if progression.stage_progress.get(state_key, 0) == old_requirement:
                        progression.stage_progress[state_key] = 0
                        changed = True
                config["_initialCultivationProgressV57"] = True
                changed = True
            if changed:
                self.store.save()

    def _normalize_level_attribute_baseline(self) -> None:
        """Migrate legacy automatic stats to the distributable-point level rules."""
        with self.store.lock:
            if migrate_level_attribute_rules(
                self.character,
                self.store.state.character_config,
            ):
                self.store.save()

    def _handle_change_map(self, read_str: str) -> None:
        """Resolve Nya's `reason, target object, portal id` request through GameData."""
        fields = self._request_fields(read_str, ClientOpcode.CHANGE_MAP)
        if len(fields) < 2 or self.current_map is None:
            self._send_system_chat("这个传送点没有可用的本地地图。")
            return

        change_reason = self._safe_int(fields[0], -1)
        # The original client always sends PORTAL, targetObject(-1), sourcePortalId.
        # The two-field shape is retained only for the local @portal diagnostic.
        requested_portal_id = str(
            self._safe_int(fields[2] if len(fields) >= 3 else fields[1], -1)
        )
        since_last_change = time.monotonic() - self.last_map_change_at
        if (
            change_reason == 2
            and self.current_map.portals.get(requested_portal_id) is None
            and self.entered_game
            and self.last_map_change_at
            and since_last_change < self.PORTAL_STALE_REQUEST_GUARD_SECONDS
        ):
            # The old map can finish dispatching CHANGE_MAP after the new map is
            # already active. An error response makes Nya abort the rest of its
            # cross-map route, so discard unknown ids during the load tail.
            print(
                "[portal] ignored stale unknown cross-map request "
                f"portal={requested_portal_id} age={since_last_change:.3f}s "
                f"previous={self.last_departure_map_id}:"
                f"{self.last_departure_portal_id} current={self.current_map.map_id} "
                f"position=({self.x},{self.y})",
                flush=True,
            )
            return
        source_portal = self.current_map.portals.get(requested_portal_id)
        if change_reason != 2 or source_portal is None:
            print(
                "[portal] rejected "
                f"reason={change_reason} map={self.current_map.map_id} "
                f"requested={requested_portal_id} position=({self.x},{self.y})",
                flush=True,
            )
            self._send_system_chat("这个传送点没有可用的本地地图。")
            return

        if self._reject_boss_locked_map_change():
            return

        if (
            self.entered_game
            and since_last_change < self.PORTAL_STALE_REQUEST_GUARD_SECONDS
        ):
            near_requested_portal = (
                abs(self.x - source_portal.x) <= self.PORTAL_NEAR_MAX_DELTA_X
                and abs(self.y - source_portal.y) <= self.PORTAL_NEAR_MAX_DELTA_Y
            )
            if self.last_arrival_portal_id == source_portal.portal_id:
                print(
                    f"[portal] ignored arrival-portal bounce ({since_last_change:.3f}s)",
                    flush=True,
                )
                return
            if not near_requested_portal:
                # A map transition can leave one CHANGE_MAP packet queued by the
                # previous map. Portal ids are reused heavily (for example id 4
                # means Konoha -> Fire Border and Fire Border -> Wave Country),
                # so accepting that stale id against the new map causes chained
                # teleports. A real next route is accepted once movement reaches
                # the new map's requested portal.
                print(
                    "[portal] ignored stale cross-map request "
                    f"portal={source_portal.portal_id} age={since_last_change:.3f}s "
                    f"player=({self.x},{self.y}) portal=({source_portal.x},{source_portal.y})",
                    flush=True,
                )
                return
        source_map = self.current_map
        if self.active_pve_level:
            rightmost_x = max(
                (portal.x for portal in source_map.portals.values()),
                default=source_portal.x,
            )
            is_next_stage_portal = source_portal.x == rightmost_x
            if is_next_stage_portal:
                if not self.active_pve_finished:
                    self._send_system_chat("击败本层全部怪物后才能进入下一关。")
                    return
                self._advance_active_pve_level()
                return
            self._leave_active_pve()
            return
        if (
            source_portal.portal_type == 10
            and source_portal.target_map_id == source_map.map_id
            and source_portal.target_portal_name
        ):
            entry = source_map.portal_named(source_portal.target_portal_name)
            if entry is None:
                print(
                    "[portal] ignored unresolved internal destination "
                    f"source={source_map.map_id}:{source_portal.portal_id}/"
                    f"{source_portal.name} target={source_portal.target_portal_name!r}",
                    flush=True,
                )
                return
            self.x = entry.x
            self.y = entry.y - 5
            self.character.x = self.x
            self.character.y = self.y
            _, _, self.character.foothold = source_map.ground_position(
                self.x,
                self.y,
                self.character.foothold,
            )
            self.last_departure_map_id = source_map.map_id
            self.last_departure_portal_id = source_portal.portal_id
            self.last_map_change_at = time.monotonic()
            self.last_arrival_portal_id = entry.portal_id
            return
        target_map = GAME_DATA_CATALOG.get_map(source_portal.target_map_id)
        entry = (
            target_map.arrival_portal(source_map.map_id, source_portal)
            if target_map is not None
            else None
        )
        if target_map is not None and entry is None:
            # Some edited or legacy maps omit the reciprocal `tn` edge even
            # though the target map itself is valid. Enter at its authored
            # spawn point instead of exposing an implementation-status notice
            # to the player or leaving the portal unusable.
            entry = target_map.spawn_portal()
        if target_map is None or entry is None:
            print(
                "[portal] unresolved "
                f"source={source_map.map_id}:{source_portal.portal_id}/{source_portal.name} "
                f"target={source_portal.target_map_id}:{source_portal.target_portal_name!r}",
                flush=True,
            )
            return

        if self.active_hero_copy_id is not None:
            self._leave_hero_copy(
                return_map_id=target_map.map_id,
                return_position=(entry.x, entry.y),
                send_message=True,
            )
            return

        if self.active_pve_level:
            self._leave_active_pve()
            return

        if self.active_copy_id is not None:
            config = GAME_DATA_CATALOG.copy_config(self.active_copy_id)
            hidden = GAME_DATA_CATALOG.hidden_copy_config(self.active_copy_id)
            allowed_maps = {
                self._safe_int(row.get("mapId"), 0)
                for row in (config.get("maps", ()) if config is not None else ())
                if isinstance(row, dict)
            }
            return_map_id = self._safe_int(
                (config or hidden or {}).get("returnMap"),
                self.active_copy_return_map_id or 100_000_000,
            )
            if target_map.map_id == return_map_id:
                self._leave_active_copy(
                    return_map_id=target_map.map_id,
                    return_position=(entry.x, entry.y),
                )
                return
            if config is not None and target_map.map_id not in allowed_maps:
                self._send_system_chat("副本进行中，不能从该传送点前往其他地图。")
                return

        if self._request_boss_map_confirmation(
            target_map.map_id,
            entry.portal_id,
        ):
            return

        print(
            "[portal] "
            f"reason={change_reason} "
            f"source={source_map.map_id}:{source_portal.portal_id}/{source_portal.name} "
            f"target={target_map.map_id}:{entry.portal_id}/{entry.name} "
            f"position=({entry.x},{entry.y})",
            flush=True,
        )
        self.last_departure_map_id = source_map.map_id
        self.last_departure_portal_id = source_portal.portal_id
        self._warp_to_map(target_map.map_id, entry.portal_id)

    def handle_change_channel(self, read_str: str) -> None:
        """Authorize a reconnect onto another independent multiplayer line."""
        fields = self._request_fields(read_str, ClientOpcode.CHANGE_CHANNEL)
        if not fields or self.hub is None or not self.account_id:
            return
        next_line = max(
            1,
            min(PUBLIC_LINE_COUNT, self._safe_int(fields[0], self.line_id)),
        )
        self._clear_monster_aggro_for_character()
        self.hub.issue_channel_ticket(
            self.account_id,
            self.character.character_id,
            next_line,
            self.native_flash_direct,
            self.lan_ip,
        )
        channel_port = CHANNEL_PORT if self.native_flash_direct else SERVER_PORT
        # Ruffle reaches the TCP game port through its local WebSocket proxy.
        # Advertising the public native-Flash address here breaks channel
        # changes on the host machine even though initial login correctly uses
        # 127.0.0.1. Keep both handshakes on the same transport policy.
        advertised_ip = self.lan_ip if self.native_flash_direct else "127.0.0.1"
        self.send_text(
            f"{op(ServerOpcode.CHANGE_CHANNEL)}:{advertised_ip}:{channel_port}:"
            f"{next_line}:{int(time.time())}:0"
        )

    def _handle_noop(self, _: str) -> None:
        """Acknowledge a harmless non-core request by keeping the connection alive."""
        return

    def send_login_bootstrap(self) -> None:
        """Send login success, server list, character list, and game-server IP."""
        self.sent_bootstrap = True
        self.send_json({"jylx": ServerOpcode.LOGIN_STATUS, "loginStatus": 0})
        self._send_server_list()
        self.send_character_list()
        self.send_server_ip()

    def _send_server_list(self) -> None:
        """Publish the three live multiplayer lines in the native small-map window."""
        loads = self._public_line_loads()
        channels = "@".join(
            f"{line_id}线&{loads[line_id]}&1&{line_id}"
            for line_id in range(1, PUBLIC_LINE_COUNT + 1)
        )
        self.send_text(f"{op(ServerOpcode.SERVERLIST)}:1:火影世界:{channels}")

    def _public_line_loads(self) -> dict[int, int]:
        """Return the live population used by login and in-game line panels."""
        loads = {line_id: 0 for line_id in range(1, PUBLIC_LINE_COUNT + 1)}
        if self.hub is not None:
            with self.hub.lock:
                for session in self.hub.sessions_by_character.values():
                    if session.entered_game and session.line_id in loads:
                        loads[session.line_id] += 1
        return loads

    def _send_channel_availability(self) -> None:
        """Open lines 1-3 in the MainLib channel UI and close reserved lines 4-8."""
        loads = self._public_line_loads()
        for line_id in range(1, 9):
            valid = line_id <= PUBLIC_LINE_COUNT
            load = loads.get(line_id, 0)
            if self.wire_mode == "original":
                self.send_original_packet(
                    ServerOpcode.UPDATE_SERVER_INFO,
                    struct.pack("<?ii", valid, line_id, load),
                )
            else:
                self.send_text(
                    f"{op(ServerOpcode.UPDATE_SERVER_INFO)}:"
                    f"{'true' if valid else 'false'}:{line_id}:{load}"
                )

    def send_character_list(self) -> None:
        """Send zero or one account character in the login module's JSON format."""
        if self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            characters = list(account.get("characters", [])) if account is not None else []
            if not characters:
                self.send_json({"jylx": ServerOpcode.CHARLIST, "maxChars": 0})
                return
        with self.store.lock:
            payload = self.character.to_charlist_dict()
            # ⚠️ 点券走**角色包**下发，与元宝不同：原版 `DataCenter.updateByCharWarpInfo`
            # 里 `this.bandMoney = param1.cash_bind`（`DataCenter.as:3151`），
            # 和 `cocoNuts`（元宝）同一个包。元宝那条另有 1073（`MoneyInfo` 只有 cashMoney 一个字段）。
            payload["cashBind"] = self.store.state.coupon_money
            payload["face"] = self._current_character_face()
            payload["vip"] = self._has_active_vip()
            payload["maxChars"] = 1
        self.send_json(payload)

    def send_server_ip(self) -> None:
        """Tell the client to connect back to this local game server."""
        channel_port = CHANNEL_PORT if self.native_flash_direct else SERVER_PORT
        if self.hub is not None and self.account_id:
            self.hub.issue_channel_ticket(
                self.account_id,
                self.character.character_id,
                self.line_id,
                self.native_flash_direct,
                self.lan_ip,
            )
        advertised_ip = self.lan_ip if self.native_flash_direct else "127.0.0.1"
        self.send_json(
            {
                "jylx": ServerOpcode.SERVER_IP,
                "ip": advertised_ip,
                "port": channel_port,
                "clientId": self.character.character_id,
                "channelId": self.line_id,
                "timeStamp": int(time.time()),
            }
        )

    def enter_game(self) -> None:
        """Send character, map, NPC, monster, inventory, stats, and quest bootstrap packets."""
        if self.entered_game:
            return
        self._sync_bond_ring_equipment()
        self.entered_game = True
        self._reset_client_skill_replay_guard()
        if self.hub is not None and self.account_id:
            # Retain the login-style list for clients that keep LoginProcessor
            # alive; the UPDATE_SERVER_INFO replay below covers MainLib's normal
            # channel connection and direct web login path.
            self._send_server_list()
        self._send_channel_availability()
        # Flash must know worn items before WARP_CHAR_INFO calculates its local addedStats.
        self._send_equipped_info()
        self._send_character_info()
        # Mode 128 makes the persisted coordinates authoritative on reconnect.
        self._send_warp("128")
        if self.hub is not None:
            self.hub.bind_world_state(self)
        self._sync_scheduled_events(publish=False)
        self._send_current_map_objects()
        self._restore_tower_session_after_reconnect()
        self._send_wave_memorial_corpses()
        self._send_current_map_rank()
        # 自己头顶那摞榜单徽记：原版登录就随生成帧下发（`Character.updatePaiHangTitle`），
        # 二进制腿 `enter_original_game` 也一直有这一句；文本腿漏了 ⇒ 本客户端进图后
        # 字典一直是空的，要等有人开排行榜（`visible=True` 广播）忍云才冒出来
        # （用户 2026-10-25 报「排行榜的忍云总是要点了排行榜，才显示出来」）。
        # 别人的那份由 `_send_foreign_player` 单独补发，这条只管自己。
        self._send_ranking_title_update()
        self._send_local_flag_spawn()
        if self.wire_mode == "original":
            self._send_mixin_state()
        with self.store.lock:
            for item in self.store.state.inventory.values():
                if item.slot > 0:
                    self._send_inventory_add(item, from_drop=2)
        self._send_all_stats()
        self._refresh_skill_gem_levels()
        # Initialize this while DataCenter is still suppressing bootstrap gain notices.
        self._finish_game_bootstrap()
        print(
            f"[game] {self.account_name or 'legacy'}:{self.character.name} "
            f"entered line {self.line_id} map {self.character.map_id} "
            f"({len(self.npcs)} NPC, {len(self.monsters)} monsters)",
            flush=True,
        )

    def kick(self, reason: str) -> None:
        """Notify and disconnect this session so a newer login owns the account."""
        if self.kicked:
            return
        self.kicked = True
        try:
            if self.entered_game:
                self._send_system_chat(reason)
        except (ConnectionError, OSError):
            pass
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError):
            pass

    def _foreign_player_payload(self) -> str:
        """Encode SpawnPlayerInfo.decode2's complete colon field order."""
        character = self.character
        movement_flag, movement_action = self._foreign_spawn_movement_state()
        visible_lianzhan_stage = (
            max(0, min(8, self.lianzhan_stage))
            if self.lianzhan_buff_expires_at > time.monotonic()
            else 0
        )
        return ":".join(
            str(value)
            for value in (
                op(ServerOpcode.SPAWN_PLAYER),
                character.character_id,
                character.name,
                character.job,
                character.gender,
                character.skin_color,
                self._current_character_face(),
                0,
                0,
                self._encode_equipped_appearance(),
                "-",
                self._current_ling_face(),
                0,
                character.foothold,
                self.x,
                self.y,
                movement_flag,
                movement_action,
                0,
                character.level,
                character.shengwang,
                character.crime,
                self._account_family_id(),
                self._current_family_name(),
                self.store.state.progression.active_achievement_title or "-",
                0,
                max((skill.level for skill in self.store.state.skills.values()), default=0),
                visible_lianzhan_stage,
                character.char_type,
            )
        )

    def _send_foreign_player(self, other: FakeFlashSession) -> None:
        self.send_text(other._foreign_player_payload())
        self.send_text(other._shenqi_status_payload())
        self.send_text(other._skill_level_payload())
        # 头顶那摞榜单徽记：原版是**装在 162 生成帧里**下发的
        # （`SpawnPlayerInfo.decode:83-90` 读 count + count 个 int，
        # `CharacterHandler.as:186` 拿去喂 `updatePaiHangTitle`）。文本腿的 162 是定长
        # 29 段、第 26 段那个 count 恒写 0，所以改走 `1346:0` 这条**本来就存在**的通道
        # 补上（二进制腿 `_original_spawn_player_payload` 一直带着真列表，两腿效果一致）。
        self.send_text(other._ranking_title_payload())
        # The original client applies these visual states outside the spawn
        # packet. Replay them whenever a player becomes visible (login/map
        # change), otherwise late joiners miss the owner's current state.
        family_flag = other._family_flag_identity_payload()
        if family_flag is not None:
            self.send_text(family_flag)
        map_flag = other._local_flag_spawn_payload()
        if map_flag is not None:
            self.send_text(map_flag)
        self.send_text(other._pvp_mode_payload())
        for pet in other.store.state.pets.values():
            if pet.position != op(PetPosition.BAG):
                self.send_text(other._pet_spawn_payload(pet))
        other._send_foreign_dark_sight_to(self)
        for clone in other.shadow_clones.values():
            self.send_text(other._shadow_clone_spawn_payload(clone))
            self.send_text(other._shenqi_status_payload(clone.actor_id))
            clone_family_flag = other._family_flag_identity_payload(clone.actor_id)
            if clone_family_flag is not None:
                self.send_text(clone_family_flag)
            self.send_text(other._pvp_mode_payload(clone.actor_id))

    def _shadow_clone_spawn_payload(self, clone: ShadowCloneState) -> str:
        """Encode a clone as a transient player without creating an account."""
        character = self.character
        return ":".join(
            str(value)
            for value in (
                op(ServerOpcode.SPAWN_PLAYER),
                clone.actor_id,
                character.name,
                character.job,
                character.gender,
                character.skin_color,
                self._current_character_face(),
                0,
                0,
                self._encode_equipped_appearance(),
                "-",
                self._current_ling_face(),
                0,
                clone.foothold,
                clone.x,
                clone.y,
                PLAYER_MOVEMENT_FLAG_GROUNDED,
                PLAYER_MOVEMENT_ACTION_STAND,
                0,
                character.level,
                character.shengwang,
                character.crime,
                self._account_family_id(),
                self._current_family_name(),
                self.store.state.progression.active_achievement_title or "-",
                "-",
                max((skill.level for skill in self.store.state.skills.values()), default=0),
                (
                    max(0, min(8, self.lianzhan_stage))
                    if self.lianzhan_buff_expires_at > time.monotonic()
                    else 0
                ),
                SHADOW_CLONE_CHARACTER_TYPE,
            )
        )

    def _shenqi_status_payload(self, character_id: int | None = None) -> str:
        item_ids = self._equipped_shenqi_ids()
        encoded = "@".join(str(item_id) for item_id in item_ids) or "-"
        return (
            f"{op(ServerOpcode.OPEN_PVP_ACTION)}:7:"
            f"{character_id or self.character.character_id}:{encoded}"
        )

    def _send_shenqi_status(self) -> None:
        """Synchronize artifact foot aura to self and every visible peer."""
        self._send_visible(self._shenqi_status_payload())

    def _send_visible(self, payload: str, include_self: bool = True) -> None:
        if include_self and not getattr(self, "server_simulated", False):
            self.send_text(payload)
        if self.hub is not None:
            self.hub.broadcast_visible(self, payload)

    def _prepare_map_objects(self) -> None:
        """Create session-owned actor state from the immutable current-map definition."""
        self.npcs.clear()
        # These dictionaries may still be the authoritative state of the old map.
        self.monsters = {}
        self.drops = {}
        self.chests = {}
        self.pending_monster_kills.clear()
        self.pending_monster_hits.clear()
        self.pending_pve_settlements.clear()
        self.pending_pve_settlement_cast_ids.clear()
        self.monster_motion_signatures.clear()
        self.active_npc_object_id = None
        if self.current_map is None:
            return
        for npc in self.current_map.npcs:
            self.npcs[npc.object_id] = npc
        # The first training arena reuses a normal map whose authored actor list
        # contains Mizuki. Never expose those placeholder actors to Flash: the
        # copy wave controller is the sole authority for trainers and instructors.
        # Clearing them after MAP_CHANGE is too late because the client has already
        # emitted its nearby-Boss discovery notice by then.
        if self.active_copy_id != 1:
            for source in self.current_map.monsters:
                definition = GAME_DATA_CATALOG.get_monster_definition(source.template_id)
                spawn_x = source.x
                spawn_y = source.y
                spawn_foothold = source.foothold
                if self.active_hero_copy_id is not None:
                    spawn_x, spawn_y, spawn_foothold = self.current_map.ground_position(
                        spawn_x,
                        spawn_y,
                        spawn_foothold,
                    )
                monster = MonsterState(
                    object_id=source.object_id,
                    template_id=source.template_id,
                    x=spawn_x,
                    y=spawn_y,
                    foothold=spawn_foothold,
                    first_attack=source.first_attack,
                    max_hp=source.max_hp,
                    hp=source.max_hp,
                    experience=source.experience,
                    spawn_x=spawn_x,
                    spawn_y=spawn_y,
                    spawn_foothold=spawn_foothold,
                    base_max_hp=source.base_max_hp,
                    base_experience=source.base_experience,
                    respawn_seconds=source.respawn_seconds,
                    patrol_left=source.patrol_left,
                    patrol_right=source.patrol_right,
                )
                self._configure_monster_variant(monster, definition)
                self.monsters[monster.object_id] = monster
        for source in self.current_map.items:
            floor = self.current_map.foothold_below(source.x, source.y)
            self.drops[900_000 + source.placement_index] = DropState(
                object_id=900_000 + source.placement_index,
                item_id=source.money if source.money > 0 else source.item_id,
                x=source.x,
                y=source.y,
                is_money=source.money > 0,
                quantity=max(1, source.money),
                aptitude=0,
                touch_up=True,
                owner_character_id=0,
                drop_mode=2,
                foothold=floor.foothold_id if floor is not None else 0,
                persistent=source.persistent,
            )
        self._configure_active_pve_monsters()
        self._ensure_world_boss_spawn()
        self.world_state = WorldMapState(self.monsters, self.drops, self.chests)

    @classmethod
    def _scheduled_occurrence(
        cls,
        clocks: tuple[tuple[int, int, int], ...],
        *,
        day: int = 0,
        duration: int = 0,
        now_epoch: float | None = None,
    ) -> tuple[bool, int, str, float, float]:
        """Resolve one daily/weekly GameData schedule against local server time."""
        now = time.time() if now_epoch is None else float(now_epoch)
        current = datetime.fromtimestamp(now)
        candidates: list[float] = []
        for offset in range(-8, 9):
            candidate_date = current.date() + timedelta(days=offset)
            game_day = ((candidate_date.weekday() + 1) % 7) + 1
            if day and game_day != day:
                continue
            for hour, minute, second in clocks:
                candidates.append(
                    datetime.combine(
                        candidate_date,
                        datetime.min.time().replace(
                            hour=hour, minute=minute, second=second
                        ),
                    ).timestamp()
                )
        previous = max((value for value in candidates if value <= now), default=now)
        following = min((value for value in candidates if value > now), default=now + 86_400)
        active = duration <= 0 or now < previous + duration
        transition = (
            max(0, int(previous + duration - now))
            if active and duration > 0
            else max(0, int(following - now))
        )
        round_key = datetime.fromtimestamp(previous).strftime("%Y-%m-%d-%H-%M-%S")
        return active, transition, round_key, previous, following

    def _wave_memorial_music_active(self, now: float | None = None) -> bool:
        """Return whether both shared Zabuza/Haku bosses are dead on this line."""
        current = time.monotonic() if now is None else float(now)
        for map_id, template_id in self.WAVE_MEMORIAL_BOSS_SPECS:
            state = (
                self.world_state
                if self.character.map_id == map_id and not self.copy_instance_id
                else None
            )
            if self.hub is not None:
                with self.hub.lock:
                    state = self.hub.world_states.get(
                        ("line", self.line_id, map_id, 0),
                        state,
                    )
            if state is None:
                # An unvisited map still has its authored boss waiting to spawn.
                return False
            bosses = [
                monster
                for monster in state.monsters.values()
                if monster.template_id == template_id
            ]
            if not bosses:
                return False
            for monster in bosses:
                if monster.hp > 0 and not monster.respawn_at:
                    return False
                if (
                    monster.respawn_at
                    and math.isfinite(monster.respawn_at)
                    and current >= monster.respawn_at
                ):
                    return False
        return True

    def _send_wave_memorial_corpses(self, active: bool | None = None) -> None:
        """Render or remove the noninteractive memorial bodies on the bridge."""
        if self.character.map_id != self.WAVE_MEMORIAL_DECORATION_MAP_ID:
            return
        show = self._wave_memorial_music_active() if active is None else bool(active)
        for object_id, template_id, x, y, foothold in self.WAVE_MEMORIAL_CORPSES:
            if not show:
                self.send_text(
                    f"{op(ServerOpcode.KILL_MONSTER)}:{object_id}:"
                    f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
                )
                continue
            corpse = MonsterState(
                object_id=object_id,
                template_id=template_id,
                x=x,
                y=y,
                foothold=foothold,
                max_hp=1,
                hp=1,
                experience=0,
                spawn_x=x,
                spawn_y=y,
                spawn_foothold=foothold,
                base_max_hp=1,
                base_experience=0,
                immobile=True,
            )
            self.send_text(self._monster_spawn_payload(corpse))
            self.send_text(
                f"{op(ServerOpcode.KILL_MONSTER)}:{object_id}:"
                f"{op(MonsterRemovalAnimation.PLAY_DEATH)}"
            )

    def _refresh_wave_memorial_music_config(self) -> None:
        """Detect same-line Zabuza/Haku death or respawn transitions."""
        active = self._wave_memorial_music_active()
        previous = self.last_wave_memorial_music_active
        self.last_wave_memorial_music_active = active
        if previous is None:
            if active:
                self._broadcast_wave_memorial_state(active)
            return
        if previous == active:
            return
        self._broadcast_wave_memorial_state(active)

    def _remove_scheduled_objects(self, event_key: str, *, publish: bool) -> None:
        state = self.world_state
        if state is None:
            return
        for object_id in state.scheduled_object_ids.pop(event_key, set()):
            if object_id in self.monsters:
                self.monsters.pop(object_id, None)
                if publish:
                    self._send_visible(
                        f"{op(ServerOpcode.KILL_MONSTER)}:{object_id}:"
                        f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
                    )
            if object_id in self.drops:
                self.drops.pop(object_id, None)
                if publish:
                    self._send_visible(
                        f"{op(ServerOpcode.REMOVE_ITEM_FROM_MAP)}:"
                        f"1:{object_id}:false:0"
                    )

    def _publish_due_event_notices(self, now_epoch: float) -> None:
        if self.hub is None:
            return
        current = datetime.fromtimestamp(now_epoch)
        if current.second > 30:
            return
        game_day = ((current.weekday() + 1) % 7) + 1

        def five_minutes_before(clocks: Iterable[tuple[int, int, int]]) -> tuple[tuple[int, int, int], ...]:
            shifted: list[tuple[int, int, int]] = []
            for hour, minute, second in clocks:
                total_minutes = (hour * 60 + minute - 5) % (24 * 60)
                shifted.append((total_minutes // 60, total_minutes % 60, second))
            return tuple(shifted)

        def boss_name(template_id: int) -> str:
            name = GAME_DATA_CATALOG.get_monster_definition(template_id).name.translate(
                SIMPLIFIED_TRANSLATION
            )
            for prefix in ("【世界BOSS】", "【BOSS】"):
                if name.startswith(prefix):
                    return name[len(prefix) :]
            return name

        # Replace authored 10/15-minute yellow Boss publicity with one native
        # white marquee five minutes before respawn and one at the actual spawn.
        boss_public_markers = ("【晓】使者", "【大蛇丸分身】", "【忍术试炼")
        due_notices = [
            notice
            for notice in GAME_DATA_CATALOG.public_event_notices()
            if not any(
                marker in str(notice.get("text") or "")
                for marker in boss_public_markers
            )
        ]
        double_gain_active, _ = self._active_double_gain(now_epoch)
        double_gain_was_active, _ = self._active_double_gain(now_epoch - 60)
        if double_gain_active != double_gain_was_active:
            started = double_gain_active
            due_notices.append(
                {
                    "id": f"double-gain:{'start' if started else 'end'}",
                    "times": ((current.hour, current.minute, 0),),
                    "day": 0,
                    "text": (
                        "【双倍活动】双倍经验、双倍掉率已经开启。"
                        if started
                        else "【双倍活动】双倍经验、双倍掉率已经结束。"
                    ),
                    "green": True,
                    "highlights": ("双倍经验", "双倍掉率"),
                }
            )
        for event in GAME_DATA_CATALOG.scheduled_monster_events():
            template_ids = tuple(
                self._safe_int(value, 0) for value in event.get("mobs", ())
            )
            if not template_ids or not any(
                GAME_DATA_CATALOG.get_monster_definition(template_id).boss
                for template_id in template_ids
            ):
                continue
            names = "、".join(dict.fromkeys(boss_name(value) for value in template_ids))
            clocks = tuple(event.get("times") or ())
            day = self._safe_int(event.get("day"), 0)
            due_notices.extend(
                (
                    {
                        "id": f"monster-boss-before:{event['id']}",
                        "times": five_minutes_before(clocks),
                        "day": day,
                        "text": f"【Boss刷新】{names}将在5分钟后复活。",
                        "green": True,
                        "highlights": (names,),
                    },
                    {
                        "id": f"monster-boss-start:{event['id']}",
                        "times": clocks,
                        "day": day,
                        "text": str(event.get("beginNotice") or "").strip()
                        or f"【Boss刷新】{names}已经复活。",
                        "green": True,
                        "highlights": (names,),
                        "flyType": (
                            2
                            if self._safe_int(event.get("groupId"), 0) in {3, 6}
                            else -1
                        ),
                        "flySeconds": self._safe_int(event.get("duration"), 0),
                    },
                )
            )
        for section_name, label, fly_type in (
            ("warfield", "神器战场", 0),
            ("pvp_warfield", "铃铛争夺战", 1),
            ("muye_battle", "木叶大战", -1),
        ):
            raw = GAME_DATA_CATALOG.huodong_config(section_name)
            config = raw.get("0") if isinstance(raw.get("0"), dict) else {}
            begin = GAME_DATA_CATALOG._event_clock_values(config.get("timeBegin"))
            end = GAME_DATA_CATALOG._event_clock_values(config.get("timeEnd"))
            iso_days = tuple(
                int(value)
                for value in str(config.get("days") or "").split(",")
                if str(value).strip().isdigit() and 1 <= int(value) <= 7
            )
            if not begin or not end or not iso_days:
                continue
            begin_seconds = begin[0][0] * 3600 + begin[0][1] * 60 + begin[0][2]
            end_seconds = end[0][0] * 3600 + end[0][1] * 60 + end[0][2]
            duration = (end_seconds - begin_seconds) % 86_400 or 86_400
            channel_notice = (
                config.get("channelNotice")
                if isinstance(config.get("channelNotice"), dict)
                else {}
            )
            start_text = str(
                channel_notice.get("startMessage")
                or f"【{label}】活动已经开始。"
            ).translate(SIMPLIFIED_TRANSLATION)
            end_text = f"【{label}】活动已经结束。"
            due_notices.extend(
                (
                    {
                        "id": f"{section_name}:start",
                        "times": begin,
                        "isoDays": iso_days,
                        "text": start_text,
                        "flyType": fly_type,
                        "flySeconds": duration,
                    },
                    {
                        "id": f"{section_name}:end",
                        "times": end,
                        "isoDays": iso_days,
                        "text": end_text,
                    },
                )
            )
        bosses_by_clock: dict[tuple[int, int, int], list[str]] = {}
        for row in GAME_DATA_CATALOG.wang_boss_entries():
            name = boss_name(self._safe_int(row.get("mobId"), 0))
            for clock in tuple(row.get("times") or ()):
                bosses_by_clock.setdefault(clock, []).append(name)
        primary_name = boss_name(self.WORLD_BOSS_TEMPLATE_ID)
        for hour, minute in self.WORLD_BOSS_SCHEDULE_TIMES:
            bosses_by_clock.setdefault((hour, minute, 0), []).append(primary_name)
        for clock, raw_names in sorted(bosses_by_clock.items()):
            names = "、".join(dict.fromkeys(raw_names))
            clock_id = f"{clock[0]:02d}{clock[1]:02d}"
            due_notices.extend(
                (
                    {
                        "id": f"boss-wang-before:{clock_id}",
                        "times": five_minutes_before((clock,)),
                        "day": 0,
                        "text": f"【Boss刷新】{names}将在5分钟后复活。",
                        "green": True,
                        "highlights": (names,),
                    },
                    {
                        "id": f"boss-wang-start:{clock_id}",
                        "times": (clock,),
                        "day": 0,
                        "text": f"【Boss刷新】{names}已经复活。",
                        "green": True,
                        "highlights": (names,),
                    },
                )
            )
        published_texts: set[str] = set()
        for notice in due_notices:
            if notice.get("day") and self._safe_int(notice.get("day"), 0) != game_day:
                continue
            if notice.get("isoDays") and current.isoweekday() not in tuple(
                notice.get("isoDays") or ()
            ):
                continue
            if (current.hour, current.minute, 0) not in tuple(notice.get("times") or ()):
                continue
            text = str(notice.get("text") or "").strip()
            if not text or text in published_texts:
                continue
            published_texts.add(text)
            notice_key = f"{current.date().isoformat()}:{notice['id']}:{current.hour:02d}:{current.minute:02d}"
            with self.hub.lock:
                if notice_key in self.hub.published_event_notices:
                    continue
                self.hub.published_event_notices.add(notice_key)
                recipients = [
                    session
                    for session in self.hub.sessions_by_character.values()
                    if session.entered_game
                ]
            green = bool(notice.get("green"))
            notice_id = str(notice.get("id") or "")
            if notice_id.startswith(("monster-boss-", "boss-wang-", "double-gain:")):
                green = False
            if green:
                self._broadcast_rare_event(
                    text,
                    highlights=tuple(notice.get("highlights") or ()),
                )
            for recipient in recipients:
                if not green:
                    recipient._send_scrolled_announcement(text)
                    recipient._send_comprehensive_chat(text)
                fly_type = self._safe_int(notice.get("flyType"), -1)
                fly_seconds = max(0, self._safe_int(notice.get("flySeconds"), 0))
                if fly_type < 0 or fly_seconds <= 0:
                    continue
                if recipient.wire_mode == "original":
                    recipient.send_original_packet(
                        ServerOpcode.FLY_NOTICE,
                        struct.pack("<ii", fly_type, fly_seconds),
                    )
                else:
                    recipient.send_text(
                        f"{op(ServerOpcode.FLY_NOTICE)}:{fly_type}:{fly_seconds}"
                    )

    def _sync_scheduled_events(
        self,
        *,
        publish: bool = True,
        force: bool = False,
    ) -> None:
        """Derive every recurring event from absolute time into shared map state."""
        now_monotonic = time.monotonic()
        if (
            publish
            and not force
            and now_monotonic - self.last_scheduled_event_sync_at < 1.0
        ):
            return
        self.last_scheduled_event_sync_at = now_monotonic
        now_epoch = time.time()
        lock = self.hub.lock if self.hub is not None else nullcontext()
        with lock:
            self._sync_primary_world_boss(now_epoch, publish=publish)
            self._sync_boss_wang_events(now_epoch, publish=publish)
            self._sync_monster_activity_events(now_epoch, publish=publish)
            self._sync_muye_gift_event(now_epoch, publish=publish)
        self._publish_due_event_notices(now_epoch)
        if publish:
            self._refresh_world_boss_music_config(now_epoch)
            self._refresh_wave_memorial_music_config()

    def _roll_elite_affixes(self, definition: MonsterDefinition) -> tuple[EliteAffix, ...]:
        """Roll every authored bianyi chance on the original per-10,000 scale."""
        if definition.boss:
            return ()
        return tuple(
            affix
            for affix in definition.elite_candidates
            if self.random.randrange(10_000) < affix.probability_per_10k
        )

    @staticmethod
    def _elite_multiplier(monster: MonsterState, attr_type: EliteAttribute) -> int:
        """Return the strongest matching elite multiplier, or one for a normal monster."""
        return max(
            (affix.value for affix in monster.elite_affixes if affix.attr_type == op(attr_type)),
            default=1,
        )

    def _send_current_map_objects(self) -> None:
        """Spawn every original NPC and monster configured for the current map."""
        for npc in self.npcs.values():
            self._send_npc_spawn(npc)
        for monster in self.monsters.values():
            if monster.hp <= 0 or monster.respawn_at:
                continue
            render_x, render_y = self._monster_render_position(monster)
            rendered = (
                replace(monster, x=render_x, y=render_y)
                if (render_x, render_y) != (monster.x, monster.y)
                else monster
            )
            self._send_monster_spawn(rendered)
            if monster.hp < monster.max_hp:
                self.send_text(
                    f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                    f"{self._monster_hp_percent(monster)}"
                )
        for drop in self.drops.values():
            self.send_text(self._drop_payload(drop))
        for chest in self.chests.values():
            self._send_chest_spawn(chest)

    def _send_npc_spawn(self, npc: NpcState) -> None:
        """Send one NPC in NpcSpawnInfo.decode2 field order."""
        self.send_text(
            f"{op(ServerOpcode.SPAWN_NPC)}:{npc.object_id}:{npc.template_id}:"
            f"{npc.x}:{npc.y}:{npc.rx0}:{npc.rx1}:{npc.direction}:{npc.foothold}"
        )

    def _hero_config(self) -> dict[str, Any]:
        raw = GAME_DATA_CATALOG._decode_section(
            GAME_DATA_CATALOG.raw_etc.get("Hero")
        )
        return raw if isinstance(raw, dict) else {}

    def _refresh_hero_day(self) -> None:
        progression = self.store.state.progression
        day_key = self._activity_day_key()
        if progression.hero_day_key == day_key:
            return
        with self.store.lock:
            progression.hero_day_key = day_key
            progression.hero_enter_counts = {}
            self.store.save()

    def _send_hero_enter_info(self) -> None:
        """Open Tsunade's native elite-copy window with GameData-authored tabs."""
        self._refresh_hero_day()
        config = self._hero_config()
        rows: list[tuple[int, list[tuple[int, int]]]] = []
        for raw_tab_id, tab in sorted(config.items(), key=lambda entry: int(entry[0])):
            if not isinstance(tab, dict) or not int(tab.get("show") or 0):
                continue
            tab_id = int(raw_tab_id)
            maps = tab.get("maps") if isinstance(tab.get("maps"), dict) else {}
            entries = [
                (
                    int(raw_copy_id),
                    self.store.state.progression.hero_enter_counts.get(int(raw_copy_id), 0),
                )
                for raw_copy_id in sorted(maps, key=int)
            ]
            rows.append((tab_id, entries))
        if self.wire_mode == "original":
            body = bytearray(struct.pack("<Bii", 0, 3, len(rows)))
            for tab_id, entries in rows:
                body.extend(struct.pack("<ii", tab_id, len(entries)))
                for copy_id, enter_count in entries:
                    body.extend(struct.pack("<ii", copy_id, enter_count))
            self.send_original_packet(ServerOpcode.HERO_ACTION, bytes(body))
            return
        encoded = "@".join(
            f"{tab_id}&" + ",".join(f"{copy_id}~{count}" for copy_id, count in entries)
            for tab_id, entries in rows
        )
        self.send_text(f"{op(ServerOpcode.HERO_ACTION)}:0:3:{encoded or '-'}")

    def handle_hero_action(self, read_str: str) -> None:
        fields = self._request_fields(read_str, ClientOpcode.HERO_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._send_hero_enter_info()
            return
        if action != 1 or len(fields) < 2:
            return
        self._refresh_hero_day()
        copy_id = self._safe_int(fields[1], 0)
        selected: tuple[dict[str, Any], dict[str, Any]] | None = None
        for tab in self._hero_config().values():
            if not isinstance(tab, dict):
                continue
            maps = tab.get("maps") if isinstance(tab.get("maps"), dict) else {}
            raw_copy = maps.get(str(copy_id))
            if isinstance(raw_copy, dict):
                selected = (tab, raw_copy)
                break
        if selected is None:
            return
        tab, raw_copy = selected
        if self.character.level < self._safe_int(tab.get("reqLevel"), 1):
            self._send_system_chat("等级不足，暂时不能进入该精英副本。")
            return
        if self.active_copy_id is not None or self.active_hero_copy_id is not None:
            self._send_system_chat("当前已经在副本中，不能重复进入。")
            return
        counts = self.store.state.progression.hero_enter_counts
        if counts.get(copy_id, 0) >= 3:
            self._send_system_chat("今天的精英副本次数已经用完。")
            return
        map_id = self._safe_int(raw_copy.get("mapid"), 0)
        boss_id = self._safe_int(raw_copy.get("boss"), 0)
        if map_id <= 0 or boss_id <= 0 or GAME_DATA_CATALOG.get_map(map_id) is None:
            self._send_system_chat("精英副本配置不完整，暂时无法进入。")
            return
        return_map_id = self.character.map_id
        return_position = (self.x, self.y)
        with self.store.lock:
            counts[copy_id] = counts.get(copy_id, 0) + 1
            self.store.save()
        self.active_hero_copy_id = copy_id
        self.active_hero_map_id = map_id
        self.active_hero_boss_id = boss_id
        self.active_hero_return_map_id = return_map_id
        self.active_hero_return_position = return_position
        self.active_hero_finished = False
        self.active_hero_return_at = 0.0
        self.copy_instance_id = (
            self.hub.allocate_copy_instance() if self.hub is not None else copy_id
        )
        self._warp_to_map(map_id)

    def _send_character_info(self) -> None:
        """Send the legacy colon field order decoded by WARP_CHAR_INFO."""
        character = self.character
        now = int(time.time())
        fields = [
            op(ServerOpcode.WARP_CHAR_INFO),
            self.line_id,
            0,
            character.character_id,
            character.name,
            character.gender,
            character.skin_color,
            self._current_character_face(),
            character.hair,
            character.level,
            character.job,
            character.ap_atk,
            character.ap_def,
            character.ap_dex,
            character.ap_phy,
            character.hp,
            self._current_max_hp(),
            character.mp,
            self._current_max_mp(),
            character.remaining_ap,
            character.remaining_sp,
            character.exp,
            character.fame,
            character.map_id,
            self.x,
            self.y,
            character.zq,
            str(self._has_active_vip()).lower(),
            character.shengwang,
            character.crime,
            character.char_type,
            self._current_ling_face(),
            50,
            self.store.state.money,
            self.store.state.bound_money,
            self.store.state.coupon_money,
            # ⚠️ 原版这里是 `CharacterWarpInfo` 的背包格数（二进制分支见 `_original_...` 里的
            #    `struct.pack("<i", self.store.state.bag_capacity)`）。原来这里**写死成 96**，
            #    而本机 `bag_capacity` 是 90 —— 客户端于是显示 96 格、多出 6 个空格，
            #    玩家以为背包没满，服务端却按 90 判"已满"并拒绝发奖（2026-09-27 用户报）。
            self.store.state.bag_capacity,
            self._special_equipped_payload("ShenQi"),
            self._special_equipped_payload("HunJie"),
            self._special_equipped_payload("LingQi"),
            # ⚠️ 原版 `CharacterWarpInfo.decode` 的顺序是 shenqi/ring/lingQi/**renJu**/skillInfoList
            #    （`CharacterWarpInfo.as:76-81`）。这一段以前漏发 ⇒ 客户端上线后忍具槽(-24)永远空：
            #    `_send_equipped_info` 只收 `section == "ZhuangBei"`（`is_equipment_item`），
            #    忍具是独立 codec，两边都收不到 —— 玩家看到"八咫镜在背包、其实身上那件看不见"。
            self._special_equipped_payload("RenJu"),
            self._encode_skill_list(),
            "-",
            48,
            "false",
            "false",
            now,
        ]
        self.send_text(":".join(str(value) for value in fields))

    def _current_character_face(self) -> int:
        """Return the transform-card face while slot -21 is occupied, otherwise the base face."""
        now = int(time.time())
        for item_id, expires_at in self.store.state.active_item_effects.items():
            if expires_at <= now:
                continue
            definition = GAME_DATA_CATALOG.get_item_definition(item_id)
            if definition is None or definition.use_type.lower() != "bianshen":
                continue
            face = self._safe_int(definition.parameters.get("face"), 0)
            if face > 0:
                return face
        transform_item = self.store.state.inventory.get(op(EquipmentPosition.TRANSFORM))
        if transform_item is None:
            return self._base_character_face()
        definition = GAME_DATA_CATALOG.get_equipment_definition(transform_item.item_id)
        if definition is None or definition.position != EquipmentPosition.TRANSFORM:
            return self._base_character_face()
        return definition.face or self._base_character_face()

    def _current_ling_face(self) -> int:
        """Resolve the equipped sword's Sharingan-gated combat appearance."""
        selected_face = max(0, int(self.character.ling_face))
        kusanagi = self.store.state.inventory.get(
            op(EquipmentPosition.NINJA_TOOL_SWORD)
        )
        sharingan_stage = max(
            0,
            int(self.store.state.progression.stages.get("写轮眼", 0)),
        )
        if (
            selected_face == KUSANAGI_SHARINGAN_FACE_ID
            and kusanagi is not None
            and kusanagi.item_id == KUSANAGI_SWORD_ITEM_ID
            and sharingan_stage >= KUSANAGI_SHARINGAN_REQUIRED_STAGE
        ):
            return selected_face
        if selected_face == KUSANAGI_SHARINGAN_FACE_ID:
            return 0
        equipped = self.store.state.inventory.get(op(EquipmentPosition.LING_QI))
        if (
            equipped is None
            or equipped.item_id != op(ItemId.OPENED_TOTSUKA_BLADE)
        ):
            return 0
        return selected_face

    def _base_character_face(self) -> int:
        """Select the original naked, sub-40, or level-40 body for current equipment."""
        body_equipment: list[EquipmentDefinition] = []
        ignored_positions = {
            EquipmentPosition.WEAPON,
            EquipmentPosition.TRANSFORM,
            EquipmentPosition.SPECIAL,
            EquipmentPosition.BADGE,
            EquipmentPosition.KUN_CHONG_A,
            EquipmentPosition.KUN_CHONG_B,
            EquipmentPosition.KUN_CHONG_C,
            EquipmentPosition.KUN_CHONG_D,
            EquipmentPosition.KUN_CHONG_BAG,
        }
        for item in self.store.state.inventory.values():
            if item.slot >= 0:
                continue
            definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            if definition is None or definition.position in ignored_positions:
                continue
            body_equipment.append(definition)
        if not body_equipment:
            # The authored Water/Wind jobs use body 00000002, while Fire/Thunder
            # use 00000001. Old saves may carry a stale gender from creation, so
            # the job is the authoritative body selector for an unequipped role.
            if self.character.job in (200, 400):
                return op(CharacterFaceId.NAKED_FEMALE)
            if self.character.job in (100, 300):
                return op(CharacterFaceId.NAKED_MALE)
            # MAIL=1(男) / FAMAIL=2(女) —— 与 `CharBox2.as` 那四格的 gender 同口径。
            # ⚠ 这一行以前写反了（`gender == 1` 给的是**女**身），只有职业不是 100/200/300/400
            #   时才会走到这里（土遁、或老存档里 job 被写坏的号）。
            #   gender == 0（服务端默认角色、没写过这一位）按男 —— 与创角窗默认第一格（火男）一致。
            return op(CharacterFaceId.NAKED_FEMALE if self.character.gender == 2 else CharacterFaceId.NAKED_MALE)
        job_base = self.character.job if self.character.job in (100, 200, 300, 400) else 300
        high_level_body = max(definition.required_level for definition in body_equipment) >= 40
        return job_base + (3 if high_level_body else 0)

    def _send_character_look(self) -> None:
        """Refresh this avatar for the local client and every visible peer."""
        character = self.character
        fields = [
            op(ServerOpcode.UPDATE_CHAR_LOOK),
            character.character_id,
            0,
            0,
            character.gender,
            character.skin_color,
            self._current_character_face(),
            0,
            0,
            self._encode_equipped_appearance(),
            "-",
            self._current_ling_face(),
            # 第 13 位：灵器颜色 id。原版 `CharacterLook` 没有这一位（颜色在
            # `CharacterSprite.lingQiColor` 本体上），但本服客户端是文本帧，
            # 换线/重进图只能靠 it 把颜色带回来；旧客户端按 size>=12 读，多一位不炸。
            int(self.character.ling_color),
        ]
        self._send_visible(":".join(str(value) for value in fields))

    def _send_all_stats(self) -> None:
        """Send current values in CocoStatItemList.decode2's type-and-value format."""
        character = self.character
        combat_stats = self._client_base_combat_stats()
        updates = {
            StatType.LEVEL: character.level,
            StatType.HP: character.hp,
            StatType.MP: character.mp,
            StatType.AP_ATK: character.ap_atk,
            StatType.AP_DEF: character.ap_def,
            StatType.AP_DEX: character.ap_dex,
            StatType.AP_PHY: character.ap_phy,
            **combat_stats,
            StatType.ZQ: character.zq,
            StatType.AVAILABLE_AP: character.remaining_ap,
            StatType.AVAILABLE_SP: character.remaining_sp,
            StatType.EXP: character.exp,
            StatType.MONEY: self.store.state.money,
            StatType.MONEY_BIND: self.store.state.bound_money,
            StatType.CASH_BIND: self.store.state.coupon_money,
            StatType.CRIME: character.crime,
        }
        self._send_stats(updates)

    @staticmethod
    def _scheduled_bgm_track(
        info: dict[str, Any],
        current: datetime | None = None,
    ) -> str | None:
        """Resolve one editor-authored local-time BGM window."""
        schedule = info.get("bgmSchedule")
        if not isinstance(schedule, list):
            return None
        now = current or datetime.now()
        minute_of_day = now.hour * 60 + now.minute

        def clock_minutes(value: Any) -> int | None:
            match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value).strip())
            if match is None:
                return None
            hour, minute = int(match.group(1)), int(match.group(2))
            if not 0 <= hour <= 23 or not 0 <= minute <= 59:
                return None
            return hour * 60 + minute

        for row in schedule:
            if not isinstance(row, dict):
                continue
            start = clock_minutes(row.get("start"))
            end = clock_minutes(row.get("end"))
            track = re.sub(r"(?i)\.mp3$", "", str(row.get("track") or "").strip())
            if start is None or end is None or not track:
                continue
            active = (
                start <= minute_of_day < end
                if start < end
                else minute_of_day >= start or minute_of_day < end
            )
            if active:
                return track
        return re.sub(r"(?i)\.mp3$", "", str(info.get("bgm") or "").strip())

    def _refresh_scheduled_map_bgm_config(self) -> None:
        """Push a config delta when a player remains in a timed-music map."""
        override = EDITOR_RUNTIME.entities("maps").get(str(self.character.map_id))
        info = override.get("info") if isinstance(override, dict) else None
        if not isinstance(info, dict) or not isinstance(info.get("bgmSchedule"), list):
            self.last_scheduled_map_bgm = ""
            return
        track = self._scheduled_bgm_track(info) or ""
        previous = self.last_scheduled_map_bgm
        self.last_scheduled_map_bgm = track
        if previous and previous != track and self.entered_game and self.wire_mode == "original":
            self._send_char_config()

    def _send_char_config(self) -> None:
        """Replay the complete persisted CharacterConfig in the client's field order."""
        config = self.store.state.character_config
        for name, default_value in (("auotReplyHpValue", 70), ("auotReplyMpValue", 50)):
            config[name] = max(
                1,
                min(99, self._config_int(config, name, default_value)),
            )
        if self.wire_mode == "original":
            payload = dict(config)
            map_data = dict(payload.get("mapData") or {}) if isinstance(payload.get("mapData"), dict) else {}
            map_bgm_choices: dict[str, list[str]] = {}
            for map_id, override in EDITOR_RUNTIME.entities("maps").items():
                info = override.get("info") if isinstance(override.get("info"), dict) else {}
                if "bgm" not in info:
                    continue
                raw_bgm = self._scheduled_bgm_track(info) or info.get("bgm")
                values = raw_bgm if isinstance(raw_bgm, list) else re.split(r"[,|;]", str(raw_bgm or ""))
                choices: list[str] = []
                for value in values:
                    token = re.sub(r"(?i)\.mp3$", "", str(value).strip())
                    weighted = re.fullmatch(r"(default|\d+)@([1-9]\d{0,2})", token)
                    track_id = weighted.group(1) if weighted else token
                    if track_id not in {"default", *(str(index) for index in range(51))}:
                        continue
                    normalized = (
                        f"{track_id}@{min(1000, int(weighted.group(2)))}"
                        if weighted
                        else track_id
                    )
                    if normalized not in choices:
                        choices.append(normalized)
                if choices:
                    map_bgm_choices[str(map_id)] = choices
            world_boss_music_active = self._world_boss_music_active()
            if world_boss_music_active:
                map_bgm_choices[str(self.WORLD_BOSS_MAP_ID)] = list(
                    self.WORLD_BOSS_BGM_CHOICES
                )
            wave_memorial_music_active = self._wave_memorial_music_active()
            if wave_memorial_music_active:
                for map_id in self.WAVE_MEMORIAL_MAP_IDS:
                    map_bgm_choices[str(map_id)] = list(
                        self.WAVE_MEMORIAL_BGM_CHOICES
                    )
            map_data["_waveMemorialSnowMapIds"] = (
                {
                    str(map_id): True
                    for map_id in self.WAVE_MEMORIAL_SNOW_MAP_IDS
                }
                if wave_memorial_music_active
                else {}
            )
            map_data["_mapBgmChoices"] = map_bgm_choices
            payload["mapData"] = map_data
            payload["keyData"] = {
                str(key): {
                    "action": binding.action,
                    "position": binding.position,
                    "type": binding.type,
                }
                for key, binding in sorted(self.store.state.keymap.items())
            }
            self.send_original_packet(
                ServerOpcode.CHAR_CONFIG,
                build_original_object_buffer(payload),
            )
            current_override = EDITOR_RUNTIME.entities("maps").get(
                str(self.character.map_id)
            )
            current_info = (
                current_override.get("info")
                if isinstance(current_override, dict)
                else None
            )
            if isinstance(current_info, dict) and isinstance(
                current_info.get("bgmSchedule"), list
            ):
                self.last_scheduled_map_bgm = (
                    self._scheduled_bgm_track(current_info) or ""
                )
            self.last_world_boss_music_active = world_boss_music_active
            self.last_wave_memorial_music_active = wave_memorial_music_active
            return
        config_values = [self._format_config_value(config.get(name)) for name in CHAR_CONFIG_FIELDS]
        key_data = "@".join(
            f"{key}&{binding.action}&{binding.position}&{binding.type}"
            for key, binding in sorted(self.store.state.keymap.items())
        ) or "-"
        config_values.append(key_data)
        config_values.extend(
            self._format_config_value(config.get(name))
            for name in CHAR_CONFIG_EXTENDED_FIELDS
        )
        self.send_text(":".join([str(op(ServerOpcode.CHAR_CONFIG)), *config_values]))

    def handle_char_config(self, read_str: str) -> None:
        """Persist JSON settings from CharacterConfig.synch or answer a query."""
        payload = self._strip_timestamp(read_str).strip()
        if not payload or payload == "0":
            self._send_char_config()
            return
        try:
            config = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(config, dict):
            return
        supported_names = set(CHAR_CONFIG_FIELDS) | set(CHAR_CONFIG_EXTENDED_FIELDS)
        with self.store.lock:
            for name in supported_names:
                value = config.get(name)
                if isinstance(value, (bool, int, float, str)):
                    if name in {"auotReplyHpValue", "auotReplyMpValue"}:
                        value = max(1, min(99, self._safe_int(value, 70)))
                    self.store.state.character_config[name] = value
            raw_keymap = config.get("keyData")
            if isinstance(raw_keymap, dict):
                replacement_keymap: dict[int, KeyBindingState] = {}
                for raw_key, raw_binding in raw_keymap.items():
                    if not isinstance(raw_binding, dict):
                        continue
                    key = self._safe_int(raw_key, 0)
                    binding_type = self._safe_int(raw_binding.get("type"), 0)
                    if key <= 0 or binding_type == 0:
                        continue
                    replacement_keymap[key] = KeyBindingState(
                        action=self._safe_int(raw_binding.get("action"), 0),
                        position=self._safe_int(raw_binding.get("position"), 0),
                        type=binding_type,
                    )
                # CharacterConfig.synch sends a complete keyboard snapshot. Replacing
                # it prevents moved skills from surviving on their former keys.
                self.store.state.keymap = replacement_keymap
            self.store.save()

    @staticmethod
    def _format_config_value(value: Any) -> str:
        """Format values exactly as handleCharConfig expects after String.split."""
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is None:
            return "0"
        return str(value)

    def handle_biguan(self, read_str: str) -> None:
        """Query or claim the original offline cultivation rewards.

        The action byte is the first payload byte of AS3 `AllInOneProcessor`:
        `requestQueryBiguanGain():3271-3276` writes byte 2, `requestBiguan(useDouble)
        :4272-4278` writes byte 1 followed by byte(useDouble ? 1 : 0), and
        `requestAnswerBiguanProblem():3882-3889` writes byte 3 + int. The binary
        reader above (:12734-12742) already decodes exactly that shape, so the text
        path must not keep a separate 10/11 dialect.
        """
        fields = self._request_fields(read_str, ClientOpcode.BIGUAN)
        action = self._safe_int(fields[0], 2) if fields else 2
        if action == 1:
            # A missing second byte is the single reward; only an explicit 1 doubles.
            self._claim_biguan_rewards(
                use_double=len(fields) > 1 and self._safe_int(fields[1], 0) == 1
            )
            return
        if action == 0:
            with self.store.lock:
                progression = self.store.state.progression
                progression.biguan_seconds = 0
                progression.biguan_updated_at = int(time.time())
                self.store.save()
            self._send_biguan_info(0, 0, 0)
            return
        # Action 2 queries the current gain. Action 3 is a legacy quiz answer;
        # this local build has no random quiz and simply refreshes the same state.
        self._send_current_biguan_info()

    def _current_biguan_seconds(self) -> int:
        progression = self.store.state.progression
        elapsed = (
            max(0, int(time.time()) - progression.biguan_updated_at)
            if progression.biguan_updated_at > 0
            else 0
        )
        return min(
            self.BIGUAN_MAX_SECONDS,
            max(0, progression.biguan_seconds) + elapsed,
        )

    def _begin_online_biguan_period(self) -> None:
        """Start a new character's continuous online/offline accrual at first entry."""
        with self.store.lock:
            progression = self.store.state.progression
            if progression.biguan_updated_at <= 0:
                progression.biguan_updated_at = int(time.time())
                self.store.save()

    def _begin_offline_biguan_period(self) -> None:
        """Keep continuous accrual valid for legacy saves that lack a start time."""
        with self.store.lock:
            progression = self.store.state.progression
            if progression.biguan_updated_at <= 0:
                progression.biguan_updated_at = int(time.time())
                self.store.save()

    def _send_current_biguan_info(self) -> None:
        seconds = self._current_biguan_seconds()
        experience, chakra = self._calculate_biguan_rewards(seconds, False)
        self._send_biguan_info(seconds, experience, chakra)

    def _send_biguan_info(self, seconds: int, experience: int, chakra: int) -> None:
        self.send_json(
            {
                "jylx": ServerOpcode.BIGUAN_INFO,
                "seconds": max(0, seconds),
                "expGain": max(0, experience),
                "zqGain": max(0, chakra),
                "problem": 0,
            }
        )

    def _refresh_xiuxing_daily(self) -> None:
        """Reset the authored cultivation-event limits at the local day boundary."""
        day_key = self._activity_day_key()
        progression = self.store.state.progression
        if progression.xiuxing_day_key == day_key:
            return
        with self.store.lock:
            progression.xiuxing_day_key = day_key
            progression.xiuxing_index = 0
            progression.xiuxing_cooldown_until = 0
            progression.xiuxing_problem_id = 0
            progression.xiuxing_xianfa_index = 0
            progression.xiuxing_yueli_index = 0
            self.store.save()

    def _choose_xiuxing_problem(self) -> int:
        """Choose a stable daily question without trusting any client-supplied ID."""
        problems = sorted(GAME_DATA_CATALOG.xiuxing_problems())
        if not problems:
            return 0
        progression = self.store.state.progression
        salt = sum(ord(character) for character in progression.xiuxing_day_key)
        offset = self.character.character_id + progression.xiuxing_index + salt
        problem_id = problems[offset % len(problems)]
        if len(problems) > 1 and problem_id == progression.xiuxing_problem_id:
            problem_id = problems[(offset + 1) % len(problems)]
        return problem_id

    def _xiuxing_status(self) -> dict[str, Any]:
        self._refresh_xiuxing_daily()
        progression = self.store.state.progression
        if (
            progression.xiuxing_index < self.XIUXING_COUNT
            and progression.xiuxing_problem_id not in GAME_DATA_CATALOG.xiuxing_problems()
        ):
            with self.store.lock:
                progression.xiuxing_problem_id = self._choose_xiuxing_problem()
                self.store.save()
        return {
            "count": self.XIUXING_COUNT,
            "index": progression.xiuxing_index,
            "problem": progression.xiuxing_problem_id,
            "remaining": max(0, progression.xiuxing_cooldown_until - int(time.time())),
        }

    def _send_xiuxing_bootstrap(self) -> None:
        if self.character.level >= self._safe_int(
            GAME_DATA_CATALOG.xiuxing_info().get("reqLevel"), 30
        ):
            self._send_xiuxing_packet(1, self._xiuxing_status())
        progression = self.store.state.progression
        self._send_xiuxing_packet(
            101,
            {
                "cash": self.XIUXING_XIANFA_COST,
                "count": self.XIUXING_XIANFA_COUNT,
                "index": progression.xiuxing_xianfa_index,
                "zq": self.XIUXING_XIANFA_GAIN,
            },
        )
        self._send_xiuxing_packet(
            102,
            {
                "cost": self.XIUXING_YUELI_COST,
                "count": self.XIUXING_YUELI_COUNT,
                "gain": self.XIUXING_YUELI_GAIN,
                "index": progression.xiuxing_yueli_index,
                "loginFlag": 1,
                "yueli": float(progression.pve_points),
            },
        )

    def handle_xiuxing(self, read_str: str) -> None:
        """Settle Nya 2.0.8 cultivation questions and its two daily purchases."""
        payload = self._strip_timestamp(read_str).strip()
        prefix = f"{op(ClientOpcode.XIUXING)}:"
        if payload.startswith(prefix):
            payload = payload[len(prefix):]
        raw_action, separator, raw_data = payload.partition(":")
        action = self._safe_int(raw_action, -1)
        try:
            data = json.loads(raw_data) if separator and raw_data else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        self._refresh_xiuxing_daily()
        if action == 1:
            self._answer_xiuxing(self._safe_int(data.get("selection"), -1))
        elif action == 2:
            self._clear_xiuxing_cooldown()
        elif action == 101:
            self._buy_xianfa()
        elif action == 102:
            self._buy_yueli()

    def _answer_xiuxing(self, selection: int) -> None:
        status = self._xiuxing_status()
        progression = self.store.state.progression
        if (
            selection not in {0, 1}
            or progression.xiuxing_index >= self.XIUXING_COUNT
            or status["remaining"] > 0
        ):
            self._send_xiuxing_packet(1, status)
            return
        problem = GAME_DATA_CATALOG.xiuxing_problems().get(
            progression.xiuxing_problem_id, {}
        )
        answer = problem.get(str(selection)) if isinstance(problem, dict) else None
        prize = answer.get("prize") if isinstance(answer, dict) else None
        if not isinstance(prize, dict):
            self._send_xiuxing_packet(1, status)
            return

        try:
            experience_multiplier = max(0.0, float(prize.get("exp", 0)))
        except (TypeError, ValueError, OverflowError):
            experience_multiplier = 0.0
        # Xiuxing GameData stores experience as a level-threshold multiplier:
        # 0.4 means 40%, while 2.5 means 250%. Converting it to int first made
        # every authored reward below 1.0 silently grant no experience.
        experience = int(
            self._experience_required_for_level(self.character.level)
            * experience_multiplier
        )
        money = max(0, self._safe_int(prize.get("money"), 0)) * 100
        bound_money = max(0, self._safe_int(prize.get("moneybind"), 0)) * 100
        chakra = max(0, self._safe_int(prize.get("zq"), 0)) * 100
        yueli = max(0, self._safe_int(prize.get("yueli"), 0)) * 100
        coupon = max(0, self._safe_int(prize.get("cashbind"), 0)) * 100
        cooldown_seconds, _ = GAME_DATA_CATALOG.xiuxing_cooldown(
            progression.xiuxing_index
        )
        with self.store.lock:
            self.store.state.money += money
            self.store.state.bound_money += bound_money
            self.store.state.coupon_money += coupon
            self._add_zq(chakra)
            progression.pve_points += yueli
            progression.xiuxing_index += 1
            progression.xiuxing_cooldown_until = int(time.time()) + cooldown_seconds
            progression.xiuxing_problem_id = (
                self._choose_xiuxing_problem()
                if progression.xiuxing_index < self.XIUXING_COUNT
                else 0
            )
            self.store.save()

        updates: dict[StatType, int] = {}
        if money:
            updates[StatType.MONEY] = self.store.state.money
        if bound_money:
            updates[StatType.MONEY_BIND] = self.store.state.bound_money
        if chakra:
            updates[StatType.ZQ] = self.character.zq
        if coupon:
            updates[StatType.CASH_BIND] = self.store.state.coupon_money
        if updates:
            self._send_stats(updates)
        if experience:
            self._grant_experience(experience)
        self._send_xiuxing_packet(1, self._xiuxing_status())
        rewards = []
        for label, value in (
            ("经验", experience),
            ("金币", money),
            ("绑定金币", bound_money),
            ("精华", chakra),
            ("阅历", yueli),
            ("点券", coupon),
        ):
            if value:
                rewards.append(f"{label} {value}")
        if rewards:
            self._send_native_server_message("获得" + "，".join(rewards), 16)

    def _buy_xianfa(self) -> None:
        progression = self.store.state.progression
        if progression.xiuxing_xianfa_index >= self.XIUXING_XIANFA_COUNT:
            self._send_xiuxing_bootstrap()
            return
        if self.store.state.cash_money < self.XIUXING_XIANFA_COST:
            self._send_native_server_message(
                f"元宝不足! 需要{self.XIUXING_XIANFA_COST}元宝", 5
            )
        else:
            with self.store.lock:
                self.store.state.cash_money -= self.XIUXING_XIANFA_COST
                self._add_zq(self.XIUXING_XIANFA_GAIN)
                progression.xiuxing_xianfa_index += 1
                self.store.save()
            self.handle_cash_money("")
            self._send_stats({StatType.ZQ: self.character.zq})
        self._send_xiuxing_packet(
            101,
            {
                "cash": self.XIUXING_XIANFA_COST,
                "count": self.XIUXING_XIANFA_COUNT,
                "index": progression.xiuxing_xianfa_index,
                "zq": self.XIUXING_XIANFA_GAIN,
            },
        )

    def _buy_yueli(self) -> None:
        progression = self.store.state.progression
        purchased = False
        if progression.xiuxing_yueli_index < self.XIUXING_YUELI_COUNT:
            if self.store.state.cash_money < self.XIUXING_YUELI_COST:
                self._send_native_server_message(
                    f"元宝不足! 需要{self.XIUXING_YUELI_COST}元宝", 5
                )
            else:
                with self.store.lock:
                    self.store.state.cash_money -= self.XIUXING_YUELI_COST
                    progression.pve_points += self.XIUXING_YUELI_GAIN
                    progression.xiuxing_yueli_index += 1
                    self.store.save()
                    purchased = True
                self.handle_cash_money("")
        if purchased:
            # The XIUXING packet refreshes the purchase window; the PVE packet
            # is what immediately settles the new YueLi in every other panel.
            self._send_pve_status()
        self._send_xiuxing_packet(
            102,
            {
                "cost": self.XIUXING_YUELI_COST,
                "count": self.XIUXING_YUELI_COUNT,
                "gain": self.XIUXING_YUELI_GAIN,
                "index": progression.xiuxing_yueli_index,
                # 0 is an interactive refresh. The native window calls setData(),
                # which re-enables its button after every successful purchase.
                "loginFlag": 0,
                "yueli": float(progression.pve_points),
            },
        )

    def handle_hang_action(self, read_str: str) -> None:
        """Track the original client's start/stop auto-battle toggle."""
        fields = self._request_fields(read_str, ClientOpcode.HANG_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == 0:
            self.hang_active = True
        elif action == 1:
            self.hang_active = False

    def _reset_xiulian_stats(self) -> None:
        self.xiulian_started_at = 0.0
        self.xiulian_total_damage = 0
        self.xiulian_max_hit = 0
        self.xiulian_character_damage = 0
        self.xiulian_an_qi_damage = 0
        self.xiulian_reflect_damage = 0
        self.xiulian_last_push_at = 0.0

    def _xiulian_stats(self, now: float | None = None) -> dict[str, Any]:
        current = time.monotonic() if now is None else now
        used = (
            min(self.xiulian_duration, max(0, int(current - self.xiulian_started_at)))
            if self.xiulian_started_at > 0
            else 0
        )
        denominator = max(1.0, current - self.xiulian_started_at) if self.xiulian_started_at else 1.0
        return {
            "selectedMobId": self.xiulian_selected_mob_id,
            "stayStill": self.xiulian_stay_still,
            "hasSummonedMonster": self.xiulian_has_summoned,
            "totalDamage": self.xiulian_total_damage,
            "dps": round(self.xiulian_total_damage / denominator, 1) if used else 0,
            "maxHit": self.xiulian_max_hit,
            "characterDamage": self.xiulian_character_damage,
            "anQiDamage": self.xiulian_an_qi_damage,
            "reflectDamage": self.xiulian_reflect_damage,
            "usedSeconds": used,
            "remainSeconds": max(0, self.xiulian_duration - used),
            "running": self.xiulian_running,
        }

    def _send_xiulian_action(self, action: int, data: dict[str, Any]) -> None:
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.XIULIAN_ACTION,
                struct.pack("<B", action & 0xFF) + build_original_object_buffer(data),
            )
            return
        self.send_text(
            f"{op(ServerOpcode.XIULIAN_ACTION)}:{action}:"
            + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        )

    def handle_xiulian_action(self, read_str: str) -> None:
        """Implement Nya's native damage-test controls on visible copy 10."""
        payload = self._strip_timestamp(read_str)
        prefix, separator, remainder = payload.partition(":")
        if not separator or prefix != str(op(ClientOpcode.XIULIAN_ACTION)):
            return
        raw_action, separator, raw_data = remainder.partition(":")
        action = self._safe_int(raw_action, -1)
        try:
            data = json.loads(raw_data) if separator and raw_data else {}
        except json.JSONDecodeError:
            data = {}
        if self.active_copy_id != self.XIULIAN_COPY_ID or self.character.map_id != self.XIULIAN_MAP_ID:
            self._send_system_chat("只有进入Nya修炼场后才能使用修炼设置。")
            return
        if self._safe_int(data.get("copyId"), self.XIULIAN_CLIENT_COPY_ID) != self.XIULIAN_CLIENT_COPY_ID:
            return
        if action == 1:
            if self.xiulian_running:
                self._send_system_chat("伤害测试进行中，不能更换怪物。")
                return
            self._summon_xiulian_monster(
                self._safe_int(data.get("mobId"), self.xiulian_selected_mob_id),
                bool(data.get("stayStill", True)),
            )
            self._send_xiulian_action(1, self._xiulian_stats())
            return
        if action == 2:
            if self.xiulian_running:
                self._send_system_chat("请先结束当前伤害测试。")
                return
            monster = self.monsters.pop(self.XIULIAN_MONSTER_OBJECT_ID, None)
            if monster is not None:
                self._send_visible(
                    f"{op(ServerOpcode.KILL_MONSTER)}:{monster.object_id}:"
                    f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
                )
            self.xiulian_has_summoned = False
            self._send_xiulian_action(1, self._xiulian_stats())
            return
        if action == 3:
            duration = self._safe_int(data.get("duration"), 60)
            if duration not in self.XIULIAN_ALLOWED_DURATIONS:
                duration = 60
            mob_id = self._safe_int(data.get("mobId"), self.xiulian_selected_mob_id)
            stay_still = bool(data.get("stayStill", True))
            if not self.xiulian_has_summoned or self.xiulian_selected_mob_id != mob_id:
                if not self._summon_xiulian_monster(mob_id, stay_still):
                    return
            monster = self.monsters.get(self.XIULIAN_MONSTER_OBJECT_ID)
            if monster is not None:
                monster.hp = monster.max_hp
            self.xiulian_duration = duration
            self._reset_xiulian_stats()
            self.xiulian_started_at = time.monotonic()
            self.xiulian_running = True
            self._send_xiulian_action(2, self._xiulian_stats())
            return
        if action == 4:
            self.xiulian_running = False
            self._send_xiulian_action(2, self._xiulian_stats())
            self._leave_active_copy()
            return
        if action == 5 and not self.xiulian_running:
            self._reset_xiulian_stats()
            self._send_xiulian_action(5, self._xiulian_stats())

    @staticmethod
    def _current_week_key() -> int:
        today = date.today()
        year, week, _ = today.isocalendar()
        return year * 100 + week

    @classmethod
    def _activity_window_state(
        cls,
        config: dict[str, Any],
        now_epoch: float | None = None,
    ) -> tuple[bool, int]:
        """Resolve battlefield `days/timeBegin/timeEnd` using ISO weekday numbers."""
        begin = GAME_DATA_CATALOG._event_clock_values(config.get("timeBegin"))
        end = GAME_DATA_CATALOG._event_clock_values(config.get("timeEnd"))
        days = tuple(
            int(value)
            for value in str(config.get("days") or "").split(",")
            if str(value).strip().isdigit() and 1 <= int(value) <= 7
        )
        if not begin or not end or not days:
            return False, 0
        begin_seconds = begin[0][0] * 3600 + begin[0][1] * 60 + begin[0][2]
        end_seconds = end[0][0] * 3600 + end[0][1] * 60 + end[0][2]
        duration = (end_seconds - begin_seconds) % 86_400
        if duration <= 0:
            duration = 86_400
        now = time.time() if now_epoch is None else float(now_epoch)
        current = datetime.fromtimestamp(now)
        candidates = []
        for offset in range(-7, 8):
            candidate_date = current.date() + timedelta(days=offset)
            if candidate_date.isoweekday() not in days:
                continue
            candidates.append(
                datetime.combine(
                    candidate_date,
                    datetime.min.time().replace(
                        hour=begin[0][0], minute=begin[0][1], second=begin[0][2]
                    ),
                ).timestamp()
            )
        previous = max((value for value in candidates if value <= now), default=0)
        following = min((value for value in candidates if value > now), default=0)
        if previous and now < previous + duration:
            return True, max(0, int(previous + duration - now))
        return False, max(0, int(following - now)) if following else 0

    @staticmethod
    def _closest_numeric_mapping_value(rows: Any, level: int) -> int:
        if not isinstance(rows, dict):
            return 0
        candidates = []
        for raw_level, raw_value in rows.items():
            try:
                numeric_level = int(str(raw_level).replace("level", ""))
                numeric_value = int(float(raw_value))
            except (TypeError, ValueError):
                continue
            candidates.append((abs(numeric_level - level), numeric_level, numeric_value))
        return min(candidates)[2] if candidates else 0

    def _send_chest_spawn(self, chest: ChestState) -> None:
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.BAO_XIANG_ACTION,
                struct.pack(
                    "<BiiBhh",
                    0,
                    chest.object_id,
                    chest.type_id,
                    int(chest.open),
                    self._short_coordinate(chest.x),
                    self._short_coordinate(chest.y),
                ),
            )
            return
        self.send_text(
            f"{op(ServerOpcode.BAO_XIANG_ACTION)}:0:{chest.object_id}:"
            f"{chest.type_id}:{int(chest.open)}:{chest.x}:{chest.y}"
        )

    def _send_chest_status(self, chest: ChestState) -> None:
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.BAO_XIANG_ACTION,
                struct.pack("<BiB", 2, chest.object_id, int(chest.open)),
            )
            return
        self.send_text(
            f"{op(ServerOpcode.BAO_XIANG_ACTION)}:2:{chest.object_id}:{int(chest.open)}"
        )

    def _send_chest_destroy(self, object_id: int) -> None:
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.BAO_XIANG_ACTION,
                struct.pack("<Bi", 1, object_id),
            )
            return
        self.send_text(f"{op(ServerOpcode.BAO_XIANG_ACTION)}:1:{object_id}")

    def handle_bao_xiang_action(self, read_str: str) -> None:
        """Open and loot hidden-copy chests with the original key and item protocol."""
        fields = self._request_fields(read_str, ClientOpcode.BAO_XIANG_ACTION)
        if len(fields) < 2:
            return
        action = self._safe_int(fields[0], -1)
        object_id = self._safe_int(fields[1], 0)
        chest = self.chests.get(object_id)
        if chest is None or self.active_copy_finished:
            return
        if action == 0:
            if not chest.open:
                with self.store.lock:
                    changes = self._consume_inventory_quantity(16_000_053, 1)
                    if not changes:
                        self._send_native_server_message("背包中没有宝箱钥匙。", 16)
                        return
                    chest.open = True
                    reward = self._roll_chest_reward(chest)
                    chest.rewards = [reward] if reward is not None else []
                    self.store.save()
                for item, removed in changes:
                    if removed:
                        self._send_inventory_clear(item.slot, InventoryType.BAG)
                    else:
                        self._send_inventory_update(item, from_drop=0)
            self._send_chest_status(chest)
            self._send_chest_items(chest)
            return
        if action == 1:
            return
        if action not in {2, 3} or not chest.open or not chest.rewards:
            return
        requested = self._safe_int(fields[2], -1) if len(fields) > 2 else -1
        rewards = (
            list(chest.rewards)
            if action == 3
            else [
                next(
                    (
                        item
                        for index, item in enumerate(chest.rewards)
                        if requested in {index, item.item_id, item.unique_id}
                    ),
                    chest.rewards[0],
                )
            ]
        )
        requirements = [(item.item_id, item.quantity) for item in rewards]
        if not self._has_inventory_capacity(requirements):
            self._send_native_server_message("背包空间不足，无法领取宝箱奖励。", 16)
            return
        granted: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            for reward in rewards:
                granted.append(self._add_inventory_item(reward.item_id, reward.quantity))
                chest.rewards.remove(reward)
            self.store.save()
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        if chest.rewards:
            self._send_chest_items(chest)
            return
        self.chests.pop(object_id, None)
        self._send_chest_destroy(object_id)
        if not self.chests:
            for member in self._active_copy_members():
                member._complete_active_copy()

    def _spawn_escort_actor(self) -> None:
        """Spawn the authored Naruto escort with the target coordinates used by client AI."""
        plan = GAME_DATA_CATALOG.escort_copy_plan(self.character.level)
        if plan is None:
            self._send_system_chat("护送配置缺失，无法生成鸣人。")
            return
        template_id, (spawn_x, spawn_y), (target_x, target_y) = plan
        definition = GAME_DATA_CATALOG.get_monster_definition(template_id)
        actor = MonsterState(
            object_id=6_900,
            template_id=template_id,
            x=spawn_x,
            y=spawn_y,
            foothold=0,
            first_attack=0,
            max_hp=definition.max_hp,
            hp=definition.max_hp,
            experience=0,
            spawn_x=spawn_x,
            spawn_y=spawn_y,
            spawn_foothold=0,
            base_max_hp=definition.max_hp,
            base_experience=0,
            respawn_seconds=24 * 60 * 60,
            attacked_by_mob=True,
            target_x=target_x,
            target_y=target_y,
            immobile=True,
            copy_spawned_at=time.monotonic(),
        )
        self.monsters[actor.object_id] = actor
        self._send_visible(self._monster_spawn_payload(actor))
        self._assign_monster_control(actor)

    def _character_info_session(self, target_id: int) -> FakeFlashSession | None:
        """Resolve self, an online peer, or a view of one persisted character."""
        if target_id in (0, self.character.character_id):
            return self
        online = (
            self.hub.session_for_character(target_id)
            if self.hub is not None
            else None
        )
        if online is not None:
            return online
        owner = self.accounts.character_owner(target_id)
        if owner is None:
            return None
        account, character = owner
        save_path = self.accounts.character_path(character)
        if not save_path.is_file():
            return None
        persisted = FakeFlashSession(
            self.conn,
            self.address,
            self.lan_ip,
            SinglePlayerStore(save_path),
            self.hub,
        )
        persisted.account_id = int(account.get("id", 0))
        persisted.account_name = str(account.get("username", ""))
        persisted.selected_character_id = int(character.get("id", target_id))
        return persisted

    def _send_target_player_info(self, target: FakeFlashSession) -> None:
        """Populate DetailsWindow so its built-in multiplayer action buttons become visible."""
        self.send_text(
            f"{op(ServerOpcode.TARGET_INFO)}:{target.character.character_id}:1:"
            f"{target.character.character_id}:{target.character.hp}:"
            f"{target._current_max_hp()}:{target._client_visible_mp()}:"
            f"{target._current_max_mp()}"
        )

    def _full_character_info_fields(
        self,
        opcode: ServerOpcode = ServerOpcode.CHAR_INFO,
        action: int = 0,
    ) -> list[int | str]:
        """Build CharacterFullInfo.decode2's complete field sequence."""
        progression = self.store.state.progression
        achievement_points = sum(
            definition.point for definition in self._gained_achievement_definitions()
        )
        pets = "@".join(
            self._encode_pet(pet)
            for pet in sorted(self.store.state.pets.values(), key=lambda value: value.unique_id)
        ) or "-"
        anqi_stage = max(1, progression.stages.get("手里剑", 1))
        anqi_level = min(4, max(1, progression.stages.get("手里剑:等级", 1)))
        anqi_master = max(0, progression.stage_progress.get("手里剑", 0))
        rouquan_stage = max(1, progression.stages.get("柔拳", 1))
        lunhui_stage = max(1, progression.stages.get("轮眼", 1))
        jieyin_stage = max(1, progression.stages.get("结印", 1))
        xielunyan_stage = max(1, progression.stages.get("写轮眼", 1))
        xielunyan_progress = max(
            0,
            progression.stage_progress.get("写轮眼", 0),
        )
        spirit_items = "@".join(
            f"{item.item_id}&{item.color}&{item.slot}&{item.experience}&{item.level}"
            for item in sorted(progression.spirit_items, key=lambda value: value.slot)
        ) or "-"
        mai_list_id = self._current_mai_list_id()
        mai_opened_count = self._mai_completed_gate_count(mai_list_id)
        fields: list[int | str] = [
            op(opcode), int(action), self.character.character_id,
            self.character.name, self.character.level, self.character.job,
            self._current_character_face(),
            self._current_family_name(), "-",
            self.character.shengwang, self.character.crime, self.character.exp,
            self._experience_required_for_level(self.character.level),
            self.character.zq, 10, self.character.hp, self._current_max_hp(),
            self._client_visible_mp(), self._current_max_mp(), self._current_attack(),
            self._current_defence(), self._current_critical(), self._current_evasion(),
            self._current_attack_speed(), self._current_walk_speed(),
            max((skill.level for skill in self.store.state.skills.values()), default=0),
            mai_list_id, mai_opened_count, achievement_points, self._character_info_equipment(),
            self._special_equipped_payload("ShenQi"),
            self._special_equipped_payload("HunJie"), pets,
            self._special_equipped_payload("LingQi"), anqi_stage, anqi_level, anqi_master,
            self._growth_attribute_bonuses()[CultivationAttribute.ANQI_TRIGGER],
            spirit_items, rouquan_stage, progression.stage_progress.get("柔拳", 0),
            lunhui_stage, progression.stage_progress.get("轮眼", 0), "-",
            jieyin_stage, progression.stage_progress.get("结印", 0),
            xielunyan_stage, xielunyan_progress,
            len(self.store.state.card_claimed_nodes),
            GAME_DATA_CATALOG.card_node_count,
            len(self.store.state.transform_card_storage),
            len(GAME_DATA_CATALOG.permanent_transform_card_ids)
            + len(GAME_DATA_CATALOG.permanent_pet_transform_card_ids),
        ]
        return fields

    def _send_full_character_info(self) -> None:
        """Send the legacy profile plus optional local multiplayer progress fields."""
        self.send_text(
            ":".join(str(value) for value in self._full_character_info_fields())
        )

    def _send_simple_character_info(self) -> None:
        """Send CharacterSimpleInfo.decode2's compact equipment preview."""
        self.send_text(
            ":".join(str(value) for value in self._simple_character_info_fields())
        )

    def _simple_character_info_fields(self) -> list[int | str]:
        """Build CharacterSimpleInfo.decode2 for self or a requesting peer."""
        active_pet = next(
            (
                pet for pet in self.store.state.pets.values()
                if pet.position != op(PetPosition.BAG)
            ),
            None,
        )
        fields: list[int | str] = [
            op(ServerOpcode.CHAR_INFO), 1, self.character.character_id,
            self._current_character_face(), 0, 0,
            self._character_info_equipment(),
            self._special_equipped_payload("ShenQi"),
            self._special_equipped_payload("HunJie"),
            active_pet.item_id if active_pet is not None else 0,
            self._special_equipped_payload("LingQi"),
        ]
        return fields

    _monster_hp_percent = staticmethod(monster_hp_percent)

    _spirit_level_for_experience = staticmethod(spirit_level_for_experience)

    def _persisted_competition_states(
        self,
    ) -> list[tuple[int, dict[str, Any], SinglePlayerState]]:
        """Load stable account-owned competition rows, including offline entrants."""
        rows: list[tuple[int, dict[str, Any], SinglePlayerState]] = []
        seen: set[int] = set()
        for account_id, summary in self.accounts.characters():
            character_id = self._safe_int(summary.get("id"), 0)
            if character_id <= 0 or character_id in seen:
                continue
            seen.add(character_id)
            online = (
                self.hub.session_for_character(character_id)
                if self.hub is not None
                else None
            )
            if character_id == self.character.character_id:
                state = self.store.state
            elif online is not None:
                state = online.store.state
            else:
                save_path = self.accounts.character_path(summary)
                if not save_path.is_file():
                    continue
                try:
                    state = SinglePlayerStore(save_path).state
                except (OSError, TypeError, ValueError, json.JSONDecodeError):
                    continue
            rows.append((account_id, summary, state))
        if self.character.character_id not in seen:
            rows.append((self.account_id, {}, self.store.state))
        return rows

    @staticmethod
    def _chunin_season_key(now: datetime | None = None) -> str:
        current = now or datetime.now()
        monday = current.date() - timedelta(days=current.weekday())
        return monday.isoformat()

    @staticmethod
    def _chunin_phase(now: datetime | None = None) -> tuple[str, int, int]:
        """Return phase, round stage, and seconds remaining for the weekly exam."""
        current = now or datetime.now()
        seconds = current.hour * 3600 + current.minute * 60 + current.second
        weekday = current.isoweekday()
        if weekday < 6 or (weekday == 6 and seconds < 20 * 3600):
            return "signup", 0, max(0, 20 * 3600 - seconds) if weekday == 6 else 0
        if weekday == 6:
            if 20 * 3600 <= seconds < 20 * 3600 + 20 * 60:
                return "group", 0, 20 * 3600 + 20 * 60 - seconds
            if 20 * 3600 + 30 * 60 <= seconds < 20 * 3600 + 50 * 60:
                return "revival", 0, 20 * 3600 + 50 * 60 - seconds
            return "rest", 0, 0
        if weekday == 7:
            for stage, start_minute in enumerate((20 * 60, 20 * 60 + 30, 21 * 60, 21 * 60 + 30, 22 * 60), 1):
                start = start_minute * 60
                if start <= seconds < start + 20 * 60:
                    return "round", stage, start + 20 * 60 - seconds
            return "rest", 0, 0
        return "closed", 0, 0

    def _prepare_chunin_season(self) -> ChuninTournamentState | None:
        if self.hub is None:
            return None
        season_key = self._chunin_season_key()
        with self.hub.lock:
            if self.hub.chunin.season_key != season_key:
                self.hub.chunin = ChuninTournamentState(season_key=season_key)
                self.hub.persist_chunin()
            return self.hub.chunin

    def _register_or_enter_chunin(self) -> None:
        tournament = self._prepare_chunin_season()
        if tournament is None:
            return
        phase, _, _ = self._chunin_phase()
        character_id = self.character.character_id
        entry = tournament.entries.get(character_id)
        if entry is None:
            if phase != "signup":
                self._send_native_server_message("本周中忍考试报名已结束。", 16)
                return
            if not self._has_stage_seven_pet():
                self._send_native_server_message("报名需要拥有7阶及以上宠物。", 16)
                return
            with self.hub.lock:
                used_slots = {value.slot for value in tournament.entries.values()}
                slot = next((value for value in range(32) if value not in used_slots), -1)
                if slot < 0:
                    self._send_native_server_message("本周32个参赛名额已满。", 16)
                    return
                entry = ChuninEntry(
                    character_id=character_id,
                    name=self.character.name,
                    slot=slot,
                    rank=slot + 1,
                    next_war_time=self._chunin_next_round_timestamp(0),
                )
                tournament.entries[character_id] = entry
                self.hub.persist_chunin()
            ticket_id = 16_000_065 + slot
            with self.store.lock:
                if self._has_inventory_capacity([(ticket_id, 1)]):
                    item, created = self._add_inventory_item(ticket_id, 1, can_trade=False)
                else:
                    item = None
                    created = False
                self.store.save()
            if item is not None:
                if created:
                    self._send_inventory_add(item, from_drop=0)
                else:
                    self._send_inventory_update(item, from_drop=0)
            self._send_native_server_message("中忍考试报名成功。", 16)
            self._send_chunin_results()
            return
        if phase in {"group", "revival", "round"}:
            self._enter_chunin_match(entry, phase)
        else:
            self._send_chunin_results()

    @staticmethod
    def _chunin_next_round_timestamp(stage: int) -> int:
        now = datetime.now()
        saturday = now.date() + timedelta(days=(5 - now.weekday()) % 7)
        if stage <= 0:
            target = datetime.combine(saturday, datetime.min.time()).replace(hour=20)
        else:
            sunday = saturday + timedelta(days=1)
            minute_offsets = (0, 30, 60, 90, 120)
            offset = minute_offsets[min(4, max(0, stage - 1))]
            target = datetime.combine(sunday, datetime.min.time()) + timedelta(hours=20, minutes=offset)
        return int(target.timestamp())

    def _send_chunin_results(self) -> None:
        tournament = self._prepare_chunin_season()
        if tournament is None:
            return
        with self.hub.lock:
            by_slot = {entry.slot: entry for entry in tournament.entries.values()}
            rows = []
            for slot in range(32):
                entry = by_slot.get(slot)
                if entry is None:
                    rows.append("-1&0&&0&0")
                else:
                    rows.append(
                        f"{entry.character_id}&{entry.rank}&{entry.name}&"
                        f"{entry.support_count}&{entry.next_war_time}"
                    )
            supported_id = next(
                (
                    entry.character_id
                    for entry in tournament.entries.values()
                    if self.character.character_id in entry.supported_by
                ),
                0,
            )
            start_time = self._chunin_next_round_timestamp(0) - 20 * 3600
            support_round = 2 if supported_id else 1
            finished_round = tournament.finished_round
        self.send_text(
            f"{op(ServerOpcode.WAR_WORLDCUP)}:0:{'@'.join(rows)}:"
            f"{start_time}:{support_round}:{supported_id}:{finished_round}"
        )

    def _support_chunin_player(self, target_id: int) -> None:
        tournament = self._prepare_chunin_season()
        if tournament is None or target_id == self.character.character_id:
            return
        with self.hub.lock:
            target = tournament.entries.get(target_id)
            if target is None or self.character.character_id in target.supported_by:
                return
        changes = self._consume_inventory_quantity(16_000_097, 1)
        if not changes:
            self._send_native_server_message("助威需要消耗一个助威号角。", 16)
            return
        with self.store.lock:
            self.store.save()
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        with self.hub.lock:
            target.supported_by.append(self.character.character_id)
            target.support_count += 1
            self.hub.persist_chunin()
        self._send_chunin_results()

    def _enter_chunin_match(self, entry: ChuninEntry, phase: str) -> None:
        if entry.eliminated and phase != "revival":
            self._send_native_server_message("你已在本阶段被淘汰。", 16)
            return
        rules = GAME_DATA_CATALOG.war_worldcup_rules()
        maps = rules.get("map", {}) if isinstance(rules.get("map"), dict) else {}
        phase_name, stage, remaining = self._chunin_phase()
        if phase_name != phase:
            return
        map_id = self._safe_int(
            maps.get("mapRound" if phase == "round" else "mapGroup"),
            504_000_000 if phase == "round" else 505_000_000,
        )
        if self.chunin_active:
            return
        self.chunin_active = True
        self.chunin_return_map_id = self.character.map_id
        self.chunin_return_position = (self.x, self.y)
        self.chunin_revival_scrolls = 5 if phase == "round" else 0
        self.chunin_protect_until = time.monotonic() + 5
        self.pvp_mode = 4
        if phase == "round":
            self.chunin_opponent_id = self._chunin_round_opponent(entry, stage)
            pair_key = min(entry.slot, self._chunin_opponent_slot(entry.slot, stage))
            self.copy_instance_id = 9_200_000 + stage * 100 + pair_key
        else:
            self.chunin_opponent_id = 0
            self.copy_instance_id = 9_100_000 + (1 if phase == "revival" else 0)
        self._warp_to_map(map_id)
        self._send_character_info()
        self.send_text(f"{op(ServerOpcode.WAR_WORLDCUP)}:3:5")
        self.send_text(f"{op(ServerOpcode.WAR_WORLDCUP)}:5:{min(5, remaining)}")

    @staticmethod
    def _chunin_opponent_slot(slot: int, stage: int) -> int:
        block = 1 << max(1, stage)
        half = block // 2
        base = (slot // block) * block
        return base + ((slot - base + half) % block)

    def _chunin_round_opponent(self, entry: ChuninEntry, stage: int) -> int:
        if self.hub is None:
            return 0
        opponent_slot = self._chunin_opponent_slot(entry.slot, stage)
        with self.hub.lock:
            opponent = next(
                (
                    value
                    for value in self.hub.chunin.entries.values()
                    if value.slot == opponent_slot
                    and not value.eliminated
                    and value.stage >= stage - 1
                ),
                None,
            )
        return opponent.character_id if opponent is not None else 0

    def _enter_chunin_spectator_map(self) -> None:
        tournament = self._prepare_chunin_season()
        if tournament is None:
            return
        supported = next(
            (
                entry
                for entry in tournament.entries.values()
                if self.character.character_id in entry.supported_by
            ),
            None,
        )
        if supported is None:
            self._send_native_server_message("请先选择一名参赛玩家助威。", 16)
            return
        self._enter_chunin_match(supported, "group")

    def _leave_chunin(self) -> None:
        if not self.chunin_active or self.chunin_return_map_id is None:
            return
        return_map = self.chunin_return_map_id
        return_position = self.chunin_return_position
        self.chunin_active = False
        self.chunin_return_map_id = None
        self.chunin_return_position = None
        self.chunin_opponent_id = 0
        self.chunin_revival_scrolls = 0
        self.chunin_protect_until = 0.0
        self.copy_instance_id = 0
        self.pvp_mode = 1
        self._warp_to_map(return_map, exact_position=return_position)
        self._send_character_info()

    def _record_chunin_defeat(self, attacker: FakeFlashSession) -> None:
        if not self.chunin_active or not attacker.chunin_active:
            return
        phase, stage, _ = self._chunin_phase()
        if phase == "round" and self.chunin_revival_scrolls > 0:
            self.chunin_revival_scrolls -= 1
            with self.store.lock:
                self.character.hp = self._current_max_hp()
                self.character.mp = self._current_max_mp()
                self.store.save()
            self._clear_revive_state()
            self.chunin_protect_until = time.monotonic() + 5
            self._warp_to_map(504_000_000)
            self._send_stats({StatType.HP: self.character.hp, StatType.MP: self.character.mp})
            return
        tournament = self._prepare_chunin_season()
        if tournament is None:
            return
        with self.hub.lock:
            loser_entry = tournament.entries.get(self.character.character_id)
            winner_entry = tournament.entries.get(attacker.character.character_id)
            if loser_entry is not None:
                loser_entry.losses += 1
                loser_entry.eliminated = True
            if winner_entry is not None:
                winner_entry.wins += 1
                winner_entry.stage = max(winner_entry.stage, 1 if phase != "round" else stage)
                if phase == "revival":
                    winner_entry.eliminated = False
                winner_entry.next_war_time = self._chunin_next_round_timestamp(
                    min(5, winner_entry.stage + 1)
                )
            tournament.finished_round = max(tournament.finished_round, stage)
            if phase == "round" and stage == 5 and winner_entry is not None:
                tournament.champion_id = winner_entry.character_id
                tournament.champion_name = winner_entry.name
                winner_entry.rank = 1
            self.hub.persist_chunin()
        with self.store.lock:
            self.store.state.progression.chunin_losses += 1
            self.store.save()
        with attacker.store.lock:
            attacker.store.state.progression.chunin_wins += 1
            attacker.store.save()
        attacker.send_text(f"{op(ServerOpcode.WAR_WORLDCUP)}:1")
        attacker.send_text(f"{op(ServerOpcode.WAR_WORLDCUP)}:4:{max(1, 33 // (2 ** max(0, stage)))}")
        with self.store.lock:
            self.character.hp = self._current_max_hp()
            self.character.mp = self._current_max_mp()
            self.store.save()
        self._clear_revive_state()
        self._leave_chunin()

    def _tick_chunin(self) -> None:
        if not self.chunin_active:
            return
        phase, stage, remaining = self._chunin_phase()
        expected_map = 504_000_000 if phase == "round" else 505_000_000
        if (
            phase not in {"group", "revival", "round"}
            or self.character.map_id != expected_map
        ):
            self._leave_chunin()
            return
        if phase == "round" and self.chunin_opponent_id == 0:
            tournament = self._prepare_chunin_season()
            if tournament is not None:
                with self.hub.lock:
                    entry = tournament.entries.get(self.character.character_id)
                    if entry is not None and entry.stage < stage:
                        entry.stage = stage
                        entry.wins += 1
                        entry.next_war_time = self._chunin_next_round_timestamp(
                            min(5, stage + 1)
                        )
                        if stage == 5:
                            entry.rank = 1
                            tournament.champion_id = entry.character_id
                            tournament.champion_name = entry.name
                        tournament.finished_round = max(
                            tournament.finished_round, stage
                        )
                        self.hub.persist_chunin()
                self.send_text(f"{op(ServerOpcode.WAR_WORLDCUP)}:1")
            self._leave_chunin()
            return
        if remaining <= 0:
            self._leave_chunin()

    def handle_change_keymap(self, read_str: str) -> None:
        """Persist the JSON CocoKeyChangeList sent by the original shortcut editor."""
        payload = self._strip_timestamp(read_str)
        try:
            changes = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(changes, list):
            return
        with self.store.lock:
            for raw_change in changes:
                if not isinstance(raw_change, dict) or not isinstance(raw_change.get("binding"), dict):
                    continue
                key = self._safe_int(raw_change.get("key"), 0)
                binding = raw_change["binding"]
                binding_type = self._safe_int(binding.get("type"), 0)
                if key <= 0:
                    continue
                if binding_type == 0:
                    self.store.state.keymap.pop(key, None)
                    continue
                self.store.state.keymap[key] = KeyBindingState(
                    action=self._safe_int(binding.get("action"), 0),
                    type=binding_type,
                )
            self.store.save()

    def _send_second_level_password_response(
        self,
        action: int,
        *values: Any,
    ) -> None:
        """Encode one response exactly as SecondLevelPasswordProcessor reads it."""
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action in {0, 1, 2, 3, 4, 8}:
            body.extend(struct.pack("<i", self._safe_int(values[0], 0)))
        elif action == 5:
            body.extend(self._original_utf(str(values[0])))
            body.extend(self._original_utf(str(values[1])))
            body.extend(struct.pack("<i", self._safe_int(values[2], 0)))
        elif action in {6, 9}:
            body.extend(
                struct.pack(
                    "<ii",
                    self._safe_int(values[0], 0),
                    self._safe_int(values[1], 0),
                )
            )
        elif action == 7:
            pass
        elif action == 10:
            body.extend(struct.pack("<i", self._safe_int(values[0], 0)))
        else:
            raise ValueError(f"Unsupported second-level password response: {action}")
        self.send_original_packet(ServerOpcode.SECOND_LEVEL_PASSWORD, bytes(body))

    @staticmethod
    def _valid_second_level_password(value: str) -> bool:
        return 6 <= len(value) <= 14

    @staticmethod
    def _valid_second_level_answer(value: str) -> bool:
        return 1 <= len(value) <= 40

    def handle_second_level_password(self, read_str: str) -> None:
        """Implement Nya's complete second-level password state machine."""
        payload = self._strip_timestamp(read_str).strip()
        try:
            request = json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(request, dict):
            return
        action = self._safe_int(request.get("action"), -1)
        raw_values = request.get("values")
        values = [str(value) for value in raw_values] if isinstance(raw_values, list) else []

        with self.store.lock:
            state = self.store.state.second_level_password
            if action == 0:
                self._send_second_level_password_response(2, int(state.configured))
                return

            if action == 1:
                password = values[0] if len(values) > 0 else ""
                confirmation = values[1] if len(values) > 1 else ""
                success = (
                    not state.configured
                    and password == confirmation
                    and self._valid_second_level_password(password)
                )
                if success:
                    self.store.state.second_level_password = SecondLevelPasswordState(
                        password_hash=_hash_second_level_secret(password)
                    )
                    self.second_level_password_unlocked = False
                    self.store.save()
                self._send_second_level_password_response(0, int(success))
                return

            if action == 2:
                success = bool(
                    state.password_hash
                    and len(values) == 3
                    and 0 < len(values[0]) <= 80
                    and len(values[1]) <= 80
                    and len(values[2]) <= 80
                )
                if success:
                    state.contact_configured = True
                    self.store.save()
                self._send_second_level_password_response(3, int(success))
                return

            if action == 3:
                question1, answer1, question2, answer2 = (values + [""] * 4)[:4]
                success = (
                    bool(state.password_hash)
                    and state.contact_configured
                    and question1.strip() != question2.strip()
                    and self._valid_second_level_question(question1)
                    and self._valid_second_level_question(question2)
                    and self._valid_second_level_answer(answer1)
                    and self._valid_second_level_answer(answer2)
                )
                if success:
                    state.question1 = question1.strip()
                    state.answer1_hash = _hash_second_level_secret(answer1)
                    state.question2 = question2.strip()
                    state.answer2_hash = _hash_second_level_secret(answer2)
                    state.questions_confirmed = False
                    self.store.save()
                self._send_second_level_password_response(1, int(success))
                return

            if action == 4:
                question1, answer1, question2, answer2 = (values + [""] * 4)[:4]
                success = bool(
                    state.password_hash
                    and question1.strip() == state.question1
                    and question2.strip() == state.question2
                    and _verify_second_level_secret(answer1, state.answer1_hash)
                    and _verify_second_level_secret(answer2, state.answer2_hash)
                )
                if success:
                    state.questions_confirmed = True
                    state.update_attempts_remaining = SECOND_LEVEL_PASSWORD_ATTEMPTS
                    state.delete_attempts_remaining = SECOND_LEVEL_PASSWORD_ATTEMPTS
                    self.store.save()
                self._send_second_level_password_response(4, int(success))
                return

            if action == 5:
                self._send_second_level_password_response(
                    5,
                    state.question1 if state.configured else "",
                    state.question2 if state.configured else "",
                    state.delete_attempts_remaining if state.configured else 0,
                )
                return

            if action == 6:
                question1, answer1, question2, answer2 = (values + [""] * 4)[:4]
                success = bool(
                    state.configured
                    and question1.strip() == state.question1
                    and question2.strip() == state.question2
                    and _verify_second_level_secret(answer1, state.answer1_hash)
                    and _verify_second_level_secret(answer2, state.answer2_hash)
                )
                if success:
                    self.store.state.second_level_password = SecondLevelPasswordState()
                    self.second_level_password_unlocked = False
                    remaining = SECOND_LEVEL_PASSWORD_ATTEMPTS
                else:
                    state.delete_attempts_remaining = max(
                        0, state.delete_attempts_remaining - 1
                    )
                    remaining = state.delete_attempts_remaining
                self.store.save()
                self._send_second_level_password_response(9, int(success), remaining)
                return

            if action == 7:
                old_password, new_password, confirmation = (values + [""] * 3)[:3]
                success = bool(
                    state.configured
                    and _verify_second_level_secret(old_password, state.password_hash)
                    and new_password == confirmation
                    and self._valid_second_level_password(new_password)
                )
                if success:
                    state.password_hash = _hash_second_level_secret(new_password)
                    state.update_attempts_remaining = SECOND_LEVEL_PASSWORD_ATTEMPTS
                    self.second_level_password_unlocked = False
                else:
                    state.update_attempts_remaining = max(
                        0, state.update_attempts_remaining - 1
                    )
                self.store.save()
                self._send_second_level_password_response(
                    6,
                    int(success),
                    state.update_attempts_remaining,
                )
                return

            if action == 8:
                password = values[0] if values else ""
                success = bool(
                    state.configured
                    and _verify_second_level_secret(password, state.password_hash)
                )
                self.second_level_password_unlocked = success
                self._send_second_level_password_response(8, int(success))
                return

            if action == 9:
                self._send_second_level_password_response(
                    10,
                    state.update_attempts_remaining if state.configured else 0,
                )

    def _local_companion_row(self) -> str:
        """Encode the deterministic local companion in FriendProcessor's field order."""
        return (
            f"{self.LOCAL_COMPANION_ID}&0&101&0&1&{self.character.level}&"
            f"{self.LOCAL_COMPANION_NAME}&0&100&{int(time.time() * 1000)}&1"
        )

    def _send_pending_social(self) -> None:
        """Replay pending applications and persisted private messages on login."""
        if self.hub is None or not self.account_id:
            return
        self._send_pending_social_cues()
        for message in self.accounts.take_offline_messages(self.account_id):
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:7:"
                f"{int(message.get('fromCharacterId', 0))}:"
                f"{str(message.get('message', ''))}:"
                f"{str(message.get('fromName', '-'))}"
            )
        for gift in self.accounts.take_pending_flower_gifts(self.account_id):
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:44:"
                f"{int(gift.get('senderCharacterId', 0))}:"
                f"{self.character.character_id}:"
                f"{str(gift.get('senderName', '-'))}:"
                f"{max(1, int(gift.get('count', 1)))}:"
                f"{int(gift.get('flowerItemId', ROSE_ITEM_ID))}"
            )

    def _send_pending_social_cues(self) -> None:
        """Replay request icons after the Flash cue manager has initialized."""
        if self.hub is None or not self.account_id:
            return
        account = self.accounts.account_by_id(self.account_id)
        if account is None:
            return
        for requester_account_id in account.get("friendRequests", []):
            requester = self.accounts.account_by_id(int(requester_account_id))
            if requester is None or not requester.get("characters"):
                continue
            character = requester["characters"][0]
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:5:{int(character['id'])}:"
                f"{character.get('name', '-')}"
            )
        for student_account_id in account.get("tutorRequests", []):
            student = self.accounts.account_by_id(int(student_account_id))
            if student is None or not student.get("characters"):
                continue
            character = student["characters"][0]
            self.send_text(
                f"{op(ServerOpcode.TUTOR)}:4:{int(character['id'])}:"
                f"{character.get('name', '-')}"
            )
        for tutor_account_id in account.get("studentRequests", []):
            tutor = self.accounts.account_by_id(int(tutor_account_id))
            if tutor is None or not tutor.get("characters"):
                continue
            character = tutor["characters"][0]
            self.send_text(
                f"{op(ServerOpcode.TUTOR)}:5:{int(character['id'])}:"
                f"{character.get('name', '-')}"
            )
        for request in account.get("bondRequests", []):
            proposer = self.accounts.account_by_id(
                int(request.get("fromAccountId", 0))
            )
            if proposer is None or not proposer.get("characters"):
                continue
            character = proposer["characters"][0]
            online = self.hub.session_for_character(int(character.get("id", 0)))
            level = online.character.level if online else int(character.get("level", 1))
            job = online.character.job if online else int(character.get("job", 300))
            face = online._current_character_face() if online else int(character.get("face", 1))
            family = self.accounts.family_by_id(int(proposer.get("familyId", 0)))
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:17:{character.get('name', '-')}:"
                f"{level}:{job}:{family.get('name', '-') if family else '-'}:"
                f"{face}:{int(character.get('id', 0))}:"
                f"{int(request.get('itemId', 0))}"
            )
        spouse_account = self.accounts.account_by_id(
            int(account.get("spouseAccountId", 0))
        )
        if spouse_account is not None and spouse_account.get("characters"):
            spouse_character = spouse_account["characters"][0]
            pair_ring = int(account.get("bondItem", 0))
            if pair_ring:
                self._ensure_bond_skills(max(1, (pair_ring // 10_000) % 10))
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:13:"
                f"{int(spouse_character.get('id', 0))}:"
                f"{spouse_character.get('name', '-')}:"
                f"{int(spouse_character.get('job', 300))}:"
                f"{pair_ring}"
            )
        family_id = max(0, int(account.get("familyInviteId", 0)))
        if family_id:
            self._send_family_invitation(family_id)

    @staticmethod
    def _money_sell_denominations(is_jingbi: bool) -> list[int]:
        raw = GAME_DATA_CATALOG._decode_section(
            GAME_DATA_CATALOG.raw_etc.get("MoneySell")
        )
        section = raw.get("jingbi" if is_jingbi else "yuanbao", {})
        if not isinstance(section, dict):
            return []
        return [
            max(1, int(value))
            for value in str(section.get("select") or "").split(",")
            if value.strip().isdigit()
        ]

    def _send_money_sell_list(
        self,
        is_jingbi: bool,
        price_index: int,
        begin: int,
        end: int,
    ) -> None:
        if self.hub is None:
            return
        with self.hub.lock:
            listings = sorted(
                (
                    value
                    for value in self.hub.money_sell_listings.values()
                    if value.is_jingbi == is_jingbi
                    and value.price_index == price_index
                ),
                key=lambda value: (value.value, value.created_at, value.sn),
            )
        total = len(listings)
        begin = max(0, begin)
        end = max(begin, min(total, end))
        rows = "@".join(
            f"{value.sn}&{value.quantity}&{value.value}"
            for value in listings[begin:end]
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.MONEY_SELL)}:0:{price_index}:"
            f"{str(is_jingbi).lower()}:0:{begin}:{total}:{rows}"
        )

    def _send_pending_money_sell_reports(self) -> None:
        reports = list(self.store.state.pending_money_sell_reports)
        if not reports:
            return
        self.store.state.pending_money_sell_reports.clear()
        self.store.save()
        for report in reports:
            self.send_text(
                f"{op(ServerOpcode.MONEY_SELL)}:1:"
                f"{str(bool(report.get('is_jingbi'))).lower()}:"
                f"{max(0, int(report.get('quantity', 0)))}:"
                f"{max(0, int(report.get('value', 0)))}:"
                f"{str(bool(report.get('succ', True))).lower()}"
            )

    def _add_money_sell_listing(
        self,
        is_jingbi: bool,
        price_index: int,
        requested_value: int,
        count: int,
    ) -> None:
        if self.hub is None or requested_value <= 0 or count <= 0:
            return
        denominations = self._money_sell_denominations(is_jingbi)
        if not (0 <= price_index < len(denominations)):
            return
        quantity = denominations[price_index] * min(count, 999)
        value = requested_value * min(count, 999)
        fee = (quantity if is_jingbi else value) * 5 // 100
        with self.hub.lock, self.store.lock:
            if is_jingbi:
                if self.store.state.money < quantity + fee:
                    self._send_native_server_message("金币不足，无法寄售。", 16)
                    return
                self.store.state.money -= quantity + fee
            else:
                if (
                    self.store.state.cash_money < quantity
                    or self.store.state.money < fee
                ):
                    self._send_native_server_message("元宝或手续费不足，无法寄售。", 16)
                    return
                self.store.state.cash_money -= quantity
                self.store.state.money -= fee
            sn = self.hub.next_money_sell_sn
            self.hub.next_money_sell_sn += 1
            self.hub.money_sell_listings[sn] = MoneySellListing(
                sn=sn,
                seller_id=self.character.character_id,
                seller_name=self.character.name,
                is_jingbi=is_jingbi,
                price_index=price_index,
                quantity=quantity,
                value=value,
                created_at=int(time.time()),
            )
            self.store.save()
            self.hub.persist_money_sell_listings()
        self._send_all_stats()
        self._send_money_sell_list(is_jingbi, price_index, 0, 8)

    def _buy_money_sell_listing(self, sn: int, begin: int, end: int) -> None:
        if self.hub is None:
            return
        with self.hub.lock:
            listing = self.hub.money_sell_listings.get(sn)
            if listing is None:
                return
            if listing.seller_id == self.character.character_id:
                self._send_native_server_message("不能购买自己寄售的货币。", 16)
                return
            seller_store, seller_online = self._character_store_for_id(
                listing.seller_id
            )
            if seller_store is None:
                return
            first, second = sorted(
                (self.store, seller_store), key=lambda value: str(value.path)
            )
            with first.lock, second.lock:
                if listing.is_jingbi:
                    if self.store.state.cash_money < listing.value:
                        self._send_native_server_message("元宝不足，无法购买。", 16)
                        return
                    self.store.state.cash_money -= listing.value
                    self.store.state.money = min(
                        2_147_483_647,
                        self.store.state.money + listing.quantity,
                    )
                    seller_store.state.cash_money = min(
                        2_147_483_647,
                        seller_store.state.cash_money + listing.value,
                    )
                else:
                    if self.store.state.money < listing.value:
                        self._send_native_server_message("金币不足，无法购买。", 16)
                        return
                    self.store.state.money -= listing.value
                    self.store.state.cash_money = min(
                        2_147_483_647,
                        self.store.state.cash_money + listing.quantity,
                    )
                    seller_store.state.money = min(
                        2_147_483_647,
                        seller_store.state.money + listing.value,
                    )
                report = {
                    "is_jingbi": listing.is_jingbi,
                    "quantity": listing.quantity,
                    "value": listing.value,
                    "succ": True,
                }
                if seller_online is None:
                    seller_store.state.pending_money_sell_reports.append(report)
                self.store.save()
                seller_store.save()
            self.hub.money_sell_listings.pop(sn, None)
            self.hub.persist_money_sell_listings()
        self._send_all_stats()
        if seller_online is not None:
            seller_online._send_all_stats()
            seller_online.send_text(
                f"{op(ServerOpcode.MONEY_SELL)}:1:"
                f"{str(listing.is_jingbi).lower()}:{listing.quantity}:"
                f"{listing.value}:true"
            )
        self._send_money_sell_list(
            listing.is_jingbi, listing.price_index, begin, end
        )

    def handle_money_sell(self, read_str: str) -> None:
        """Serve the native coin/ingot consignment market and its cue type 13."""
        fields = self._request_fields(read_str, ClientOpcode.MONEY_SELL)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == 0 and len(fields) >= 5:
            self._send_money_sell_list(
                self._safe_int(fields[1], 0) != 0,
                self._safe_int(fields[2], 0),
                self._safe_int(fields[3], 0),
                self._safe_int(fields[4], 8),
            )
        elif action == 1 and len(fields) >= 5:
            self._add_money_sell_listing(
                self._safe_int(fields[1], 0) != 0,
                self._safe_int(fields[2], 0),
                self._safe_int(fields[3], 0),
                self._safe_int(fields[4], 1),
            )
        elif action == 2 and len(fields) >= 4:
            self._buy_money_sell_listing(
                self._safe_int(fields[1], 0),
                self._safe_int(fields[2], 0),
                self._safe_int(fields[3], 8),
            )

    def _bond_partner_session(self) -> FakeFlashSession | None:
        if self.hub is None or not self.account_id:
            return None
        account = self.accounts.account_by_id(self.account_id)
        spouse_account_id = int(account.get("spouseAccountId", 0)) if account else 0
        if spouse_account_id <= 0:
            return None
        return self.hub.sessions_by_account.get(spouse_account_id)

    def handle_player_interaction(self, read_str: str) -> None:
        """Run the original two-player trade state machine against live inventories."""
        if self.hub is None:
            return
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_INTERACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        character_id = self.character.character_id
        if action == 2 and len(fields) >= 2:
            target = self.hub.session_for_character(self._safe_int(fields[1], 0))
            if target is not None and self.hub.invite_trade(self, target):
                target.send_text(
                    f"{op(ServerOpcode.PLAYER_INTERACTION)}:3:"
                    f"{character_id}:{self.character.name}"
                )
                self._send_character_notice("交易申请已发送。")
            return
        if action == 3:
            canceled = self.hub.cancel_trade(character_id)
            if canceled is not None:
                for participant in canceled[1]:
                    participant.send_text(
                        f"{op(ServerOpcode.PLAYER_INTERACTION)}:9:0"
                    )
            return
        if action == 4 and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            accepted = self.hub.accept_trade(self, target_id)
            if accepted is None:
                stall = self.hub.stall_for(target_id)
                if stall is not None:
                    self._send_stall(stall)
                else:
                    self._send_dynamic_info("该玩家当前没有摆摊。")
                return
            _, inviter = accepted
            inviter.send_text(
                f"{op(ServerOpcode.PLAYER_INTERACTION)}:22:0:"
                f"{inviter.character.character_id}:{inviter.character.name}:1:"
                f"{character_id}:{self.character.name}"
            )
            self.send_text(
                f"{op(ServerOpcode.PLAYER_INTERACTION)}:22:0:"
                f"{character_id}:{self.character.name}:1:"
                f"{inviter.character.character_id}:{inviter.character.name}"
            )
            self._broadcast_trade_snapshot(accepted[0])
            return
        trade = self.hub.trades_by_character.get(character_id)
        if trade is None:
            return
        participants = self._trade_participants(trade)
        if action == 10:
            canceled = self.hub.cancel_trade(character_id)
            if canceled is not None:
                for participant in canceled[1]:
                    participant.send_text(
                        f"{op(ServerOpcode.PLAYER_INTERACTION)}:9:0"
                    )
            return
        if action == 13 and len(fields) >= 2:
            if character_id in trade.locked:
                return
            amount = max(
                0,
                min(self.store.state.cash_money, self._safe_int(fields[1], 0)),
            )
            trade.offered_cash_money[character_id] = amount
            self._broadcast_trade_snapshot(trade)
            return
        if action == 15 and len(fields) >= 2:
            if character_id in trade.locked:
                return
            amount = max(0, min(self.store.state.money, self._safe_int(fields[1], 0)))
            trade.offered_money[character_id] = amount
            self._broadcast_trade_snapshot(trade)
            return
        if action == 14 and len(fields) >= 3:
            if character_id in trade.locked:
                return
            bag_slot = self._safe_int(fields[1], 0)
            trade_slot = self._safe_int(fields[2], 0)
            item = self.store.state.inventory.get(bag_slot)
            if item is None or bag_slot <= 0 or not 1 <= trade_slot <= 5:
                return
            if not self._item_can_leave_owner(item):
                self._send_dynamic_info("绑定物品不能交易。")
                return
            offers = trade.offered_slots.setdefault(character_id, {})
            for existing_slot, existing_bag_slot in list(offers.items()):
                if existing_bag_slot == bag_slot and existing_slot != trade_slot:
                    offers.pop(existing_slot, None)
            offers[trade_slot] = bag_slot
            self._broadcast_trade_snapshot(trade)
            return
        if action == 17 and len(fields) >= 2:
            if character_id in trade.locked:
                return
            trade_slot = self._safe_int(fields[1], -1)
            bag_slot = trade.offered_slots.setdefault(character_id, {}).pop(
                trade_slot,
                None,
            )
            if bag_slot is not None:
                item = self.store.state.inventory.get(bag_slot)
                if item is not None:
                    encoded = self._encode_item_payload(
                        replace(item, slot=trade_slot)
                    )
                    for participant in participants:
                        slot = 0 if participant is self else 1
                        participant.send_text(
                            f"{op(ServerOpcode.PLAYER_INTERACTION)}:21:{slot}:{encoded}"
                        )
            self._broadcast_trade_snapshot(trade)
            return
        if action == 18 and len(fields) >= 2:
            if character_id in trade.locked:
                return
            pet_uid = self._safe_int(fields[1], 0)
            pet = self.store.state.pets.get(pet_uid)
            if pet is None:
                return
            if not self._trade_pet_can_leave_owner(pet):
                self._send_dynamic_info("绑定、出战或附身的通灵兽不能交易。")
                return
            trade.offered_pets[character_id] = pet_uid
            self._broadcast_trade_snapshot(trade)
            return
        if action == 19:
            if character_id in trade.locked:
                return
            pet_uid = trade.offered_pets.pop(character_id, 0)
            pet = self.store.state.pets.get(pet_uid)
            if pet is not None:
                for participant in participants:
                    slot = 0 if participant is self else 1
                    participant.send_text(
                        f"{op(ServerOpcode.PLAYER_INTERACTION)}:11:"
                        f"{slot}:{self._encode_pet(pet)}"
                    )
            self._broadcast_trade_snapshot(trade)
            return
        if action == 9:
            self._broadcast_trade_snapshot(trade)
            trade.locked.add(character_id)
            if trade.locked == {trade.first_id, trade.second_id}:
                for participant in participants:
                    participant.send_text(
                        f"{op(ServerOpcode.PLAYER_INTERACTION)}:7"
                    )
            return
        if action == 16 and trade.locked == {trade.first_id, trade.second_id}:
            trade.confirmed.add(character_id)
            if trade.confirmed == {trade.first_id, trade.second_id}:
                if self._complete_trade(trade):
                    for participant in participants:
                        participant.send_text(
                            f"{op(ServerOpcode.PLAYER_INTERACTION)}:8"
                        )
                else:
                    for participant in participants:
                        participant.send_text(
                            f"{op(ServerOpcode.PLAYER_INTERACTION)}:9:0"
                        )
                self.hub.cancel_trade(character_id)

    def _character_store_for_id(
        self, character_id: int
    ) -> tuple[SinglePlayerStore | None, FakeFlashSession | None]:
        online = self.hub.session_for_character(character_id) if self.hub else None
        if online is not None:
            return online.store, online
        owner = self.accounts.character_owner(character_id)
        if owner is None:
            return None, None
        path = self.accounts.character_path(owner[1])
        if not path.is_file():
            return None, None
        store = self.hub.character_store(path) if self.hub else SinglePlayerStore(path)
        return store, None

    TOWER_MAP_ID = 400_000_900
    TOWER_MAX_LEVEL = 60
    TOWER_FREE_ATTEMPTS = 3
    TOWER_CONTINUE_PREPARE_SECONDS = 10
    TOWER_HUD_REPLAY_ATTEMPTS = 2
    TOWER_HUD_REPLAY_INTERVAL = 3.0
    TOWER_MILESTONES = {
        5: (16_000_001, 1),
        10: (16_000_002, 2),
        20: (16_000_053, 2),
        30: (13_200_000, 3),
        40: (13_200_001, 3),
        50: (13_200_002, 3),
        60: (13_200_009, 5),
    }

    @staticmethod
    def _next_week_reset() -> int:
        now = datetime.now()
        days = 7 - now.weekday()
        reset = (now + timedelta(days=days)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return int(reset.timestamp())

    def _send_bounty_result(self, code: int, bounty_id: int, message: str) -> None:
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.BOUNTY_ACTION,
                b"\x02" + struct.pack("<i", code) + self._pack_long(bounty_id)
                + self._original_utf(message),
            )
        else:
            self.send_text(
                f"{op(ServerOpcode.BOUNTY_ACTION)}:2:{code}:{bounty_id}:{message}"
            )

    def _bounty_view_payload(self, entry: BountyEntry) -> bytes:
        viewer_id = self.character.character_id
        my_status = 0
        if entry.acceptor_id == viewer_id:
            my_status = 2 if entry.winner_id == viewer_id else 1
        publisher_name = "匿名发布者" if entry.anonymous and entry.publisher_id != viewer_id else entry.publisher_name
        body = bytearray()
        body.extend(self._pack_long(entry.bounty_id))
        body.extend(struct.pack("<i", entry.publisher_id))
        body.extend(self._original_utf(publisher_name))
        body.extend(struct.pack("<i", entry.target_id))
        body.extend(self._original_utf(entry.target_name))
        body.extend(struct.pack("<i", entry.target_face))
        body.extend(self._pack_long(entry.gold))
        body.extend(
            struct.pack(
                "<iii",
                entry.yb,
                entry.required_kills,
                int(entry.acceptor_id > 0),
            )
        )
        body.extend(self._pack_long(entry.expire_at))
        body.extend(self._pack_long(entry.created_at))
        body.extend(struct.pack("<BiB", entry.status, entry.kill_count if entry.acceptor_id == viewer_id else 0, my_status))
        body.extend(struct.pack("<i", entry.winner_id))
        body.extend(self._original_utf(entry.winner_name))
        body.extend(
            struct.pack(
                "<BiiBB",
                int(entry.claimed),
                entry.kill_count,
                entry.publisher_deposit_yb,
                int(entry.publisher_deposit_settled),
                int(entry.accepted_at_expiry),
            )
        )
        body.extend(self._original_utf(entry.completion_message))
        body.extend(struct.pack("<B", min(255, len(entry.reward_items))))
        for item in entry.reward_items[:255]:
            body.extend(struct.pack("<iiB", item.item_id, item.quantity, int(GAME_DATA_CATALOG.is_equipment_item(item.item_id))))
            body.extend(self._original_item_payload(item))
        return bytes(body)

    def _refresh_bounties(self) -> None:
        if self.hub is None:
            return
        now = int(time.time())
        changed = False
        refund_publishers: list[int] = []
        with self.hub.lock:
            for entry in self.hub.bounties.values():
                if entry.status != 1 or now < entry.expire_at:
                    continue
                entry.status = 4
                entry.accepted_at_expiry = entry.acceptor_id > 0
                if entry.accepted_at_expiry and not entry.publisher_deposit_settled:
                    entry.publisher_deposit_settled = True
                    refund_publishers.append(entry.publisher_id)
                changed = True
            for publisher_id in refund_publishers:
                store, online = self._character_store_for_id(publisher_id)
                if store is None:
                    continue
                with store.lock:
                    store.state.cash_money += 500
                    store.save()
                if online is not None:
                    online.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{store.state.cash_money}")
            if changed:
                self.hub.persist_bounties()

    def _send_bounty_list(self, filter_type: int, keyword: str, page: int) -> None:
        self._refresh_bounties()
        keyword = keyword.strip().casefold()
        with self.hub.lock:
            rows = [
                entry
                for entry in self.hub.bounties.values()
                if entry.status == 1
                and (
                    not keyword
                    or keyword in entry.target_name.casefold()
                    or keyword in entry.publisher_name.casefold()
                )
            ]
        if filter_type == 1:
            rows.sort(key=lambda row: (-(row.gold + row.yb * 10000), row.expire_at))
        else:
            rows.sort(key=lambda row: (-row.created_at, row.bounty_id))
        total = len(rows)
        page = max(0, page)
        rows = rows[page * 5 : page * 5 + 5]
        body = bytearray(struct.pack("<BBiii", 0, filter_type & 0xFF, page, total, len(rows)))
        for entry in rows:
            body.extend(self._bounty_view_payload(entry))
        self.send_original_packet(ServerOpcode.BOUNTY_ACTION, bytes(body))

    def _send_bounty_search(self, keyword: str) -> None:
        normalized = keyword.strip().casefold()
        rows = []
        for _, summary in self.accounts.characters():
            if int(summary.get("id", 0)) == self.character.character_id:
                continue
            name = str(summary.get("name") or "")
            if normalized and normalized not in name.casefold():
                continue
            rows.append(summary)
        rows = rows[:50]
        body = bytearray(struct.pack("<Bi", 1, len(rows)))
        for summary in rows:
            character_id = int(summary.get("id", 0))
            online = self.hub.session_for_character(character_id) if self.hub else None
            body.extend(struct.pack("<i", character_id))
            body.extend(self._original_utf(str(summary.get("name") or "")))
            body.extend(
                struct.pack(
                    "<iiBi",
                    int(summary.get("level", 1)),
                    int(summary.get("job", 100)),
                    int(online is not None),
                    online.line_id if online is not None else 0,
                )
            )
        self.send_original_packet(ServerOpcode.BOUNTY_ACTION, bytes(body))

    def _send_bounty_mine(self) -> None:
        self._refresh_bounties()
        own_id = self.character.character_id
        with self.hub.lock:
            published = [entry for entry in self.hub.bounties.values() if entry.publisher_id == own_id]
            accepted = [entry for entry in self.hub.bounties.values() if entry.acceptor_id == own_id]
        published.sort(key=lambda row: -row.created_at)
        accepted.sort(key=lambda row: -row.created_at)
        body = bytearray(b"\x03" + struct.pack("<i", len(published)))
        for entry in published:
            body.extend(self._bounty_view_payload(entry))
        body.extend(struct.pack("<i", len(accepted)))
        for entry in accepted:
            body.extend(self._bounty_view_payload(entry))
        self.send_original_packet(ServerOpcode.BOUNTY_ACTION, bytes(body))

    def _send_bounty_tracking(self) -> None:
        self._refresh_bounties()
        own_id = self.character.character_id
        with self.hub.lock:
            rows = [
                entry
                for entry in self.hub.bounties.values()
                if entry.acceptor_id == own_id and entry.status == 1
            ][:10]
        body = bytearray(struct.pack("<Bi", 7, len(rows)))
        for entry in rows:
            target = self.hub.session_for_character(entry.target_id)
            body.extend(self._pack_long(entry.bounty_id))
            body.extend(struct.pack("<i", entry.target_id))
            body.extend(self._original_utf(entry.target_name))
            body.extend(
                struct.pack(
                    "<BiiBii",
                    int(target is not None),
                    target.line_id if target is not None else 0,
                    target.character.map_id if target is not None else 0,
                    int(target is None or target.pvp_mode == 1),
                    entry.kill_count,
                    entry.required_kills,
                )
            )
        self.send_original_packet(ServerOpcode.BOUNTY_ACTION, bytes(body))

    def handle_bounty_action(self, read_str: str) -> None:
        """Publish, accept, track, complete, and settle native underground bounties."""
        if self.hub is None:
            return
        fields = self._request_fields(read_str, ClientOpcode.BOUNTY_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == 0:
            self._send_bounty_list(
                self._safe_int(fields[1], 0) if len(fields) > 1 else 0,
                fields[2] if len(fields) > 2 else "",
                self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
            )
        elif action == 1:
            self._send_bounty_search(fields[1] if len(fields) > 1 else "")
        elif action == 2:
            self._publish_bounty(fields)
        elif action == 3 and len(fields) > 1:
            self._accept_bounty(self._safe_int(fields[1], 0))
        elif action == 4 and len(fields) > 1:
            self._abort_bounty(self._safe_int(fields[1], 0))
        elif action == 5 and len(fields) > 1:
            self._cancel_bounty(self._safe_int(fields[1], 0))
        elif action == 6 and len(fields) > 1:
            self._claim_bounty(self._safe_int(fields[1], 0))
        elif action == 7:
            self._send_bounty_mine()
        elif action == 8:
            self._send_bounty_tracking()

    def _publish_bounty(self, fields: list[str]) -> None:
        if len(fields) < 9:
            self._send_bounty_result(-1, 0, "悬赏参数不完整。")
            return
        target_id = self._safe_int(fields[1], 0)
        gold = max(0, self._safe_int(fields[2], 0))
        yb = max(0, self._safe_int(fields[3], 0))
        required = max(1, min(100, self._safe_int(fields[4], 1)))
        hours = max(6, min(48, self._safe_int(fields[5], 24)))
        anonymous = bool(self._safe_int(fields[7], 0))
        note = fields[8][:60]
        target_owner = self.accounts.character_owner(target_id)
        if target_owner is None or target_id == self.character.character_id:
            self._send_bounty_result(-1, 0, "不能悬赏该目标。")
            return
        with self.hub.lock:
            active_count = sum(
                entry.publisher_id == self.character.character_id and entry.status == 1
                for entry in self.hub.bounties.values()
            )
        if active_count >= 3:
            self._send_bounty_result(-1, 0, "最多同时发布 3 个悬赏。")
            return
        requested: list[tuple[int, int]] = []
        if fields[6] != "-":
            for row in fields[6].split(";")[:12]:
                raw_slot, _, raw_qty = row.partition(",")
                requested.append((self._safe_int(raw_slot, 0), max(1, self._safe_int(raw_qty, 1))))
        escrow_items: list[InventoryItem] = []
        changed_items: list[tuple[int, InventoryItem | None]] = []
        with self.hub.lock, self.store.lock:
            if self.store.state.money < gold or self.store.state.cash_money < yb + 500:
                self._send_bounty_result(-1, 0, "金币或元宝不足。")
                return
            if len({slot for slot, _ in requested}) != len(requested):
                self._send_bounty_result(-1, 0, "奖励物品栏位重复。")
                return
            for slot, quantity in requested:
                item = self.store.state.inventory.get(slot)
                if item is None or not self._item_can_leave_owner(item) or quantity > item.quantity:
                    self._send_bounty_result(-1, 0, "奖励物品不可交易或数量不足。")
                    return
                escrow_items.append(self._clone_escrow_item(item, quantity))
            self.store.state.money -= gold
            self.store.state.cash_money -= yb + 500
            for (slot, quantity), item in zip(requested, escrow_items):
                source = self.store.state.inventory[slot]
                source.quantity -= quantity
                if source.quantity <= 0:
                    self.store.state.inventory.pop(slot, None)
                    changed_items.append((slot, None))
                else:
                    changed_items.append((slot, source))
            bounty_id = self.hub.next_bounty_uid()
            target_summary = target_owner[1]
            self.hub.bounties[bounty_id] = BountyEntry(
                bounty_id=bounty_id,
                publisher_id=self.character.character_id,
                publisher_name=self.character.name,
                target_id=target_id,
                target_name=str(target_summary.get("name") or "无名忍者"),
                target_face=int(target_summary.get("face", 1)),
                gold=gold,
                yb=yb,
                required_kills=required,
                expire_at=int(time.time()) + hours * 3600,
                created_at=int(time.time()),
                completion_message=note,
                anonymous=anonymous,
                reward_items=escrow_items,
            )
            self.store.save()
            self.hub.persist_bounties()
        for slot, current in changed_items:
            if current is None:
                self._send_inventory_clear(slot, InventoryType.BAG)
            else:
                self._send_inventory_update(current, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        self._send_bounty_result(0, bounty_id, "悬赏发布成功。")

    def _accept_bounty(self, bounty_id: int) -> None:
        with self.hub.lock, self.store.lock:
            entry = self.hub.bounties.get(bounty_id)
            active_count = sum(
                row.acceptor_id == self.character.character_id and row.status == 1
                for row in self.hub.bounties.values()
            )
            if (
                entry is None
                or entry.status != 1
                or entry.acceptor_id > 0
                or self.character.character_id in {entry.publisher_id, entry.target_id}
                or active_count >= 3
                or self.store.state.cash_money < 500
                or self._same_family_character(entry.publisher_id)
                or self._same_family_character(entry.target_id)
            ):
                self._send_bounty_result(-1, bounty_id, "当前悬赏不可接取。")
                return
            self.store.state.cash_money -= 500
            entry.acceptor_id = self.character.character_id
            entry.acceptor_name = self.character.name
            entry.kill_count = 0
            self.store.save()
            self.hub.persist_bounties()
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        self._send_bounty_result(0, bounty_id, "悬赏接取成功。")
        self._send_bounty_tracking()

    def _abort_bounty(self, bounty_id: int) -> None:
        with self.hub.lock:
            entry = self.hub.bounties.get(bounty_id)
            if entry is None or entry.status != 1 or entry.acceptor_id != self.character.character_id:
                self._send_bounty_result(-1, bounty_id, "当前悬赏不可放弃。")
                return
            entry.acceptor_id = 0
            entry.acceptor_name = ""
            entry.kill_count = 0
            self.hub.persist_bounties()
        self._send_bounty_result(0, bounty_id, "已放弃悬赏，接取保证金不予退还。")
        self._send_bounty_tracking()

    def _cancel_bounty(self, bounty_id: int) -> None:
        with self.hub.lock, self.store.lock:
            entry = self.hub.bounties.get(bounty_id)
            if entry is None or entry.publisher_id != self.character.character_id or entry.status != 1 or entry.acceptor_id > 0:
                self._send_bounty_result(-1, bounty_id, "当前悬赏不可取消。")
                return
            if not self._has_inventory_capacity([(item.item_id, item.quantity) for item in entry.reward_items]):
                self._send_bounty_result(-1, bounty_id, "背包空间不足。")
                return
            restored = [self._restore_escrow_item(self.store, item) for item in entry.reward_items]
            self.store.state.money += entry.gold
            self.store.state.cash_money += entry.yb
            entry.status = 3
            entry.claimed = True
            self.store.save()
            self.hub.persist_bounties()
        for item, created in restored:
            if item is not None:
                self._send_inventory_add(item, 0) if created else self._send_inventory_update(item, 0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        self._send_bounty_result(0, bounty_id, "悬赏已取消，奖励已返还。")

    def _record_bounty_player_kill(self, victim: FakeFlashSession) -> None:
        if self.hub is None or victim is self:
            return
        progressed: list[BountyEntry] = []
        completed: list[BountyEntry] = []
        with self.hub.lock:
            for entry in self.hub.bounties.values():
                if (
                    entry.status == 1
                    and entry.acceptor_id == self.character.character_id
                    and entry.target_id == victim.character.character_id
                ):
                    entry.kill_count += 1
                    progressed.append(entry)
                    if entry.kill_count >= entry.required_kills:
                        entry.status = 2
                        entry.winner_id = self.character.character_id
                        entry.winner_name = self.character.name
                        completed.append(entry)
            if progressed:
                self.hub.persist_bounties()
        for entry in progressed:
            body = b"\x04" + self._pack_long(entry.bounty_id) + struct.pack(
                "<iiB", entry.kill_count, entry.required_kills, int(entry.status == 2)
            )
            self.send_original_packet(ServerOpcode.BOUNTY_ACTION, body)
        for entry in completed:
            publisher = self.hub.session_for_character(entry.publisher_id)
            if publisher is not None:
                notify = bytearray(struct.pack("<BB", 6, 0))
                notify.extend(self._pack_long(entry.bounty_id))
                notify.extend(self._original_utf(entry.target_name))
                notify.extend(self._original_utf(self.character.name))
                publisher.send_original_packet(ServerOpcode.BOUNTY_ACTION, bytes(notify))
        if progressed and not completed:
            self._send_bounty_tracking()

    ## ── 商城目录访问层：**唯一来源是原版抓包** `NYA208_CASH_CATALOG` ──────────
    ##
    ## 2026-09-26 之前这里是一整套"从 GameData 分区猜分类"的实现（`_cash_shop_config` +
    ## `cash_shop_item_ids_by_category` + 自造运营表）。那套已经全部删掉 ——
    ## 详见 `NYA208_CASH_ROW_STRUCT` 上方那段长注释。
    ## ⚠️ `GAME_DATA_CATALOG.cash_shop_item_ids_by_category()` **仍然保留**，
    ##    因为编辑器的 `catalog.py::_build_cash_shop` 还在用它；但**服务端这条链路不再碰它**。

    @staticmethod
    def _weekly_login_key() -> str:
        iso_year, iso_week, _ = date.today().isocalendar()
        return f"{iso_year:04d}-W{iso_week:02d}"

    def _refresh_weekly_login(self) -> int:
        """Register today's login and reset only when the ISO week changes."""
        progression = self.store.state.progression
        week_key = self._weekly_login_key()
        today_key = date.today().isoformat()
        changed = False
        with self.store.lock:
            if progression.weekly_login_week_key != week_key:
                progression.weekly_login_week_key = week_key
                progression.weekly_login_dates = []
                progression.weekly_login_claimed_days = []
                changed = True
            if today_key not in progression.weekly_login_dates:
                progression.weekly_login_dates.append(today_key)
                progression.weekly_login_dates.sort()
                changed = True
            if changed:
                self.store.save()
        return min(7, len(progression.weekly_login_dates))

    def handle_news(self, read_str: str) -> None:
        news = self.hub.news if self.hub is not None else DEFAULT_NEWS
        title = str(news.get("title") or "")
        subtitle = str(news.get("subtitle") or "")
        entries = [str(value) for value in (news.get("entries") or [])]
        if self.wire_mode == "original":
            body = bytearray(struct.pack("<B", 0))
            body.extend(self._original_utf(title))
            body.extend(self._original_utf(subtitle))
            body.extend(struct.pack("<H", len(entries)))
            for entry in entries:
                body.extend(self._original_utf(entry))
            self.send_original_packet(ServerOpcode.NEWS, bytes(body))
            return
        self.send_text(f"{op(ServerOpcode.NEWS)}:0:{title}|{subtitle}|{'@'.join(entries)}")

    def _display_xielunyan_stage(self) -> int:
        progression = self.store.state.progression
        return progression.effect_xielunyan_stage or max(
            1, progression.stages.get("写轮眼", 1)
        )

    def _display_realm(self) -> int:
        selected = self.store.state.progression.effect_skill_jingjie
        return selected if selected >= 0 else self._skill_jingjie_realm()

    def _send_effect_switch_state(self, effect_type: int, confirm: bool = False) -> None:
        progression = self.store.state.progression
        if effect_type == 1:
            actual = max(1, progression.stages.get("写轮眼", 1))
            value = progression.effect_xielunyan_stage or actual
            follow = progression.effect_xielunyan_stage == 0
            names = {0: "跟随实际"}
            for stage in range(1, actual + 1):
                row = GAME_DATA_CATALOG.get_cultivation_stage("XieLunYan", stage)
                names[stage] = str(row.get("name") or f"写轮眼{stage}阶")
            options = [0, *range(1, actual + 1)]
        elif effect_type == 2:
            actual = self._skill_jingjie_realm()
            value = progression.effect_skill_jingjie if progression.effect_skill_jingjie >= 0 else actual
            follow = progression.effect_skill_jingjie < 0
            realm_names = ("下忍", "中忍", "上忍", "特忍", "影级", "超影", "六道")
            names = {-1: "跟随实际"}
            names.update({realm: realm_names[realm] for realm in range(actual + 1)})
            options = [-1, *range(actual + 1)]
        else:
            return
        if self.wire_mode == "original":
            body = bytearray(struct.pack(
                "<BBiBB", 1 if confirm else 0, effect_type, value,
                1 if follow else 0, len(options),
            ))
            for option in options:
                body.extend(struct.pack("<i", option))
                body.extend(self._original_utf(names.get(option, "")))
            self.send_original_packet(ServerOpcode.EFFECT_SWITCH, bytes(body))
            return
        encoded = "@".join(f"{option}|{names.get(option, '')}" for option in options)
        self.send_text(
            f"{op(ServerOpcode.EFFECT_SWITCH)}:{1 if confirm else 0}:"
            f"{effect_type}:{value}:{1 if follow else 0}:{encoded}"
        )

    def handle_effect_switch(self, read_str: str) -> None:
        fields = self._request_fields(read_str, ClientOpcode.EFFECT_SWITCH)
        if len(fields) < 2:
            return
        effect_type = self._safe_int(fields[0], -1)
        value = self._safe_int(fields[1], -999)
        progression = self.store.state.progression
        if value == -999:
            self._send_effect_switch_state(effect_type)
            return
        with self.store.lock:
            if effect_type == 1:
                actual = max(1, progression.stages.get("写轮眼", 1))
                progression.effect_xielunyan_stage = 0 if value == 0 else max(1, min(actual, value))
            elif effect_type == 2:
                actual = self._skill_jingjie_realm()
                progression.effect_skill_jingjie = -1 if value < 0 else max(0, min(actual, value))
            else:
                return
            self.store.save()
        self._send_effect_switch_state(effect_type, confirm=True)
        if effect_type == 1:
            self._broadcast_xielunyan_status()
        else:
            self._broadcast_display_skill_level()

    def handle_auto_sell_config(self, read_str: str) -> None:
        fields = self._request_fields(read_str, ClientOpcode.AUTO_SELL_CONFIG)
        if len(fields) < 4:
            return
        flags = self._safe_int(fields[0], 0)
        max_level = max(0, min(120, self._safe_int(fields[1], 0)))
        job_mask = self._safe_int(fields[2], 0) & 0x0F
        max_quality = max(0, min(6, self._safe_int(fields[3], 0)))
        with self.store.lock:
            config = self.store.state.character_config
            config.update({
                "autoSellEnabled": bool(flags & 0x01),
                "autoSellIngredients": bool(flags & 0x02),
                "autoSellFragments": bool(flags & 0x04),
                "autoSellBooks": bool(flags & 0x08),
                "autoSellMaxLevel": max_level,
                "autoSellJobMask": job_mask,
                "autoSellMaxQuality": max_quality,
            })
            self.store.save()
        if config["autoSellEnabled"]:
            self._auto_sell_next_check_at = min(
                self._auto_sell_next_check_at, time.monotonic() + 1.0
            )
        self._send_system_chat("自动出售已开启。" if config["autoSellEnabled"] else "自动出售已关闭。")

    @staticmethod
    def _auto_sell_job_matches(required_job: int, job_mask: int) -> bool:
        if required_job <= 0 or job_mask <= 0:
            return True
        return any(job_mask & bit and required_job == job for bit, job in AUTO_SELL_JOB_CODE_BY_MASK.items())

    def _run_auto_sell(self) -> None:
        config = self.store.state.character_config
        if not config.get("autoSellEnabled"):
            return
        max_level = max(0, self._safe_int(config.get("autoSellMaxLevel"), 0))
        job_mask = self._safe_int(config.get("autoSellJobMask"), 0) & 0x0F
        max_quality = max(0, self._safe_int(config.get("autoSellMaxQuality"), 0))
        sold_slots: list[int] = []
        sold_names: list[str] = []
        total_price = 0
        merchant = self._merchant_shop_config(0)
        with self.store.lock:
            for slot, item in list(self.store.state.inventory.items()):
                if slot <= 0:
                    continue
                item_definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id) or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
                matches = False
                if config.get("autoSellIngredients") and item.item_id in AUTO_SELL_COOKING_INGREDIENT_RANGE:
                    matches = True
                elif config.get("autoSellFragments") and self._inventory_item_section(item) == "JiNengCanJuan":
                    matches = True
                elif config.get("autoSellBooks") and self._inventory_item_section(item) == "JiNengShu" and item.item_id not in AUTO_SELL_PROTECTED_SKILL_BOOKS:
                    matches = True
                elif self._is_normal_quick_sale_equipment(item, definition):
                    if item.inlays or item.strength_level >= 7:
                        continue
                    if max_level > 0 and definition is not None and definition.required_level > max_level:
                        continue
                    if not self._auto_sell_job_matches(definition.required_job if definition else 0, job_mask):
                        continue
                    if max_quality > 0 and item.aptitude > max_quality:
                        continue
                    matches = True
                if not matches:
                    continue
                base_price = item_definition.price if item_definition is not None else 0
                if definition is not None:
                    base_price = merchant.get("prices", {}).get(str(item.item_id), base_price)
                if base_price <= 0:
                    continue
                total_price += max(1, round(self._safe_int(base_price, 1) * merchant.get("sell_multiplier", 1.0))) * max(1, item.quantity)
                if item_definition is not None:
                    sold_names.append(f"{item_definition.name}×{item.quantity}")
                sold_slots.append(slot)
                del self.store.state.inventory[slot]
            if sold_slots:
                self.store.state.money += total_price
                self.store.save()
        for slot in sold_slots:
            self._send_inventory_clear(slot, InventoryType.BAG)
        if sold_slots:
            self._send_stats({StatType.MONEY: self.store.state.money})
            summary = "、".join(sold_names[:8])
            if len(sold_names) > 8:
                summary += f" 等{len(sold_names)}种"
            self._send_system_chat(f"自动出售：{summary}，获得金币 {total_price}。")

    def handle_cheng_jiu(self, read_str: str) -> None:
        """Serve original achievement search, gained-list, and title actions."""
        fields = self._request_fields(read_str, ClientOpcode.CHENG_JIU)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._send_achievement_search(fields[1:])
        elif action == 1:
            gained = "@".join(
                f"{definition.tab_id}&{definition.index}"
                for definition in self._gained_achievement_definitions()
            ) or "-"
            self.send_text(f"{op(ServerOpcode.CHENG_JIU)}:1:{gained}")
        elif action == 2 and len(fields) >= 3:
            self._use_achievement_title(
                self._safe_int(fields[1], 0),
                self._safe_int(fields[2], 0),
            )
        elif action == 3:
            with self.store.lock:
                self.store.state.progression.active_achievement_title = ""
                self.store.save()
            self._send_visible(
                f"{op(ServerOpcode.CHENG_JIU)}:4:{self.character.character_id}"
            )

    def handle_pai_hang(self, read_str: str) -> None:
        """Return a leaderboard built only from characters currently in game."""
        fields = self._request_fields(read_str, ClientOpcode.PAI_HANG)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 1 and len(fields) >= 2:
            tab_id = max(0, self._safe_int(fields[1], 0))
            current_week = self._weekly_login_key()
            candidates = []
            for _, _, state in self._persisted_competition_states():
                progression = state.progression
                points = (
                    progression.war_3v3_points_weekly
                    if progression.war_3v3_week_key == current_week
                    else 0
                )
                candidates.append(
                    {
                        "id": state.character.character_id,
                        "name": state.character.name,
                        "value": points,
                    }
                )
            candidates.sort(key=lambda row: (-int(row["value"]), int(row["id"])))
            rank = next(
                (
                    index
                    for index, row in enumerate(candidates, start=1)
                    if int(row["id"]) == self.character.character_id
                ),
                0,
            )
            rows = [
                f"1&{row['id']}&{row['name']}&0&{row['value']}"
                for row in candidates[:100]
            ]
            self.send_text(
                f"{op(ServerOpcode.PAI_HANG)}:2:{tab_id}:{rank}:"
                f"{'@'.join(rows) or '-'}"
            )
            return
        if action != 0 or len(fields) < 3:
            return
        tab_id = max(0, self._safe_int(fields[1], 0))
        is_jiang_hu = self._safe_int(fields[2], 1) != 0
        rank_definition = next(
            (
                definition
                for definition in GAME_DATA_CATALOG.paihang_definitions()
                if definition["menuId"] == tab_id
            ),
            None,
        )
        value_type = rank_definition["valueType"] if rank_definition else ""
        if value_type in MANUAL_RANK_TYPES:
            summaries = {
                self._safe_int(summary.get("id"), 0): summary
                for _, summary in self.accounts.characters()
            }
            ranked = [
                {
                    "id": character_id,
                    "name": str(
                        summaries[character_id].get("name")
                        or "无名忍者"
                    ),
                    "value": character_id,
                }
                for character_id in GM_STATE.rankings(value_type)
                if character_id in summaries
            ]
            rank = next(
                (
                    index
                    for index, row in enumerate(ranked, start=1)
                    if int(row["id"]) == self.character.character_id
                ),
                0,
            )
            rows = [
                f"1&{row['id']}&{row['name']}&0&{row['value']}"
                for row in ranked[:100]
            ]
            self.send_text(
                f"{op(ServerOpcode.PAI_HANG)}:1:{tab_id}:"
                f"{'true' if is_jiang_hu else 'false'}:{rank}:"
                f"{'@'.join(rows) or '-'}"
            )
            self._send_ranking_title_update(visible=True)
            return
        candidates: list[dict[str, Any]] = []
        seen: set[int] = set()
        for _, summary in self.accounts.characters():
            character_id = self._safe_int(summary.get("id"), 0)
            if character_id <= 0 or character_id in seen:
                continue
            seen.add(character_id)
            online = (
                self.hub.session_for_character(character_id)
                if self.hub is not None
                else None
            )
            if online is not None and online.entered_game:
                state = online.store.state
                character = state.character
                value = online._ranking_value(tab_id)
            else:
                offline_store, _ = self._character_store_for_id(character_id)
                if offline_store is None:
                    continue
                state = offline_store.state
                character = state.character
                value = self._ranking_value_for_state(state, value_type)
            if value_type == "MENGMEI_PH" and character.gender != 1:
                continue
            if value_type == "SHUAIGE_PH" and character.gender != 0:
                continue
            pet_uid = 0
            if value_type == "PET_WORTH" and state.pets:
                pet_uid = max(state.pets.values(), key=self._pet_rank_value).unique_id
            candidates.append(
                {
                    "id": character.character_id,
                    "name": character.name,
                    "petUid": pet_uid,
                    "value": value,
                }
            )
        if not any(
            int(row["id"]) == self.character.character_id for row in candidates
        ):
            candidates.append(
                {
                    "id": self.character.character_id,
                    "name": self.character.name,
                    "petUid": 0,
                    "value": self._ranking_value(tab_id),
                }
            )
        ranked = sorted(
            candidates,
            key=lambda row: (
                -int(row["value"]),
                int(row["id"]),
            ),
        )
        rank = next(
            (
                index for index, row in enumerate(ranked, start=1)
                if int(row["id"]) == self.character.character_id
            ),
            0,
        )
        rows = [
            f"1&{row['id']}&{row['name']}&{row['petUid']}&{row['value']}"
            for row in ranked[:100]
        ]
        self.send_text(
            f"{op(ServerOpcode.PAI_HANG)}:1:{tab_id}:"
            f"{'true' if is_jiang_hu else 'false'}:{rank}:"
            f"{'@'.join(rows) or '-'}"
        )
        self._send_ranking_title_update(visible=True)

    def handle_wang_list(self, _: str) -> None:
        """Open the right-top Boss panel with every original world Boss available."""
        rows = [dict(entry) for entry in GAME_DATA_CATALOG.wang_boss_entries()]
        for row in rows:
            _, next_time, _, _, _ = self._scheduled_occurrence(
                tuple(row.get("times") or ()), now_epoch=time.time()
            )
            row["nextTime"] = next_time
            if row.get("onlyOneChannel") and self.line_id != 1:
                row["alive"] = False
                continue
            matching_bosses: list[MonsterState] = []
            if row["mapId"] == self.character.map_id:
                matching_bosses = [
                    monster
                    for monster in self.monsters.values()
                    if monster.template_id == row["mobId"]
                ]
            elif self.hub is not None:
                with self.hub.lock:
                    state = self.hub.world_states.get(
                        ("line", self.line_id, row["mapId"], 0)
                    )
                    if state is not None:
                        matching_bosses = [
                            monster
                            for monster in state.monsters.values()
                            if monster.template_id == row["mobId"]
                        ]
            row["alive"] = (
                any(monster.hp > 0 and not monster.respawn_at for monster in matching_bosses)
                if matching_bosses
                else True
            )
        encoded_rows = "||".join(
            json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            for row in rows
        )
        self.send_json(
            {
                "jylx": ServerOpcode.WANG_LIST,
                "wanglist": encoded_rows,
            }
        )

    def handle_huo_dong_panel(self, read_str: str) -> None:
        """Open the original activity window with all 29 GameData-defined rows."""
        fields = self._request_fields(read_str, ClientOpcode.HUO_DONG_PANEL)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action != 0:
            return
        source_entries = GAME_DATA_CATALOG.activity_panel_entries()
        runtime_entries: list[dict[str, Any]] = []
        for position, entry in enumerate(source_entries, 1):
            config = EDITOR_RUNTIME.entity(
                "activities",
                f"activity_{position}",
                {**entry, "enabled": True, "visible": True, "conditions": []},
            )
            if config.get("enabled", True) is False or config.get("visible", True) is False:
                continue
            if not conditions_match(config.get("conditions", []), self._editor_runtime_context()):
                continue
            runtime_entries.append(config)
        rows = "@".join(
            "&".join(
                (
                    str(entry["index"]),
                    "0",
                    "0",
                    "1" if entry["isDungeon"] else "0",
                    "1" if entry.get("open", True) else "0",
                )
            )
            for entry in runtime_entries
        )
        self.send_text(f"{op(ServerOpcode.HUO_DONG_PANEL)}:0:{rows or '-'}")

    def _send_huodong_countdowns(self) -> None:
        """Populate the native left-side activity countdown window."""
        rows = list(GAME_DATA_CATALOG.activity_countdown_rows())
        custom_rows = []
        for config in EDITOR_RUNTIME.entities("activities").values():
            description = str(config.get("countdownText") or "").strip()
            if config.get("enabled", True) is not False and description:
                custom_rows.append((description, max(0, self._safe_int(config.get("countdownSeconds"), 0))))
        if custom_rows:
            rows = custom_rows
        if self.wire_mode == "original":
            body = bytearray(struct.pack("<Bi", 2, len(rows)))
            for description, remaining in rows:
                body.extend(self._original_utf(description))
                body.extend(struct.pack("<i", remaining))
            self.send_original_packet(ServerOpcode.HUODONG_ACTION, bytes(body))
            return
        encoded = "@".join(f"{description}&{remaining}" for description, remaining in rows)
        self.send_text(f"{op(ServerOpcode.HUODONG_ACTION)}:2:{encoded or '-'}")

    def handle_huodong_action(self, read_str: str) -> None:
        """Answer the activity bootstrap request and send authored countdown rows."""
        fields = self._request_fields(read_str, ClientOpcode.HUODONG_ACTION)
        action = self._safe_int(fields[0], 0) if fields else 0
        if action != 0:
            return
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.HUODONG_ACTION,
                struct.pack("<Bi", 0, 0),
            )
        else:
            self.send_text(f"{op(ServerOpcode.HUODONG_ACTION)}:0:-")
        self._send_huodong_countdowns()

    def _send_czhuodong_command(self, command: int, params: dict[str, Any]) -> None:
        """Send one Nya recharge/new-server activity object command."""
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.CZHUODONG,
                struct.pack("<i", int(command)) + build_original_object_buffer(params),
            )
            return
        json_params = {
            key: value.isoformat(sep=" ") if isinstance(value, datetime) else value
            for key, value in params.items()
        }
        self.send_json(
            {"jylx": ServerOpcode.CZHUODONG, "command": command, **json_params}
        )

    @staticmethod
    def _limited_activity_period() -> tuple[datetime, datetime]:
        """Return this calendar month's window for the limited BOSS-kill event.

        The capture pinned 2026-07-01 08:00..2026-08-01 07:59:59 (the live server's
        recharge window). 2026-10-31 the user asked for "本月的月初到月末", so the
        window is derived from today instead of a literal: the page shows the
        current month and never goes stale.
        """
        now = datetime.now()
        begin = datetime(now.year, now.month, 1)
        if now.month == 12:
            end = datetime(now.year + 1, 1, 1) - timedelta(seconds=1)
        else:
            end = datetime(now.year, now.month + 1, 1) - timedelta(seconds=1)
        return begin, end

    @classmethod
    def _czhuodong_configs(cls) -> dict[str, dict[str, Any]]:
        """Build the three activity resources exactly as represented in the capture.

        ⚠️ 奖励物品逐条照抄线上；`cash` 这个**键名**也留着 —— 原版 `PrizeActivityPanel.as:72/88`
        就是拿 `_loc4_["cash"]` 去填「活动期间累计充值%1元宝」那句文案，改了键名参考端（Flash
        客户端）会读到 undefined。但它的**值**本轮按用户口径已是「累计击杀BOSS数」，
        文案在场景里重烘（`福利窗口.tscn`），门槛与页面数字一致由
        `开发工具/服务端福利页体检.py` 逐条对。
        """
        return {
            "fc": {
                "info": {
                    "desc": "首杀礼包：击杀任意BOSS一只",
                    "libaoId": FIRST_DAY_GIFT_ITEM_ID,
                },
                "actions": {
                    "each": {
                        "0": {
                            "items": cls._czhuodong_item_rows(
                                ((FIRST_DAY_GIFT_ITEM_ID, 10, 1),)
                            )
                        }
                    }
                },
            },
            "_xinfu": {
                "actions": {
                    "each": {
                        "6000057": {
                            "id": 6_000_057,
                            "name": "免费修炼灵符（小）",
                            "desc": "免费修炼灵符（小）",
                            "cash": 0,
                            "items": cls._czhuodong_item_rows(
                                NYA_CAPTURED_NEW_SERVER_REWARDS[6_000_057][2]
                            ),
                        }
                    },
                    "rank": {
                        "6000058": {
                            "id": 6_000_058,
                            "name": "免费精华露",
                            "desc": "免费精华露",
                            "cash": 0,
                            "items": cls._czhuodong_item_rows(
                                NYA_CAPTURED_NEW_SERVER_REWARDS[6_000_058][2]
                            ),
                        }
                    },
                }
            },
            "limit": {
                "info": {"id": 1, "desc": "BOSS击杀奖励"},
                "actions": {
                    "total": [
                        {"cash": cash, "items": cls._czhuodong_item_rows(rewards)}
                        for cash, rewards in LIMITED_ACTIVITY_BOSS_TOTAL
                    ],
                    "each": [
                        {"cash": cash, "items": cls._czhuodong_item_rows(rewards)}
                        for cash, rewards in LIMITED_ACTIVITY_BOSS_EACH
                    ],
                },
            },
        }

    def _send_czhuodong_activity_status(self) -> None:
        state = self.store.state
        total_claimed = set(state.limited_recharge_total_claims)
        each_claimed = set(state.limited_recharge_each_claims)
        begin_time, end_time = self._limited_activity_period()
        # `bossKills` 取代原版的 `chargeTotal`（= 累计击杀 BOSS 数，`_handle_monster_killed`
        # 里按 `definition.boss` 累加）。这一页从此与充值无关，页面上的数字也就是这个数。
        击杀数 = state.activity_boss_kills
        self._send_czhuodong_command(
            1,
            {
                "active": 1,
                "path": "limit",
                "style": 0,
                "beginTime": begin_time,
                "endTime": end_time,
                "bossKills": 击杀数,
                "statusTotal": [
                    int(击杀数 >= cash and index not in total_claimed)
                    for index, (cash, _rewards) in enumerate(
                        LIMITED_ACTIVITY_BOSS_TOTAL
                    )
                ],
                "statusEach": [
                    int(击杀数 >= cash and index not in each_claimed)
                    for index, (cash, _rewards) in enumerate(
                        LIMITED_ACTIVITY_BOSS_EACH
                    )
                ],
                "detailTotal": [
                    {"curr": int(index in total_claimed), "count": 1}
                    for index in range(len(LIMITED_ACTIVITY_BOSS_TOTAL))
                ],
                "detailEach": [
                    {
                        "curr": int(index in each_claimed),
                        "count": int(击杀数 >= cash or index in each_claimed),
                    }
                    for index, (cash, _rewards) in enumerate(
                        LIMITED_ACTIVITY_BOSS_EACH
                    )
                ],
            },
        )

    def _send_czhuodong_new_server_status(self) -> None:
        claimed = set(self.store.state.new_server_claimed_ids)
        # 这两条都是**无门槛的免费档**：`count` 恒 1（= 一共可领一次），`curr` 才是领过没有。
        # 原来这里写的是 `count = int(在已领列表里)` —— 没领时 count=0，而原版
        # `PrizeXinFuWindow.clickHandler:254-262` 的规则是 `count == 0` 只弹
        # 「很抱歉，您尚未达到领取条件」、**不发协议**，于是这两条免费档永远领不到。
        self._send_czhuodong_command(
            3,
            {
                "active": 1,
                "detailEach": {
                    "6000057": {
                        "curr": int(6_000_057 in claimed),
                        "count": 1,
                    }
                },
                "detailRank": {
                    "6000058": {
                        "curr": int(6_000_058 in claimed),
                        "count": 1,
                    }
                },
            },
        )

    def _send_czhuodong_first_kill_status(self) -> None:
        """首杀礼包（`1814` cmd 4）的状态：领过没有 + 当前 BOSS 击杀数。

        原版这页是首充礼包（`PrizeFirstCZWindow.as:234-250` 看充值额是否大于 0）；
        2026-10-28 去掉充值后曾改成「建号当天可领」，2026-10-31 用户口径再改为
        「击杀一只 BOSS 即可领」⇒ 条件与限时大奖同一把尺子（`activity_boss_kills`）。
        `active` 仍是已领标志（存档键 `first_charge_claimed` 不动，避免旧档重复发奖）。
        """
        state = self.store.state
        self._send_czhuodong_command(
            4,
            {
                "active": int(state.first_charge_claimed),
                "bossKills": state.activity_boss_kills,
            },
        )

    def _send_czhuodong_bootstrap(self) -> None:
        """Send captured activity resources followed by all persisted claim states."""
        configs = self._czhuodong_configs()
        config_payload: dict[str, Any]
        if self.wire_mode == "original":
            config_payload = {
                key: zlib.compress(encode_amf3_value(value))
                for key, value in configs.items()
            }
        else:
            config_payload = configs
        self._send_czhuodong_command(2, config_payload)
        self._send_czhuodong_activity_status()
        self._send_czhuodong_new_server_status()
        self._send_czhuodong_first_kill_status()

    def _send_czhuodong_inventory_changes(
        self,
        granted: list[tuple[InventoryItem, bool]],
    ) -> None:
        for item, created in granted:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)

    def handle_czhuodong(self, read_str: str) -> None:
        """Refresh or atomically claim the 首日礼包 / 限时大奖(BOSS击杀) / 新服有礼 rewards."""
        command, params = self._parse_czhuodong_request(read_str)
        if command == 2:
            self._send_czhuodong_bootstrap()
            return

        granted: list[tuple[InventoryItem, bool]] | None = None
        with self.store.lock:
            state = self.store.state
            if command == 1:
                reward_type = str(params.get("type") or "").lower()
                gain_id = self._safe_int(params.get("gainId"), -1)
                table = (
                    LIMITED_ACTIVITY_BOSS_TOTAL
                    if reward_type == "total"
                    else LIMITED_ACTIVITY_BOSS_EACH
                    if reward_type == "each"
                    else ()
                )
                claimed = (
                    state.limited_recharge_total_claims
                    if reward_type == "total"
                    else state.limited_recharge_each_claims
                )
                if (
                    str(params.get("huodongId") or "") not in {"1", "limit"}
                    or not 0 <= gain_id < len(table)
                    or gain_id in claimed
                    or state.activity_boss_kills < table[gain_id][0]
                ):
                    self._send_czhuodong_activity_status()
                    return
                granted = self._grant_czhuodong_rewards(table[gain_id][1])
                if granted is None:
                    return
                claimed.append(gain_id)
                claimed.sort()
            elif command == 3:
                gain_id = self._safe_int(params.get("gainId"), 0)
                reward = NYA_CAPTURED_NEW_SERVER_REWARDS.get(gain_id)
                requested_type = str(params.get("type") or "").upper()
                if (
                    reward is None
                    or requested_type != reward[0]
                    or gain_id in state.new_server_claimed_ids
                ):
                    self._send_czhuodong_new_server_status()
                    return
                granted = self._grant_czhuodong_rewards(reward[2])
                if granted is None:
                    return
                state.new_server_claimed_ids.append(gain_id)
                state.new_server_claimed_ids.sort()
            elif command == 4:
                # 首杀礼包：击杀至少 1 只 BOSS 才可领。先判领过 —— 已领的人不该再发一份。
                if state.first_charge_claimed or state.activity_boss_kills < 1:
                    self._send_czhuodong_first_kill_status()
                    return
                granted = self._grant_czhuodong_rewards(
                    ((FIRST_DAY_GIFT_ITEM_ID, 1, 1),)
                )
                if granted is None:
                    return
                state.first_charge_claimed = True
            else:
                return
            self.store.save()

        if granted is not None:
            self._send_czhuodong_inventory_changes(granted)
        if command == 1:
            self._send_czhuodong_activity_status()
        elif command == 3:
            self._send_czhuodong_new_server_status()
        elif command == 4:
            self._send_czhuodong_first_kill_status()

    def _charge_portable_service(self, amount: int) -> bool:
        """Charge the native confirmation price before opening a portable service."""
        cost = max(0, int(amount))
        with self.store.lock:
            if self.store.state.cash_money < cost:
                self._send_system_chat("元宝不足。")
                return False
            self.store.state.cash_money -= cost
            self.store.save()
        self.handle_cash_money("")
        return True

    def handle_pve_action(self, read_str: str) -> None:
        """Open, enter, and progress all 40 GameData-authored 百炼忍传 floors."""
        fields = self._request_fields(read_str, ClientOpcode.PVE_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._send_pve_status()
        elif action == 1:
            level = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            self._enter_pve_level(level)
        elif action == 2:
            self._send_pve_enter_list()

    def _send_pve_status(self) -> None:
        progression = self.store.state.progression
        self.send_text(
            f"{op(ServerOpcode.PVE_ACTION)}:0:"
            f"{progression.pve_progress}:{progression.pve_points}"
        )
        self._send_pve_enter_list()

    def _send_pve_enter_list(self) -> None:
        progression = self.store.state.progression
        maximum_open_level = min(
            len(GAME_DATA_CATALOG.pve_levels()),
            progression.pve_progress + 1,
        )
        rows = "@".join(
            f"{level}:{0 if level <= maximum_open_level else 1}"
            for level in sorted(GAME_DATA_CATALOG.pve_levels())
        )
        # PveActionProcessor splits each row on '&', not ':'.
        rows = rows.replace(":", "&")
        self.send_text(f"{op(ServerOpcode.PVE_ACTION)}:2:{rows or '-'}")

    def _enter_pve_level(self, level_number: int) -> None:
        levels = GAME_DATA_CATALOG.pve_levels()
        level = levels.get(level_number)
        common = GAME_DATA_CATALOG.pve_common()
        battle = level.get("A") if isinstance(level, dict) else None
        required_level = self._safe_int(common.get("reqLevel"), 55)
        if (
            not isinstance(battle, dict)
            or self.character.level < required_level
            or level_number > self.store.state.progression.pve_progress + 1
            or self.active_pve_level
            or self.active_copy_id is not None
            or self.local_pk_opponent_id
            or self.local_pk_return_at
            or self.muye_battle_team in (1, 2)
        ):
            self._send_pve_status()
            return
        map_id = self._safe_int(battle.get("mapid"), 0)
        if GAME_DATA_CATALOG.get_map(map_id) is None:
            self._send_pve_status()
            return
        self.active_pve_level = level_number
        self.active_pve_return_map_id = self.character.map_id
        self.active_pve_return_position = (self.x, self.y)
        self.active_pve_finished = False
        self.active_pve_map_id = map_id
        if self.hub is not None:
            self.hub.before_map_change(self)
            self.copy_instance_id = self.hub.allocate_copy_instance()
        else:
            self.copy_instance_id = max(1, level_number)
        self._warp_to_map(map_id)

    def _complete_active_pve_if_ready(self) -> None:
        if (
            not self.active_pve_level
            or self.active_pve_finished
            or not self.monsters
            or any(monster.hp > 0 for monster in self.monsters.values())
        ):
            return
        level_number = self.active_pve_level
        level = GAME_DATA_CATALOG.pve_levels().get(level_number, {})
        battle = level.get("A") if isinstance(level, dict) else {}
        point = self._safe_int(battle.get("point"), 0) if isinstance(battle, dict) else 0
        gain_ap = self._safe_int(level.get("gainAp"), 0) if isinstance(level, dict) else 0
        progression = self.store.state.progression
        first_clear = level_number > progression.pve_progress
        with self.store.lock:
            if first_clear:
                progression.pve_progress = level_number
                progression.pve_points = max(progression.pve_points, point)
                self.character.remaining_ap += max(0, gain_ap)
            self.store.save()
        if first_clear and gain_ap > 0:
            self._send_stats({StatType.AVAILABLE_AP: self.character.remaining_ap})
        self._send_pve_status()
        self._send_system_chat(
            f"百炼忍传第 {level_number} 层通关"
            + (f"，首次通关获得 {gain_ap} 属性点。" if first_clear else "。")
            + "请拾取掉落后从传送点离开。"
        )
        self.active_pve_finished = True

    def _advance_active_pve_level(self) -> None:
        """Move the completed Hundred Trials run through its right-side portal."""
        current_level = self.active_pve_level
        next_level = current_level + 1
        levels = GAME_DATA_CATALOG.pve_levels()
        level = levels.get(next_level)
        battle = level.get("A") if isinstance(level, dict) else None
        if not isinstance(battle, dict):
            self._leave_active_pve()
            return
        map_id = self._safe_int(battle.get("mapid"), 0)
        if map_id <= 0 or GAME_DATA_CATALOG.get_map(map_id) is None:
            self._send_system_chat("下一关地图配置无效，请从左侧传送门返回木叶。")
            return
        self.active_pve_level = next_level
        self.active_pve_finished = False
        self.active_pve_map_id = map_id
        if self.hub is not None:
            self.hub.before_map_change(self)
            self.copy_instance_id = self.hub.allocate_copy_instance()
        self._warp_to_map(map_id)
        self._send_system_chat(f"已进入百炼忍传第 {next_level} 关。")

    def _leave_active_pve(self) -> None:
        if not self.active_pve_level:
            return
        common = GAME_DATA_CATALOG.pve_common()
        return_map_id = self._safe_int(
            common.get("returnMap"),
            self.active_pve_return_map_id or DEFAULT_MAP_ID,
        )
        fallback_position = self.active_pve_return_position
        if GAME_DATA_CATALOG.get_map(return_map_id) is None:
            return_map_id = self.active_pve_return_map_id or DEFAULT_MAP_ID
        self.active_pve_level = 0
        self.active_pve_return_map_id = None
        self.active_pve_return_position = None
        self.active_pve_finished = False
        self.active_pve_map_id = 0
        if self.hub is not None:
            self.hub.before_map_change(self)
        self.copy_instance_id = 0
        self._warp_to_map(
            return_map_id,
            exact_position=(
                fallback_position
                if return_map_id == self.character.map_id
                else None
            ),
        )

    def handle_pk_action(self, read_str: str) -> None:
        """Run the native arena panel, snapshot battle, reports, rank, and rewards."""
        fields = self._request_fields(read_str, ClientOpcode.PK_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._send_arena_panel()
        elif action in (1, 6):
            target_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            battle_type = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
            self._start_arena_challenge(
                target_id,
                battle_type,
                clear_cooldown=action == 6,
            )
        elif action == 2:
            self._clear_arena_cooldown()
        elif action == 3:
            self._buy_arena_attempt()
        elif action == 4:
            self._send_arena_heroes()
        elif action == 5:
            self._claim_arena_rank_prize()

    @staticmethod
    def _seconds_until_tomorrow() -> int:
        now = time.localtime()
        tomorrow = time.mktime(
            (
                now.tm_year,
                now.tm_mon,
                now.tm_mday + 1,
                0,
                0,
                0,
                0,
                0,
                -1,
            )
        )
        return max(1, int(tomorrow - time.time()))

    @staticmethod
    def _local_pk_window(now_epoch: float | None = None) -> tuple[int, int, int]:
        """Return seconds until begin/end plus active seconds for the authored windows."""
        now_epoch = time.time() if now_epoch is None else now_epoch
        now = time.localtime(now_epoch)
        raw_times = GAME_DATA_CATALOG.local_pk_common().get("time")
        if not isinstance(raw_times, dict):
            return 1, 0, 0

        def window_epochs(day_offset: int) -> list[tuple[float, float]]:
            midnight = time.mktime(
                (
                    now.tm_year,
                    now.tm_mon,
                    now.tm_mday + day_offset,
                    0,
                    0,
                    0,
                    0,
                    0,
                    -1,
                )
            )
            values: list[tuple[float, float]] = []
            for raw_window in raw_times.values():
                if not isinstance(raw_window, dict):
                    continue
                try:
                    begin_parts = [
                        int(part)
                        for part in str(raw_window.get("beginTime") or "").split(":")
                    ]
                    end_parts = [
                        int(part)
                        for part in str(raw_window.get("endTime") or "").split(":")
                    ]
                    if len(begin_parts) != 3 or len(end_parts) != 3:
                        continue
                    begin = midnight + (
                        begin_parts[0] * 3600
                        + begin_parts[1] * 60
                        + begin_parts[2]
                    )
                    end = midnight + (
                        end_parts[0] * 3600
                        + end_parts[1] * 60
                        + end_parts[2]
                    )
                    if end > begin:
                        values.append((begin, end))
                except (TypeError, ValueError):
                    continue
            return sorted(values)

        for begin, end in window_epochs(0):
            if begin <= now_epoch < end:
                remaining = max(1, int(end - now_epoch))
                return 0, remaining, remaining
            if now_epoch < begin:
                return (
                    max(1, int(begin - now_epoch)),
                    max(1, int(end - now_epoch)),
                    0,
                )
        tomorrow = window_epochs(1)
        if tomorrow:
            begin, end = tomorrow[0]
            return (
                max(1, int(begin - now_epoch)),
                max(1, int(end - now_epoch)),
                0,
            )
        return 1, 0, 0

    def _refresh_local_pk_daily(self) -> None:
        """Reset daily duel counters while preserving score and lifetime best streak."""
        progression = self.store.state.progression
        day_key = self._activity_day_key()
        if progression.local_pk_day_key == day_key:
            return
        with self.store.lock:
            progression.local_pk_day_key = day_key
            progression.local_pk_battles = 0
            progression.local_pk_wins = 0
            progression.local_pk_win_streak = 0
            progression.local_pk_lose_streak = 0
            progression.local_pk_best_win_streak_today = 0
            progression.local_pk_claimed_prizes = []
            self.store.save()

    def handle_local_pk(self, read_str: str) -> None:
        """Run native local-duel status, matching, settlement, and prize claims."""
        fields = self._request_fields(read_str, ClientOpcode.LOCAL_PK_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._send_local_pk_status()
        elif action == 1:
            self._register_local_pk()
        elif action == 2:
            self._cancel_local_pk_registration()
        elif action == 3:
            prize_index = self._safe_int(fields[1], -1) if len(fields) > 1 else -1
            self._claim_local_pk_prize(prize_index)

    def _send_local_pk_status(self) -> None:
        self._refresh_local_pk_daily()
        progression = self.store.state.progression
        begin_seconds, end_seconds, _ = self._local_pk_window()
        claimed = "@".join(
            str(value) for value in progression.local_pk_claimed_prizes
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.LOCAL_PK_ACTION)}:0:"
            f"{progression.local_pk_battles}:{progression.local_pk_wins}:"
            f"{progression.local_pk_win_streak}:{progression.local_pk_lose_streak}:"
            f"{progression.local_pk_best_win_streak}:{claimed}:"
            f"{begin_seconds}:{end_seconds}:{progression.local_pk_points}:"
            f"{progression.local_pk_best_win_streak_today}"
        )

    def _register_local_pk(self) -> None:
        self._refresh_local_pk_daily()
        common = GAME_DATA_CATALOG.local_pk_common()
        _, _, active_seconds = self._local_pk_window()
        required_level = self._safe_int(common.get("reqLevel"), 45)
        required_line = self._safe_int(common.get("channel"), 3)
        if (
            self.hub is None
            or not self.entered_game
            or self.line_id != required_line
            or self.character.level < required_level
            or active_seconds <= 0
            or self.local_pk_opponent_id
            or self.local_pk_return_at
            or self.active_copy_id is not None
            or self.muye_battle_team in (1, 2)
        ):
            self.send_text(f"{op(ServerOpcode.LOCAL_PK_ACTION)}:1:0")
            return
        level_range = max(0, self._safe_int(common.get("matchLevelRange"), 5))
        opponent: FakeFlashSession | None = None
        with self.hub.lock:
            valid_queue: list[int] = []
            for character_id in self.hub.local_pk_queue:
                queued = self.hub.sessions_by_character.get(character_id)
                if (
                    queued is None
                    or not queued.entered_game
                    or queued.line_id != required_line
                    or queued.local_pk_opponent_id
                    or queued.local_pk_return_at
                ):
                    continue
                if (
                    opponent is None
                    and queued is not self
                    and abs(queued.character.level - self.character.level) <= level_range
                ):
                    opponent = queued
                    continue
                valid_queue.append(character_id)
            if (
                opponent is None
                and self.character.character_id not in valid_queue
            ):
                valid_queue.append(self.character.character_id)
            self.hub.local_pk_queue = valid_queue
        self.send_text(f"{op(ServerOpcode.LOCAL_PK_ACTION)}:1:1")
        if opponent is not None:
            opponent.send_text(f"{op(ServerOpcode.LOCAL_PK_ACTION)}:1:1")
            self._start_local_pk_match(opponent)

    def _cancel_local_pk_registration(self) -> None:
        if self.hub is not None:
            with self.hub.lock:
                self.hub.local_pk_queue = [
                    character_id
                    for character_id in self.hub.local_pk_queue
                    if character_id != self.character.character_id
                ]
        self.send_text(f"{op(ServerOpcode.LOCAL_PK_ACTION)}:1:0")

    def _finish_local_pk_battle(
        self,
        loser: FakeFlashSession,
        *,
        notify_loser: bool = True,
    ) -> None:
        """Settle one kill/forfeit once and schedule both players' exact return."""
        if (
            self.local_pk_opponent_id != loser.character.character_id
            or loser.local_pk_opponent_id != self.character.character_id
        ):
            return
        common = GAME_DATA_CATALOG.local_pk_common()
        rewarded_limit = max(
            0,
            self._safe_int(common.get("rewardedBattleLimit"), 20),
        )
        winner_rewarded = (
            self.store.state.progression.local_pk_battles < rewarded_limit
        )
        loser_rewarded = (
            loser.store.state.progression.local_pk_battles < rewarded_limit
        )
        win_experience = (
            max(
                0,
                round(
                    self._experience_required_for_level(self.character.level)
                    * float(common.get("winExpRate") or 0)
                ),
            )
            if winner_rewarded
            else 0
        )
        lose_experience = (
            max(
                0,
                round(
                    loser._experience_required_for_level(loser.character.level)
                    * float(common.get("loseExpRate") or 0)
                ),
            )
            if loser_rewarded
            else 0
        )
        shengwang = (
            max(0, self._safe_int(common.get("winShengWang"), 50))
            if winner_rewarded
            else 0
        )
        self._record_local_pk_result(won=True, shengwang=shengwang)
        loser._record_local_pk_result(
            won=False,
            shengwang=0,
            notify=notify_loser,
        )
        self._grant_experience(win_experience)
        if notify_loser:
            loser._grant_experience(lose_experience)
        now = time.monotonic()
        exit_seconds = max(
            0,
            self._safe_int(common.get("exitCountDown"), 5),
        )
        for participant in (self, loser):
            participant.local_pk_opponent_id = 0
            participant.local_pk_deadline = 0.0
            participant.local_pk_protect_until = 0.0
            participant.local_pk_return_at = now + exit_seconds
        self.send_text(
            f"{op(ServerOpcode.LOCAL_PK_ACTION)}:2:1:"
            f"{win_experience}:{shengwang}"
        )
        self.send_text(
            f"{op(ServerOpcode.LOCAL_PK_ACTION)}:5:{exit_seconds}"
        )
        if notify_loser:
            loser.send_text(
                f"{op(ServerOpcode.LOCAL_PK_ACTION)}:2:0:"
                f"{lose_experience}:0"
            )
            loser.send_text(
                f"{op(ServerOpcode.LOCAL_PK_ACTION)}:5:{exit_seconds}"
            )

    def _record_local_pk_result(
        self,
        *,
        won: bool,
        shengwang: int,
        notify: bool = True,
    ) -> None:
        self._refresh_local_pk_daily()
        progression = self.store.state.progression
        with self.store.lock:
            progression.local_pk_battles += 1
            if won:
                progression.local_pk_wins += 1
                progression.local_pk_win_streak += 1
                progression.local_pk_lose_streak = 0
                progression.local_pk_best_win_streak = max(
                    progression.local_pk_best_win_streak,
                    progression.local_pk_win_streak,
                )
                progression.local_pk_best_win_streak_today = max(
                    progression.local_pk_best_win_streak_today,
                    progression.local_pk_win_streak,
                )
                progression.local_pk_points += shengwang
                self.character.shengwang += shengwang
            else:
                progression.local_pk_win_streak = 0
                progression.local_pk_lose_streak += 1
            self.character.hp = self._current_max_hp()
            self.character.mp = self._current_max_mp()
            self.store.save()
        if notify:
            self._send_stats(
                {
                    StatType.HP: self.character.hp,
                    StatType.MP: self.character.mp,
                }
            )

    def _finish_local_pk_draw(self, opponent: FakeFlashSession) -> None:
        """Close a five-minute no-kill match as a loss for both, without fake rewards."""
        if (
            self.local_pk_opponent_id != opponent.character.character_id
            or opponent.local_pk_opponent_id != self.character.character_id
        ):
            return
        common = GAME_DATA_CATALOG.local_pk_common()
        exit_seconds = max(0, self._safe_int(common.get("exitCountDown"), 5))
        now = time.monotonic()
        for participant in (self, opponent):
            experience = max(
                0,
                round(
                    participant._experience_required_for_level(
                        participant.character.level
                    )
                    * float(common.get("loseExpRate") or 0)
                ),
            )
            participant._record_local_pk_result(won=False, shengwang=0)
            participant._grant_experience(experience)
            participant.local_pk_opponent_id = 0
            participant.local_pk_deadline = 0.0
            participant.local_pk_protect_until = 0.0
            participant.local_pk_return_at = now + exit_seconds
            participant.send_text(
                f"{op(ServerOpcode.LOCAL_PK_ACTION)}:2:0:{experience}:0"
            )
            participant.send_text(
                f"{op(ServerOpcode.LOCAL_PK_ACTION)}:5:{exit_seconds}"
            )

    def _tick_local_pk(self) -> None:
        now = time.monotonic()
        if self.local_pk_return_at and now >= self.local_pk_return_at:
            return_map_id = self.local_pk_return_map_id or DEFAULT_MAP_ID
            return_position = self.local_pk_return_position
            self.local_pk_return_at = 0.0
            self.local_pk_return_map_id = None
            self.local_pk_return_position = None
            if self.hub is not None:
                self.hub.before_map_change(self)
            self.copy_instance_id = 0
            self._warp_to_map(return_map_id, exact_position=return_position)
            return
        if (
            not self.local_pk_opponent_id
            or not self.local_pk_deadline
            or now < self.local_pk_deadline
            or self.hub is None
        ):
            return
        opponent = self.hub.session_for_character(self.local_pk_opponent_id)
        if opponent is None:
            self.local_pk_opponent_id = 0
            self.local_pk_deadline = 0.0
            self.local_pk_return_at = now
            return
        if self.character.character_id < opponent.character.character_id:
            self._finish_local_pk_draw(opponent)

    def _apply_kun_chong_profile(
        self, item: InventoryItem, aptitude: int, strength_level: int
    ) -> None:
        """Apply one GameData-authored insect profile; 附加属性**条数随品质**（白3/绿4/蓝5/紫6，§3.278；色名 2026-10-27 照显示表纠正、见 `equipment_plus_attribute_count`）。"""
        equipment = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
        if equipment is not None:
            item.base_attr_type = equipment.base_attr_type
            item.base_attr_value = equipment.base_attr_value
            item.max_endure = equipment.max_endure
            item.endure = equipment.max_endure
        item.aptitude = min(4, max(1, int(aptitude)))
        item.strength_level = min(19, max(0, int(strength_level)))
        item.strength_info = [True] * item.strength_level
        strength_root = GAME_DATA_CATALOG.get_equipment_system_config("KunChong").get(
            "strength"
        )
        strength_row = (
            strength_root.get(str(item.strength_level))
            if item.strength_level > 0 and isinstance(strength_root, dict)
            else None
        )
        ratio = (
            self._safe_int(strength_row.get("addRatio"), 0)
            if isinstance(strength_row, dict)
            else 0
        )
        item.strength_value = round(item.base_attr_value * ratio / 100)
        profile = KUN_CHONG_SIX_BASE_ATTRIBUTES.get(item.item_id) or []
        count = equipment_plus_attribute_count(item.aptitude, self.random)
        item.plus_attributes = [
            [int(attribute_type), int(value)]
            for attribute_type, value in profile[:count]
        ]

    def _draw_treasure_candidates(
        self, type_id: int, pool: tuple[int, ...]
    ) -> tuple[list[int], list[int], list[int]]:
        """Sample the 16 treasure candidates, swapping in equipment where authored.

        Item slots keep the pre-existing uniform draw; each slot then independently
        rolls equipment against the baked item/equipment weight ratio (type 4 only),
        so the new pool does not reweight the item rewards.
        """
        candidates = list(
            self.random.sample(pool, 16)
            if len(pool) >= 16
            else [self.random.choice(pool) for _ in range(16)]
        )
        aptitudes = [0] * len(candidates)
        strengths = [0] * len(candidates)
        equipment_rows = TREASURE_EQUIPMENT_TABLES.get(type_id, ())
        equipment_ids = self._treasure_equipment_ids() if equipment_rows else ()
        item_weight = sum(
            weight
            for _item_id, weight in GAME_DATA_CATALOG.baoxiang_reward_tables.get(type_id, ())
        )
        equipment_weight = sum(weight for _aptitude, _star, weight in equipment_rows)
        total_weight = item_weight + equipment_weight
        if not equipment_ids or total_weight <= 0:
            return candidates, aptitudes, strengths
        for index in range(len(candidates)):
            if self.random.randrange(total_weight) >= equipment_weight:
                continue
            profile = self._choose_treasure_equipment_profile(type_id)
            if profile is None:
                continue
            aptitude, strength = profile
            candidates[index] = self.random.choice(equipment_ids)
            aptitudes[index] = aptitude
            strengths[index] = strength
        return candidates, aptitudes, strengths

    def _create_fudai_transaction(
        self, item_id: int, type_id: int, source_slot: int
    ) -> FudaiTransaction | None:
        """Create the 16 reward nodes shown by the original SuccessWindow."""
        if type_id == 1:
            return FudaiTransaction(
                item_id=item_id,
                type_id=type_id,
                candidates=self.random.sample(CAPTURED_FUDAI_REWARD_POOL, 16),
                mode="fudai",
                source_slot=source_slot,
            )
        if type_id != 6:
            return None
        candidates: list[int] = []
        aptitudes: list[int] = []
        strengths: list[int] = []
        for _ in range(16):
            profile = self._choose_fudai_equipment_profile(type_id)
            if profile is None:
                return None
            aptitude, strength = profile
            candidates.append(self.random.choice(KUN_CHONG_ITEM_IDS))
            aptitudes.append(aptitude)
            strengths.append(strength)
        return FudaiTransaction(
            item_id=item_id,
            type_id=type_id,
            candidates=candidates,
            mode="fudai",
            source_slot=source_slot,
            candidate_aptitudes=aptitudes,
            candidate_strengths=strengths,
        )

    def handle_fudai(self, read_str: str) -> None:
        """Run normal Fudai plus the client-native 亲热天堂 treasure transaction."""
        fields = self._request_fields(read_str, ClientOpcode.FUDAI)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 17:
            # 亲热天堂只读自己的槽；成就福袋的交易在 `fudai_transaction`（动作 1/2/3），
            # 两边互不占用 —— 否则一条没领的福袋能把「显示宝贝」永久卡成静默无反应。
            self._send_treasure_state(self.store.state.baoxiang_transaction)
            return
        if action == 18:
            type_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            slot = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
            with self.store.lock:
                transaction = self.store.state.baoxiang_transaction
                consumed = None
                removed = False
                if transaction is None:
                    item = self.store.state.inventory.get(slot)
                    actual_type = (
                        GAME_DATA_CATALOG.baoxiang_item_types.get(item.item_id, 0)
                        if item is not None
                        else 0
                    )
                    pool = tuple(
                        item_id
                        for item_id in GAME_DATA_CATALOG.baoxiang_reward_pools.get(
                            actual_type, ()
                        )
                        if GAME_DATA_CATALOG.get_item_definition(item_id) is not None
                    )
                    if item is None or actual_type <= 0 or actual_type != type_id or not pool:
                        self._send_treasure_state(None)
                        return
                    consumed, removed = self._consume_bag_slot(slot, item.item_id)
                    if consumed is None:
                        # 扣件失败也要回一帧：不回的话客户端等到下一次别的帧之前都是「没反应」。
                        self._send_treasure_state(None)
                        return
                    candidates, aptitudes, strengths = self._draw_treasure_candidates(
                        actual_type, pool
                    )
                    transaction = FudaiTransaction(
                        item_id=item.item_id,
                        type_id=actual_type,
                        candidates=candidates,
                        mode="treasure",
                        source_slot=slot,
                        candidate_aptitudes=aptitudes,
                        candidate_strengths=strengths,
                    )
                    self.store.state.baoxiang_transaction = transaction
                    self.store.save()
                elif transaction.mode != "treasure":
                    self._send_treasure_state(None)
                    return
            if consumed is not None:
                if removed:
                    self._send_inventory_clear(consumed.slot, InventoryType.BAG)
                else:
                    self._send_inventory_update(consumed, from_drop=0)
            self._send_treasure_state(transaction)
            return
        if action == 19:
            with self.store.lock:
                transaction = self.store.state.baoxiang_transaction
                if transaction is None or transaction.mode != "treasure":
                    self._send_treasure_state(None)
                    return
                if transaction.selected_index < 0:
                    transaction.selected_index = self.random.randrange(len(transaction.candidates))
                    self.store.save()
                selected_index = transaction.selected_index
            self.send_text(f"{op(ServerOpcode.FUDAI)}:18:2:{selected_index}")
            return
        if action == 20:
            with self.store.lock:
                transaction = self.store.state.baoxiang_transaction
                if (
                    transaction is None
                    or transaction.mode != "treasure"
                    or transaction.selected_index < 0
                ):
                    self._send_treasure_state(None)
                    return
                reward_id = transaction.candidates[transaction.selected_index]
                if not self._has_inventory_capacity([(reward_id, 1)]):
                    self._send_treasure_state(transaction)
                    return
                reward, created = self._add_inventory_item(reward_id, 1)
                # 装备候选的资质/强化星级落在**发到背包的那一件**上（预览同口径，
                # 见 `_treasure_candidate_item`）；必须在 `store.save()` 之前写。
                aptitude = (
                    transaction.candidate_aptitudes[transaction.selected_index]
                    if transaction.selected_index < len(transaction.candidate_aptitudes)
                    else 0
                )
                strength = (
                    transaction.candidate_strengths[transaction.selected_index]
                    if transaction.selected_index < len(transaction.candidate_strengths)
                    else 0
                )
                if (aptitude > 0 or strength > 0) and GAME_DATA_CATALOG.is_equipment_item(reward_id):
                    self._apply_gift_equipment_profile(reward, aptitude or 1, strength)
                self.store.state.baoxiang_transaction = None
                self.store.save()
            if created:
                self._send_inventory_add(reward, from_drop=0)
            else:
                self._send_inventory_update(reward, from_drop=0)
            self._send_treasure_state(None)
            return
        if action == 1:
            slot = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            with self.store.lock:
                transaction = self.store.state.fudai_transaction
                if transaction is not None and transaction.mode != "fudai":
                    return
                if transaction is None:
                    item = self.store.state.inventory.get(slot)
                    type_id = (
                        GAME_DATA_CATALOG.fudai_item_types.get(item.item_id, 0)
                        if item is not None
                        else 0
                    )
                    transaction = (
                        self._create_fudai_transaction(item.item_id, type_id, slot)
                        if item is not None
                        else None
                    )
                    if item is None or transaction is None:
                        return
                    consumed, removed = self._consume_bag_slot(slot, item.item_id)
                    if consumed is None:
                        return
                    self.store.state.fudai_transaction = transaction
                    self.store.save()
                else:
                    consumed = None
                    removed = False
            if consumed is not None:
                if removed:
                    self._send_inventory_clear(consumed.slot, InventoryType.BAG)
                else:
                    self._send_inventory_update(consumed, from_drop=0)
            self._send_fudai_state(transaction)
            return
        if action == 2:
            with self.store.lock:
                transaction = self.store.state.fudai_transaction
                if transaction is None or transaction.mode != "fudai":
                    return
                if transaction.selected_index < 0:
                    transaction.selected_index = self.random.randrange(len(transaction.candidates))
                    self.store.save()
                selected_index = transaction.selected_index
            self.send_text(f"{op(ServerOpcode.FUDAI)}:2:2:{selected_index}")
            return
        if action != 3:
            return
        with self.store.lock:
            transaction = self.store.state.fudai_transaction
            if (
                transaction is None
                or transaction.mode != "fudai"
                or transaction.selected_index < 0
            ):
                return
            reward_id = transaction.candidates[transaction.selected_index]
            if not self._has_inventory_capacity([(reward_id, 1)]):
                self._send_fudai_state(transaction)
                return
            reward, created = self._add_inventory_item(reward_id, 1)
            if reward_id in KUN_CHONG_ITEM_IDS:
                aptitude = (
                    transaction.candidate_aptitudes[transaction.selected_index]
                    if transaction.selected_index < len(transaction.candidate_aptitudes)
                    else 1
                )
                strength = (
                    transaction.candidate_strengths[transaction.selected_index]
                    if transaction.selected_index < len(transaction.candidate_strengths)
                    else 0
                )
                self._apply_kun_chong_profile(reward, aptitude or 1, strength)
            next_slot = next(
                (
                    candidate_slot
                    for candidate_slot in (
                        transaction.source_slot,
                        *sorted(self.store.state.inventory),
                    )
                    if candidate_slot > 0
                    and (candidate := self.store.state.inventory.get(candidate_slot)) is not None
                    and candidate.item_id == transaction.item_id
                    and candidate.quantity > 0
                ),
                0,
            )
            next_consumed = None
            next_removed = False
            next_transaction = None
            if next_slot > 0:
                next_consumed, next_removed = self._consume_bag_slot(
                    next_slot, transaction.item_id
                )
                if next_consumed is not None:
                    next_transaction = self._create_fudai_transaction(
                        transaction.item_id, transaction.type_id, next_slot
                    )
            self.store.state.fudai_transaction = next_transaction
            self.store.save()
        if created:
            self._send_inventory_add(reward, from_drop=0)
        else:
            self._send_inventory_update(reward, from_drop=0)
        if next_consumed is not None:
            if next_removed:
                self._send_inventory_clear(next_consumed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(next_consumed, from_drop=0)
        if next_transaction is not None:
            self._send_fudai_state(next_transaction)
        else:
            self.send_text(f"{op(ServerOpcode.FUDAI)}:1:0:-:-:1")

    def _send_fudai_state(self, transaction: FudaiTransaction) -> None:
        """Resynchronize one persisted Fudai transaction with SuccessWindow."""
        selected = transaction.selected_index
        state = 2 if selected >= 0 else 1
        gained = (
            self._encode_item_payload(
                self._fudai_candidate_item(transaction, selected)
            )
            if selected >= 0
            else "-"
        )
        candidates = "@".join(
            self._encode_item_payload(self._fudai_candidate_item(transaction, index))
            for index in range(len(transaction.candidates))
        )
        self.send_text(
            f"{op(ServerOpcode.FUDAI)}:1:{state}:{gained}:{candidates}:{transaction.type_id}"
        )

    def _send_treasure_state(self, transaction: FudaiTransaction | None) -> None:
        """Resynchronize the original TreasureBoxWindow action-17 field layout."""
        if transaction is None or transaction.mode != "treasure":
            owned_type = next(
                (
                    GAME_DATA_CATALOG.baoxiang_item_types[item.item_id]
                    for item in self.store.state.inventory.values()
                    if item.slot > 0
                    and item.item_id in GAME_DATA_CATALOG.baoxiang_item_types
                ),
                0,
            )
            type_id = (
                owned_type
                or (2 if 2 in GAME_DATA_CATALOG.baoxiang_reward_pools else 0)
                or next(iter(GAME_DATA_CATALOG.baoxiang_reward_pools), 0)
            )
            pool = tuple(
                item_id
                for item_id in GAME_DATA_CATALOG.baoxiang_reward_pools.get(type_id, ())
                if GAME_DATA_CATALOG.get_item_definition(item_id) is not None
            )
            if pool:
                preview = list(pool[:16])
                while len(preview) < 16:
                    preview.append(pool[len(preview) % len(pool)])
                candidates = "@".join(
                    self._encode_item_payload(
                        InventoryItem(item_id=item_id, slot=0, unique_id=0)
                    )
                    for item_id in preview
                )
                self.send_text(
                    f"{op(ServerOpcode.FUDAI)}:17:0:-:{candidates}:{type_id}"
                )
                return
            self.send_text(f"{op(ServerOpcode.FUDAI)}:17:0:-:-:{type_id}")
            return
        selected = transaction.selected_index
        state = 2 if selected >= 0 else 1
        gained = (
            self._encode_item_payload(self._treasure_candidate_item(transaction, selected))
            if selected >= 0
            else "-"
        )
        candidates = "@".join(
            self._encode_item_payload(self._treasure_candidate_item(transaction, index))
            for index in range(len(transaction.candidates))
        )
        self.send_text(
            f"{op(ServerOpcode.FUDAI)}:17:{state}:{gained}:{candidates}:{transaction.type_id}"
        )

    @staticmethod
    def _activity_day_key(now: time.struct_time | None = None) -> str:
        """Return the local-calendar key used by the original daily task cycle."""
        return time.strftime("%Y-%m-%d", now or time.localtime())

    def _refresh_daily_activity(self) -> None:
        """Reset daily counters atomically without counting disconnected time."""
        progression = self.store.state.progression
        day_key = self._activity_day_key()
        now = int(time.time())
        changed = False
        with self.store.lock:
            if progression.activity_day_key != day_key:
                progression.activity_day_key = day_key
                progression.activity_counts = [0] * 15
                progression.activity_score = 0
                progression.activity_claimed_level = -1
                progression.activity_online_seconds = 0
                changed = True
            if progression.activity_online_updated_at != now:
                progression.activity_online_updated_at = now
                changed = True
            if changed:
                self.store.save()

    def _advance_activity(self, slot: int, amount: int = 1) -> None:
        """Advance one authored daily task and emit the native incremental update."""
        self._refresh_daily_activity()
        tasks = GAME_DATA_CATALOG.huoyuedu_tasks()
        if not 0 <= slot < len(tasks) or amount <= 0:
            return
        progression = self.store.state.progression
        required = int(tasks[slot]["requiredCount"])
        old_count = progression.activity_counts[slot]
        new_count = min(required, old_count + amount)
        added = new_count - old_count
        if added <= 0:
            return
        # The original panel totals 150 points across 15 independently completed tasks.
        added_score = 10 if old_count < required <= new_count else 0
        with self.store.lock:
            progression.activity_counts[slot] = new_count
            progression.activity_score = min(
                150, progression.activity_score + added_score
            )
            self.store.save()
        if self.entered_game:
            self.send_text(
                f"{op(ServerOpcode.HUO_YUE)}:2:{slot + 1}:"
                f"{new_count}:{added_score}"
            )

    def _tick_activity_online(self, now: float) -> None:
        """Accumulate connected playtime and complete the authored three-hour task."""
        self._refresh_daily_activity()
        elapsed = max(0, int(now - self.last_activity_online_tick))
        if elapsed <= 0:
            return
        self.last_activity_online_tick = now
        progression = self.store.state.progression
        with self.store.lock:
            progression.activity_online_seconds = min(
                3 * 60 * 60,
                progression.activity_online_seconds + elapsed,
            )
            progression.activity_online_updated_at = int(time.time())
            self.store.save()
        if progression.activity_online_seconds >= 3 * 60 * 60:
            self._advance_activity(0)

    def handle_huo_yue(self, read_str: str) -> None:
        """Serve and settle the complete GameData-authored daily activity loop."""
        fields = self._request_fields(read_str, ClientOpcode.HUO_YUE)
        action = self._safe_int(fields[0], -1) if fields else -1
        self._refresh_daily_activity()
        progression = self.store.state.progression
        if action == 0:
            self._send_activity_panel()
            return
        if action == 1:
            self._claim_next_activity_reward()

    def _send_activity_panel(self) -> None:
        """Push the complete daily activity snapshot expected by HuoyueduProcessor."""
        self._refresh_daily_activity()
        progression = self.store.state.progression
        counts = ":".join(
            str(max(0, value)) for value in progression.activity_counts
        )
        self.send_text(
            f"{op(ServerOpcode.HUO_YUE)}:0:15:{counts}:"
            f"{progression.activity_claimed_level}:"
            f"{progression.activity_score}"
        )

    def _send_legacy_hokage_collection_info(self) -> None:
        """Send both authored catalogs and the cards currently stored in the album."""
        role_catalog = GAME_DATA_CATALOG.permanent_transform_card_ids
        pet_catalog = GAME_DATA_CATALOG.permanent_pet_transform_card_ids
        stored_ids = set(self.store.state.transform_card_storage)
        role_collected = sorted(
            item_id for item_id in stored_ids if item_id in set(role_catalog)
        )
        pet_collected = sorted(
            item_id for item_id in stored_ids if item_id in set(pet_catalog)
        )
        body = bytearray(struct.pack("<B", 0))
        for values in (role_catalog, pet_catalog, role_collected, pet_collected):
            body.extend(struct.pack("<i", len(values)))
            for value in values:
                body.extend(struct.pack("<i", int(value)))
        body.extend(struct.pack("<3i", len(role_collected), len(pet_collected), len(stored_ids)))
        self.send_original_packet(ServerOpcode.HOKAGE_COLLECTION, bytes(body))

    def _handle_legacy_hokage_collection(self, read_str: str) -> None:
        """Store and restore complete transform-card instances through the native album."""
        fields = self._request_fields(read_str, ClientOpcode.HOKAGE_COLLECTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._send_hokage_collection_info()
            return
        if action not in (1, 2, 6) or len(fields) < 3:
            return
        item_id = self._safe_int(fields[1], 0)
        category = self._safe_int(fields[2], -1)
        catalog = (
            set(GAME_DATA_CATALOG.permanent_pet_transform_card_ids)
            if category == 1
            else set(GAME_DATA_CATALOG.permanent_transform_card_ids)
        )
        if item_id not in catalog:
            return
        if action == 1:
            if item_id in self.store.state.transform_card_storage:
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
                self._send_system_chat("背包中没有这张变身卡。")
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
            return
        if action == 6:
            self._switch_collection_transform_card(item_id, category)
            return
        stored = self.store.state.transform_card_storage.get(item_id)
        if stored is None:
            self._send_hokage_collection_info()
            return
        slot = next(
            (
                value
                for value in range(1, self.store.state.bag_capacity + 1)
                if value not in self.store.state.inventory
            ),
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

    def _hokage_collection_charm(self) -> tuple[int, int, int]:
        """Calculate authoritative role, pet, and total charm from lifetime collection."""
        collected = set(self.store.state.transform_card_collection)
        role_charm = sum(
            GAME_DATA_CATALOG.get_collection_charm(item_id)
            for item_id in GAME_DATA_CATALOG.permanent_transform_card_ids
            if item_id in collected
        )
        pet_charm = sum(
            GAME_DATA_CATALOG.get_collection_charm(item_id)
            for item_id in GAME_DATA_CATALOG.permanent_pet_transform_card_ids
            if item_id in collected
        )
        return role_charm, pet_charm, role_charm + pet_charm

    def _send_hokage_collection_info(self) -> None:
        """Send current album occupancy while preserving lifetime charm progress."""
        stored_ids = set(self.store.state.transform_card_storage)
        role_catalog = GAME_DATA_CATALOG.permanent_transform_card_ids
        pet_catalog = GAME_DATA_CATALOG.permanent_pet_transform_card_ids
        role_collected = tuple(
            item_id for item_id in role_catalog if item_id in stored_ids
        )
        pet_collected = tuple(
            item_id for item_id in pet_catalog if item_id in stored_ids
        )
        role_charm, pet_charm, total_charm = self._hokage_collection_charm()
        body = bytearray(struct.pack("<B", 0))
        for values in (
            role_catalog,
            pet_catalog,
            role_collected,
            pet_collected,
        ):
            body.extend(struct.pack("<i", len(values)))
            for value in values:
                body.extend(struct.pack("<i", int(value)))
        body.extend(struct.pack("<3i", role_charm, pet_charm, total_charm))
        self.send_original_packet(ServerOpcode.HOKAGE_COLLECTION, bytes(body))

    def _send_hokage_charm_info(self) -> None:
        """Send captured charm rewards, neutral Simplified Chinese colors, and selections."""
        role_charm, pet_charm, total_charm = self._hokage_collection_charm()
        claimed = set(self.store.state.charm_claimed_reward_ids)
        body = bytearray(struct.pack("<B3ii", 1, role_charm, pet_charm, total_charm, len(NYA208_CHARM_REWARDS)))
        for reward_id, need_charm, items in NYA208_CHARM_REWARDS:
            body.extend(
                struct.pack(
                    "<iiBBi",
                    reward_id,
                    need_charm,
                    int(reward_id in claimed),
                    int(total_charm >= need_charm and reward_id not in claimed),
                    len(items),
                )
            )
            for item_id, count, bind in items:
                body.extend(struct.pack("<iiB", item_id, count, bind))
        body.extend(struct.pack("<i", len(NYA208_CHARM_COLORS)))
        for reward_id, need_charm, name, prefix_color, name_color, text_color in NYA208_CHARM_COLORS:
            body.extend(struct.pack("<iiB", reward_id, need_charm, int(total_charm >= need_charm)))
            body.extend(self._original_utf(name))
            body.extend(self._original_utf("【明星】 "))
            body.extend(struct.pack("<III", prefix_color, name_color, text_color))
        body.extend(
            struct.pack(
                "<ii",
                self.store.state.charm_name_color_reward_id,
                self.store.state.charm_text_color_reward_id,
            )
        )
        self.send_original_packet(ServerOpcode.HOKAGE_COLLECTION, bytes(body))

    def _set_hokage_charm_colors(self, name_reward_id: int, text_reward_id: int) -> None:
        total_charm = self._hokage_collection_charm()[2]
        colors = {row[0]: row for row in NYA208_CHARM_COLORS}
        valid_name = name_reward_id == 0 or (
            name_reward_id in colors and total_charm >= colors[name_reward_id][1]
        )
        valid_text = text_reward_id == 0 or (
            text_reward_id in colors and total_charm >= colors[text_reward_id][1]
        )
        if not valid_name or not valid_text:
            self._send_system_chat("该聊天颜色尚未解锁。")
            self._send_hokage_charm_info()
            return
        with self.store.lock:
            self.store.state.charm_name_color_reward_id = name_reward_id
            self.store.state.charm_text_color_reward_id = text_reward_id
            self.store.save()
        self._send_hokage_charm_info()

    def handle_hokage_collection(self, read_str: str) -> None:
        """Serve permanent catalogs, storage, charm rewards, and trusted chat colors."""
        fields = self._request_fields(read_str, ClientOpcode.HOKAGE_COLLECTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 0:
            self._send_hokage_collection_info()
        elif action == 1 and len(fields) >= 3:
            self._store_hokage_collection_item(
                self._safe_int(fields[1], 0), self._safe_int(fields[2], -1)
            )
        elif action == 2 and len(fields) >= 3:
            self._retrieve_hokage_collection_item(
                self._safe_int(fields[1], 0), self._safe_int(fields[2], -1)
            )
        elif action == 3 and len(fields) >= 2:
            self._claim_hokage_charm_reward(self._safe_int(fields[1], 0))
        elif action == 4:
            self._send_hokage_charm_info()
        elif action == 5 and len(fields) >= 3:
            self._set_hokage_charm_colors(
                self._safe_int(fields[1], 0), self._safe_int(fields[2], 0)
            )
        elif action == 6 and len(fields) >= 3:
            self._switch_collection_transform_card(
                self._safe_int(fields[1], 0), self._safe_int(fields[2], -1)
            )

    def handle_change_name(self, read_str: str) -> None:
        """Handle Nya's role rename card and name-history requests on opcode 2330."""
        fields = self._request_fields(read_str, ClientOpcode.CHANGE_NAMES)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == 10:
            owner = self.accounts.character_owner(self.character.character_id)
            character = owner[1] if owner is not None else {}
            history = [
                str(value)
                for value in character.get("nameHistory", [])
                if str(value).strip()
            ]
            self._send_change_name_result(10, self.character.name, history)
            return
        if action == 12 and len(fields) >= 2:
            requested_name = fields[1].strip().casefold()
            character = next(
                (
                    value
                    for _, value in self.accounts.characters()
                    if str(value.get("name", "")).casefold() == requested_name
                ),
                None,
            )
            history = [
                str(value)
                for value in (character or {}).get("nameHistory", [])
                if str(value).strip()
            ]
            self._send_change_name_result(
                12,
                str((character or {}).get("name", fields[1])),
                history,
            )
            return
        if action != 1 or len(fields) < 2:
            return
        new_name = fields[1].strip()
        rename_card_id = 16_000_180
        if self._inventory_item_quantity(rename_card_id) < 1:
            self._send_character_notice("改名卡不足")
            self._send_change_name_result(1, "改名卡不足")
            return
        try:
            renamed = self.accounts.rename_character(
                self.account_id,
                self.character.character_id,
                new_name,
            )
        except ValueError as exc:
            message = str(exc)
            self._send_character_notice(message)
            self._send_change_name_result(1, message)
            return
        with self.store.lock:
            consumed, removed = self._consume_bag_item(rename_card_id)
            if consumed is None:
                return
            self.character.name = str(renamed["name"])
            self.store.save()
        if removed:
            self._send_inventory_clear(consumed.slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed, from_drop=0)
        self._send_change_name_result(0, self.character.name)

    def _send_change_name_result(
        self,
        result: int,
        message: str,
        history: list[str] | None = None,
    ) -> None:
        values = "@".join(history or []) or "-"
        self.send_text(
            f"{op(ServerOpcode.CHANGE_NAMES)}:{result}:{message}:{values}"
        )

    def _persisted_character_state(
        self,
        character: dict[str, Any],
    ) -> SinglePlayerState | None:
        """Load authoritative offline character data used by social list views."""
        character_id = self._safe_int(character.get("id"), 0)
        if character_id <= 0:
            return None
        online = (
            self.hub.session_for_character(character_id)
            if self.hub is not None
            else None
        )
        if online is not None:
            return online.store.state
        save_path = self.accounts.character_path(character)
        if not save_path.is_file():
            return None
        try:
            return SinglePlayerStore(save_path).state
        except (OSError, UnicodeError, ValueError, TypeError):
            return None

    def _add_zq(self, amount: int) -> int:
        """Apply one essence delta while preserving the client's fixed 500000 cap."""
        self.character.zq = max(0, min(MAX_ZQ, self.character.zq + int(amount)))
        return self.character.zq

    def _send_stats(self, updates: dict[StatType, int]) -> None:
        """Send one or more incremental character stat changes."""
        synchronized = dict(updates)
        changed = False
        maximum_hp = synchronized.get(StatType.MAX_HP)
        maximum_mp = synchronized.get(StatType.MAX_MP)
        with self.store.lock:
            if StatType.ZQ in synchronized:
                clamped_zq = max(0, min(MAX_ZQ, self.character.zq))
                if clamped_zq != self.character.zq:
                    self.character.zq = clamped_zq
                    changed = True
                synchronized[StatType.ZQ] = self.character.zq
            current_max_hp = self._current_max_hp()
            current_max_mp = self._current_max_mp()
            if maximum_hp is not None and self.character.hp > current_max_hp:
                self.character.hp = max(0, current_max_hp)
                synchronized[StatType.HP] = self.character.hp
                changed = True
            if maximum_mp is not None and self.character.mp > current_max_mp:
                self.character.mp = max(0, current_max_mp)
                synchronized[StatType.MP] = self.character.mp
                changed = True
            if changed:
                self.store.save()
        if StatType.MP in synchronized and self._is_mp_sealed():
            synchronized[StatType.MP] = 0
        encoded = "@".join(
            f"{op(stat_type)}&{value}" for stat_type, value in synchronized.items()
        )
        self.send_text(f"{op(ServerOpcode.UPDATE_STATS)}:{encoded}")
        if any(
            stat_type in synchronized
            for stat_type in (StatType.HP, StatType.MAX_HP, StatType.MP, StatType.MAX_MP)
        ):
            self._broadcast_party_member_stats()
        if StatType.LEVEL in synchronized and self.hub is not None:
            party = self.hub.party_for(self.character.character_id)
            if party is not None:
                self._broadcast_party_status(party)

    def _send_authoritative_resources(
        self,
        *,
        include_hp: bool = True,
        include_mp: bool = True,
    ) -> None:
        """Synchronize current and maximum resources through 32-bit stat rows."""
        updates: dict[StatType, int] = {}
        if include_hp:
            updates[StatType.MAX_HP] = self._current_max_hp()
            updates[StatType.HP] = self.character.hp
        if include_mp:
            updates[StatType.MAX_MP] = self._current_max_mp()
            updates[StatType.MP] = self.character.mp
        if updates:
            self._send_stats(updates)

    def _send_crime_update(self) -> None:
        """Refresh local crime combat stats and nearby name-color state."""
        self._send_stats(
            {
                StatType.CRIME: self.character.crime,
                StatType.ATTACK: self._current_attack(),
                StatType.DEFENCE: self._current_defence(),
            }
        )
        if self.hub is None:
            return
        payload = (
            f"{op(ServerOpcode.UPDATE_FOREIGN_STATS)}:"
            f"{self.character.character_id}:"
            f"{op(StatType.CRIME)}&{self.character.crime}"
        )
        self.hub.broadcast_visible(self, payload)

    def _change_crime(self, delta: int) -> int:
        """Persist a bounded crime delta and return the amount actually applied."""
        with self.store.lock:
            previous = max(0, self.character.crime)
            self.character.crime = max(0, previous + delta)
            applied = self.character.crime - previous
            if applied:
                self.store.save()
        if applied:
            self._send_crime_update()
        return applied

    def _tick_crime_decay(self, now: float) -> None:
        """Remove the GameData-authored crime amount for each full online interval."""
        rules = GAME_DATA_CATALOG.pvp_open_config().get("crime")
        if not isinstance(rules, dict):
            self.last_crime_decay_at = now
            return
        interval = max(1, self._safe_int(rules.get("crimeDesTimeIntv"), 60))
        intervals = int((now - self.last_crime_decay_at) // interval)
        if intervals <= 0:
            return
        self.last_crime_decay_at += intervals * interval
        decrease = max(0, self._safe_int(rules.get("crimeDesTimePoint"), 0))
        if decrease and self.character.crime > 0:
            self._change_crime(-(decrease * intervals))

    def handle_distribute_ap(self, read_str: str) -> None:
        """Apply the four attribute increments sent by the character panel."""
        fields = self._request_fields(read_str, ClientOpcode.DISTRIBUTE_AP)
        if len(fields) < 4:
            return
        increments = tuple(self._safe_int(value, -1) for value in fields[:4])
        spent = sum(increments)
        if any(value < 0 for value in increments) or spent > self.character.remaining_ap:
            self._send_system_chat("属性点不足，本次分配已取消。")
            return
        if spent == 0:
            return
        current = self._base_attributes()
        requested = tuple(value + increment for value, increment in zip(current, increments))
        self._apply_attribute_values(requested, spent)

    def handle_distribute_auto_ap(self, read_str: str) -> None:
        """Distribute every remaining point evenly when an automatic request is received."""
        remaining = self.character.remaining_ap
        if remaining <= 0:
            return
        values = list(self._base_attributes())
        for index in range(remaining):
            values[index % len(values)] += 1
        self._apply_attribute_values(tuple(values), remaining)

    def handle_rewash_ap(self, read_str: str) -> None:
        """Refund the exact four attribute amounts selected in the native wash panel."""
        fields = self._request_fields(read_str, ClientOpcode.REWASH_AP)
        if len(fields) < 4:
            return
        requested = tuple(self._safe_int(value, -1) for value in fields[:4])
        if any(value < 0 for value in requested):
            return
        baseline = self._level_attribute_baseline()
        current = self._base_attributes()
        available = tuple(max(0, value - base) for value, base in zip(current, baseline))
        if any(value > maximum for value, maximum in zip(requested, available)):
            self._send_native_server_message("洗点数值无效，请重新打开洗点窗口。", 16)
            return
        refunded = sum(requested)
        if refunded == 0:
            self._send_native_server_message("当前没有选中需要重洗的潜能点。", 16)
            return
        material_id = 16_000_011
        super_material_id = 15_016_001
        material_count = refunded if self.character.level > 30 else 0
        use_super_material = bool(
            material_count
            and requested == available
            and self._inventory_item_quantity(super_material_id) > 0
        )
        if (
            material_count
            and not use_super_material
            and self._inventory_item_quantity(material_id) < material_count
        ):
            self._send_native_server_message("洗点卷数量不足，洗点失败。", 16)
            return
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            if use_super_material:
                inventory_changes = self._consume_inventory_quantity(
                    super_material_id, 1
                )
            elif material_count:
                inventory_changes = self._consume_inventory_quantity(
                    material_id, material_count
                )
            self.character.ap_atk, self.character.ap_def, self.character.ap_dex, self.character.ap_phy = (
                value - refund for value, refund in zip(current, requested)
            )
            self.character.remaining_ap += refunded
            self.store.save()
        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_attribute_stats()
        self._send_native_server_message(f"洗点成功，返还 {refunded} 点潜能。", 5)

    def handle_mixin(self, read_str: str) -> None:
        """Run the native three-attempt escort flow used by Oil Girl Shino."""
        payload = self._strip_timestamp(read_str)
        values = payload.split(":", 2)
        if values and values[0] == str(op(ClientOpcode.MIXIN)):
            values = values[1:]
        if not values:
            return
        action = self._safe_int(values[0], -1)
        data: dict[str, Any] = {}
        if len(values) > 1:
            try:
                decoded = json.loads(values[1])
                if isinstance(decoded, dict):
                    data = decoded
            except json.JSONDecodeError:
                pass
        if action == 1:
            progress = self.store.state.original_quests.get(8100)
            if progress is not None and QuestState(progress.state) in (
                QuestState.ACTIVE,
                QuestState.READY_TO_COMPLETE,
            ):
                self._send_native_server_message("护送进行中不能刷新任务品质。", 16)
                self._send_mixin_state()
                return
            current = self._mixin_pending_color()
            if current >= 5:
                self._send_native_server_message("护送任务已经是最高品质。", 16)
                self._send_mixin_state()
                return
            with self.store.lock:
                progression = self.store.state.progression.stage_progress
                new_quality = current + 1
                progression["护送:品质"] = new_quality
                progression["护送:刷新次数"] = self._mixin_refresh_count() + 1
                self.store.save()
            self._send_mixin_state()
            if new_quality >= 4:
                quality_name = {4: "紫色", 5: "橙色"}.get(
                    new_quality,
                    f"{new_quality}级",
                )
                self._broadcast_rare_event(
                    f"{self.character.name}将护送任务刷新到了{quality_name}品质！",
                    highlights=(self.character.name, quality_name),
                    colored_values=((quality_name, "#ff5498"),),
                    action_link=("我要护送", f"npc{self._escort_start_npc_id()}"),
                )
            return
        if action == 2:
            self._start_mixin_escort()
            return
        if action == 3:
            self._mark_mixin_escort_ready()
            return
        if action == 4:
            self._send_mixin_state()
            return
        if action == 5:
            self._cancel_mixin_escort(notify=True)
            return
        if action == 6:
            self._claim_mixin_escort_reward()

    def _cancel_mixin_escort(self, *, notify: bool) -> bool:
        """Clear quest, copy, and actor remnants from normal and legacy escort saves."""
        progress = self.store.state.original_quests.get(8100)
        state = self._safe_int(progress.state, -1) if progress is not None else -1
        quest_active = state not in {
            int(QuestState.NOT_STARTED),
            int(QuestState.COMPLETED),
        }
        copy_active = self.pending_copy_id == 9 or self.active_copy_id == 9
        actor_active = 6_900 in self.monsters
        if not (quest_active or copy_active or actor_active):
            if notify:
                self._send_native_server_message("当前没有进行中的护送任务。", 16)
            return False
        with self.store.lock:
            if progress is not None and quest_active:
                progress.state = int(QuestState.NOT_STARTED)
                progress.progress = {}
            progression = self.store.state.progression.stage_progress
            progression["护送:品质"] = 1
            progression["护送:刷新次数"] = 0
            if self.pending_copy_id == 9:
                self.pending_copy_id = None
                self.pending_copy_enter_at = 0.0
            self.store.save()
        if actor_active:
            self.monsters.pop(6_900, None)
            self._send_visible(
                f"{op(ServerOpcode.KILL_MONSTER)}:6900:"
                f"{op(MonsterRemovalAnimation.IMMEDIATE)}"
            )
        if self.active_copy_id == 9:
            self._leave_active_copy()
        self._send_original_quest_lists()
        self._send_npc_quest_status()
        self._send_stats({StatType.WALK_SPEED: self._current_walk_speed()})
        if notify:
            self._send_native_server_message(
                "已取消护送任务，移动速度已恢复。",
                16,
            )
        return True

    def _mixin_pending_color(self) -> int:
        """Read the selected escort quality from persisted character state."""
        return max(
            1,
            min(
                5,
                self._safe_int(
                    self.store.state.progression.stage_progress.get("护送:品质"),
                    1,
                ),
            ),
        )

    def _mixin_refresh_count(self) -> int:
        """Read the persisted escort quality-refresh count."""
        return max(
            0,
            self._safe_int(
                self.store.state.progression.stage_progress.get("护送:刷新次数"),
                0,
            ),
        )

    def _mixin_dynamic_data(self, progress: OriginalQuestProgress) -> dict[str, Any]:
        color = max(1, min(5, self._safe_int(progress.progress.get("color"), 3)))
        exp = max(0, self._safe_int(progress.progress.get("exp"), 0))
        zq = max(0, self._safe_int(progress.progress.get("zq"), 0))
        definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        return {
            "check": {"info": {"level": color}},
            "act": {"info": {"level": color}, "exp": exp, "zq": zq},
            "actEx": {},
            "npc": definition.end_npc_id if definition is not None else 75,
        }

    def _send_mixin_state(self) -> None:
        progress = self.store.state.original_quests.get(8100)
        definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        color = self._mixin_pending_color()
        if progress is not None:
            color = max(1, min(5, self._safe_int(progress.progress.get("color"), color)))
        exp, zq = self._mixin_reward_values()
        if progress is not None and QuestState(progress.state) in (
            QuestState.ACTIVE,
            QuestState.READY_TO_COMPLETE,
        ):
            exp = max(0, self._safe_int(progress.progress.get("exp"), exp))
            zq = max(0, self._safe_int(progress.progress.get("zq"), zq))
        data = {
            "npcid": definition.end_npc_id if definition is not None else 75,
            "color": color,
            "add_hp": 0,
            "time_limit": 1200,
            "refresh_count": self._mixin_refresh_count(),
            "total_free_count": 3,
            "total_quest_count": 3,
            "exp": exp,
            "zq": zq,
        }
        self.send_original_packet(
            ServerOpcode.MIXIN,
            b"\x01" + build_original_object_buffer(data),
        )

    def _mark_mixin_escort_ready(self) -> None:
        """Finish navigation and open the native reward-card flow at the target NPC."""
        progress = self.store.state.original_quests.get(8100)
        if progress is None or QuestState(progress.state) != QuestState.ACTIVE:
            if progress is None or QuestState(progress.state) != QuestState.READY_TO_COMPLETE:
                self._send_native_server_message("当前没有进行中的护送任务。", 16)
            return
        definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        if definition is None:
            return
        with self.store.lock:
            progress.state = int(QuestState.READY_TO_COMPLETE)
            self.store.save()
        self._return_mixin_to_shino()
        # PrizeCardSprite snapshots these values as soon as status 2 arrives.
        # Publish the level-scaled reward first so its five cards never render as zero.
        if self.wire_mode == "original":
            self._send_mixin_state()
        self._send_original_quest_full_progress(definition, progress, flash_status=2)
        self._send_original_quest_lists()
        self._send_original_quest_completion_notification(8100)
        self._send_npc_quest_status()

    def _return_mixin_to_shino(self) -> None:
        """Return a completed escort beside Oil Girl Shino in Konoha."""
        definition = GAME_DATA_CATALOG.get_quest_definition(8100)
        target_map_id = 100_000_000
        target_map = GAME_DATA_CATALOG.get_map(target_map_id)
        start_npc_id = definition.start_npc_id if definition is not None else 23
        shino = next(
            (
                npc
                for npc in target_map.npcs
                if npc.template_id == start_npc_id
            ),
            None,
        ) if target_map is not None else None
        target_position = (shino.x - 80, shino.y) if shino is not None else None
        target_foothold = shino.foothold if shino is not None else None
        if self.active_copy_id == 9:
            self._leave_active_copy(
                return_map_id=target_map_id,
                return_position=target_position,
                return_foothold=target_foothold,
            )
            return
        if target_foothold is not None:
            self.character.foothold = target_foothold
        self._warp_to_map(target_map_id, exact_position=target_position)

    def _apply_attribute_values(self, values: tuple[int, int, int, int], spent: int) -> None:
        """Persist one validated attribute allocation and refresh all affected UI fields."""
        with self.store.lock:
            self.character.ap_atk, self.character.ap_def, self.character.ap_dex, self.character.ap_phy = values
            self.character.remaining_ap -= spent
            self.store.save()
        self._send_attribute_stats()

    def _send_attribute_stats(self) -> None:
        """Refresh the four base attributes and remaining point count in one packet."""
        self._send_stats(
            {
                StatType.AP_ATK: self.character.ap_atk,
                StatType.AP_DEF: self.character.ap_def,
                StatType.AP_DEX: self.character.ap_dex,
                StatType.AP_PHY: self.character.ap_phy,
                StatType.AVAILABLE_AP: self.character.remaining_ap,
                **self._client_base_combat_stats(),
            }
        )

    def _base_attributes(self) -> tuple[int, int, int, int]:
        """Return persisted attack, defence, agility, and constitution values."""
        return (
            self.character.ap_atk,
            self.character.ap_def,
            self.character.ap_dex,
            self.character.ap_phy,
        )

    _level_attribute_baseline = staticmethod(level_attribute_baseline)

        # Field 3 is the movement state, not direction; the local Flash physics owns it.

    def handle_stop_aggro(self, _: str) -> None:
        """Accept the client's binary stop-aggro notice and end the local combat window."""
        self.last_combat_at = 0.0

    def handle_heal_over_time(self, read_str: str) -> None:
        """Start or stop original single-player meditation and its HP/MP recovery ticks."""
        fields = self._request_fields(read_str, ClientOpcode.HEAL_OVER_TIME)
        if not fields:
            return
        try:
            action = HealAction(self._safe_int(fields[0], -1))
        except ValueError:
            return
        if action == HealAction.START:
            if self._is_dead() or self._is_in_combat():
                self._send_heal_state(HealState.STOPPED)
                return
            was_active = self.healing_active
            self.healing_active = True
            if not was_active:
                self.last_meditation_reward_at = time.monotonic()
            self._send_heal_state(HealState.SINGLE)
            if not was_active:
                self._send_dynamic_info(
                    "你获得了【单人打坐】状态。你进入了打坐状态，"
                    "每隔一段时间可以获得经验和查克拉精华。"
                )
            self._runtime_tick()
        elif action == HealAction.STOP:
            self._stop_healing(send_state=True)
        elif action == HealAction.QUERY_XINFA:
            self._send_default_xinfa()
        elif action == HealAction.CHANGE_XINFA:
            requested_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            if (
                requested_id in self.store.state.skills
                and GAME_DATA_CATALOG.is_xinfa_skill(requested_id)
            ):
                self.store.state.character_config["defaultXinfaId"] = requested_id
                self.store.save()
            else:
                selected_id = self._default_xinfa_id()
                if self.store.state.character_config.get("defaultXinfaId") != selected_id:
                    self.store.state.character_config["defaultXinfaId"] = selected_id
                    self.store.save()
        elif action == HealAction.DOUBLE_INVITE:
            target_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            target = (
                self.hub.session_for_character(target_id)
                if self.hub is not None
                else None
            )
            if (
                target is None
                or target not in self.hub.visible_peers(self)
                or self._is_dead()
                or target._is_dead()
            ):
                self.send_text(f"{op(ServerOpcode.HEAL_STATE)}:4:{target_id}")
                self._send_dynamic_info("对方不在当前地图或暂时无法双修。")
                return
            self.hub.double_heal_invites[target_id] = self.character.character_id
            target.send_text(
                f"{op(ServerOpcode.HEAL_STATE)}:2:{self.character.character_id}"
            )
            self._send_dynamic_info(f"已向{target.character.name}发送双修邀请。")
        elif action == HealAction.DOUBLE_ACCEPT:
            inviter_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            inviter = (
                self.hub.session_for_character(inviter_id)
                if self.hub is not None
                else None
            )
            if (
                inviter is None
                or self.hub.double_heal_invites.get(self.character.character_id)
                != inviter_id
            ):
                self.send_text(f"{op(ServerOpcode.HEAL_STATE)}:4:{inviter_id}")
                return
            self.hub.double_heal_invites.pop(self.character.character_id, None)
            now = time.monotonic()
            for participant, partner in ((self, inviter), (inviter, self)):
                participant.healing_active = True
                participant.healing_partner_id = partner.character.character_id
                participant.last_meditation_reward_at = now
                participant.double_meditation_started_at = now
            for participant, partner in ((self, inviter), (inviter, self)):
                participant.send_text(
                    f"{op(ServerOpcode.HEAL_STATE)}:1:{op(HealState.DOUBLE)}:"
                    f"{participant.character.character_id}:"
                    f"{partner.character.character_id}"
                )
                participant.send_text(
                    f"{op(ServerOpcode.HEAL_STATE)}:1:{op(HealState.DOUBLE)}:"
                    f"{partner.character.character_id}:"
                    f"{participant.character.character_id}"
                )
                participant._send_dynamic_info(
                    f"你与{partner.character.name}开始双修。"
                )
        elif action == HealAction.DOUBLE_DENY:
            target_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            if self.hub is not None:
                source_id = self.hub.double_heal_invites.pop(
                    self.character.character_id,
                    None,
                )
                inviter = self.hub.session_for_character(source_id or target_id)
                if inviter is not None:
                    inviter.send_text(
                        f"{op(ServerOpcode.HEAL_STATE)}:4:"
                        f"{self.character.character_id}"
                    )
            self.send_text(f"{op(ServerOpcode.HEAL_STATE)}:4:{target_id}")

    def _default_xinfa_id(self) -> int:
        """Resolve the selected learned xinfa, repairing stale saved selections."""
        configured = self._safe_int(
            self.store.state.character_config.get("defaultXinfaId"), 0
        )
        if (
            configured in self.store.state.skills
            and GAME_DATA_CATALOG.is_xinfa_skill(configured)
        ):
            return configured
        return next(
            (
                skill_id
                for skill_id in sorted(self.store.state.skills)
                if GAME_DATA_CATALOG.is_xinfa_skill(skill_id)
            ),
            0,
        )

    def _send_default_xinfa(self) -> None:
        """Open or refresh the original xinfa window with a valid learned skill."""
        selected_id = self._default_xinfa_id()
        if self.store.state.character_config.get("defaultXinfaId") != selected_id:
            self.store.state.character_config["defaultXinfaId"] = selected_id
            self.store.save()
        self.send_text(f"{op(ServerOpcode.HEAL_STATE)}:3:{selected_id}")

    def handle_char_search(self, read_str: str) -> None:
        """Return searchable account characters or visible players in original row order."""
        fields = self._request_fields(read_str, ClientOpcode.CHAR_SEARCH)
        if len(fields) < 2:
            return
        search_id = self._safe_int(fields[0], -1)
        mode = self._safe_int(fields[1], -1)
        if search_id < 0 or mode not in (1, 2):
            return
        blocked_accounts: set[int] = set()
        if self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            if account is not None:
                blocked_accounts.update(
                    int(value) for value in account.get("blocked", [])
                )
            for other_account_id, _ in self.accounts.characters():
                other = self.accounts.account_by_id(other_account_id)
                if (
                    other is not None
                    and self.account_id
                    in {int(value) for value in other.get("blocked", [])}
                ):
                    blocked_accounts.add(int(other_account_id))
        candidates: list[tuple[int, dict[str, Any], FakeFlashSession | None]] = []
        if mode == 2 and self.hub is not None:
            candidates = [
                (
                    peer.account_id,
                    {
                        "id": peer.character.character_id,
                        "name": peer.character.name,
                        "level": peer.character.level,
                        "job": peer.character.job,
                    },
                    peer,
                )
                for peer in self.hub.visible_peers(self)
            ]
        else:
            query = fields[2].strip().casefold() if len(fields) > 2 else ""
            for account_id, character in self.accounts.characters():
                state = self._persisted_character_state(character)
                if state is not None:
                    character = {
                        **character,
                        "id": state.character.character_id,
                        "name": state.character.name,
                        "level": state.character.level,
                        "job": state.character.job,
                    }
                if query and query not in str(character.get("name", "")).casefold():
                    continue
                online = (
                    self.hub.session_for_character(int(character["id"]))
                    if self.hub is not None
                    else None
                )
                candidates.append((account_id, character, online))
        rows: list[str] = []
        seen_character_ids: set[int] = set()
        for account_id, character, online in candidates:
            character_id = int(character.get("id", 0))
            if (
                character_id <= 0
                or character_id in seen_character_ids
                or character_id == self.character.character_id
                or int(account_id) in blocked_accounts
            ):
                continue
            seen_character_ids.add(character_id)
            account = self.accounts.account_by_id(account_id)
            family_id = int(account.get("familyId", 0)) if account is not None else 0
            family = self.accounts.family_by_id(family_id) if family_id else None
            rows.append(
                "&".join(
                    str(value)
                    for value in (
                        online.line_id if online is not None else -1,
                        character_id,
                        int(
                            online.character.level
                            if online is not None
                            else character.get("level", 1)
                        ),
                        int(
                            online.character.job
                            if online is not None
                            else character.get("job", 300)
                        ),
                        str(character.get("name", "忍者")),
                        family_id,
                        family.get("name", "-") if family is not None else "-",
                        "-",
                    )
                )
            )
        self.send_text(
            f"{op(ServerOpcode.CHAR_SEARCH)}:{search_id}:"
            f"{'@'.join(rows) or '-'}"
        )
        if search_id == 4 and not rows:
            self._send_dynamic_info(
                "\u5f53\u524d\u5730\u56fe\u6ca1\u6709\u53ef\u53cc\u4fee\u7684\u5176\u4ed6\u73a9\u5bb6\u3002"
            )

    def _send_heal_state(self, state: HealState) -> None:
        """Update the original HealHandler using action/state/partner/character fields."""
        self.send_text(
            f"{op(ServerOpcode.HEAL_STATE)}:1:{op(state)}:"
            f"{self.character.character_id}:0"
        )

    def _stop_healing(self, send_state: bool) -> None:
        """Clear meditation and optionally tell Flash to return to its standing state."""
        was_active = self.healing_active
        partner_id = self.healing_partner_id
        self.healing_active = False
        self.healing_partner_id = 0
        self.last_meditation_reward_at = 0.0
        self.double_meditation_started_at = 0.0
        if send_state and was_active:
            self._send_heal_state(HealState.STOPPED)
            if partner_id:
                self.send_text(
                    f"{op(ServerOpcode.HEAL_STATE)}:1:{op(HealState.STOPPED)}:"
                    f"{partner_id}:0"
                )
            self._send_dynamic_info("【单人打坐】状态已消失。")
        if partner_id and self.hub is not None:
            partner = self.hub.session_for_character(partner_id)
            if (
                partner is not None
                and partner.healing_partner_id == self.character.character_id
            ):
                partner.healing_partner_id = 0
                partner.double_meditation_started_at = 0.0
                # ★ 10-17 改口径（用户实机指出）：双修断了，**没动的那一方回到单人打坐**，
                # 不是整个人退出打坐。依据在客户端那一侧：`HealHandler.healStateChange`
                # 收到 state=1 走 `startHealSingle()` ⇒ `Character.as:2735` 设 **SIT0**（正面打坐），
                # 只有 state=0 才 `endHeal()` 站起来。上一版这里发 STOPPED ⇒ 没动的人
                # 被一起弹出打坐，与原版观感不符。
                # ⇒ `healing_active` 保持 True、`last_meditation_reward_at` 不动，
                #   单人那份奖励继续走。
                partner._send_heal_state(HealState.SINGLE)
                partner.send_text(
                    f"{op(ServerOpcode.HEAL_STATE)}:1:{op(HealState.SINGLE)}:"
                    f"{self.character.character_id}:0"
                )
                partner._send_dynamic_info("双修已结束，回到单人打坐。")

    def _runtime_tick(self, *, allow_original: bool = False) -> None:
        """Restore HP/MP after combat while preserving the explicit meditation protocol."""
        now = time.monotonic()
        self._tick_welcome_announcement(now)
        if self.entered_game and now >= self._auto_sell_next_check_at:
            self._auto_sell_next_check_at = now + AUTO_SELL_CHECK_INTERVAL_SECONDS
            self._run_auto_sell()
        self._tick_pending_edo_prompt(now)
        self._tick_edo_tensei_control(now)
        self._tick_shadow_clones(now)
        self._tick_flying_raijin_mark(now)
        self._tick_auto_consume_effects(now)
        self._settle_due_pve_attacks(now)
        if self.pending_monster_hits:
            self.pending_monster_hits = {
                object_id: [
                    claim for claim in claims if claim.expires_at > now
                ]
                for object_id, claims in self.pending_monster_hits.items()
                if any(claim.expires_at > now for claim in claims)
            }
        with self.combat_lock:
            if self.pending_pvp_hits:
                self.pending_pvp_hits = {
                    attacker_id: [
                        pending for pending in hits if pending.expires_at > now
                    ]
                    for attacker_id, hits in self.pending_pvp_hits.items()
                    if any(pending.expires_at > now for pending in hits)
                }
        self._settle_due_pvp_hits(now)
        if self.preconsumed_skill_casts:
            self.preconsumed_skill_casts = {
                skill_id: [
                    expires_at for expires_at in casts if expires_at > now
                ]
                for skill_id, casts in self.preconsumed_skill_casts.items()
                if any(expires_at > now for expires_at in casts)
            }
        if self.announced_skill_replay_acks:
            self.announced_skill_replay_acks = {
                skill_id: expires_at
                for skill_id, expires_at in self.announced_skill_replay_acks.items()
                if expires_at > now
            }
        if self.pending_combat_save_at and now >= self.pending_combat_save_at:
            self.pending_combat_save_at = 0.0
            self.pending_combat_save_started_at = 0.0
            self.store.request_save()
        if self.entered_game:
            self._flush_pending_drop_publications()
            self._expire_map_drops(now)
        if (
            self.pending_walk_speed_refresh_at
            and now >= self.pending_walk_speed_refresh_at
        ):
            self.pending_walk_speed_refresh_at = 0.0
            self._send_stats({StatType.WALK_SPEED: self._current_walk_speed()})
        if (
            self.pending_weather_refresh_at
            and now >= self.pending_weather_refresh_at
        ):
            self._refresh_weather(force=True)
            self.pending_weather_refresh_attempts = max(
                0, self.pending_weather_refresh_attempts - 1
            )
            if self.pending_weather_refresh_attempts:
                self.pending_weather_refresh_at = now + 0.75
            else:
                self.pending_weather_refresh_at = 0.0
        if (
            self.pending_persistent_status_replay_at
            and now >= self.pending_persistent_status_replay_at
        ):
            self.pending_persistent_status_replay_at = 0.0
            self._send_persistent_status_replay()
        if self.entered_game:
            self._send_system_activity_buffs()
            self._expire_spirit_panel_items(notify=True)
        # These timers are native-client bootstrap work, not part of the
        # Ruffle-oriented periodic simulation below.  They must run before the
        # original-wire early return or active loop/escort quests can remain in
        # QuestDataManager while never reaching the late-created tracker window.
        if (
            self.pending_quest_list_replay_at
            and now >= self.pending_quest_list_replay_at
        ):
            self._send_original_quest_lists()
            self.pending_quest_list_replay_attempts = max(
                0, self.pending_quest_list_replay_attempts - 1
            )
            if self.pending_quest_list_replay_attempts:
                self.pending_quest_list_replay_at = (
                    now + self.QUEST_LIST_BOOTSTRAP_REPLAY_INTERVAL
                )
            else:
                self.pending_quest_list_replay_at = 0.0
        if (
            self.pending_quest_notifications_at
            and now >= self.pending_quest_notifications_at
        ):
            quest_ids = self.pending_quest_notifications
            self.pending_quest_notifications = []
            self.pending_quest_notifications_at = 0.0
            for quest_id in quest_ids:
                self._send_original_quest_started_notification(quest_id)
        if (
            self.pending_tower_hud_replay_at
            and now >= self.pending_tower_hud_replay_at
        ):
            self._send_tower_hud_state()
            self.pending_tower_hud_replay_attempts = max(
                0, self.pending_tower_hud_replay_attempts - 1
            )
            if self.pending_tower_hud_replay_attempts:
                self.pending_tower_hud_replay_at = (
                    now + self.TOWER_HUD_REPLAY_INTERVAL
                )
            else:
                self.pending_tower_hud_replay_at = 0.0
        if self.entered_game:
            self._tick_tower_challenge()
        # Arena snapshots are server-owned actors and must continue to tick for
        # native Flash sessions before the original-wire early return below.
        self._tick_arena()
        if self.wire_mode == "original" and not allow_original:
            # Native Flash does not need the Ruffle-oriented periodic replay loop,
            # but server-authored multi-phase skills must still advance while the
            # socket is idle. Keep this narrow so monster AI and timed rewards are
            # not processed twice by native and shared-world sessions.
            if self.entered_game and (
                self.hub is None or self.hub.claim_monster_control(self)
            ):
                self._refresh_monster_if_due()
                self._tick_server_monsters(now)
                self._flush_copy1_refill()
            return
        self._flush_pending_tutorials()
        if self.pending_social_replay_at and now >= self.pending_social_replay_at:
            self.pending_social_replay_at = 0.0
            self._send_pending_social_cues()
        if self.pending_peer_snapshot_at and now >= self.pending_peer_snapshot_at:
            self.pending_peer_snapshot_at = 0.0
            if self.hub is not None and self.entered_game:
                for peer in self.hub.visible_peers(self):
                    self._send_foreign_player(peer)
        if self.entered_game:
            self._resolve_pending_mai_explosion()
        if (
            self.pending_copy_id is not None
            and self.pending_copy_enter_at
            and now >= self.pending_copy_enter_at
        ):
            self._enter_pending_copy()
        self._flush_pending_monster_kills()
        self._refresh_monster_if_due()
        self._tick_server_monsters()
        self._flush_copy1_refill()
        self._tick_hero_copy(now)
        self._tick_copy_objectives(now)
        self._tick_xiulian(now)
        self._refresh_vip_entitlement()
        self._refresh_active_item_effects()
        self._tick_player_skill_statuses(int(time.time() * 1_000))
        self._refresh_active_skill_buffs()
        self._refresh_lianzhan(now)
        if self.entered_game:
            self._sync_scheduled_events()
            self._refresh_scheduled_map_bgm_config()
        self._refresh_weather()
        self._tick_revive()
        self._tick_muye_battle()
        self._tick_local_pk()
        self._tick_war_3v3()
        self._tick_war_battle()
        self._tick_chunin()
        self._expire_artifact_ownership()
        self._tick_scheduled_warfield()
        if self.entered_game:
            self._tick_crime_decay(now)
            self._tick_online_duration_reward(now)
            self._tick_activity_online(now)
            if now - self.last_editor_timer_at >= 1.0:
                self.last_editor_timer_at = now
                self._trigger_editor_events("定时器", {"online_seconds": round(now - self.session_started_at)})
            if now - self.last_achievement_refresh_at >= 1.0:
                self.last_achievement_refresh_at = now
                self._refresh_achievement_completion_notices(notify=True)
        if not self.entered_game or self._is_dead():
            return
        if self._is_in_combat(now):
            return
        self._tick_meditation_rewards(now)
        if now - self.last_recovery_at < self.RECOVERY_INTERVAL_SECONDS:
            return
        self.last_recovery_at = now
        maximum_hp = self._current_max_hp()
        maximum_mp = self._current_max_mp()
        hp_gain = max(1, maximum_hp * self.RECOVERY_PERCENT // 100)
        mp_gain = max(1, maximum_mp * self.RECOVERY_PERCENT // 100)
        next_hp = min(maximum_hp, self.character.hp + hp_gain)
        next_mp = min(maximum_mp, self.character.mp + mp_gain)
        updates: dict[StatType, int] = {}
        with self.store.lock:
            if next_hp != self.character.hp:
                self.character.hp = next_hp
                updates[StatType.HP] = next_hp
            if next_mp != self.character.mp:
                self.character.mp = next_mp
                updates[StatType.MP] = next_mp
            if updates:
                self.store.save()
        if updates:
            self._send_stats(updates)

    def _welcome_announcement_repeat_seconds(self) -> float:
        """Return the hot-reloadable interval for the recurring anti-piracy notice."""
        configured = EDITOR_RUNTIME.number(
            "game_texts",
            "welcome",
            "repeatIntervalSeconds",
            WELCOME_ANNOUNCEMENT_REPEAT_SECONDS,
        )
        return max(30.0, min(configured, 24 * 60 * 60))

    def _tick_welcome_announcement(self, now: float) -> None:
        """Replay the anti-piracy marquee while the character remains in game."""
        if (
            not self.entered_game
            or not self.next_welcome_announcement_at
            or now < self.next_welcome_announcement_at
        ):
            return
        welcome = EDITOR_RUNTIME.text("welcome", WELCOME_ANNOUNCEMENT_DEFAULT)
        if not welcome:
            self.next_welcome_announcement_at = 0.0
            return
        self._send_scrolled_announcement(welcome)
        self.next_welcome_announcement_at = (
            now + self._welcome_announcement_repeat_seconds()
        )

    def _tick_xiulian(self, now: float) -> None:
        if self.active_copy_id != self.XIULIAN_COPY_ID or not self.xiulian_running:
            return
        elapsed = now - self.xiulian_started_at
        if elapsed >= self.xiulian_duration:
            self.xiulian_running = False
            stats = self._xiulian_stats(now)
            self._send_xiulian_action(2, stats)
            self._send_xiulian_action(
                3,
                {
                    **stats,
                    "summary": f"总伤害 {self.xiulian_total_damage:,} / DPS {stats['dps']:,.1f}",
                },
            )
            return
        if now - self.xiulian_last_push_at >= 1.0:
            self.xiulian_last_push_at = now
            self._send_xiulian_action(1, self._xiulian_stats(now))

    @staticmethod
    def _objective_step_x(
        current_x: int,
        goal_x: int,
        step: int,
        floor: FootholdState,
    ) -> int:
        """Advance at most `step` toward `goal_x`, never off the current floor."""
        offset = max(-step, min(step, goal_x - current_x))
        return max(floor.left, min(floor.right, current_x + offset))

    @staticmethod
    def _short_coordinate(value: int) -> int:
        return max(-0x8000, min(0x7FFF, int(value)))

    _defence_skill_probability = staticmethod(defence_skill_probability)

    def _triggered_knockback_passive(
        self,
        attack: SkillDefinition | None,
    ) -> tuple[SkillDefinition, int] | None:
        """Resolve the learned 怪力 passive attached to a job's first attack."""
        if attack is None or attack.trigger_skill_id != 1_002_001:
            return None
        passive = GAME_DATA_CATALOG.get_skill_definition(attack.trigger_skill_id)
        state = self.store.state.skills.get(attack.trigger_skill_id)
        if passive is None or state is None or passive.effect_type != "knock_back":
            return None
        return passive, self._effective_skill_level(state)

    def _refresh_weather(self, force: bool = False) -> None:
        """按**当前这张图所属的天气池**发天气（2026-10-27 用户改需求，不再全服一条）。

        · 池 = 大地图（子图跟大地图同池）；没有对应大地图的散图自己一个池 —— 细节见
          `GameDataCatalog.weather_pool_key`。
        · GM 指定天气（`GM_STATE.weather_override()`）**压过池**：那是运营在手动造场面，
          不该被某张图的概率盖掉。
        · 「天气有变」公告只在**本期摇出结果**时发（`period_changed`）：走进另一张图虽然
          类型会变、也要发 1570，但那不是"天气变了"，是"换了张图"。
        """
        if not self.entered_game:
            return
        period = int(time.time()) // self.WEATHER_INTERVAL_SECONDS
        forced_weather = GM_STATE.weather_override()
        地图号 = int(self._safe_int(self.character.map_id, DEFAULT_MAP_ID))
        if forced_weather is None:
            global_type, notice = GAME_DATA_CATALOG.weather_for_map(地图号, period)
        else:
            global_type, notice = forced_weather, ""
        weather_type = max(0, min(9, self._safe_int(global_type, 0)))
        period_changed = period != self.weather_period
        weather_changed = weather_type != self.weather_type
        changed = period_changed or weather_changed
        if not changed and not force:
            return
        self.weather_period = period
        self.weather_type = weather_type
        self.send_text(f"{op(ServerOpcode.CHANGE_WEATHER)}:{weather_type}")
        if weather_changed:
            self._send_all_stats()
        if period_changed and notice:
            self._send_dynamic_info(notice)

    def _schedule_weather_refresh(
        self,
        *,
        delay_seconds: float = 0.75,
        attempts: int = 8,
    ) -> None:
        """Replay weather after asynchronous map and UI creation has settled."""
        if not self.entered_game:
            return
        self.pending_weather_refresh_attempts = max(
            self.pending_weather_refresh_attempts,
            max(1, int(attempts)),
        )
        self.pending_weather_refresh_at = time.monotonic() + max(
            0.05,
            float(delay_seconds),
        )

    @staticmethod
    def _double_gain_activity_periods(
        now_epoch: float | None = None,
    ) -> tuple[tuple[bool, int, int], tuple[bool, int, int]]:
        """Return active state, remaining seconds, and total seconds for gain events."""
        current = datetime.fromtimestamp(time.time() if now_epoch is None else now_epoch)
        seconds = (
            current.hour * 3600
            + current.minute * 60
            + current.second
            + current.microsecond / 1_000_000
        )
        config = GAME_DATA_CATALOG._balance_monster_drops()

        def clock_seconds(value: Any, fallback: int) -> int:
            match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
            if match is None:
                return fallback
            hour, minute = int(match.group(1)), int(match.group(2))
            if hour == 24 and minute == 0:
                return 86_400
            if not (0 <= hour < 24 and 0 <= minute < 60):
                return fallback
            return hour * 3600 + minute * 60

        raw_days = config.get("weekendDays", "5,6,7")
        day_values = (
            re.split(r"[,，\s]+", raw_days.strip())
            if isinstance(raw_days, str)
            else raw_days
            if isinstance(raw_days, (list, tuple, set))
            else (5, 6, 7)
        )
        weekend_days = {
            int(value)
            for value in day_values
            if str(value).isdigit() and 1 <= int(value) <= 7
        }
        weekend_start = clock_seconds(config.get("weekendStartTime"), 10 * 3600)
        weekend_end = clock_seconds(config.get("weekendEndTime"), 20 * 3600)
        raw_holidays = config.get("holidayDates", "")
        holiday_values = (
            re.split(r"[,，\s]+", raw_holidays.strip())
            if isinstance(raw_holidays, str)
            else raw_holidays
            if isinstance(raw_holidays, (list, tuple, set))
            else ()
        )
        holiday_dates = {str(value) for value in holiday_values if value}

        base_intervals: list[tuple[int, int]] = [
            (12 * 3600, 13 * 3600),
            (19 * 3600, 20 * 3600),
        ]
        if (
            current.isoweekday() in weekend_days
            and weekend_start < weekend_end
        ):
            base_intervals.append((weekend_start, weekend_end))
        if current.date().isoformat() in holiday_dates:
            base_intervals.append((0, 86_400))

        def resolve(
            intervals: Iterable[tuple[int, int]],
        ) -> tuple[bool, int, int]:
            merged: list[list[int]] = []
            for start, end in sorted(intervals):
                start = max(0, min(86_400, int(start)))
                end = max(0, min(86_400, int(end)))
                if end <= start:
                    continue
                if merged and start <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], end)
                else:
                    merged.append([start, end])
            for start, end in merged:
                if start <= seconds < end:
                    return (
                        True,
                        max(1, math.ceil(end - seconds)),
                        max(1, end - start),
                    )
            return False, 0, 0

        monster_period = resolve(base_intervals)
        meditation_period = resolve((*base_intervals, (0, 8 * 3600)))
        return monster_period, meditation_period

    def _send_persistent_status_replay(self) -> None:
        """Replay persistent icons after the Flash HUD has finished constructing."""
        self._send_active_item_effects()
        self._send_auto_consume_effects()
        self._send_active_skill_buffs()
        self._send_system_activity_buffs(force=True)
        self._send_lianzhan_count()
        self._send_lianzhan_stage()
        self._send_crime_update()
        self._send_arena_rank_reward_status()

        # The stat packets above already trigger the client's native gain
        # floaters. Skill updates also trigger the client's original xinfa +1 tip.

    def _try_auto_use_potion(self, now: float) -> None:
        """Legacy test helper; live auto-use is triggered exclusively by the Flash client."""
        if now - self.last_auto_potion_at < 1.0:
            return
        config = self.store.state.character_config
        maximum_hp = self._current_max_hp()
        maximum_mp = self._current_max_mp()
        hp_threshold = max(1, min(99, self._config_int(config, "auotReplyHpValue", 70)))
        mp_threshold = max(1, min(99, self._config_int(config, "auotReplyMpValue", 50)))
        need_hp = (
            self._config_bool(config, "autoReplyHp", True)
            and self.character.hp < maximum_hp
            and self.character.hp * 100 <= maximum_hp * hp_threshold
        )
        mp_sealed = self._is_mp_sealed()
        need_mp = (
            not mp_sealed
            and self._config_bool(config, "autoReplyMp", True)
            and self.character.mp < maximum_mp
            and self.character.mp * 100 <= maximum_mp * mp_threshold
        )
        if not need_hp and not need_mp:
            return
        self.last_auto_potion_at = now
        for slot, item in sorted(self.store.state.inventory.items()):
            if slot <= 0 or item.quantity <= 0:
                continue
            definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
            if definition is None or self.character.level < definition.required_level:
                continue
            if mp_sealed and definition.mp_restore > 0:
                continue
            if not (
                (need_hp and definition.hp_restore > 0)
                or (need_mp and definition.mp_restore > 0)
            ):
                continue
            with self.store.lock:
                current = self.store.state.inventory.get(slot)
                if current is None or current.item_id != item.item_id or current.quantity <= 0:
                    return
                hp_before = self.character.hp
                mp_before = self.character.mp
                current.quantity -= 1
                self.character.hp = min(maximum_hp, self.character.hp + definition.hp_restore)
                self.character.mp = min(maximum_mp, self.character.mp + definition.mp_restore)
                removed = current.quantity == 0
                if removed:
                    del self.store.state.inventory[slot]
                self.store.save()
            if removed:
                self._send_inventory_clear(slot, InventoryType.BAG)
            else:
                self._send_inventory_update(current, from_drop=0)
            updates: dict[StatType, int] = {}
            if definition.hp_restore:
                updates[StatType.HP] = self.character.hp
            if definition.mp_restore:
                updates[StatType.MP] = self.character.mp
            if updates:
                self._send_stats(updates)
                self._share_bond_potion(
                    definition.hp_restore,
                    definition.mp_restore,
                )
            print(
                f"[auto-potion] item={item.item_id} slot={slot} "
                f"hp={self.character.hp}/{maximum_hp} mp={self.character.mp}/{maximum_mp}",
                flush=True,
            )
            restored: list[str] = []
            if self.character.hp > hp_before:
                restored.append(f"生命 {self.character.hp - hp_before}")
            if self.character.mp > mp_before:
                restored.append(f"查克拉 {self.character.mp - mp_before}")
            if restored:
                self._send_character_notice(
                    f"自动使用{definition.name}，恢复{'、'.join(restored)}。"
                )
            return

    def _share_bond_potion(self, hp_value: int, mp_value: int) -> None:
        """Share a ring-stage percentage of medicine with an online same-map spouse."""
        spouse = self._bond_partner_session()
        account = self.accounts.account_by_id(self.account_id) if self.account_id else None
        half_ring = int(account.get("bondHalfRingItem", 0)) if account else 0
        stage = (half_ring // 10_000) % 10
        share_rate = max(0, min(100, stage * 10))
        if (
            spouse is None
            or share_rate <= 0
            or spouse.character.map_id != self.character.map_id
            or spouse.line_id != self.line_id
            or spouse.copy_instance_id != self.copy_instance_id
        ):
            return
        hp_gain = max(0, round(int(hp_value) * share_rate / 100))
        mp_gain = max(0, round(int(mp_value) * share_rate / 100))
        with spouse.store.lock:
            previous_hp = spouse.character.hp
            previous_mp = spouse.character.mp
            spouse.character.hp = min(
                spouse._current_max_hp(),
                spouse.character.hp + hp_gain,
            )
            spouse.character.mp = min(
                spouse._current_max_mp(),
                spouse.character.mp + mp_gain,
            )
            if spouse.character.hp != previous_hp or spouse.character.mp != previous_mp:
                spouse.store.save()
        updates: dict[StatType, int] = {}
        if spouse.character.hp != previous_hp:
            updates[StatType.HP] = spouse.character.hp
        if spouse.character.mp != previous_mp:
            updates[StatType.MP] = spouse.character.mp
        if updates:
            spouse._send_stats(updates)
            spouse._send_character_notice(
                f"羁绊共享药品，恢复生命{spouse.character.hp - previous_hp}、"
                f"查克拉{spouse.character.mp - previous_mp}。"
            )

    @staticmethod
    def _config_bool(config: dict[str, Any], name: str, default: bool) -> bool:
        value = config.get(name, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _config_int(config: dict[str, Any], name: str, default: int) -> int:
        try:
            return int(float(config.get(name, default)))
        except (TypeError, ValueError):
            return default

    def handle_can_juan_action(self, read_str: str) -> None:
        """Compose one skill book from its authored fragments and optional lucky charms."""
        fields = self._request_fields(read_str, ClientOpcode.CAN_JUAN_ACTION)
        if len(fields) < 3 or self._safe_int(fields[0], -1) != 0:
            return
        selected_unique_id = self._safe_int(fields[1], 0)
        requested_helper_count = max(0, self._safe_int(fields[2], 0))
        selected_item = next(
            (
                item
                for item in self.store.state.inventory.values()
                if item.slot > 0 and item.unique_id == selected_unique_id
            ),
            None,
        )
        recipe = (
            GAME_DATA_CATALOG.skill_fragment_recipe(selected_item.item_id)
            if selected_item is not None
            else None
        )
        if selected_item is None or recipe is None:
            self.send_text(f"{op(ServerOpcode.CAN_JUAN_ACTION)}:0:0")
            return
        book_id, fragment_count = recipe
        zq_cost, _authored_probability, helper_item_id = (
            GAME_DATA_CATALOG.skill_fragment_composition_config()
        )
        base_probability = _authored_probability  # 2026-10-11 §3.101：原来**写死 30**（表 `Etc.CanJuanHeCheng.prob` 是 25）⇒ 客户端按表显示几率、服务端按另一套掷，玩家看到的成功率是错的
        helper_count = min(9, requested_helper_count)
        fragment_available = self._inventory_item_quantity(selected_item.item_id)
        helper_available = (
            self._inventory_item_quantity(helper_item_id)
            if helper_item_id > 0
            else 0
        )
        if (
            fragment_available < fragment_count
            or self.character.zq < zq_cost
            or helper_count > helper_available
        ):
            self.send_text(f"{op(ServerOpcode.CAN_JUAN_ACTION)}:0:0")
            return

        result_stack_exists = any(
            item.slot > 0 and item.item_id == book_id
            for item in self.store.state.inventory.values()
        )
        source_slot_will_free = fragment_available == fragment_count
        helper_slot_will_free = (
            helper_count > 0 and helper_available == helper_count
        )
        if (
            not result_stack_exists
            and not source_slot_will_free
            and not helper_slot_will_free
            and not self._has_inventory_capacity([(book_id, 1)])
        ):
            self.send_text(f"{op(ServerOpcode.CAN_JUAN_ACTION)}:0:0")
            return

        probability = min(100, base_probability + helper_count * 3)
        succeeded = self.random.randrange(100) < probability
        with self.store.lock:
            consumed_fragment_count = (
                fragment_count if succeeded else max(0, fragment_count - 1)
            )
            inventory_changes = self._consume_inventory_quantity(
                selected_item.item_id,
                consumed_fragment_count,
            )
            if helper_count > 0:
                inventory_changes.extend(
                    self._consume_inventory_quantity(helper_item_id, helper_count)
                )
            self.character.zq -= zq_cost
            result_item = None
            result_created = False
            if succeeded:
                result_item, result_created = self._add_inventory_item(book_id, 1)
            self.store.save()

        for item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.ZQ: self.character.zq})
        if result_item is not None:
            if result_created:
                self._send_inventory_add(result_item, from_drop=0)
            else:
                self._send_inventory_update(result_item, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.CAN_JUAN_ACTION)}:0:{1 if succeeded else 0}"
        )
        if succeeded:
            self._send_system_chat("秘籍合成成功，获得忍术秘笈。")
        else:
            self._send_system_chat("秘籍合成失败，辅残卷已回收，主残卷已保留。")

    _pet_evolution_success_chance = staticmethod(pet_evolution_success_chance)

    def handle_map_flag_action(self, read_str: str) -> None:
        """Handle the original 1815 map-flag actions with persisted family state."""
        fields = self._request_fields(read_str, ClientOpcode.MAP_FLAG_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action == 0:
            family_list = self.accounts.families()
            flag_list = "@".join(
                self._encode_local_flag_info(map_id, family_list)
                for map_id in self.MAP_FLAG_LOCATIONS
                if GAME_DATA_CATALOG.get_map(map_id) is not None
            )
            self.send_text(f"{op(ServerOpcode.MAP_FLAG_ACTION)}:0:{flag_list or '-'}")
            return
        if action == 3:
            # 文本桥接测试入口：原版客户端用 FlagDamageInfo 二进制包，
            # 本地 Godot 桥用等价的 1815:3:<地图>:<伤害> 注入服务端伤害结果。
            if len(fields) < 3:
                return
            family = self._current_family()
            map_id = self._safe_int(fields[1], 0)
            damage = max(0, self._safe_int(fields[2], 0))
            if family is None or map_id not in self.MAP_FLAG_LOCATIONS:
                return
            maps = family.get("flagMaps", {})
            maps = dict(maps) if isinstance(maps, dict) else {}
            current = maps.get(str(map_id))
            if not isinstance(current, dict):
                return
            current = dict(current)
            current["hp"] = max(0, self._safe_int(current.get("hp"), 10_000) - damage)
            current["maxHp"] = max(1, self._safe_int(current.get("maxHp"), 10_000))
            maps[str(map_id)] = current
            self.accounts.update_family(int(family["id"]), flagMaps=maps)
            self._send_map_flag_list()
            return
        if action not in {1, 2} or len(fields) < 2:
            return
        family = self._current_family()
        map_id = self._safe_int(fields[1], 0)
        if family is None or map_id not in self.MAP_FLAG_LOCATIONS:
            self._send_character_notice("当前无法操作族旗。")
            return
        if int(family.get("leaderAccountId", 0)) != int(self.account_id):
            self._send_character_notice("只有族长可以操作族旗。")
            return
        maps = family.get("flagMaps", {})
        maps = dict(maps) if isinstance(maps, dict) else {}
        key = str(map_id)
        if action == 1:
            if key in maps:
                self._send_character_notice("该地图已经有族旗。")
                return
            if len(maps) >= 10:
                self._send_character_notice("本族可安插的族旗已达上限。")
                return
            maps[key] = {"hp": 10_000, "maxHp": 10_000}
        else:
            current = maps.get(key)
            if not isinstance(current, dict):
                self._send_character_notice("该地图没有本族族旗。")
                return
            if self._safe_int(current.get("hp"), 10_000) >= 10_000:
                self._send_character_notice("族旗生命值已经满了。")
                return
            current = dict(current)
            current["hp"] = 10_000
            current["maxHp"] = 10_000
            maps[key] = current
        self.accounts.update_family(int(family["id"]), flagMaps=maps)
        self._send_map_flag_list()

    def _send_map_flag_list(self) -> None:
        families = self.accounts.families()
        flag_list = "@".join(
            self._encode_local_flag_info(map_id, families)
            for map_id in self.MAP_FLAG_LOCATIONS
            if GAME_DATA_CATALOG.get_map(map_id) is not None
        )
        self.send_text(f"{op(ServerOpcode.MAP_FLAG_ACTION)}:0:{flag_list or '-'}")

    def _encode_local_flag_info(
        self,
        map_id: int,
        families: list[dict[str, Any]],
    ) -> str:
        """Encode one map row, including an owned flag only when persisted."""
        x, y, channel = self.MAP_FLAG_LOCATIONS[map_id]
        owner: dict[str, Any] | None = None
        flag_state: dict[str, Any] = {}
        for family in families:
            raw_maps = family.get("flagMaps", {})
            if not isinstance(raw_maps, dict) or str(map_id) not in raw_maps:
                continue
            owned = raw_maps[str(map_id)]
            if not isinstance(owned, dict):
                continue
            owner = family
            flag_state = owned
            break
        family_name = str(owner.get("name", "-")) if owner else "-"
        flag_level = max(1, int(owner.get("flagLevel", 1))) if owner else 0
        flag_style = self._family_display_flag_style(owner) if owner else 0
        flag_name = str(owner.get("flagName", "-")) if owner else "-"
        hp = max(0, int(flag_state.get("hp", 0))) if owner else 0
        max_hp = max(0, int(flag_state.get("maxHp", 0))) if owner else 0
        return "&".join(
            str(value)
            for value in (
                map_id, x, y, channel, int(owner.get("id", 0)) if owner else 0,
                family_name, hp, max_hp, flag_level, flag_style,
                int(owner.get("flagColor", 0)) if owner else 0, flag_name,
            )
        )

    def _local_flag_spawn_payload(self) -> str | None:
        """Build the fixed map flag packet for this player's family, when present."""
        if self.character.map_id not in self.MAP_FLAG_LOCATIONS:
            return None
        family = self._flag_owner_family()
        if family is None:
            return None
        raw_maps = family.get("flagMaps", {})
        if not isinstance(raw_maps, dict) or str(self.character.map_id) not in raw_maps:
            return None
        return (
            f"{op(ServerOpcode.MAP_FLAG_ACTION)}:1:{self.character.map_id}:"
            f"{self._encode_local_flag_info(self.character.map_id, [family])}"
        )

    def _send_local_flag_spawn(self, *, visible: bool = False) -> None:
        """Spawn the fixed map flag locally and optionally replay it to peers."""
        payload = self._local_flag_spawn_payload()
        if payload is None:
            return
        if visible:
            self._send_visible(payload)
        else:
            self.send_text(payload)

    def _redeem_code(self, raw_code: str) -> bool:
        code = raw_code.strip().upper()
        if self.hub is None or not code:
            return False
        with self.hub.lock:
            record = self.hub.redemption_codes.get(code)
            if record is None:
                self._send_system_chat("兑换码不存在或已被删除。")
                return True
            now = int(time.time())
            if record.get("expiresAt") and now > int(record.get("expiresAt", 0)):
                self._send_system_chat("该兑换码已过期。")
                return True
            used_by = [int(value) for value in (record.get("usedBy") or [])]
            if len(used_by) >= max(1, int(record.get("maxUses", 1))):
                self._send_system_chat("该兑换码已被使用完。")
                return True
            if self.character.character_id in used_by:
                self._send_system_chat("你已经使用过该兑换码。")
                return True
            rewards = record.get("rewards") or []
            if not isinstance(rewards, list) or not rewards:
                self._send_system_chat("该兑换码没有配置奖励。")
                return True
            granted: list[str] = []
            try:
                for reward in rewards:
                    item_id = int(reward.get("itemId") or 0)
                    quantity = max(1, int(reward.get("quantity") or 1))
                    definition = GAME_DATA_CATALOG.get_item_definition(item_id)
                    if definition is None:
                        continue
                    item, created = self._add_inventory_item(item_id, quantity)
                    if created:
                        self._send_inventory_add(item, from_drop=0)
                    else:
                        self._send_inventory_update(item, from_drop=0)
                    granted.append(f"【{definition.name}】×{quantity}")
            except InventoryCapacityError:
                self._send_system_chat("背包空间不足，兑换未完成。")
                return True
            if not granted:
                self._send_system_chat("兑换码奖励发放失败（奖励物品无效）。")
                return True
            record["usedBy"] = [*used_by, self.character.character_id]
            self.store.save()
            self.hub.persist_redemption_codes()
        self._send_dynamic_info(f"兑换成功：{'、'.join(granted)}。")
        return True

    def _send_scrolled_announcement(self, message: str) -> None:
        """Show the client's native white top marquee without a chat record."""
        safe_message = message.replace(":", "：")
        # ScrolledAnnouncePane renders this field through TextField.htmlText.
        # Keep the wire text ASCII-only so legacy Flash/Ruffle font and string
        # paths cannot replace CJK characters with question marks.
        safe_message = "".join(
            f"&#{ord(character)};" if ord(character) > 0x7F else character
            for character in safe_message
        )
        self.send_text(
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:1:{safe_message}:SYSTEM:"
            f"0:0:-::0:0:0"
        )

    def _gm_event_display_name(self, event_key: str) -> str:
        """Resolve a persisted GM event key into a player-facing activity name."""
        key = str(event_key).strip()
        if key == "world-boss":
            return "世界 Boss 宇智波斑"
        if key == "muye-gift":
            return "木叶馈赠"
        if key.startswith("monster-event:"):
            group_id = self._safe_int(key.rsplit(":", 1)[-1], 0)
            names: list[str] = []
            for event in GAME_DATA_CATALOG.scheduled_monster_events():
                if self._safe_int(event.get("groupId"), 0) != group_id:
                    continue
                for template_id in event.get("mobs", ()):
                    definition = GAME_DATA_CATALOG.get_monster_definition(
                        self._safe_int(template_id, 0)
                    )
                    if definition.name not in names:
                        names.append(definition.name)
            if names:
                return " / ".join(names)
        if key.startswith("boss-wang:"):
            index = self._safe_int(key.rsplit(":", 1)[-1], -1)
            row = next(
                (
                    row
                    for row in GAME_DATA_CATALOG.wang_boss_entries()
                    if self._safe_int(row.get("index"), -1) == index
                ),
                None,
            )
            if row is not None:
                definition = GAME_DATA_CATALOG.get_monster_definition(
                    self._safe_int(row.get("mobId"), 0)
                )
                return f"Boss {definition.name}"
        return key or "未知事件"

    def _send_active_gm_event_statuses(self) -> None:
        """Tell a newly entered player which GM-forced events are still active."""
        now = int(time.time())
        events = GM_STATE.snapshot().get("events", {})
        if not isinstance(events, dict):
            return
        for event_key, state in events.items():
            if not isinstance(state, dict):
                continue
            remaining = max(0, self._safe_int(state.get("expiresAt"), 0) - now)
            if remaining <= 0:
                continue
            display_minutes = max(1, (remaining + 59) // 60)
            message = (
                f"【GM事件】{self._gm_event_display_name(str(event_key))}"
                f"正在进行，剩余约{display_minutes}分钟。"
            )
            self._send_scrolled_announcement(message)
            self._send_comprehensive_chat(message)

    def _send_dynamic_info(self, message: str) -> None:
        """Show one native transient status line without adding a chat record."""
        safe_message = message.replace(":", "：")
        self.send_text(
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:1024:{safe_message}:系统:"
            f"0:0:-::0:0:0"
        )

    @staticmethod
    def _rare_event_markup(
        message: str,
        highlights: Iterable[str] = (),
        colored_values: Iterable[tuple[str, str]] = (),
        action_link: tuple[str, str] | None = None,
    ) -> str:
        """Render the native top notice with the original semantic colour rules."""
        candidates = {
            str(value).translate(SIMPLIFIED_TRANSLATION).replace(":", "：")
            for value in highlights
            if str(value).strip()
        }
        # Higher-priority authored colours (notably Will quality colours) win
        # over the generic player/value and rare-name rules.
        ranges: list[tuple[int, int, str, int]] = []
        for raw_value, raw_color in colored_values:
            candidate = str(raw_value).translate(SIMPLIFIED_TRANSLATION).replace(":", "：")
            color = str(raw_color or "#ff5498")
            start = 0
            while candidate:
                start = message.find(candidate, start)
                if start < 0:
                    break
                ranges.append((start, start + len(candidate), color, 100))
                start += len(candidate)
        for candidate in candidates:
            start = 0
            while True:
                start = message.find(candidate, start)
                if start < 0:
                    break
                color = "#ff5498" if start > 0 and message[start - 1] == "【" else "#00ff00"
                ranges.append((start, start + len(candidate), color, 70))
                start += len(candidate)
        for match in re.finditer(r"(?<=【)[^】]+(?=】)", message):
            ranges.append((*match.span(), "#ff5498", 60))
        for match in re.finditer(
            r"第?\d+(?:区|服|线|阶|级|层|次|朵|连杀|分钟|秒|个|件|组)|"
            r"\d+(?:%|％)|×\d+|\*\d+",
            message,
        ):
            ranges.append((*match.span(), "#00ff00", 50))

        selected: list[tuple[int, int, str, int]] = []
        for start, end, color, priority in sorted(
            ranges,
            key=lambda value: (-value[3], -(value[1] - value[0]), value[0]),
        ):
            if any(
                start < current_end and end > current_start
                for current_start, current_end, _, _ in selected
            ):
                continue
            selected.append((start, end, color, priority))
        selected.sort(key=lambda value: value[0])

        parts: list[str] = []
        cursor = 0
        for start, end, color, _ in selected:
            parts.append(html.escape(message[cursor:start]))
            parts.append(
                f'<font color="{html.escape(color, quote=True)}">'
                f'{html.escape(message[start:end])}</font>'
            )
            cursor = end
        parts.append(html.escape(message[cursor:]))
        markup = f'<font color="#ffff00">{"".join(parts)}</font>'
        if action_link is not None:
            label, target = action_link
            # The text bridge is colon-delimited.  The numeric entity survives
            # that bridge and Flash decodes it back to event:npcXX in htmlText.
            safe_target = html.escape(str(target), quote=True)
            markup += (
                '<br/><font color="#00ff00">'
                f'<a href="event&#58;{safe_target}"><u>{html.escape(str(label))}</u></a>'
                '</font>'
            )
        return markup

    _should_announce_reward_probability = staticmethod(should_announce_reward_probability)

    def _send_character_notice(self, message: str) -> None:
        """Show one native yellow floating notice without adding a chat record."""
        now = time.monotonic()
        recent = getattr(self, "_recent_character_notices", None)
        if recent is None:
            recent = {}
            self._recent_character_notices = recent
        previous = recent.get(message, 0.0)
        if now - previous < 1.5:
            return
        recent[message] = now
        if len(recent) > 32:
            cutoff = now - 10.0
            self._recent_character_notices = {
                text: sent_at
                for text, sent_at in recent.items()
                if sent_at >= cutoff
            }
        safe_message = message.replace(":", "：")
        self.send_text(
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:512:{safe_message}:系统:"
            f"0:0:-::0:0:0"
        )

    def _register_server_settled_pve_impact(self, skill_id: int) -> None:
        now = time.monotonic()
        live = [
            expires_at
            for expires_at in self.server_settled_pve_impacts.get(int(skill_id), ())
            if expires_at > now
        ]
        live.append(now + self.PVE_LATE_IMPACT_SUPPRESS_SECONDS)
        self.server_settled_pve_impacts[int(skill_id)] = live[-16:]

    def _consume_server_settled_pve_impact(self, skill_id: int) -> bool:
        now = time.monotonic()
        live = [
            expires_at
            for expires_at in self.server_settled_pve_impacts.get(int(skill_id), ())
            if expires_at > now
        ]
        if not live:
            self.server_settled_pve_impacts.pop(int(skill_id), None)
            return False
        live.pop(0)
        if live:
            self.server_settled_pve_impacts[int(skill_id)] = live
        else:
            self.server_settled_pve_impacts.pop(int(skill_id), None)
        return True

    def _apply_shinra_player_knockback(
        self,
        attacker: FakeFlashSession,
        skill_level: int,
        source_x: int | None = None,
        *,
        normal_knockback: bool = False,
        distance_pixels: int | None = None,
    ) -> int:
        """Commit a player landing so later movement sync cannot pull it back."""
        attack_x = attacker.x if source_x is None else source_x
        distance = abs(self.x - attack_x)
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
        direction = 1 if self.x >= attack_x else -1
        origin = (self.x, self.y)
        travel_distance = (
            max(0, distance_pixels)
            if distance_pixels is not None
            else round(velocity_x * flight_seconds)
        )
        destination_x = self.x + direction * travel_distance
        floor = (
            self.current_map.footholds.get(self.character.foothold)
            if self.current_map is not None
            else None
        )
        if floor is not None:
            destination_x = max(floor.left, min(floor.right, destination_x))
            destination_y = round(floor.y_at(destination_x))
        else:
            destination_y = self.y
        with self.store.lock:
            self.x = self._short_coordinate(destination_x)
            self.y = self._short_coordinate(destination_y)
            self.character.x = self.x
            self.character.y = self.y
            # Knockback changes the authoritative world position, so persist it
            # immediately; ordinary combat resource changes remain coalesced.
            self.store.save()
        now = time.monotonic()
        self.player_knockback_origin = origin
        self.player_knockback_guard_until = (
            now + self.PLAYER_KNOCKBACK_INPUT_GUARD_SECONDS
        )
        self._record_position_sample(now)
        return direction

    _PVP配置缓存 = None

    _increase_skill_mastery = staticmethod(increase_skill_mastery)

    def _send_foreign_dark_sight_to(self, observer: FakeFlashSession) -> None:
        """Replay active invisibility and Debuff icons when an observer enters view."""
        visible_types = {op(CombatBuffType.DARKSIGHT)} | {
            op(value) for value in COMBAT_DEBUFF_TYPE_BY_EFFECT.values()
        }
        now_ms = int(time.time() * 1_000)
        rows: list[str] = []
        for buff_type, payload in self.store.state.active_skill_buffs.items():
            if buff_type not in visible_types:
                continue
            remaining_ms = self._safe_int(payload.get("expires_at"), 0) - now_ms
            if remaining_ms <= 0:
                continue
            rows.append(
                f"{buff_type}&"
                f"{format(float(payload.get('value_percent') or 0) / 100.0, '.6g')}&"
                f"{self._safe_int(payload.get('skill_id'), 0)}&"
                f"{max(1, self._safe_int(payload.get('skill_level'), 1))}&"
                f"{remaining_ms}"
            )
        if rows:
            observer.send_text(
                f"{op(ServerOpcode.GIVE_FOREIGN_BUFF)}:"
                f"{self.character.character_id}:{'@'.join(rows)}:0"
            )

    def _izanagi_payload(self) -> dict[str, Any] | None:
        """Return the live Izanagi recovery window stored under one visible icon."""
        payload = self.store.state.active_skill_buffs.get(op(CombatBuffType.RECOVERY))
        now_ms = int(time.time() * 1_000)
        if (
            not isinstance(payload, dict)
            or payload.get("effect_type") != "izanagi"
            or self._safe_int(payload.get("expires_at"), 0) <= now_ms
        ):
            return None
        return payload

    def _try_izanagi_revive(self) -> bool:
        """Instantly restore the cast-time half resources after a lethal hit."""
        if not self._is_dead():
            return False
        payload = self._izanagi_payload()
        now_ms = int(time.time() * 1_000)
        if payload is None or now_ms < self._safe_int(
            payload.get("invincible_until"),
            0,
        ):
            return False
        restore_hp = max(1, self._safe_int(payload.get("restore_hp"), 1))
        restore_mp = max(1, self._safe_int(payload.get("restore_mp"), 1))
        with self.store.lock:
            self.character.hp = min(self._current_max_hp(), restore_hp)
            self.character.mp = min(self._current_max_mp(), restore_mp)
            self.store.save()
        self._clear_revive_state()
        self._consume_active_skill_buff(CombatBuffType.RECOVERY)
        self._send_stats({StatType.HP: self.character.hp, StatType.MP: self.character.mp})
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
            f"{self._current_max_hp()}:{self.character.hp}"
        )
        return True

    def _selected_player_ids(self, read_str: str) -> tuple[int, ...]:
        """Return the explicit PlayerAttackInfo player list without trusting stats."""
        if not read_str.startswith(f"{op(ClientOpcode.PLAYER_ATTACK)}:"):
            return ()
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_ATTACK)
        if len(fields) <= 12 or fields[12] in {"", "-"}:
            return ()
        return tuple(
            character_id
            for character_id in (self._safe_int(value, 0) for value in fields[12].split("@"))
            if character_id > 0
        )

    def _send_edo_control_prompt(self, target: FakeFlashSession) -> None:
        """Ask the caster whether this Edo resurrection should take control."""
        nonce = self.next_edo_prompt_nonce
        self.next_edo_prompt_nonce += 1
        self.pending_edo_prompt = {
            "nonce": nonce,
            "target_id": target.character.character_id,
            "deadline": time.monotonic() + EDO_TENSEI_PROMPT_SECONDS,
        }
        message = f"__EDO_CONTROL__|{nonce}|{target.character.name}"
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.SERVERMESSAGE,
                struct.pack("<B", 0) + self._original_utf(message),
            )
        else:
            self.send_text(f"{op(ServerOpcode.SERVERMESSAGE)}:0:{message}")

    def handle_edo_tensei_control(self, read_str: str) -> None:
        """Accept one nonce-bound Edo control choice from the native client."""
        fields = self._request_fields(read_str, ClientOpcode.EDO_TENSEI_CONTROL)
        pending = self.pending_edo_prompt
        if len(fields) < 2 or pending is None:
            return
        nonce = self._safe_int(fields[0], -1)
        if nonce != self._safe_int(pending.get("nonce"), -2):
            return
        self.pending_edo_prompt = None
        if self.hub is None:
            return
        target = self.hub.session_for_character(
            self._safe_int(pending.get("target_id"), 0)
        )
        if target is None or not target._is_dead():
            return
        controlled = str(fields[1]).lower() in {"1", "true", "yes"}
        target._schedule_skill_revive(controller=self, controlled=controlled)

    def _tick_pending_edo_prompt(self, now: float) -> None:
        """Default an unanswered Edo prompt to an ordinary resurrection."""
        pending = self.pending_edo_prompt
        if pending is None or now < float(pending.get("deadline") or 0):
            return
        self.pending_edo_prompt = None
        if self.hub is None:
            return
        target = self.hub.session_for_character(
            self._safe_int(pending.get("target_id"), 0)
        )
        if target is not None and target._is_dead():
            target._schedule_skill_revive(controller=self, controlled=False)

    def _is_edo_controlled(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return self.edo_controlled_until > current

    def _finish_edo_tensei_control(self) -> None:
        """End Edo control, kill the vessel, and return normal death control."""
        if not self.edo_controlled_until:
            return
        self.edo_controlled_until = 0.0
        self.edo_controller_id = 0
        self.edo_preferred_character_id = 0
        self.edo_preferred_monster_id = 0
        self.edo_next_action_at = 0.0
        self.edo_skill_cursor = 0
        with self.store.lock:
            self.character.hp = 0
            self.store.save()
        self._consume_active_skill_buff(CombatBuffType.SEDUCE)
        self._send_edo_state_message(False)
        self._send_stats({StatType.HP: 0})
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
            f"{self._current_max_hp()}:0"
        )
        self.death_penalty_applied = True
        self._send_player_dead_box()

    def _tick_edo_tensei_control(self, now: float) -> None:
        """Move and attack with a small server-authoritative combat AI."""
        if not self.edo_controlled_until:
            return
        if now >= self.edo_controlled_until:
            self._finish_edo_tensei_control()
            return
        if now < self.edo_next_action_at or self._is_dead():
            return
        self.edo_next_action_at = now + 0.45
        player_target = None
        if self.hub is not None and self.edo_preferred_character_id:
            candidate = self.hub.session_for_character(self.edo_preferred_character_id)
            if candidate is not None and self._can_attack_player(candidate):
                player_target = candidate
        monster_target = self.monsters.get(self.edo_preferred_monster_id)
        if monster_target is not None and monster_target.hp <= 0:
            monster_target = None
        if player_target is None and monster_target is None:
            monsters = [monster for monster in self.monsters.values() if monster.hp > 0]
            if monsters:
                monster_target = min(
                    monsters,
                    key=lambda monster: (monster.x - self.x) ** 2 + (monster.y - self.y) ** 2,
                )
            elif self.hub is not None:
                enemies = [
                    peer
                    for peer in self.hub.visible_peers(self)
                    if self._can_attack_player(peer)
                ]
                if enemies:
                    player_target = min(
                        enemies,
                        key=lambda peer: (peer.x - self.x) ** 2 + (peer.y - self.y) ** 2,
                    )
        target_x = player_target.x if player_target is not None else (
            monster_target.x if monster_target is not None else self.x
        )
        target_y = player_target.y if player_target is not None else (
            monster_target.y if monster_target is not None else self.y
        )
        distance_sq = (target_x - self.x) ** 2 + (target_y - self.y) ** 2
        if distance_sq > 210**2:
            distance = max(1.0, math.sqrt(distance_sq))
            step = min(90.0, distance - 190.0)
            self.x = self._short_coordinate(self.x + (target_x - self.x) * step / distance)
            self.y = self._short_coordinate(self.y + (target_y - self.y) * step / distance)
            self.character.x = self.x
            self.character.y = self.y
            self._send_visible(
                f"{op(ServerOpcode.MOVE_PLAYER)}:0:{self.character.character_id}:0:0:"
                f"{self.x}:{self.y}:0:0:0:0:0:0"
            )
            return
        direction = 1 if target_x >= self.x else -1
        skill_definition, skill_level = self._next_ai_combat_ninjutsu(
            self.edo_skill_cursor
        )
        self.edo_skill_cursor += 1
        skill_id = skill_definition.skill_id if skill_definition is not None else 0
        damage_percent = (
            skill_definition.damage_percent(skill_level)
            if skill_definition is not None
            else 100
        )
        if monster_target is not None:
            damage, critical = self._calculate_player_damage(
                monster_target,
                damage_percent,
                force_hit=False,
            )
            damage = self._apply_copy_damage_rules(
                monster_target,
                self._monster_damage_amount(monster_target, damage),
            )
            monster_target.hp -= damage
            if skill_definition is not None:
                self._apply_monster_skill_status(
                    monster_target,
                    skill_definition,
                    skill_level,
                )
            self._broadcast_player_attack_info(
                character_id=self.character.character_id,
                skill_id=skill_id,
                skill_level=skill_level,
                x=self.x,
                y=self.y,
                monsters=(monster_target.object_id,),
                stance=0,
                direction=direction,
            )
            self._send_visible(
                f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster_target.object_id}:{damage}"
            )
            if monster_target.hp == 0:
                self._handle_monster_killed(monster_target, critical=critical)
            return
        if player_target is not None:
            pending = PendingPvpHit(
                skill_id=skill_id,
                skill_level=skill_level,
                created_at=now,
                expires_at=now + self.COMBAT_CAST_WINDOW_SECONDS,
                server_settle_at=now,
                attacker_x=self.x,
                attacker_y=self.y,
                target_x=player_target.x,
                target_y=player_target.y,
                map_id=self.character.map_id,
                line_id=self.line_id,
                copy_instance_id=self.copy_instance_id,
            )
            player_target.pending_pvp_hits.setdefault(
                self.character.character_id,
                [],
            ).append(pending)
            self._broadcast_player_attack_info(
                character_id=self.character.character_id,
                skill_id=skill_id,
                skill_level=skill_level,
                x=self.x,
                y=self.y,
                players=(player_target.character.character_id,),
                stance=0,
                direction=direction,
            )
            player_target.handle_player_damage(
                f"{op(ClientOpcode.PLAYER_DAMAGE)}:{self.character.character_id}:0:0:"
                f"{skill_id}:{skill_level}:true:{direction}"
            )

    def _clear_shadow_clones(self) -> None:
        """Remove every transient clone without touching account or save state."""
        if not self.shadow_clones:
            return
        clones = tuple(self.shadow_clones.values())
        self.shadow_clones.clear()
        self._send_shadow_clone_buff_state(clones[0].skill_id, active=False)
        for clone in clones:
            self._broadcast_shadow_clone_despawn(clone)
            self._send_visible(
                f"{op(ServerOpcode.REMOVE_PLAYER_FROM_MAP)}:{clone.actor_id}"
            )

    def _remove_shadow_clone(self, actor_id: int) -> bool:
        """Remove one clone exactly once and publish its disappearance."""
        clone = self.shadow_clones.pop(int(actor_id), None)
        if clone is None:
            return False
        if not self.shadow_clones:
            self._send_shadow_clone_buff_state(clone.skill_id, active=False)
        self._broadcast_shadow_clone_despawn(clone)
        self._send_visible(
            f"{op(ServerOpcode.REMOVE_PLAYER_FROM_MAP)}:{clone.actor_id}"
        )
        return True

    def _spawn_shadow_clones(self, skill_id: int) -> bool:
        balance = PROJECT_SPECIAL_SKILL_BALANCE[skill_id]
        clone_count = max(1, balance["clone_count"])
        duration_seconds = balance["duration_ms"] / 1_000.0
        skill_state = self.store.state.skills.get(skill_id)
        skill_level = (
            self._effective_skill_level(skill_state)
            if skill_state is not None
            else 1
        )
        attribute_ratio_bp = project_shadow_clone_attribute_ratio_bp(
            skill_id,
            skill_level,
        )

        def clone_stat(value: int, *, minimum: int = 1) -> int:
            return max(minimum, round(value * attribute_ratio_bp / 10_000.0))

        self._clear_shadow_clones()
        now = time.monotonic()
        # Keep every clone clear of the owner so its player model and effects remain
        # distinguishable. Keep edge-clamped offsets on the owner's actual floor;
        # generic ground projection can otherwise snap an overflow point onto a
        # lower stacked platform and make a clone appear to fall through the map.
        offsets = (80,) if clone_count == 1 else (-120, 80, 160)
        owner_floor = self._shadow_clone_floor(
            self.x,
            self.y,
            self.character.foothold,
        )
        occupied_x: set[int] = set()
        for offset in offsets[:clone_count]:
            actor_id = (
                self.hub.allocate_transient_player_id()
                if self.hub is not None
                else 1_700_000_000 + len(self.shadow_clones)
            )
            x, y, foothold = self.x + offset, self.y, self.character.foothold
            if owner_floor is not None:
                margin = min(24, max(0, (owner_floor.right - owner_floor.left) // 6))
                left = owner_floor.left + margin
                right = owner_floor.right - margin
                x = max(left, min(right, x))
                if x in occupied_x:
                    alternatives = sorted(
                        range(left, right + 1, 32),
                        key=lambda candidate: (
                            candidate in occupied_x,
                            abs(candidate - (self.x + offset)),
                        ),
                    )
                    x = next(
                        (candidate for candidate in alternatives if candidate not in occupied_x),
                        x,
                    )
                y = owner_floor.y_at(x)
                foothold = owner_floor.foothold_id
            elif self.current_map is not None:
                x, y, foothold = self.current_map.ground_position(x, y, foothold)
            occupied_x.add(x)
            clone = ShadowCloneState(
                actor_id=actor_id,
                skill_id=skill_id,
                x=x,
                y=y,
                foothold=foothold,
                max_hp=clone_stat(self._current_max_hp()),
                hp=clone_stat(self._current_max_hp()),
                attack=clone_stat(self._current_attack()),
                defence=clone_stat(self._current_defence()),
                critical=clone_stat(self._current_critical()),
                evasion=clone_stat(self._current_evasion()),
                dexterity=clone_stat(self.character.ap_dex, minimum=0),
                attack_speed=clone_stat(self._current_attack_speed()),
                walk_speed=clone_stat(self._current_walk_speed()),
                expires_at=now + duration_seconds,
                next_action_at=now + 0.35,
                next_move_at=now + 0.05,
                facing_right=self.direction == 0,
            )
            self.shadow_clones[actor_id] = clone
            self._send_visible(self._shadow_clone_spawn_payload(clone))
            self._send_visible(self._shenqi_status_payload(clone.actor_id))
            clone_family_flag = self._family_flag_identity_payload(clone.actor_id)
            if clone_family_flag is not None:
                self._send_visible(clone_family_flag)
            self._send_visible(self._pvp_mode_payload(clone.actor_id))
            self._broadcast_player_attack_info(
                character_id=clone.actor_id,
                skill_id=skill_id,
                skill_level=skill_level,
                x=clone.x,
                y=clone.y,
                stance=0,
                direction=0 if clone.facing_right else 1,
                speed=0,
                attack=0,
                defence=0,
                critical=0,
                evasion=0,
                tag={"semantic": "shadow_clone_summon"},
            )
        self._send_shadow_clone_buff_state(
            skill_id,
            active=True,
            duration_ms=balance["duration_ms"],
        )
        return True

    def _shadow_clone_target(
        self,
        clone: ShadowCloneState,
    ) -> tuple[MonsterState | None, FakeFlashSession | None]:
        monster_target = self.monsters.get(self.last_combat_target_monster_id)
        if monster_target is not None and monster_target.hp <= 0:
            monster_target = None
            self.last_combat_target_monster_id = 0
        player_target = None
        if self.hub is not None and self.last_combat_target_character_id:
            candidate = self.hub.session_for_character(
                self.last_combat_target_character_id
            )
            if candidate is not None and self._can_attack_player(candidate):
                player_target = candidate
            else:
                self.last_combat_target_character_id = 0
        if monster_target is None and player_target is None:
            living = [monster for monster in self.monsters.values() if monster.hp > 0]
            if living:
                monster_target = min(
                    living,
                    key=lambda monster: (monster.x - clone.x) ** 2
                    + (monster.y - clone.y) ** 2,
                )
            elif self.hub is not None:
                enemies = [
                    peer
                    for peer in self.hub.visible_peers(self)
                    if self._can_attack_player(peer)
                ]
                if enemies:
                    player_target = min(
                        enemies,
                        key=lambda peer: (peer.x - clone.x) ** 2
                        + (peer.y - clone.y) ** 2,
                    )
        return monster_target, player_target

    def _shadow_clone_floor(
        self,
        x: int,
        y: int,
        foothold_id: int = 0,
    ) -> FootholdState | None:
        """Resolve a clone/target floor without projecting across stacked platforms."""
        if self.current_map is None:
            return None
        floor = self.current_map.footholds.get(int(foothold_id))
        if (
            floor is not None
            and floor.x1 != floor.x2
            and floor.left - 24 <= x <= floor.right + 24
            and abs(floor.y_at(max(floor.left, min(floor.right, x))) - y) <= 120
        ):
            return floor
        return self.current_map.foothold_below(x, y)

    def _shadow_clone_target_floor(
        self,
        monster: MonsterState | None,
        player: FakeFlashSession | None,
    ) -> FootholdState | None:
        if monster is not None:
            return self._shadow_clone_floor(
                monster.x,
                monster.y,
                monster.foothold,
            )
        if player is not None:
            return self._shadow_clone_floor(
                player.x,
                player.y,
                player.character.foothold,
            )
        return None

    def _stop_shadow_clone(self, clone: ShadowCloneState) -> None:
        if not clone.moving:
            return
        clone.moving = False
        self._send_visible(
            f"{op(ServerOpcode.MOVE_PLAYER)}:0:{clone.actor_id}:0:0:"
            f"{clone.x}:{clone.y}:0:0:{PLAYER_MOVEMENT_FLAG_GROUNDED}:"
            f"{PLAYER_MOVEMENT_ACTION_STAND}:0:{clone.foothold}"
        )

    def _move_shadow_clone(
        self,
        clone: ShadowCloneState,
        target_x: int,
        target_y: int,
        target_foothold: int = 0,
        now: float | None = None,
    ) -> bool:
        current = time.monotonic() if now is None else now
        # Nya samples native player movement every 100 ms. The fragment starts
        # at the old position and velocity carries the remote actor to the new
        # authoritative position; sending the endpoint as the fragment origin
        # makes the client overshoot and snap back on every update.
        interval_seconds = 0.10
        # Clone combat attributes remain one tenth of the owner's, but its
        # visible movement must track the owner. Re-read the value here so
        # equipment, skill buffs, weather and other live modifiers are not
        # frozen at the moment the clone was summoned.
        owner_walk_speed = max(1, self._current_walk_speed())
        clone.walk_speed = max(1, round(owner_walk_speed / 10.0))
        visual_speed = float(owner_walk_speed)
        max_step = visual_speed * interval_seconds
        floor = self._shadow_clone_floor(clone.x, clone.y, clone.foothold)
        target_floor = self._shadow_clone_floor(target_x, target_y, target_foothold)
        if self.current_map is not None and floor is not None:
            grounded_x = max(floor.left, min(floor.right, clone.x))
            clone.x = grounded_x
            clone.y = floor.y_at(grounded_x)
            clone.foothold = floor.foothold_id

        destination_x = target_x
        stop_distance = 190.0
        arrival_distance = 210.0
        if (
            self.current_map is not None
            and floor is not None
            and target_floor is not None
            and floor.foothold_id != target_floor.foothold_id
        ):
            path_edge = self.current_map.monster_path_next_edge(
                floor.foothold_id,
                target_floor.foothold_id,
            )
            if path_edge is None:
                self._stop_shadow_clone(clone)
                return False
            next_foothold_id, transition_kind, transition_x = path_edge
            next_floor = self.current_map.footholds[next_foothold_id]
            destination_x = max(floor.left, min(floor.right, transition_x))
            stop_distance = 0.0
            arrival_distance = float(self.MONSTER_PATH_JOINT_TOLERANCE)
            if abs(destination_x - clone.x) <= self.MONSTER_PATH_JOINT_TOLERANCE:
                clone.facing_right = target_x >= clone.x
                if transition_kind == "ladder":
                    previous_x, previous_y = clone.x, clone.y
                    next_x = max(next_floor.left, min(next_floor.right, transition_x))
                    next_y = next_floor.y_at(next_x)
                    duration_ms = max(
                        250,
                        min(
                            2_000,
                            round(abs(next_y - previous_y) / visual_speed * 1_000),
                        ),
                    )
                    velocity_y = self._short_coordinate(
                        (next_y - previous_y) * 1_000 / duration_ms
                    )
                    clone.x, clone.y, clone.foothold = (
                        next_x,
                        next_y,
                        next_foothold_id,
                    )
                    clone.moving = True
                    clone.attack_animation_until = 0.0
                    clone.next_move_at = current + duration_ms / 1_000.0
                    self._send_visible(
                        f"{op(ServerOpcode.MOVE_PLAYER)}:0:{clone.actor_id}:0:0:"
                        f"{previous_x}:{previous_y}:0:{velocity_y}:"
                        f"{PLAYER_MOVEMENT_FLAG_CLIMBING}:"
                        f"{PLAYER_MOVEMENT_ACTION_LADDER}:{duration_ms}:"
                        f"{clone.foothold}"
                    )
                    # Queue the grounded endpoint immediately after the ladder
                    # fragment. The client applies movement fragments in order;
                    # without this queued reset, a delayed/missing server tick
                    # can leave the remote clone's climbing flag set forever.
                    self._send_visible(
                        f"{op(ServerOpcode.MOVE_PLAYER)}:0:{clone.actor_id}:0:0:"
                        f"{next_x}:{next_y}:0:0:{PLAYER_MOVEMENT_FLAG_GROUNDED}:"
                        f"{PLAYER_MOVEMENT_ACTION_STAND}:0:{clone.foothold}"
                    )
                    return True
                clone.foothold = next_foothold_id
                floor = next_floor
                clone.x = max(floor.left, min(floor.right, transition_x))
                clone.y = floor.y_at(clone.x)
                clone.next_move_at = current + interval_seconds
                self._stop_shadow_clone(clone)
                return True
        elif floor is not None and target_floor is not None:
            if floor.foothold_id != target_floor.foothold_id:
                self._stop_shadow_clone(clone)
                return False
            destination_x = max(floor.left, min(floor.right, target_x))
        elif abs(target_y - clone.y) > 120:
            self._stop_shadow_clone(clone)
            return False

        horizontal_distance = abs(destination_x - clone.x)
        if horizontal_distance <= max(arrival_distance, stop_distance):
            self._stop_shadow_clone(clone)
            return False
        step = min(max_step, max(0.0, horizontal_distance - stop_distance))
        if step <= 0:
            self._stop_shadow_clone(clone)
            return False
        previous_x, previous_y = clone.x, clone.y
        direction = 1 if destination_x >= clone.x else -1
        next_x = self._short_coordinate(clone.x + direction * step)
        next_y = previous_y if floor is None else floor.y_at(next_x)
        clone.facing_right = direction > 0
        clone.x, clone.y = next_x, next_y
        clone.moving = True
        clone.attack_animation_until = 0.0
        velocity_x = self._short_coordinate(
            (next_x - previous_x) / interval_seconds
        )
        self._send_visible(
            f"{op(ServerOpcode.MOVE_PLAYER)}:0:{clone.actor_id}:0:0:"
            f"{previous_x}:{previous_y}:{velocity_x}:0:"
            f"{PLAYER_MOVEMENT_FLAG_GROUNDED}:{PLAYER_MOVEMENT_ACTION_WALK}:"
            f"{round(interval_seconds * 1000)}:{clone.foothold}"
        )
        clone.next_move_at = current + interval_seconds
        return True

    def _tick_shadow_clones(self, now: float) -> None:
        if not self.shadow_clones:
            return
        if self._is_dead():
            self._clear_shadow_clones()
            return
        expired = [
            actor_id
            for actor_id, clone in self.shadow_clones.items()
            if now >= clone.expires_at or clone.hp <= 0
        ]
        for actor_id in expired:
            self._remove_shadow_clone(actor_id)
        for clone in tuple(self.shadow_clones.values()):
            monster_target, player_target = self._shadow_clone_target(clone)
            target_x = (
                player_target.x
                if player_target is not None
                else monster_target.x
                if monster_target is not None
                else clone.x
            )
            target_y = (
                player_target.y
                if player_target is not None
                else monster_target.y
                if monster_target is not None
                else clone.y
            )
            target_floor = self._shadow_clone_target_floor(
                monster_target,
                player_target,
            )
            target_foothold = target_floor.foothold_id if target_floor is not None else 0
            if clone.moving and now < clone.next_move_at:
                continue
            if now >= clone.next_move_at and self._move_shadow_clone(
                clone,
                target_x,
                target_y,
                target_foothold,
                now,
            ):
                continue
            if monster_target is None and player_target is None:
                continue
            if not self._shadow_clone_can_attack(
                clone,
                target_x,
                target_y,
                target_foothold,
            ):
                continue
            if now < clone.next_action_at:
                if (
                    clone.attack_animation_until
                    and now >= clone.attack_animation_until
                ):
                    clone.attack_animation_until = 0.0
                    self._send_visible(
                        f"{op(ServerOpcode.MOVE_PLAYER)}:0:{clone.actor_id}:0:0:"
                        f"{clone.x}:{clone.y}:0:0:"
                        f"{PLAYER_MOVEMENT_FLAG_GROUNDED}:"
                        f"{PLAYER_MOVEMENT_ACTION_STAND}:0:{clone.foothold}"
                    )
                continue
            clone.next_action_at = now + max(
                0.55,
                1.15 - min(500, clone.attack_speed) / 1_000.0,
            )
            direction = 0 if target_x >= clone.x else 1
            clone.facing_right = direction == 0
            clone.moving = False
            clone.attack_animation_until = now + 0.35
            self._send_visible(
                f"{op(ServerOpcode.MOVE_PLAYER)}:0:{clone.actor_id}:0:0:"
                f"{clone.x}:{clone.y}:0:0:{PLAYER_MOVEMENT_FLAG_GROUNDED}:"
                f"{PLAYER_MOVEMENT_ACTION_ATTACK}:350:{clone.foothold}"
            )
            skill_definition, skill_level = self._next_ai_combat_ninjutsu(
                clone.skill_cursor
            )
            clone.skill_cursor += 1
            skill_id = skill_definition.skill_id if skill_definition is not None else 0
            if monster_target is not None:
                damage, critical = self._shadow_clone_monster_damage(
                    clone,
                    monster_target,
                    skill_definition,
                    skill_level,
                )
                monster_target.target_character_id = clone.actor_id
                monster_target.engaged_character_ids.add(clone.actor_id)
                monster_target.hp -= damage
                if skill_definition is not None:
                    self._apply_monster_skill_status(
                        monster_target,
                        skill_definition,
                        skill_level,
                    )
                self._record_world_boss_damage(monster_target, damage)
                self._record_xiulian_damage(monster_target, damage)
                self._broadcast_player_attack_info(
                    character_id=clone.actor_id,
                    skill_id=skill_id,
                    skill_level=skill_level,
                    x=clone.x,
                    y=clone.y,
                    monsters=(monster_target.object_id,),
                    stance=0,
                    direction=direction,
                    attack=clone.attack,
                    defence=clone.defence,
                    critical=clone.critical,
                    evasion=clone.evasion,
                )
                self._send_visible(
                    f"{op(ServerOpcode.DAMAGE_MONSTER)}:"
                    f"{monster_target.object_id}:{damage}:{int(critical)}"
                )
                self._send_visible(
                    f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster_target.object_id}:"
                    f"{round(monster_target.hp * 100 / monster_target.max_hp)}"
                )
                if monster_target.hp == 0:
                    self._handle_monster_killed(monster_target, critical=critical)
            elif player_target is not None:
                self._broadcast_player_attack_info(
                    character_id=clone.actor_id,
                    skill_id=skill_id,
                    skill_level=skill_level,
                    x=clone.x,
                    y=clone.y,
                    players=(player_target.character.character_id,),
                    stance=0,
                    direction=direction,
                    attack=clone.attack,
                    defence=clone.defence,
                    critical=clone.critical,
                    evasion=clone.evasion,
                )
                self._apply_shadow_clone_player_damage(
                    clone,
                    player_target,
                    skill_definition,
                    skill_level,
                )

    def _tick_flying_raijin_mark(self, now: float) -> None:
        if (
            self.flying_raijin_instant_chain_until
            and now >= self.flying_raijin_instant_chain_until
        ):
            self.flying_raijin_instant_chain_until = 0.0
            self._send_flying_raijin_buff_state(
                FLYING_RAIJIN_INSTANT_SKILL_ID,
                active=False,
            )
            skill_state = self.store.state.skills.get(FLYING_RAIJIN_INSTANT_SKILL_ID)
            skill_level = (
                self._effective_skill_level(skill_state)
                if skill_state is not None
                else 1
            )
            cooldown_ms = project_special_skill_cooldown_ms(
                FLYING_RAIJIN_INSTANT_SKILL_ID,
                skill_level,
            )
            with self.store.lock:
                self.store.state.skill_cooldowns[
                    FLYING_RAIJIN_INSTANT_SKILL_ID
                ] = int(time.time() * 1_000) + cooldown_ms
                self.store.request_cooldown_save()
            self.send_text(
                f"{op(ServerOpcode.COOLDOWN)}:{FLYING_RAIJIN_INSTANT_SKILL_ID}:{cooldown_ms}"
            )
            self._send_character_notice("飞雷神之术·瞬的连用窗口已结束，进入冷却。")
        mark = self.flying_raijin_mark
        if mark is not None and now >= mark.expires_at:
            self.flying_raijin_mark = None
            self._send_flying_raijin_buff_state(
                FLYING_RAIJIN_MARK_SKILL_ID,
                active=False,
            )
            self._send_character_notice("飞雷神标记已消失。")

    def _selected_flying_raijin_target(
        self,
        read_str: str,
    ) -> tuple[int, int, int, bool] | None:
        if not read_str.startswith(f"{op(ClientOpcode.PLAYER_ATTACK)}:"):
            return None
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_ATTACK)
        player_ids = (
            [self._safe_int(value, 0) for value in fields[12].split("@")]
            if len(fields) > 12 and fields[12] not in {"", "-"}
            else []
        )
        monster_ids = (
            [self._safe_int(value, 0) for value in fields[13].split("@")]
            if len(fields) > 13 and fields[13] not in {"", "-"}
            else []
        )
        if self.hub is not None:
            for character_id in player_ids:
                target = self.hub.session_for_character(character_id)
                if (
                    target is not None
                    and target is not self
                    and target in self.hub.visible_peers(self)
                    and (self._same_party_as(target) or self._can_attack_player(target))
                ):
                    return (
                        target.x,
                        target.y,
                        target.character.foothold,
                        target.direction == 0,
                    )
        for object_id in monster_ids:
            monster = self.monsters.get(object_id)
            if monster is not None and monster.hp > 0:
                x, y = self._monster_render_position(monster)
                return x, y, monster.foothold, monster.facing_right
        return None

    def _apply_shiki_fujin_recoil(self, dealt_damage: int) -> int:
        """Mirror Shiki Fujin's real damage to its caster without killing them."""
        recoil = min(max(0, int(dealt_damage)), max(0, self.character.hp - 1))
        if recoil <= 0:
            return 0
        with self.store.lock:
            self.character.hp -= recoil
        self._schedule_combat_save()
        self.send_text(
            f"{op(ServerOpcode.DAMAGE_PLAYER)}:{self.character.character_id}:"
            f"4008:false:{recoil}:0:0:0:0"
        )
        self._send_stats({StatType.HP: self.character.hp})
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
            f"{self._current_max_hp()}:{self.character.hp}"
        )
        return recoil

    _monster_damage_amount = staticmethod(monster_damage_amount)

    _is_five_hit_mouse_template = staticmethod(is_five_hit_mouse_template)

    @staticmethod
    def _is_wealth_mouse_template(template_id: int) -> bool:
        """Match every real wealth-mouse row without including its linked variants."""
        return 4_100_000 <= template_id <= 4_100_012 and template_id % 2 == 0

    _is_wealth_mouse_family = staticmethod(is_wealth_mouse_family)

    def _is_dead(self) -> bool:
        """Use persisted HP as the single authority for the local death state."""
        return self.character.hp <= 0

    def _add_player_kill_crime(self, victim: FakeFlashSession) -> None:
        """Apply the authored crime gain for a normal open-world player kill."""
        if victim._is_pvp_death_penalty_exempt(self):
            return
        rules = GAME_DATA_CATALOG.pvp_open_config().get("crime")
        if not isinstance(rules, dict):
            return
        gain = max(0, self._safe_int(rules.get("crimeAddByPlayer"), 0))
        if gain:
            self._change_crime(gain)

    def _apply_death_durability_loss(self) -> list[InventoryItem]:
        """Roll normal durability loss independently for each authored equipment slot."""
        durability = GAME_DATA_CATALOG.get_equipment_system_config("naijiu")
        probability = max(0, min(100, self._safe_int(durability.get("deathLoseProb"), 0)))
        repairs = durability.get("repair")
        if probability <= 0 or not isinstance(repairs, dict):
            return []
        changed: list[InventoryItem] = []
        with self.store.lock:
            for item in self.store.state.inventory.values():
                if item.slot >= 0 or item.max_endure < 0 or item.endure <= 0:
                    continue
                definition = GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
                row = (
                    repairs.get(f"stage{definition.stage}")
                    if definition is not None
                    else None
                )
                loss = (
                    max(0, self._safe_int(row.get("normalLose"), 0))
                    if isinstance(row, dict)
                    else 0
                )
                if loss <= 0 or self.random.randrange(100) >= probability:
                    continue
                item.endure = max(0, item.endure - loss)
                changed.append(item)
            if changed:
                self.store.save()
        return changed

    def _settle_death_penalties(
        self, killer: FakeFlashSession | None = None
    ) -> None:
        """Settle one death edge exactly once from current GameData rules."""
        if self.death_penalty_applied:
            return
        self.death_penalty_applied = True
        if self._is_pvp_death_penalty_exempt(killer):
            return
        changed_equipment = self._apply_death_durability_loss()
        tier = (
            GAME_DATA_CATALOG.crime_tier_config(self.character.crime)
            if killer is not None
            else None
        )
        dropped: list[DropState] = []
        fragmented: InventoryItem | None = None
        if tier is not None:
            dropped = self._drop_crime_inventory_items(tier)
            fragmented = self._fragment_crime_equipment(tier)
        refresh_items = {item.slot: item for item in changed_equipment}
        if fragmented is not None:
            refresh_items[fragmented.slot] = fragmented
        for item in refresh_items.values():
            self._refresh_inventory_item(item)
        if refresh_items:
            self._clamp_resources_after_equipment_change()
            self._send_all_stats()
        if changed_equipment:
            self._send_character_notice(
                f"死亡惩罚：{len(changed_equipment)} 件装备损失耐久"
            )
        if dropped:
            self._send_character_notice(
                f"罪恶惩罚：掉落 {len(dropped)} 件非绑定物品"
            )
        if fragmented is not None:
            definition = GAME_DATA_CATALOG.get_item_definition(fragmented.item_id)
            name = definition.name if definition is not None else "未知物品"
            self._send_character_notice(f"罪恶惩罚：{name} 已粉碎")

    def _send_player_dead_box(
        self, killer: FakeFlashSession | None = None
    ) -> None:
        """Open Flash's original return-map/original-position revive window."""
        now = time.monotonic()
        if not self.death_started_at:
            self._clear_monster_aggro_for_character()
            self._settle_death_penalties(killer)
            self.death_started_at = now
            self.auto_return_revive_at = now + self.REVIVE_WINDOW_SECONDS
            self.death_map_id = self.character.map_id
            self.death_position = (self.x, self.y)
        remaining_seconds = max(1, int(self.auto_return_revive_at - now + 0.999))
        item_requirement = (
            0
            if self.character.level < self.FREE_IN_PLACE_REVIVE_BELOW_LEVEL
            else 1
        )
        # UPDATE_STATS drives the local DIE action. PLAYER_HP preserves the
        # original server's world-state packet immediately before this dialog.
        self.send_text(
            f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
            f"{self._current_max_hp()}:0"
        )
        self.send_text(
            f"{op(ServerOpcode.PLAYER_DEAD_BOX)}:1:{remaining_seconds}:"
            f"{item_requirement}"
        )

    def handle_make_alive(self, read_str: str) -> None:
        """Start the original in-place countdown or revive at the return map."""
        if not self._is_dead():
            return
        fields = self._request_fields(read_str, ClientOpcode.MAKE_ALIVE)
        if not fields:
            return
        try:
            revive_mode = ReviveMode(self._safe_int(fields[0], -1))
        except ValueError:
            return
        if revive_mode == ReviveMode.RETURN_TO_MAP:
            self._complete_revive(revive_mode)
            return
        if self.pending_in_place_revive_at:
            return
        requested_item_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
        if requested_item_id not in (0, self.REVIVE_ITEM_ID):
            return
        if self.character.level >= self.FREE_IN_PLACE_REVIVE_BELOW_LEVEL:
            revive_item = next(
                (
                    item
                    for item in self.store.state.inventory.values()
                    if item.slot > 0
                    and item.item_id == self.REVIVE_ITEM_ID
                    and item.quantity > 0
                ),
                None,
            )
            if revive_item is None:
                return
            with self.store.lock:
                revive_item.quantity -= 1
                removed = revive_item.quantity == 0
                if removed:
                    del self.store.state.inventory[revive_item.slot]
                self.store.save()
            if removed:
                self._send_inventory_clear(revive_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(revive_item, from_drop=0)
        now = time.monotonic()
        if not self.death_started_at:
            self.death_started_at = now
            self.death_map_id = self.character.map_id
            self.death_position = (self.x, self.y)
        self.pending_in_place_revive_at = now + self.IN_PLACE_REVIVE_SECONDS
        self.auto_return_revive_at = 0.0
        self.send_text(
            f"{op(ServerOpcode.PLAYER_DEAD_BOX)}:2:{self.IN_PLACE_REVIVE_SECONDS}"
        )

    def _tick_revive(self, now: float | None = None) -> None:
        """Complete server-authoritative five/10-second revive deadlines."""
        if not self._is_dead():
            self._clear_revive_state()
            return
        current_time = time.monotonic() if now is None else now
        if self.pending_in_place_revive_at:
            if current_time >= self.pending_in_place_revive_at:
                if self.pending_skill_revive_kind == "edo_control":
                    self._start_edo_tensei_control(
                        self.pending_skill_revive_controller_id
                    )
                else:
                    self._complete_revive(ReviveMode.IN_PLACE)
            return
        if self.auto_return_revive_at and current_time >= self.auto_return_revive_at:
            self._complete_revive(ReviveMode.RETURN_TO_MAP)

    def _complete_revive(self, revive_mode: ReviveMode) -> None:
        """Restore resources once and apply the selected authoritative destination."""
        return_map_id = (
            self.current_map.return_map_id
            if self.current_map is not None
            else DEFAULT_MAP_ID
        )
        with self.store.lock:
            self.character.hp = max(1, self._current_max_hp() * self.REVIVE_PERCENT // 100)
            self.character.mp = max(1, self._current_max_mp() * self.REVIVE_PERCENT // 100)
            if revive_mode == ReviveMode.IN_PLACE:
                if self.death_position is not None:
                    self.x, self.y = self.death_position
                self.character.x = self.x
                self.character.y = self.y
            self.store.save()
        self._clear_revive_state()
        self.last_combat_at = time.monotonic()
        self.last_recovery_at = self.last_combat_at
        self._send_stats({StatType.HP: self.character.hp, StatType.MP: self.character.mp})
        if (
            revive_mode == ReviveMode.RETURN_TO_MAP
            and self.muye_battle_team in (1, 2)
            and self.character.map_id == 507_000_000
        ):
            self._warp_to_map(
                507_000_000,
                "3" if self.muye_battle_team == 1 else "0",
            )
            return
        if revive_mode == ReviveMode.RETURN_TO_MAP:
            self._warp_to_map(return_map_id)

    def _clear_revive_state(self) -> None:
        """Drop session-only death deadlines after a completed or externally restored revive."""
        self.death_started_at = 0.0
        self.death_penalty_applied = False
        self.auto_return_revive_at = 0.0
        self.pending_in_place_revive_at = 0.0
        self.pending_skill_revive_kind = ""
        self.pending_skill_revive_controller_id = 0
        self.death_map_id = 0
        self.death_position = None

    _semantic_monster_drop_probability_ppm = staticmethod(semantic_monster_drop_probability_ppm)

    _experience_required_for_level = staticmethod(experience_required_for_level)

    @staticmethod
    def _active_double_gain(now_epoch: float | None = None) -> tuple[bool, bool]:
        """Return monster/meditation double states from the formal recurring timetable."""
        monster_period, meditation_period = (
            FakeFlashSession._double_gain_activity_periods(now_epoch)
        )
        return monster_period[0], meditation_period[0]

    def _grant_experience(
        self,
        amount: int,
        *,
        apply_item_effect: bool = True,
        defer_save: bool = False,
    ) -> None:
        """Add experience, perform every crossed level-up, grow stats, and persist the result."""
        if amount <= 0:
            return
        experience_rate = 100 + (
            self._active_gain_item_rate("exp") if apply_item_effect else 0
        )
        amount = max(1, round(amount * experience_rate / 100))
        with self.store.lock:
            character = self.character
            starting_level = character.level
            character.exp += amount
            leveled_up = False
            while character.level < len(EXP_BY_LEVEL) - 1:
                required = self._experience_required_for_level(character.level)
                if required <= 0 or character.exp < required:
                    break
                character.exp -= required
                character.level += 1
                character.max_hp += 25
                character.max_mp += 10
                character.remaining_ap += 10 if character.level >= 70 else 5
                leveled_up = True
            if leveled_up:
                # Level-up restores the derived limits, including cultivation and attached pet.
                character.hp = self._current_max_hp()
                character.mp = self._current_max_mp()
            if defer_save:
                self._schedule_combat_save()
            else:
                self.store.save()
        updates: dict[StatType, int] = {}
        if leveled_up:
            account = self.accounts.account_by_id(self.account_id) if self.account_id else None
            half_ring = int(account.get("bondHalfRingItem", 0)) if account else 0
            if half_ring:
                self._ensure_bond_skills(max(1, (half_ring // 10_000) % 10))
            updates.update(
                {
                    StatType.LEVEL: character.level,
                    StatType.HP: character.hp,
                    StatType.MP: character.mp,
                    StatType.AP_ATK: character.ap_atk,
                    StatType.AP_DEF: character.ap_def,
                    StatType.AP_DEX: character.ap_dex,
                    StatType.AP_PHY: character.ap_phy,
                    StatType.AVAILABLE_AP: character.remaining_ap,
                    **self._client_base_combat_stats(),
                }
            )
        updates[StatType.EXP] = character.exp
        self._send_stats(updates)
        if leveled_up and self.entered_game:
            # 原版升级时由服务端推 GIFT_INFO:3 并给第一只成长礼包；旧实现只在
            # 登录/手动查询 action 21 时补，升到 5 级后要重登才看得到。
            last_level_gift = self._grant_due_level_gifts()
            if last_level_gift:
                self.send_text(f"{op(ServerOpcode.GIFT_INFO)}:3:{last_level_gift}")
        if leveled_up:
            if self.account_id:
                self.accounts.update_character_summary(
                    self.character.character_id,
                    level=character.level,
                    mapId=character.map_id,
                    line=self.line_id,
                )
                account = self.accounts.account_by_id(self.account_id)
                for reached_level in range(starting_level + 1, character.level + 1):
                    if reached_level < TUTOR_STUDENT_MIN_LEVEL:
                        continue
                    if reached_level < TUTOR_LEVEL:
                        if account is not None and not int(account.get("tutorAccountId", 0)):
                            self._send_tutor_recommendations(want_tutors=True)
                    elif account is not None and len(
                        {int(value) for value in account.get("studentAccountIds", [])}
                    ) < TUTOR_MAX_STUDENTS:
                        self._send_tutor_recommendations(want_tutors=False)
            self._refresh_all_original_quests()
            self._trigger_editor_events(
                "升级",
                {"old_level": starting_level, "level": character.level},
            )

    def _normalize_kun_chong_attributes(self) -> None:
        """Align legacy insect profiles to the quality rule (§3.278).

        条数**空** ⇒ 按品质补前 N 行（原行为）；条数**多于**规则值 ⇒ 裁到前 N 行。
        2026-10-27 用户报「背包绿色品质的昆虫有 6 条附加属性」：§3.278 只修了两个
        写入点、这条补档路只处理"缺行"，旧随机夹具/整表时代写进存档的 6 行老虫
        原样穿透 ⇒ 显示还是 6 条。裁的是 authored 表的**前缀**（当年补档就按前缀
        写，裁回规则值即原行序的前 N 条，**不发明数值**）；**低于**规则值的不加
        （那是老随机档少随出来的，补齐就是造属性了）。
        """
        changed = False
        with self.store.lock:
            for item in (
                *self.store.state.inventory.values(),
                *self.store.state.storage.values(),
            ):
                profile = KUN_CHONG_SIX_BASE_ATTRIBUTES.get(item.item_id)
                if not profile:
                    continue
                count = equipment_plus_attribute_count(item.aptitude, self.random)
                if not item.plus_attributes:
                    item.plus_attributes = [
                        [int(attribute_type), int(value)] for attribute_type, value in profile[:count]
                    ]
                    changed = True
                elif len(item.plus_attributes) > count:
                    item.plus_attributes = item.plus_attributes[:count]
                    changed = True
            if changed:
                self.store.save()

    _supports_standard_equipment_forge = staticmethod(supports_standard_equipment_forge)

    def _has_inventory_capacity(self, rewards: list[tuple[int, int]]) -> bool:
        """Check free slots before transactions that must not partially mutate state."""
        occupied = {slot for slot in self.store.state.inventory if slot > 0}
        required_slots = 0
        for item_id, quantity in rewards:
            if quantity <= 0:
                continue
            if GAME_DATA_CATALOG.is_equipment_item(item_id):
                required_slots += quantity
                continue
            stack_limit = _item_stack_limit(item_id)
            can_trade = item_id not in GAME_DATA_CATALOG.bind_item_ids()
            room = sum(
                max(
                    0,
                    stack_limit
                    - _safe_item_quantity(current.item_id, current.quantity),
                )
                for current in self.store.state.inventory.values()
                if current.slot > 0
                and self._items_can_stack(
                    current,
                    InventoryItem(item_id=item_id, slot=0, can_trade=can_trade),
                )
            )
            remaining = max(0, int(quantity) - room)
            required_slots += (remaining + stack_limit - 1) // stack_limit
        return required_slots <= self.store.state.bag_capacity - len(occupied)

    @staticmethod
    def _inventory_type_for_position(section: str, position: int) -> InventoryType:
        """Map one item family and slot to the matching client-side item list."""
        if position > 0:
            return InventoryType.BAG
        if section == "ShenQi":
            return InventoryType.SHEN_QI
        if section == "LingQi":
            return InventoryType.LING_QI
        if section == "RenJu":
            return InventoryType.REN_JU
        return InventoryType.EQUIPPED

    def _is_mp_sealed(self) -> bool:
        """Return whether Five Elements Seal currently suppresses usable chakra."""
        return self._has_active_skill_buff(
            CombatBuffType.LOSE_MP,
            CombatBuffType.TIAN_ZHAO,
        )

    def _client_visible_mp(self) -> int:
        """Expose sealed chakra as zero without mutating the authoritative value."""
        return 0 if self._is_mp_sealed() else self.character.mp

    _apply_independent_percentage_bonuses = staticmethod(apply_independent_percentage_bonuses)

    def _crime_attribute_bonus(self, attribute_name: str) -> int:
        """Read one flat attack/defence modifier from the active crime tier."""
        tier = GAME_DATA_CATALOG.crime_tier_config(self.character.crime)
        attributes = tier.get("atrr") if isinstance(tier, dict) else None
        if not isinstance(attributes, dict):
            return 0
        return sum(
            self._safe_int(row.get("value"), 0)
            for row in attributes.values()
            if isinstance(row, dict) and str(row.get("type", "")) == attribute_name
        )

    def _scale_edo_stat(self, value: int) -> int:
        """Apply Edo Tensei's temporary one-tenth attribute rule."""
        return max(1, round(value / 10.0)) if self._is_edo_controlled() else value

    def _unscaled_current_evasion(self) -> int:
        """Return actual evasion value from equipment, cultivation, and attached pet."""
        base_value = (
            self._base_attribute_bonuses()[CultivationAttribute.EVASION]
            + self._equipped_attribute_bonus(EquipmentAttribute.EVASION)
            + self._growth_attribute_bonuses()[CultivationAttribute.EVASION]
        )
        skill_rate = self._active_skill_buff_value(
            CombatBuffType.ADD_AVD,
            CombatBuffType.PET_ADD_AVD,
        ) - self._active_skill_buff_value(
            CombatBuffType.REDUCE_AVD_ADD_MAXHP,
            CombatBuffType.REDUCE_AVD,
        )
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._equipped_myth_attribute_rate(EquipmentAttribute.EVASION),
            self._active_item_parameter("avd_rate"),
            skill_rate,
        ) + self._editor_buff_bonus("闪避")

    def _current_evasion(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_evasion())

    def _unscaled_current_max_hp(self) -> int:
        """Return actual maximum HP from every implemented growth system."""
        base_value = (
            self.character.max_hp
            + self._base_attribute_bonuses()[CultivationAttribute.MAX_HP]
            + self._equipped_attribute_bonus(EquipmentAttribute.MAX_HP)
            + self._growth_attribute_bonuses()[CultivationAttribute.MAX_HP]
        )
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._equipped_myth_attribute_rate(EquipmentAttribute.MAX_HP),
            self._active_item_parameter("maxhp_rate"),
            self._family_flag_attr_rates().get("maxhp_rate", 0),
            self._active_skill_buff_value(CombatBuffType.REDUCE_AVD_ADD_MAXHP),
        ) + self._editor_buff_bonus("生命上限")

    def _current_max_hp(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_max_hp())

    def _unscaled_current_max_mp(self) -> int:
        """Return actual maximum MP from every implemented growth system."""
        base_value = (
            self.character.max_mp
            + self._base_attribute_bonuses()[CultivationAttribute.MAX_MP]
            + self._equipped_attribute_bonus(EquipmentAttribute.MAX_MP)
            + self._growth_attribute_bonuses()[CultivationAttribute.MAX_MP]
        )
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._equipped_myth_attribute_rate(EquipmentAttribute.MAX_MP),
            self._active_item_parameter("maxmp_rate"),
        ) + self._editor_buff_bonus("查克拉上限")

    def _current_max_mp(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_max_mp())

    def _base_attribute_bonuses(self) -> dict[CultivationAttribute, int]:
        """Convert each complete five-point AP group with the documented Nya ratios."""
        attack_groups = max(0, self.character.ap_atk) // 5
        defence_groups = max(0, self.character.ap_def) // 5
        agility_groups = max(0, self.character.ap_dex) // 5
        constitution_groups = max(0, self.character.ap_phy) // 5
        return {
            CultivationAttribute.ATTACK: attack_groups * 8,
            CultivationAttribute.DEFENCE: defence_groups * 10,
            CultivationAttribute.CRITICAL: agility_groups * 4,
            CultivationAttribute.EVASION: agility_groups * 10,
            CultivationAttribute.MAX_HP: constitution_groups * 40,
            CultivationAttribute.MAX_MP: constitution_groups * 20,
        }

    def _growth_attribute_bonuses(self) -> dict[CultivationAttribute, int]:
        """Aggregate original stage, Eight Gates, and attached-pet bonuses once per stat read."""
        bonuses = {attribute: 0 for attribute in CultivationAttribute}
        self._merge_growth_attributes(bonuses, self._passive_skill_attribute_bonuses())
        for state_key, config_name, maximum_stage in (
            ("结印", "JieYin", 12),
            ("柔拳", "RouQuan", 8),
            (
                "写轮眼",
                "XieLunYan",
                GAME_DATA_CATALOG.cultivation_max_stage("XieLunYan"),
            ),
            ("轮眼", "LunHuiYan", 8),
        ):
            if state_key not in self.store.state.progression.stages:
                continue
            stage = self._cultivation_stage(state_key, maximum_stage)
            if config_name == "XieLunYan":
                attributes = self._xielunyan_current_attributes(stage)
            elif config_name == "RouQuan":
                attributes = self._rouquan_current_attributes(stage, state_key)
            else:
                attributes = self._cultivation_attributes(config_name, stage)
            self._merge_growth_attributes(
                bonuses,
                attributes,
            )
        self._merge_growth_attributes(bonuses, self._mai_attribute_bonuses())
        self._merge_growth_attributes(bonuses, self._attached_pet_attribute_bonuses())
        self._merge_growth_attributes(bonuses, self._spirit_attribute_bonuses())
        return bonuses

    _pet_passive_attribute_rate = staticmethod(pet_passive_attribute_rate)

    _pet_attack_bonus = staticmethod(pet_attack_bonus)

    _pet_defence_bonus = staticmethod(pet_defence_bonus)

    _pet_critical_bonus = staticmethod(pet_critical_bonus)

    _pet_hp_bonus = staticmethod(pet_hp_bonus)

    _pet_mp_bonus = staticmethod(pet_mp_bonus)

    def _send_auto_consume_effect_state(
        self,
        item_id: int,
        remaining: int,
        total: int,
    ) -> None:
        """Update one original automatic-elixir capacity Buff."""
        self.send_text(
            f"{op(ServerOpcode.AUTO_CONSUME)}:{item_id}:"
            f"{max(0, remaining)}:{max(0, total)}"
        )

    def _send_auto_consume_effects(self) -> None:
        """Restore persisted life/chakra elixir capacities after reconnect."""
        for item_id, effect in sorted(self.store.state.auto_consume_effects.items()):
            remaining = max(0, self._safe_int(effect.get("remaining"), 0))
            if remaining <= 0:
                continue
            total = max(remaining, self._safe_int(effect.get("total"), remaining))
            self._send_auto_consume_effect_state(item_id, remaining, total)

    def _tick_auto_consume_effects(self, now: float) -> None:
        """Drain elixir capacity into missing HP/MP using the original one-second cadence."""
        if (
            not self.entered_game
            or self._is_dead()
            or now - self.last_auto_potion_at < 1.0
            or now - self.last_pvp_damage_at < self.OUT_OF_COMBAT_SECONDS
            or self.war_battle_active
            or self.war_3v3_match_id > 0
            or self.muye_battle_team in (1, 2)
            or self.local_pk_opponent_id > 0
            or self.arena_opponent is not None
        ):
            return
        maximum_hp = self._current_max_hp()
        maximum_mp = self._current_max_mp()
        mp_sealed = self._is_mp_sealed()
        updates: dict[StatType, int] = {}
        changed: list[tuple[int, int, int]] = []
        restored_hp = 0
        restored_mp = 0
        with self.store.lock:
            for item_id, effect in list(self.store.state.auto_consume_effects.items()):
                definition = GAME_DATA_CATALOG.get_item_definition(item_id)
                remaining = max(0, self._safe_int(effect.get("remaining"), 0))
                total = max(remaining, self._safe_int(effect.get("total"), remaining))
                if definition is None or definition.use_type.lower() != "zidong":
                    del self.store.state.auto_consume_effects[item_id]
                    changed.append((item_id, 0, total))
                    continue
                used = 0
                if definition.hp_restore > 0 and self.character.hp < maximum_hp:
                    used = min(remaining, maximum_hp - self.character.hp)
                    self.character.hp += used
                    restored_hp += used
                    updates[StatType.HP] = self.character.hp
                elif (
                    not mp_sealed
                    and definition.mp_restore > 0
                    and self.character.mp < maximum_mp
                ):
                    used = min(remaining, maximum_mp - self.character.mp)
                    self.character.mp += used
                    restored_mp += used
                    updates[StatType.MP] = self.character.mp
                if used <= 0:
                    continue
                remaining -= used
                if remaining <= 0:
                    del self.store.state.auto_consume_effects[item_id]
                else:
                    effect["remaining"] = remaining
                changed.append((item_id, remaining, total))
            if changed:
                self.last_auto_potion_at = now
                self.store.save()
        if updates:
            self._send_stats(updates)
        for item_id, remaining, total in changed:
            self._send_auto_consume_effect_state(item_id, remaining, total)
        if restored_hp or restored_mp:
            restored = []
            if restored_hp:
                restored.append(f"生命 {restored_hp}")
            if restored_mp:
                restored.append(f"查克拉 {restored_mp}")
            self._send_character_notice(f"灵药自动恢复{'、'.join(restored)}。")

    def _lianzhan_config(self) -> dict[str, Any]:
        raw = GAME_DATA_CATALOG.raw_etc.get("Lianzhan")
        decoded = GAME_DATA_CATALOG._decode_section(raw) if raw is not None else {}
        return decoded if isinstance(decoded, dict) else {}

    def _lianzhan_exp_rate(self) -> int:
        if self.lianzhan_stage <= 0 or self.lianzhan_buff_expires_at <= time.monotonic():
            return 0
        rates = self._lianzhan_config().get("exp")
        return (
            max(0, self._safe_int(rates.get(str(self.lianzhan_stage)), 0))
            if isinstance(rates, dict)
            else 0
        )

    def _send_lianzhan_count(self) -> None:
        count = max(0, min(32767, self.lianzhan_count))
        if self.wire_mode == "original":
            self.send_original_packet(ServerOpcode.LIANZHAN, struct.pack("<Bh", 1, count))
        else:
            self.send_text(f"{op(ServerOpcode.LIANZHAN)}:1:{count}")

    def _send_lianzhan_stage(self) -> None:
        remaining = max(0, round(self.lianzhan_buff_expires_at - time.monotonic()))
        experience_rate = self._lianzhan_exp_rate()
        total_seconds = (
            max(1, self._safe_int(self._lianzhan_config().get("cooldown"), 900))
            if self.lianzhan_stage > 0
            else 0
        )
        self._send_visible(
            f"{op(ServerOpcode.LIANZHAN)}:2:{self.lianzhan_stage}:"
            f"{experience_rate}:{remaining}:{total_seconds}:"
            f"{self.character.character_id}"
        )

    def _refresh_lianzhan(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        if self.lianzhan_count > 0 and self.lianzhan_last_kill_at > 0:
            intervals = self._lianzhan_config().get("interval")
            interval_ms = (
                self._safe_int(
                    intervals.get(str(min(8, self.lianzhan_count // 100))),
                    15_000,
                )
                if isinstance(intervals, dict)
                else 15_000
            )
            if current - self.lianzhan_last_kill_at >= max(0.5, interval_ms / 1000):
                self.lianzhan_count = 0
                self.store.state.progression.lianzhan_count = 0
                self.store.save()
                self._send_lianzhan_count()
        if self.lianzhan_stage > 0 and self.lianzhan_buff_expires_at <= current:
            self.lianzhan_stage = 0
            self.lianzhan_buff_expires_at = 0.0
            self.store.state.progression.lianzhan_stage = 0
            self.store.state.progression.lianzhan_buff_expires_at = 0
            self.store.save()
            self._send_lianzhan_stage()

    def _advance_lianzhan_kill(self, *, defer_save: bool = False) -> None:
        now = time.monotonic()
        self._refresh_lianzhan(now)
        self.lianzhan_count = min(899, self.lianzhan_count + 1)
        self.lianzhan_last_kill_at = now
        self.store.state.progression.lianzhan_count = self.lianzhan_count
        new_stage = min(8, self.lianzhan_count // 100)
        if new_stage > self.lianzhan_stage:
            self.lianzhan_stage = new_stage
            cooldown = max(
                1,
                self._safe_int(self._lianzhan_config().get("cooldown"), 900),
            )
            self.lianzhan_buff_expires_at = now + cooldown
            self.store.state.progression.lianzhan_stage = self.lianzhan_stage
            self.store.state.progression.lianzhan_buff_expires_at = int(time.time()) + cooldown
            self._send_lianzhan_stage()
            self._send_character_notice(f"达成{self.lianzhan_count}连斩！")
        if defer_save:
            self._schedule_combat_save(now)
        else:
            self.store.save()
        self.store.state.progression.lianzhan_best = max(
            self.store.state.progression.lianzhan_best,
            self.lianzhan_count,
        )
        self._send_lianzhan_count()

    def _use_hidden_treasure_scroll(
        self,
        slot: int,
        definition: ItemDefinition,
    ) -> bool:
        """Validate the authored party/map rules and enter the hidden treasure copy."""
        params = definition.parameters
        required_map = self._safe_int(params.get("map"), 0)
        required_members = max(1, self._safe_int(params.get("level"), 1))
        if self.active_copy_id is not None or self.active_pve_level:
            self._send_native_server_message("当前已经在副本中，无法使用藏宝卷轴。", 16)
            return True
        if required_map and self.character.map_id != required_map:
            self._send_native_server_message("请先到达藏宝卷轴指定的地图再使用。", 16)
            return True
        if self.hub is None:
            self._send_native_server_message(
                f"该藏宝卷轴需要至少 {required_members} 人组队后由队长使用。",
                16,
            )
            return True
        party = self.hub.party_for(self.character.character_id)
        if party is None or party.leader_id != self.character.character_id:
            self._send_native_server_message("藏宝卷轴只能由队长使用。", 16)
            return True
        members = [
            member
            for member in self.hub.party_sessions(party)
            if member.entered_game
            and member.line_id == self.line_id
            and member.character.map_id == self.character.map_id
            and member.active_copy_id is None
        ]
        if len(members) < required_members:
            self._send_native_server_message(
                f"队伍中需要至少 {required_members} 人同时到达卷轴指定地图。",
                16,
            )
            return True
        copy_id = self._choose_hidden_treasure_copy(params.get("fuben"))
        definition_row = self._copy_definition(copy_id)
        if copy_id <= 0 or definition_row is None:
            self._send_native_server_message("藏宝卷轴的隐藏副本配置缺失。", 16)
            return True
        _, required_level = definition_row
        if any(member.character.level < required_level for member in members):
            self._send_native_server_message(
                f"队伍成员需要全部达到 {required_level} 级。",
                16,
            )
            return True
        with self.store.lock:
            consumed, _ = self._consume_parameter_item(slot, definition)
        if consumed is None:
            return True
        instance_id = self.hub.allocate_copy_instance()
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
                member.active_copy_target_kills = leader.active_copy_target_kills
                member.active_copy_kills = leader.active_copy_kills
        return True

    _gift_reward_probability_ppm = staticmethod(gift_reward_probability_ppm)

    def _editor_runtime_context(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """Expose a small, read-only value set to the no-code condition interpreter."""
        context = {
            "level": self.character.level,
            "vip_level": self._effective_vip_level(),
            "map_id": self.character.map_id,
            "job": self.character.job,
            "money": self.store.state.money,
            "cash": self.store.state.cash_money,
            "coupon": self.store.state.coupon_money,
            "has_family": self._current_family() is not None,
            "has_party": self.hub is not None and self.hub.party_for(self.character.character_id) is not None,
        }
        context.update(extra or {})
        return context

    def _execute_editor_actions(self, actions: Any, context: dict[str, Any], depth: int = 0) -> bool:
        """Execute validated no-code actions; arbitrary source code is never evaluated."""
        if not isinstance(actions, list) or depth > 4:
            return False
        changed = False
        for action in actions[:64]:
            if not isinstance(action, dict):
                continue
            action_type = str(action.get("type") or "")
            amount = max(0, self._safe_int(action.get("amount", action.get("value", 0)), 0))
            if action_type == "发送提示":
                self._send_character_notice(str(action.get("text") or ""))
            elif action_type == "发送公告":
                self._send_scrolled_announcement(str(action.get("text") or ""))
            elif action_type in {"增加金币", "扣除金币", "增加元宝", "增加点券"}:
                with self.store.lock:
                    if action_type == "增加金币":
                        self.store.state.money += amount
                    elif action_type == "扣除金币":
                        self.store.state.money = max(0, self.store.state.money - amount)
                    elif action_type == "增加元宝":
                        self.store.state.cash_money += amount
                    else:
                        self.store.state.coupon_money += amount
                    self.store.save()
                changed = True
            elif action_type in {"恢复生命", "恢复查克拉"}:
                with self.store.lock:
                    if action_type == "恢复生命":
                        self.character.hp = min(self._current_max_hp(), self.character.hp + amount)
                    else:
                        self.character.mp = min(self._current_max_mp(), self.character.mp + amount)
                    self.store.save()
                changed = True
            elif action_type == "增加经验" and amount:
                self._grant_experience(amount)
                changed = True
            elif action_type == "发放物品":
                item_id = self._safe_int(action.get("itemId"), 0)
                quantity = max(1, self._safe_int(action.get("count"), 1))
                if GAME_DATA_CATALOG.get_item_definition(item_id) is not None:
                    with self.store.lock:
                        item, created = self._add_inventory_item(item_id, quantity)
                        item.bound = bool(action.get("bound", True))
                        self.store.save()
                    self._send_inventory_add(item, from_drop=0) if created else self._send_inventory_update(item, from_drop=0)
                    changed = True
            elif action_type == "移除物品":
                item_id = self._safe_int(action.get("itemId"), 0)
                remaining = max(1, self._safe_int(action.get("count"), 1))
                for slot, item in list(self.store.state.inventory.items()):
                    if item.item_id != item_id or remaining <= 0:
                        continue
                    removed = min(item.quantity, remaining)
                    item.quantity -= removed
                    remaining -= removed
                    if item.quantity <= 0:
                        del self.store.state.inventory[slot]
                        self._send_inventory_clear(slot, InventoryType.BAG)
                    else:
                        self._send_inventory_update(item, from_drop=0)
                    changed = True
                if changed:
                    self.store.save()
            elif action_type == "应用Buff":
                self._apply_editor_buff(str(action.get("buffId") or ""))
                changed = True
            elif action_type == "移除Buff":
                self.editor_buffs.pop(str(action.get("buffId") or ""), None)
                self._send_all_stats()
                changed = True
            elif action_type == "传送":
                map_id = self._safe_int(action.get("mapId"), 0)
                if map_id in GAME_DATA_CATALOG.map_names:
                    raw_x = action.get("x")
                    raw_y = action.get("y")
                    exact = (
                        (self._safe_int(raw_x, 0), self._safe_int(raw_y, 0))
                        if raw_x is not None and raw_y is not None
                        else None
                    )
                    self._warp_to_map(map_id, exact_position=exact)
                    changed = True
            elif action_type in {"开始任务", "完成任务"}:
                quest_id = self._safe_int(action.get("questId"), 0)
                definition = GAME_DATA_CATALOG.get_quest_definition(quest_id)
                if definition is not None and action_type == "开始任务" and self._can_start_original_quest(definition):
                    self._start_original_quest(definition)
                    changed = True
                elif definition is not None and action_type == "完成任务":
                    progress = self.store.state.original_quests.get(quest_id)
                    if progress is not None:
                        progress.state = int(QuestState.READY_TO_COMPLETE)
                        self._complete_original_quest(definition, definition.end_npc_id)
                        changed = True
            elif action_type == "触发事件":
                self._run_editor_event(str(action.get("eventId") or ""), context, depth + 1)
                changed = True
        if changed:
            self._send_all_stats()
        return changed

    def _run_editor_event(self, event_id: str, context: dict[str, Any], depth: int = 0) -> bool:
        config = EDITOR_RUNTIME.entity("automation_events", event_id)
        if not config or config.get("enabled") is not True:
            return False
        now = time.monotonic()
        if now < self.editor_event_cooldowns.get(event_id, 0.0):
            return False
        if not conditions_match(config.get("conditions", []), context):
            return False
        cooldown = max(0.0, float(config.get("cooldownSeconds") or 0))
        self.editor_event_cooldowns[event_id] = now + cooldown
        return self._execute_editor_actions(config.get("actions", []), context, depth)

    def _trigger_editor_events(self, trigger: str, extra: dict[str, Any] | None = None) -> None:
        context = self._editor_runtime_context(extra)
        rows = EDITOR_RUNTIME.entities("automation_events")
        ordered = sorted(rows.items(), key=lambda row: self._safe_int(row[1].get("priority"), 100))
        for event_id, config in ordered:
            if config.get("trigger") == trigger:
                self._run_editor_event(event_id, context)

    def _use_legacy_ration_pill(
        self,
        slot: int,
        item_id: int,
        consume_count: int,
    ) -> None:
        stat_names = ("攻击", "防御", "灵巧", "健体")
        stat_keys = ("ap_atk", "ap_def", "ap_dex", "ap_phy")
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if item is None or item.item_id != item_id or item.quantity <= 0:
                return
            consume_count = max(1, min(consume_count, item.quantity))
            index = self.random.randrange(len(stat_keys))
            key = stat_keys[index]
            gain = RATION_PILL_RANDOM_ATTRIBUTE_GAIN * consume_count
            setattr(self.character, key, max(0, int(getattr(self.character, key, 0))) + gain)
            item.quantity -= consume_count
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_all_stats()
        self._send_character_notice(f"使用兵粮丸，{stat_names[index]}永久增加 {gain} 点。")
        self._advance_original_quests(
            QuestObjectiveKind.USE_ITEM,
            item_id,
            amount=consume_count,
            map_id=self.character.map_id,
        )
        self._refresh_all_original_quests()

    _is_high_level_skill = staticmethod(is_high_level_skill)

    def _send_inventory_add(self, item: InventoryItem, from_drop: int) -> None:
        """Add one item using AddInventorySlotInfo.decode2 and CocoItem.decode3."""
        section = self._inventory_item_section(item)
        inventory_type = self._inventory_type_for_position(section, item.slot)
        item_payload = self._encode_item_payload(item)
        self.send_text(
            f"{op(ServerOpcode.MODIFY_INVENTORY_ITEM)}:{op(InventoryUpdateFlag.ADD)}:"
            f"{item_payload}:{from_drop}:{op(inventory_type)}:{item.slot}"
        )
        if item.unique_id in self.pending_equipment_pickups:
            self.pending_equipment_pickups.discard(item.unique_id)
            self._send_equipment_pickup(item)

    def _send_inventory_update(self, item: InventoryItem, from_drop: int) -> None:
        """Update one stack quantity using UpdateInventorySlotInfo.decode2."""
        quantity = _safe_item_quantity(item.item_id, item.quantity)
        self.send_text(
            f"{op(ServerOpcode.MODIFY_INVENTORY_ITEM)}:{op(InventoryUpdateFlag.UPDATE)}:"
            f"{from_drop}:{item.item_id}:{item.slot}:{quantity}:1:"
            f"{int(item.can_trade)}"
        )

    def _send_inventory_clear(self, slot: int, inventory_type: InventoryType) -> None:
        """Clear one slot using ClearInventoryItemInfo.decode2."""
        self.send_text(
            f"{op(ServerOpcode.MODIFY_INVENTORY_ITEM)}:{op(InventoryUpdateFlag.CLEAR)}:"
            f"false:{op(inventory_type)}:{slot}"
        )

    def _is_merchant_npc(self, npc_template_id: int) -> bool:
        if npc_template_id in NYA208_MERCHANT_CATALOG:
            return True
        script_name, _ = GAME_DATA_CATALOG.npc_functions.get(npc_template_id, ("", ""))
        return (
            npc_template_id in self.MERCHANT_NPC_TEMPLATE_IDS
            or script_name == "\u7269\u54c1\u4ea4\u6613"
        )

    def _merchant_price(self, item_id: int, config: dict[str, Any]) -> int:
        definition = GAME_DATA_CATALOG.get_item_definition(item_id)
        if definition is None:
            return 1
        configured = config["prices"].get(str(item_id), definition.price)
        return max(1, round(max(0, self._safe_int(configured, definition.price)) * config["buy_multiplier"]))

    def handle_npc_talk(self, read_str: str) -> None:
        """Show authored dialogue with native quest rows and optional service actions."""
        npc = self._resolve_talk_npc(read_str)
        if npc is None:
            return
        if (
            self.active_copy_id == 8
            and self.character.map_id == 406_010_001
            and npc.template_id == 64
        ):
            self._complete_active_copy()
            return
        self.active_npc_object_id = npc.object_id
        self._clear_active_quest_dialog()
        self._send_current_npc_dialog(
            npc,
            include_automatic=npc.object_id == self.QUEST_NPC_OBJECT_ID,
        )

    def _send_current_npc_dialog(
        self,
        npc: NpcState,
        include_automatic: bool = False,
    ) -> None:
        """Refresh one NPC's authored services and currently actionable quest rows."""
        if npc.object_id != self.QUEST_NPC_OBJECT_ID:
            menu_entries = [
                f"{label}&{op(action)}"
                for label, action in self.NPC_SERVICE_MENUS.get(npc.template_id, ())
            ]
            if (
                npc.template_id in self.STORAGE_NPC_TEMPLATE_IDS
                and not self._npc_supports_menu_action(npc, NpcMenuAction.STORAGE)
            ):
                menu_entries.append(f"打开仓库&{op(NpcMenuAction.STORAGE)}")
            if self._is_merchant_npc(npc.template_id):
                menu_entries.append(f"物品交易&{op(NpcMenuAction.SHOP)}")
            if npc.template_id in self.CARD_COLLECTION_NPC_TEMPLATE_IDS:
                menu_entries.append(
                    f"卡片套册收集&{op(NpcMenuAction.CARD_COLLECTION)}"
                )
            menu_entries.append(f"离开&{op(NpcMenuAction.LEAVE)}")
            self._send_npc_dialog(
                npc.dialogue,
                npc.template_id,
                "@".join(menu_entries),
                self._npc_quest_selections(npc),
            )
            return
        selections = self._npc_quest_selections(npc, include_automatic=True)
        menu = "-"
        if selections == "-":
            menu = (
                "训练任务&0@木叶商店&1@公共仓库&2@传送木叶村&3@"
                "人物养成&5@单人试炼&6@成就奖励&7@离开&-1"
            )
        self._send_npc_dialog(npc.dialogue, npc.template_id, menu, selections)

    def _npc_supports_menu_action(
        self,
        npc: NpcState,
        action: NpcMenuAction,
    ) -> bool:
        """Keep every authored service action scoped to the NPC that exposes it."""
        return any(
            candidate == action
            for _, candidate in self.NPC_SERVICE_MENUS.get(npc.template_id, ())
        )

    def handle_npc_talk_more_ex(self, read_str: str) -> None:
        """Execute one selected guide menu action from NPC_TALK_MORE_EX."""
        fields = self._request_fields(read_str, ClientOpcode.NPC_TALK_MORE_EX)
        if len(fields) < 2 or self.active_npc_object_id is None:
            return
        command_type = self._safe_int(fields[0], -1)
        active_npc = self.npcs.get(self.active_npc_object_id)
        is_guide = self.active_npc_object_id == self.QUEST_NPC_OBJECT_ID
        if active_npc is None:
            return
        if command_type == op(NpcTalkCommandType.CLOSE):
            self._clear_active_quest_dialog()
            return
        if command_type == op(NpcTalkCommandType.NEXT):
            self._continue_original_quest_dialog(active_npc)
            return
        if command_type == op(NpcTalkCommandType.SELECTION):
            quest_id = self._safe_int(fields[1], -1)
            if not self._handle_original_quest_npc(
                active_npc,
                include_automatic=is_guide,
                selected_quest_id=quest_id,
            ):
                self._send_current_npc_dialog(active_npc, include_automatic=is_guide)
            return
        if command_type != op(NpcTalkCommandType.MENU):
            return
        raw_action = self._safe_int(fields[1], -1)
        if active_npc.template_id == 76 and raw_action in (100, 200, 300, 400):
            label = next(
                label
                for job, label in self.JOB_TRANSFER_CHOICES.values()
                if job == raw_action
            )
            self._change_character_job(raw_action, label)
            return
        try:
            action = NpcMenuAction(raw_action)
        except ValueError:
            return
        if action == NpcMenuAction.LEAVE:
            self._clear_active_quest_dialog()
            self.active_npc_object_id = None
        elif action == NpcMenuAction.QUEST and is_guide:
            self._handle_quest_npc_talk()
        elif action == NpcMenuAction.SHOP and (
            is_guide or self._is_merchant_npc(active_npc.template_id)
        ):
            self._send_npc_shop(active_npc.template_id)
        elif action == NpcMenuAction.STORAGE and (
            is_guide or active_npc.template_id in self.STORAGE_NPC_TEMPLATE_IDS
        ):
            self._send_storage_open()
        elif action == NpcMenuAction.TELEPORT and is_guide:
            self._warp_to_map(100_000_000)
        elif action == NpcMenuAction.ORIGINAL_QUEST:
            if not self._handle_original_quest_npc(
                active_npc,
                include_automatic=True,
            ):
                self._send_npc_dialog("当前没有可推进的原版任务。", active_npc.template_id)
        elif action == NpcMenuAction.PROGRESSION and is_guide:
            self._upgrade_offline_progression()
        elif action == NpcMenuAction.SOLO_TRIAL and is_guide:
            self._start_solo_trial()
        elif action == NpcMenuAction.ACHIEVEMENTS and is_guide:
            self._claim_available_achievements()
        elif action == NpcMenuAction.CARD_COLLECTION and (
            active_npc.template_id in self.CARD_COLLECTION_NPC_TEMPLATE_IDS
        ):
            # Client.onShowNpcTriggerPanel maps original panel id 5 to GuwanshoujiWindow.
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:5"
            )
        elif action == NpcMenuAction.JOB_TRANSFER and self._npc_supports_menu_action(
            active_npc, action
        ):
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:100"
            )
        elif action in self.JOB_TRANSFER_CHOICES and active_npc.template_id == 76:
            job, label = self.JOB_TRANSFER_CHOICES[action]
            self._change_character_job(job, label)
        elif not self._npc_supports_menu_action(active_npc, action):
            return
        elif action == NpcMenuAction.ITEM_EXCHANGE:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:10"
            )
        elif action == NpcMenuAction.TRANSFORM_CARD_SWAP:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:60"
            )
        elif action == NpcMenuAction.TRANSFORM_CARD_SPECIAL_SWAP:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:102"
            )
        elif action == NpcMenuAction.TOTSUKA_EXCHANGE:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:51"
            )
        elif action == NpcMenuAction.ARTIFACT_INFO:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:50"
            )
        elif action == NpcMenuAction.RENJU_EXCHANGE:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:61"
            )
        elif action == NpcMenuAction.JOB_EQUIPMENT_CONVERT:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:101"
            )
        elif action == NpcMenuAction.PVE:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:6"
            )
            self._send_pve_status()
        elif action == NpcMenuAction.COPY:
            self._send_copy_history()
        elif action == NpcMenuAction.ELITE_COPY:
            self._send_hero_enter_info()
        elif action == NpcMenuAction.BADGE:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:11"
            )
        elif action == NpcMenuAction.TREASURE:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:8"
            )
            self._send_treasure_state(self.store.state.baoxiang_transaction)
        elif action == NpcMenuAction.COOKING:
            self.send_text(f"{op(ServerOpcode.BUFF_HECHENG)}:1:0")
        elif action == NpcMenuAction.WASH_POINT:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:4"
            )
        elif action == NpcMenuAction.JADE:
            self.send_text(
                f"{op(ServerOpcode.SHOW_NPC_PANEL)}:{active_npc.object_id}:7"
            )
        elif action == NpcMenuAction.WAR:
            self.handle_war_panel_action(f"{op(ClientOpcode.WAR_PANEL_ACTION)}:0")
        elif action == NpcMenuAction.ARTIFACT_WAR:
            self._enter_artifact_warfield()
        elif action == NpcMenuAction.CHUNIN_EXAM:
            self._send_chunin_results()
            self.send_text(f"{op(ServerOpcode.WAR_WORLDCUP)}:2")

    def _change_character_job(self, new_job: int, label: str) -> None:
        """Atomically consume the transfer token, change job, and unequip old gear."""
        if new_job not in (100, 200, 300, 400):
            return
        if self.character.job == new_job:
            self._send_native_server_message(f"你已经是{label}。", 16)
            return
        replaced_skills: list[tuple[SkillState, SkillState]] = []
        moved_items: list[tuple[InventoryItem, int]] = []
        consumed_item: InventoryItem | None = None
        consumed_removed = False
        with self.store.lock:
            incompatible = [
                item
                for item in self.store.state.inventory.values()
                if item.slot < 0
                and (definition := GAME_DATA_CATALOG.get_equipment_definition(item.item_id))
                is not None
                and definition.required_job not in (0, new_job)
            ]
            consumed_item = next(
                (
                    item
                    for item in self.store.state.inventory.values()
                    if item.slot > 0
                    and item.item_id == self.JOB_TRANSFER_ITEM_ID
                    and item.quantity > 0
                ),
                None,
            )
            if consumed_item is None:
                self._send_native_server_message("缺少转职凭证，无法转职。", 16)
                return
            free_slots = [
                slot
                for slot in range(1, self.store.state.bag_capacity + 1)
                if slot not in self.store.state.inventory
            ]
            if consumed_item.quantity == 1:
                free_slots.append(consumed_item.slot)
                free_slots.sort()
            if len(free_slots) < len(incompatible):
                self._send_native_server_message(
                    "背包空间不足，无法卸下原职业装备。", 16
                )
                return
            consumed_item.quantity -= 1
            consumed_removed = consumed_item.quantity == 0
            if consumed_removed:
                self.store.state.inventory.pop(consumed_item.slot, None)
            for item, destination in zip(incompatible, free_slots):
                old_slot = item.slot
                self.store.state.inventory.pop(old_slot, None)
                item.slot = destination
                self.store.state.inventory[destination] = item
                moved_items.append((item, old_slot))
            profession_skill_ids = {
                job * 10_000 + 1_000 + index
                for job in (100, 200, 300, 400)
                for index in (1, 2, 3)
            }
            for skill_id, skill in list(self.store.state.skills.items()):
                if skill_id not in profession_skill_ids:
                    continue
                target_skill_id = new_job * 10_000 + skill_id % 10_000
                if target_skill_id == skill_id:
                    continue
                if GAME_DATA_CATALOG.get_skill_definition(target_skill_id) is None:
                    continue
                replacement = SkillState(
                    skill_id=target_skill_id,
                    level=skill.level,
                    master_level=skill.master_level,
                )
                existing = self.store.state.skills.get(target_skill_id)
                if existing is not None:
                    replacement.level = max(replacement.level, existing.level)
                    replacement.master_level = max(
                        replacement.master_level,
                        existing.master_level,
                    )
                self.store.state.skills.pop(skill_id, None)
                self.store.state.skills[target_skill_id] = replacement
                for binding in self.store.state.keymap.values():
                    if binding.action == skill_id:
                        binding.action = target_skill_id
                replaced_skills.append((skill, replacement))
            self.character.job = new_job
            self.character.gender = 1 if new_job in (200, 400) else 0
            self.character.face = 2 if self.character.gender else 1
            self.store.save()
        if self.account_id:
            self.accounts.update_character_summary(
                self.character.character_id,
                job=new_job,
                gender=self.character.gender,
                face=self.character.face,
            )
        if consumed_removed:
            self._send_inventory_clear(consumed_item.slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed_item, from_drop=0)
        self._send_stats({StatType.JOB: new_job})
        for item, old_slot in moved_items:
            self._send_inventory_clear(old_slot, InventoryType.EQUIPPED)
            self._send_inventory_add(item, from_drop=0)
        for old_skill, new_skill in replaced_skills:
            self._send_skill_update(
                SkillState(skill_id=old_skill.skill_id, level=0, master_level=0)
            )
            self._send_skill_update(new_skill)
        self._send_char_config()
        self._send_character_info()
        self._send_equipped_info()
        self._send_character_look()
        self._send_all_stats()
        if self.wire_mode == "original":
            inventory = sorted(
                self.store.state.inventory.values(), key=lambda item: item.slot
            )
            equipped = [
                item
                for item in inventory
                if item.slot < 0
                and self._inventory_item_section(item)
                not in {"ShenQi", "HunJie", "LingQi", "RenJu"}
            ]
            bag = [item for item in inventory if item.slot > 0]
            self.send_original_packet(
                ServerOpcode.EQUIPPED_INFO,
                self._original_item_list_payload(equipped),
            )
            self.send_original_packet(
                ServerOpcode.BAG_INFO,
                self._original_item_list_payload(bag),
            )
            self.send_original_packet(
                ServerOpcode.UPDATE_STATS,
                self._original_update_stats_payload(),
            )
            self._send_character_look()
        self._send_native_server_message(f"转职成功：{label}。")

    @staticmethod
    def _scheduled_warfield_for_map(map_id: int) -> tuple[str, str] | None:
        """Resolve direct activity-map requests to their authored schedule section."""
        for section_name, label in (
            ("warfield", "神器战场"),
            ("pvp_warfield", "铃铛争夺战"),
        ):
            raw = GAME_DATA_CATALOG.huodong_config(section_name)
            config = raw.get("0") if isinstance(raw.get("0"), dict) else {}
            try:
                configured_map_id = int(float(config.get("mapid") or 0))
            except (TypeError, ValueError):
                configured_map_id = 0
            if configured_map_id == int(map_id):
                return section_name, label
        return None

    def _clear_scheduled_warfield_state(self) -> None:
        self.scheduled_warfield_section = ""
        self.scheduled_warfield_return_map_id = None
        self.scheduled_warfield_return_position = None
        self.pvp_mode = 1

    def _enter_scheduled_warfield(self, section_name: str, label: str) -> bool:
        """Validate and enter one GameData-authored recurring battlefield."""
        raw = GAME_DATA_CATALOG.huodong_config(section_name)
        config = raw.get("0") if isinstance(raw.get("0"), dict) else {}
        map_id = self._safe_int(config.get("mapid"), 0)
        required_level = max(1, self._safe_int(config.get("reqLevel"), 45))
        required_channel = max(0, self._safe_int(config.get("channel"), 3))
        if self.character.level < required_level:
            self._send_native_server_message(
                f"进入{label}需要达到{required_level}级。", 16
            )
            return False
        if required_channel and self.line_id != required_channel:
            self._send_native_server_message(
                f"{label}只在{required_channel}线开放。", 16
            )
            return False
        active, remaining = self._activity_window_state(config)
        if not active:
            self._send_native_server_message(
                f"{label}尚未开放，距离下次开启还有{remaining}秒。", 16
            )
            return False
        if GAME_DATA_CATALOG.get_map(map_id) is None:
            self._send_native_server_message(f"{label}地图资源尚未恢复。", 16)
            return False
        if (
            self.active_copy_id is not None
            or self.active_hero_copy_id is not None
            or self.active_pve_level
            or self.muye_battle_team in (1, 2)
            or self.war_battle_active
            or self.war_3v3_match_id
        ):
            self._send_native_server_message("请先离开当前副本或战场。", 16)
            return False
        if self.character.map_id != map_id:
            self.scheduled_warfield_return_map_id = self.character.map_id
            self.scheduled_warfield_return_position = (self.x, self.y)
        elif self.scheduled_warfield_return_map_id is None:
            self.scheduled_warfield_return_map_id = DEFAULT_MAP_ID
            self.scheduled_warfield_return_position = None
        self.scheduled_warfield_section = section_name
        self.pvp_mode = 5
        self._warp_to_map(map_id)
        self.send_text(f"{op(ServerOpcode.OPEN_PVP_ACTION)}:8:{remaining}")
        self.send_text(f"{op(ServerOpcode.OPEN_PVP_ACTION)}:9:0:-:{remaining}")
        self._send_native_server_message(
            f"已进入{label}，活动结束后将自动返回。", 16
        )
        return True

    def _leave_scheduled_warfield(self, label: str) -> None:
        return_map_id = self.scheduled_warfield_return_map_id or DEFAULT_MAP_ID
        return_position = self.scheduled_warfield_return_position
        self._clear_scheduled_warfield_state()
        self.send_text(f"{op(ServerOpcode.OPEN_PVP_ACTION)}:8:0")
        self._warp_to_map(return_map_id, exact_position=return_position)
        self._send_native_server_message(f"{label}已结束，已返回原地图。", 16)

    def _tick_scheduled_warfield(self) -> None:
        """End recurring battlefields by wall-clock time, including after reconnect."""
        resolved = self._scheduled_warfield_for_map(self.character.map_id)
        if resolved is None:
            return
        section_name, label = resolved
        if section_name == "warfield":
            self._tick_artifact_war()
            return
        raw = GAME_DATA_CATALOG.huodong_config(section_name)
        config = raw.get("0") if isinstance(raw.get("0"), dict) else {}
        active, remaining = self._activity_window_state(config)
        if not active:
            if not self.scheduled_warfield_section:
                self.scheduled_warfield_section = section_name
                self.scheduled_warfield_return_map_id = DEFAULT_MAP_ID
            self._leave_scheduled_warfield(label)
            return
        if not self.scheduled_warfield_section:
            self.scheduled_warfield_section = section_name
            self.scheduled_warfield_return_map_id = DEFAULT_MAP_ID
            self.scheduled_warfield_return_position = None
            self.pvp_mode = 5
            self.send_text(f"{op(ServerOpcode.OPEN_PVP_ACTION)}:8:{remaining}")
            self.send_text(f"{op(ServerOpcode.OPEN_PVP_ACTION)}:9:0:-:{remaining}")

    def _upgrade_offline_progression(self) -> None:
        """Refresh the real character-tab systems instead of advancing a made-up guide track."""
        self._send_cultivation_states()
        self._send_all_stats()
        self._send_npc_dialog(
            "人物属性的手里剑、结印、八门、柔拳、昆虫、写轮眼和轮回六道已同步，请在对应页签操作。",
            self.QUEST_NPC_TEMPLATE_ID,
        )

    def _an_qi_level(self) -> int:
        """Return the persisted level within the current shuriken stage."""
        level = self.store.state.progression.stages.get("手里剑:等级", 1)
        return min(max(1, level), 4)

    def _send_an_qi_state(self) -> None:
        """Send the persisted shuriken stage, level, mastery, and open state."""
        stage = self._cultivation_stage("手里剑", 7)
        level = self._an_qi_level()
        mastery, _ = self._an_qi_mastery(stage, level)
        enabled = bool(self.store.state.progression.stage_progress.get("手里剑:开启", 1))
        self.send_text(
            f"{op(ServerOpcode.AN_QI)}:{op(CultivationResponseAction.STATUS)}:"
            f"{stage}:{level}:{mastery}:{str(enabled).lower()}"
        )

    def _train_an_qi(self, *, use_all: bool) -> int:
        """Consume authored training seals and advance all four levels safely."""
        config = GAME_DATA_CATALOG.get_cultivation_config("AnQi")
        common = config.get("common") if isinstance(config.get("common"), dict) else {}
        speed_up = (
            common.get("speedUp")
            if isinstance(common.get("speedUp"), dict)
            else {}
        )
        item_id = max(0, self._safe_int(speed_up.get("needItemId"), 15_020_001))
        mastery_gain = max(1, self._safe_int(speed_up.get("addMaster"), 50))
        available = self._inventory_item_quantity(item_id)
        if available <= 0:
            self._send_system_chat("手里剑修炼符不足。")
            self._send_an_qi_state()
            return 0

        stage = self._cultivation_stage("手里剑", 7)
        level = self._an_qi_level()
        current, maximum = self._an_qi_mastery(stage, level)
        if level >= 4 and current >= maximum:
            self._send_system_chat("当前手里剑熟练度已经满了，请先突破。")
            self._send_an_qi_state()
            return 0

        limit = available if use_all else 1
        used = 0
        while used < limit:
            current += mastery_gain
            used += 1
            if current < maximum:
                continue
            if level >= 4:
                current = maximum
                break
            level += 1
            current = 0
            _, maximum = self._an_qi_mastery(stage, level)

        with self.store.lock:
            changes = self._consume_inventory_quantity(item_id, used)
            self.store.state.progression.stages["手里剑:等级"] = level
            self.store.state.progression.stage_progress["手里剑"] = current
            self.store.save()
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_an_qi_state()
        self._send_system_chat(f"手里剑修炼成功，消耗修炼符 {used} 个。")
        return used

    def _send_jie_yin_state(self) -> None:
        """Send JieYinProcessor action 0 with the persisted seal-training progress."""
        stage = self._cultivation_stage("结印", 12)
        count = max(0, self.store.state.progression.stage_progress.get("结印", 0))
        self.send_text(
            f"{op(ServerOpcode.JIE_YIN)}:{op(CultivationResponseAction.STATUS)}:"
            f"{stage}:{count}"
        )

    def handle_an_qi(self, read_str: str) -> None:
        """Toggle, speed up, or advance the original shuriken cultivation panel."""
        fields = self._request_fields(read_str, ClientOpcode.AN_QI)
        action = self._safe_int(fields[0], op(CultivationRequestAction.STATUS_OR_TRAIN)) if fields else 0
        if action == op(CultivationRequestAction.STAGE_UP_OR_AUTO):
            stage = self._cultivation_stage("手里剑", 7)
            level = self._an_qi_level()
            mastery, maximum = self._an_qi_mastery(stage, level)
            if level < 4 or mastery < maximum:
                self._send_system_chat("手里剑熟练度还没有满。")
                self._send_an_qi_state()
                return
            self._advance_stage_cultivation("手里剑", "AnQi", 7, ServerOpcode.AN_QI)
            return
        if action == 2:
            use_all = len(fields) > 1 and fields[1].strip().lower() in {
                "1",
                "true",
            }
            self._train_an_qi(use_all=use_all)
            return
        if action == op(CultivationRequestAction.STATUS_OR_TRAIN) and len(fields) > 1:
            with self.store.lock:
                self.store.state.progression.stage_progress["手里剑:开启"] = int(
                    fields[1].lower() in {"1", "true"}
                )
                self.store.save()
        self._send_an_qi_state()

    def handle_jie_yin(self, read_str: str) -> None:
        """Consume one authored essence cost and add one small seal-training roll."""
        fields = self._request_fields(read_str, ClientOpcode.JIE_YIN)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action not in (
            op(CultivationRequestAction.STATUS_OR_TRAIN),
            op(CultivationRequestAction.STAGE_UP_OR_AUTO),
        ):
            return
        stage = self._cultivation_stage("结印", 12)
        if stage >= 12:
            self._send_jie_yin_state()
            return
        stage_data = GAME_DATA_CATALOG.get_cultivation_stage("JieYin", stage)
        stage_up = stage_data.get("stageUp") if isinstance(stage_data.get("stageUp"), dict) else {}
        zq_cost = max(0, self._safe_int(stage_up.get("needZq"), 1_000))
        required = max(1, self._safe_int(stage_up.get("needPointCnt"), 1))
        if self.character.zq < zq_cost:
            self._send_system_chat("查克拉精华不足。")
            return
        current = max(0, self.store.state.progression.stage_progress.get("结印", 0))
        gain = min(required - current, self.random.randint(1, 10))
        next_stage = stage
        with self.store.lock:
            self.character.zq -= zq_cost
            current += gain
            self.store.state.progression.stage_progress["结印"] = current
            if current >= required and stage < 12:
                next_stage = stage + 1
                self._apply_cultivation_attribute_delta("JieYin", stage, next_stage)
                self.store.state.progression.stages["结印"] = next_stage
                self.store.state.progression.stage_progress["结印"] = 0
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.JIE_YIN)}:{op(CultivationResponseAction.RESULT)}:{1 if next_stage > stage else 0}:{gain}"  # 原版 result = 「阶段推上下一层了没有」(`JieYinTiShengWindow.onJieYin_stageupResult:182-193`)，1 就停客户端那个自动提升循环；不是「这一跳加没加熟练度」——每跳都加
        )
        self._send_stats({StatType.ZQ: self.character.zq})
        self._send_jie_yin_state()
        self._send_all_stats()

    def handle_rou_quan(self, read_str: str) -> None:
        """Handle the original RouQuan stage-up request and response."""
        self._handle_progress_cultivation_request(
            read_str,
            ClientOpcode.ROU_QUAN,
            ServerOpcode.ROU_QUAN,
            "柔拳",
            "RouQuan",
        )

    def handle_renju(self, read_str: str) -> None:
        """Handle the native RenJu awakening and six-fragment exchange actions."""
        fields = self._request_fields(read_str, ClientOpcode.RENJU)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action == op(RenJuAction.KAI_GUANG):
            self._open_renju(fields)
            return
        if action == op(RenJuAction.SWITCH_RESISTANCE):
            self._switch_yata_resistance(fields)
            return
        if action != op(RenJuAction.COMBINE):
            return
        fragment_ids = tuple(range(16_000_278, 16_000_284))
        result = 0
        changes: list[tuple[InventoryItem, bool]] = []
        reward: InventoryItem | None = None
        if all(self._inventory_item_quantity(item_id) >= 1 for item_id in fragment_ids):
            try:
                with self.store.lock:
                    for item_id in fragment_ids:
                        changes.extend(self._consume_inventory_quantity(item_id, 1))
                    reward, _ = self._add_inventory_item(65_000_001, 1)
                    self.store.save()
                result = 1
            except InventoryCapacityError:
                self._send_native_server_message("背包空间不足，无法兑换忍具。", 16)
        else:
            self._send_native_server_message("请先集齐六种八咫镜碎片。", 16)
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        if reward is not None:
            self._send_inventory_add(reward, from_drop=0)
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.RENJU,
                struct.pack("<Bi", op(RenJuAction.COMBINE), result),
            )
        else:
            self.send_text(
                f"{op(ServerOpcode.RENJU)}:{op(RenJuAction.COMBINE)}:{result}"
            )

    def _send_renju_result(self, action: RenJuAction, result: int) -> None:
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.RENJU,
                struct.pack("<Bi", op(action), result),
            )
            return
        self.send_text(f"{op(ServerOpcode.RENJU)}:{op(action)}:{result}")

    def _open_renju(self, fields: list[str]) -> None:
        """Awaken the base Yata Mirror using the materials shown by the client."""
        if len(fields) < 3:
            self._send_renju_result(RenJuAction.KAI_GUANG, 0)
            return
        item_id = self._safe_int(fields[1], 0)
        slot = self._safe_int(fields[2], 0)
        item = self.store.state.inventory.get(slot)
        if (
            slot <= 0
            or item is None
            or item.item_id != item_id
            or item_id != 65_000_001
        ):
            self._send_character_notice("请选择背包中的八咫镜进行开光。")
            self._send_renju_result(RenJuAction.KAI_GUANG, 0)
            return
        requirements = ((16_000_116, 1), (16_000_117, 100))
        if not self._ling_qi_materials_available(requirements):
            self._send_character_notice("开光需要1把开光锤和100颗开光石。")
            self._send_renju_result(RenJuAction.KAI_GUANG, 0)
            return
        with self.store.lock:
            changes = self._consume_ling_qi_materials(requirements)
            item.item_id = 65_000_002
            self.store.save()
        self._send_ling_qi_inventory_changes(changes)
        self._send_inventory_clear(slot, InventoryType.BAG)
        self._send_inventory_add(item, from_drop=0)
        self._send_renju_result(RenJuAction.KAI_GUANG, 1)
        self._send_character_notice("八咫镜开光成功，装备属性已更新。")
        self._send_all_stats()

    def handle_xielunyan(self, read_str: str) -> None:
        """Promote the Sharingan with authored materials, chance, and blessing."""
        fields = self._request_fields(read_str, ClientOpcode.XIELUNYAN_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action != op(CultivationRequestAction.STATUS_OR_TRAIN):
            return
        self._advance_stage_cultivation(
            "写轮眼",
            "XieLunYan",
            GAME_DATA_CATALOG.cultivation_max_stage("XieLunYan"),
            ServerOpcode.XIELUNYAN_ACTION,
        )

    def _send_xielunyan_blessing(self) -> None:
        self._send_cultivation_blessing(
            ServerOpcode.XIELUNYAN_ACTION,
            "写轮眼",
        )

    def _absorb_lunhuiyan_soul(self, source_object_id: int, amount: int) -> int:
        """Credit a fixed authored soul amount and play the source-to-player effect."""
        if self.character.level < 65:
            return 0
        stage = self._cultivation_stage("轮眼", 8)
        requirement = GAME_DATA_CATALOG.cultivation_progress_requirement(
            "LunHuiYan",
            stage,
        )
        current = max(
            0,
            self.store.state.progression.stage_progress.get("轮眼", 0),
        )
        if requirement <= 0 or current >= requirement:
            return 0
        granted = min(max(0, amount), requirement - current)
        if granted <= 0:
            return 0
        current += granted
        with self.store.lock:
            self.store.state.progression.stages.setdefault("轮眼", 1)
            self.store.state.progression.stage_progress["轮眼"] = current
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.LUN_HUI_YAN)}:5:{source_object_id}:"
            f"{self.character.character_id}"
        )
        self._send_progress_cultivation_state(
            ServerOpcode.LUN_HUI_YAN,
            "轮眼",
            "LunHuiYan",
        )
        return granted

    def handle_lun_hui_yan(self, read_str: str) -> None:
        """Handle the original Rinnegan Six Paths stage-up request and response."""
        self._handle_progress_cultivation_request(
            read_str,
            ClientOpcode.LUN_HUI_YAN,
            ServerOpcode.LUN_HUI_YAN,
            "轮眼",
            "LunHuiYan",
        )

    def _threshold_stage_up_success(
        self,
        stage_up: dict[str, Any],
        blessing: int,
        base_probability: int,
    ) -> bool:
        """Apply the original minimum, rising-chance, and guaranteed-luck bands."""
        blessing_min = max(0, self._safe_int(stage_up.get("zhufu_min"), 0))
        blessing_max = max(
            blessing_min,
            self._safe_int(stage_up.get("zhufu_max"), blessing_min),
        )
        if blessing < blessing_min:
            return False
        if blessing >= blessing_max:
            return True
        probability_per_mille = base_probability * 10
        probability_per_mille += (
            (1_000 - probability_per_mille)
            * (blessing - blessing_min)
            // (blessing_max - blessing_min)
        )
        return self.random.randint(1, 1_000) <= probability_per_mille

    def _consume_inventory_quantity(
        self,
        item_id: int,
        quantity: int,
    ) -> list[tuple[InventoryItem, bool]]:
        """Consume a material across bag stacks and return protocol update records."""
        remaining = quantity
        changes: list[tuple[InventoryItem, bool]] = []
        for slot, item in list(self.store.state.inventory.items()):
            if remaining <= 0:
                break
            if slot <= 0 or item.item_id != item_id:
                continue
            consumed = min(item.quantity, remaining)
            item.quantity -= consumed
            remaining -= consumed
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            changes.append((item, removed))
        return changes

    def _xielunyan_current_attributes(self, stage: int) -> dict[str, int]:
        """Interpolate the current eye stage from its saved spirit-item progress."""
        target = self._cultivation_attributes("XieLunYan", stage)
        previous = (
            self._cultivation_attributes("XieLunYan", stage - 1)
            if stage > 1
            else {}
        )
        requirement = GAME_DATA_CATALOG.cultivation_progress_requirement("XieLunYan", stage)
        progress = min(
            requirement,
            max(0, self.store.state.progression.stage_progress.get("写轮眼", 0)),
        )
        if requirement <= 0:
            return target
        names = set(previous) | set(target)
        return {
            name: previous.get(name, 0)
            + (target.get(name, 0) - previous.get(name, 0)) * progress // requirement
            for name in names
        }

    def _rouquan_current_attributes(
        self,
        stage: int,
        state_key: str,
    ) -> dict[str, int]:
        """Sum completed fist stages and grow the current stage independently from zero."""
        completed: dict[str, int] = {}
        for completed_stage in range(1, stage):
            for name, value in self._cultivation_attributes(
                "RouQuan",
                completed_stage,
            ).items():
                completed[name] = completed.get(name, 0) + value
        target = self._cultivation_attributes("RouQuan", stage)
        requirement = GAME_DATA_CATALOG.cultivation_progress_requirement(
            "RouQuan",
            stage,
        )
        progress = min(
            requirement,
            max(0, self.store.state.progression.stage_progress.get(state_key, 0)),
        )
        if requirement <= 0:
            result = dict(completed)
            for name, value in target.items():
                result[name] = result.get(name, 0) + value
        else:
            names = set(completed) | set(target)
            result = {
                name: completed.get(name, 0)
                + target.get(name, 0) * progress // requirement
                for name in names
            }
        return result

    _cultivation_attributes_from_catalog = staticmethod(cultivation_attributes_from_catalog)

    def _send_myth_attribute_result(
        self,
        item: InventoryItem,
        result: ForgeResult,
    ) -> None:
        attributes = "@".join(
            f"{values[0]}&{values[1]}"
            for values in item.myth_attributes
            if len(values) >= 2
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.WASH_MYTH_ATTRIBUTE_RESULT)}:{item.slot}:"
            f"{op(result)}:{attributes}:{item.myth_forge_count}:"
            f"{item.myth_forge_type}:{item.myth_skill_id}:"
            f"{item.myth_skill_level}:{item.myth_wuxing}:"
            f"{item.myth_wuxing_level}"
        )

    def _reset_myth_wuxing(self, item: InventoryItem) -> None:
        material_id = 16_000_189
        if item.myth_forge_count <= 0 or item.myth_wuxing <= 0:
            self._send_system_chat("该装备还没有可重置的神话五行。")
            return
        if self._inventory_item_quantity(material_id) < 1 or self.store.state.money < 5_000_000:
            self._send_system_chat("神话五行重置石或金币不足。")
            return
        candidates = [value for value in range(1, 6) if value != item.myth_wuxing]
        with self.store.lock:
            changes = self._consume_inventory_quantity(material_id, 1)
            self.store.state.money -= 5_000_000
            item.myth_wuxing = self.random.choice(candidates)
            self._finish_forge(item, changes, True)
        self._send_myth_attribute_result(item, ForgeResult.SUCCESS)
        self._send_all_stats()

    def _change_jade_attribute(self, slot: int) -> None:
        """Convert one Gouyu to a different authored attribute family at the same level."""
        item = self.store.state.inventory.get(slot)
        progression = (
            GAME_DATA_CATALOG.get_stone_progression(item.item_id)
            if item is not None and item.slot > 0 and item.item_id // 100_000 == 131
            else None
        )
        if item is None or progression is None or not progression[2]:
            self._send_system_chat("请放入勾玉。")
            return
        level, _, attribute_name = progression
        config = GAME_DATA_CATALOG.get_equipment_system_config("jade").get("change")
        row = config.get(f"level{level}") if isinstance(config, dict) else None
        candidates = [
            item_id
            for item_id in GAME_DATA_CATALOG.jade_items_at_level(level)
            if (candidate := GAME_DATA_CATALOG.get_stone_progression(item_id)) is not None
            and candidate[2] != attribute_name
        ]
        if not isinstance(row, dict) or not candidates:
            self._send_system_chat("该勾玉暂时无法转换属性。")
            return
        money_cost = max(0, self._safe_int(row.get("needMoney"), 0))
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足。")
            return
        target_item_id = self.random.choice(candidates)
        if item.quantity > 1 and not self._has_inventory_capacity([(target_item_id, 1)]):
            self._send_system_chat("背包已满，无法转换勾玉。")
            return
        old_item_id = item.item_id
        with self.store.lock:
            self.store.state.money -= money_cost
            succeeded = self._roll_forge(self._safe_int(row.get("prob"), 0))
            created_result = None
            if succeeded and item.quantity == 1:
                item.item_id = target_item_id
            elif succeeded:
                item.quantity -= 1
                created_result = self._add_inventory_item(
                    target_item_id,
                    1,
                    can_trade=item.can_trade,
                )
            self.store.save()
        self._send_stats({StatType.MONEY: self.store.state.money})
        if succeeded and item.quantity == 1 and item.item_id == target_item_id:
            self._send_inventory_clear(slot, InventoryType.BAG)
            self._send_inventory_add(item, from_drop=0)
        elif succeeded:
            self._send_inventory_update(item, from_drop=0)
            if created_result is not None:
                changed, created = created_result
                if created:
                    self._send_inventory_add(changed, from_drop=0)
                else:
                    self._send_inventory_update(changed, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.STONE_MERGE_RESPONSE)}:{1 if succeeded else 0}:"
            f"{target_item_id if succeeded else 0}:{level}:{0 if succeeded else 1}:"
            f"{old_item_id}:{level}:0:{old_item_id}:{level}"
        )

    def _special_stage_up(self, slot: int) -> None:
        """Advance one jade chain through EquipSystem.special.stageup."""
        item = self.store.state.inventory.get(slot)
        definition = (
            GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            if item is not None
            else None
        )
        if (
            item is None
            or definition is None
            or definition.type_name != "EquipS1"
            or item.item_id // 10_000 != 120
        ):
            self._send_system_chat("请放入玉链。")
            return
        next_stage = definition.stage + 1
        equip_system = GAME_DATA_CATALOG.get_cultivation_config("EquipSystem")
        special = equip_system.get("special") if isinstance(equip_system, dict) else {}
        stageup = special.get("stageup") if isinstance(special, dict) else {}
        config = stageup.get(f"stage{next_stage}") if isinstance(stageup, dict) else None
        next_definition = GAME_DATA_CATALOG.get_equipment_definition(
            definition.next_item_id
        )
        if not isinstance(config, dict) or next_definition is None:
            self._send_system_chat("该玉链已达到最高阶。")
            return
        money_cost = max(0, self._safe_int(config.get("needMoney"), 0))
        if self.store.state.money < money_cost:
            self._send_system_chat("金币不足。")
            return
        with self.store.lock:
            self.store.state.money -= money_cost
            succeeded = self._roll_forge(self._safe_int(config.get("prob"), 0))
            if succeeded:
                item.item_id = next_definition.item_id
                item.base_attr_type = next_definition.base_attr_type
                item.base_attr_value = next_definition.base_attr_value
                item.max_endure = next_definition.max_endure
                item.endure = next_definition.max_endure
                item.plus_attributes = [
                    [int(attribute_type), int(value)]
                    for attribute_type, value in next_definition.additional_attributes
                ]
            self.store.save()
        self._send_stats({StatType.MONEY: self.store.state.money})
        inventory_type = InventoryType.EQUIPPED if slot < 0 else InventoryType.BAG
        self._send_inventory_clear(slot, inventory_type)
        self._send_inventory_add(item, from_drop=0)
        self._send_all_stats()
        self._send_system_chat(
            "玉链进阶成功。" if succeeded else "玉链进阶失败，原玉链保留。"
        )

    def _plus_stage_config(self, definition: EquipmentDefinition) -> dict[str, Any]:
        """`plus.stage<阶>.<部位>` —— 这一件装备**能出**的附加属性候选表。"""
        plus_root = GAME_DATA_CATALOG.get_equipment_system_config("plus")
        stage_root = plus_root.get(f"stage{definition.stage}")
        type_root = stage_root.get(definition.type_name) if isinstance(stage_root, dict) else None
        return type_root if isinstance(type_root, dict) else {}

    def _pick_plus_types(
        self,
        definition: EquipmentDefinition,
        count: int,
    ) -> list[dict[str, Any]]:
        """从候选表里抽 `count` 条 —— **可重复**（同一条能被抽中多次）。

        ⚠️ 2026-10-09 改（紫装池子，Nya V2.6 参考）。原实现是 `random.sample` 的
        **不重复**抽取，且 `count >= 池子` 时直接返回**整池** —— 紫装要 6 条、部位池只有
        3~4 条，于是"随机抽"退化成"整池冻结"，「洗附加属性」永远换不了类型（§3.19.5）。
        参考口径：**部位池内逐条独立抽、允许重复**（紫 6 条可全同）—— 参考的真实存档里
        4 阶 22 件有 14 件带重复类型（例：六条全是 `atk`）。值仍按各自类型区间独立掷。
        """
        candidates = [value for _, value in sorted(self._plus_stage_config(definition).items())
                      if isinstance(value, dict)]
        if count <= 0 or not candidates:
            return []
        return [self.random.choice(candidates) for _ in range(count)]

    def _roll_plus_value(self, config: dict[str, Any]) -> int:
        """按候选条目**自己的**区间掷一个数值。"""
        value_from = self._safe_int(config.get("valueFrom"), 1)
        value_to = max(value_from, self._safe_int(config.get("valueTo"), value_from))
        return self.random.randint(value_from, value_to)

    def _generate_plus_attributes(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition,
        requested_count: int,
    ) -> list[list[int]]:
        """重掷一组附加属性：**类型随机（可重复）+ 数值随机**；无部位候选时走整 stage 兜底。"""
        attributes: list[list[int]] = []
        for config in (self._定值部位逐条(definition) or self._pick_plus_types(definition, requested_count) or self._整阶兜底(definition, requested_count)):
            attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(str(config.get("type") or "").lower())
            if attribute is None:
                continue
            attributes.append([int(attribute), self._roll_plus_value(config)])
        return attributes

    def _wash_plus_values(self, item: InventoryItem, definition: EquipmentDefinition) -> list[list[int]]:
        """只重掷**数值**，类型一律照旧（洗附加数值）。

        判据是 `plus.washvalue` 的 **`rateInc / rateDes / rateSame`（50 / 35 / 15）**——
        这三个键导出来**一直没人用过**（`grep rateInc/rateDes/rateSame` 全项目零命中），
        原实现是写死的 `randrange(100) < 70`。逐条**独立**掷：

          rateInc  上升 → 在 (旧值, 上限] 里重掷
          rateDes  下降 → 在 [下限, 旧值) 里重掷
          rateSame 不变 → 原样

        已经到满值的**不再变** —— 客户端说明原话：「达到满属性后再次重置将不会改变」。
        """
        type_root = self._plus_stage_config(definition)
        按类型: dict[int, dict[str, Any]] = {}
        for _, 条目 in sorted(type_root.items()):
            if isinstance(条目, dict):
                属性 = EQUIPMENT_ATTRIBUTE_BY_NAME.get(str(条目.get("type") or "").lower())
                if 属性 is not None:
                    按类型[int(属性)] = 条目
        wash = GAME_DATA_CATALOG.get_equipment_system_config("plus").get("washvalue") or {}
        上升率 = max(0, self._safe_int(wash.get("rateInc"), 0))
        下降率 = max(0, self._safe_int(wash.get("rateDes"), 0))
        不变率 = max(0, self._safe_int(wash.get("rateSame"), 0))
        总率 = max(1, 上升率 + 下降率 + 不变率)
        结果: list[list[int]] = []
        for 条 in item.plus_attributes:
            属性 = int(条[0])
            旧值 = int(条[1])
            配置 = 按类型.get(属性)
            if not 配置:
                # 表里没有这个类型（特殊来源加的）→ **原样留着**，别把它洗没了
                结果.append([属性, 旧值])
                continue
            下限 = max(0, self._safe_int(配置.get("valueFrom"), 1))
            上限 = max(下限, self._safe_int(配置.get("valueTo"), 下限))
            if 旧值 >= 上限:
                结果.append([属性, 旧值])
                continue
            掷 = self.random.randrange(总率)
            if 掷 < 上升率:
                新值 = self.random.randint(min(旧值 + 1, 上限), 上限)
            elif 掷 < 上升率 + 下降率:
                新值 = self.random.randint(下限, max(下限, 旧值 - 1))
            else:
                新值 = 旧值
            结果.append([属性, 新值])
        return 结果

    def _wash_special_attribute(self, item: InventoryItem, is_transform_card: bool) -> None:
        stone_id = 16_000_181
        gold_cost = 1_000_000
        with self.store.lock:
            if self._inventory_item_quantity(stone_id) < 1:
                self._send_system_chat("特性洗练石不足。")
                return
            if self.store.state.money < gold_cost:
                self._send_system_chat("金币不足，需要1000000金币。")
                return
            changes = self._consume_inventory_quantity(stone_id, 1)
            self.store.state.money -= gold_cost
            percent_candidates = [
                int(EquipmentAttribute.MAX_HP), int(EquipmentAttribute.MAX_MP),
                int(EquipmentAttribute.ATTACK), int(EquipmentAttribute.DEFENCE),
                int(EquipmentAttribute.CRITICAL), int(EquipmentAttribute.EVASION),
                int(EquipmentAttribute.ATTACK_SPEED), int(EquipmentAttribute.WALK_SPEED),
                int(EquipmentAttribute.ATTACK_RATE),
            ]
            fixed_candidates = [
                int(EquipmentAttribute.MAX_HP), int(EquipmentAttribute.MAX_MP),
                int(EquipmentAttribute.ATTACK), int(EquipmentAttribute.DEFENCE),
                int(EquipmentAttribute.CRITICAL), int(EquipmentAttribute.EVASION),
            ]
            used_types: set[int] = set()
            attributes: list[list[int]] = []
            for _ in range(4 if is_transform_card else 3):
                remaining = [value for value in percent_candidates if value not in used_types] or percent_candidates
                attribute_type = self.random.choice(remaining)
                used_types.add(attribute_type)
                attributes.append([attribute_type, self.random.randint(1, 5)])
            stage = max(1, int(getattr(item, "stage", 1) or 1))
            for _ in range(3):
                remaining = [value for value in fixed_candidates if value not in used_types] or fixed_candidates
                attribute_type = self.random.choice(remaining)
                used_types.add(attribute_type)
                base_value = 100 + stage * 50
                attributes.append([
                    attribute_type,
                    self.random.randint(base_value, base_value + stage * 100),
                ])
            extra = (
                len(attributes),
                self.random.randint(1, 3),
                1 if self.random.randrange(100) < 15 else 0,
            )
            self.pending_special_attributes[item.slot] = [list(row) for row in attributes]
            self.pending_special_extra[item.slot] = extra
            self._finish_forge(item, changes, False)
        encoded = "@".join(f"{row[0]}&{row[1]}" for row in attributes) or "-"
        self.send_text(
            f"{op(ServerOpcode.WASH_SPECIAL_ATTR_RESULT)}:{item.slot}:"
            f"{op(ForgeResult.SUCCESS)}:{encoded}:{extra[0]}:{extra[1]}:{extra[2]}"
        )

    def _select_special_attribute(self, item: InventoryItem, accepted: bool) -> None:
        preview = self.pending_special_attributes.pop(item.slot, None)
        extra = self.pending_special_extra.pop(item.slot, None)
        if not accepted or preview is None or extra is None:
            return
        with self.store.lock:
            item.special_attributes = [list(row) for row in preview]
            item.special_level, item.special_effect_type, item.afterimage_flag = extra
            self._finish_forge(item, [], True)

    def _roll_tale_attribute(self, item: InventoryItem) -> None:
        """Roll one original orange legendary core attribute from EquipSystem.taleAttributes."""
        rows = GAME_DATA_CATALOG.get_equipment_system_config("taleAttributes")
        candidates = [row for row in rows.values() if isinstance(row, dict)]
        if not candidates:
            return
        selected = self.random.choice(candidates)
        attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(
            str(selected.get("type") or "").lower()
        )
        if attribute is None:
            return
        value_from = self._safe_int(selected.get("valueFrom"), 1)
        value_to = max(value_from, self._safe_int(selected.get("valueTo"), value_from))
        item.tale_attr_type = op(attribute)
        if attribute in {
            EquipmentAttribute.ATTACK_RATE,
            EquipmentAttribute.DAMAGE_REFLECT,
            EquipmentAttribute.DAMAGE_REDUCE,
            EquipmentAttribute.IGNORE_DEFENCE,
        }:
            item.tale_attr_value = self.random.randint(1, 5)
        else:
            item.tale_attr_value = self.random.randint(value_from, value_to)

    def _quick_sale_category(
        self,
        item: InventoryItem,
        definition: EquipmentDefinition | None,
        sell_targets: int,
    ) -> int:
        """Bucket one bag instance against the `QuickSaleWindow.as:18-22` bitmap; 0 = never sold."""
        if item.slot <= 0:
            return 0
        if sell_targets & 2 and self._inventory_item_section(item) == "JiNengCanJuan":
            return 0 if self._is_ultimate_skill_fragment(item.item_id) else 2
        if (
            sell_targets & 4
            and definition is not None
            and definition.type_name == "EquipS1"
            and item.item_id // 10_000 == 120
        ):
            return 4
        if sell_targets & 1 and self._is_normal_quick_sale_equipment(item, definition):
            return 1
        return 0

    def _resolve_talk_npc(self, read_str: str) -> NpcState | None:
        """Resolve object/template IDs while retaining the active NPC for continue packets."""
        fields = read_str.split(":") if read_str else []
        if False and fields and fields[0].isdigit():	# 2026-10-04 修:bridge text 的 read_str 不带 opcode 前缀(是"参数:时间戳"),原剥首段把 object_id 当 opcode 吃掉——54 文道真 bug,行号税由 校对服务端引用.py 验证
            fields = fields[1:]
        if fields and fields[-1].isdigit() and len(fields[-1]) >= 10:
            fields = fields[:-1]
        for field in fields:
            candidate = self._safe_int(field, -1)
            if candidate in self.npcs:
                return self.npcs[candidate]
        for field in fields:
            candidate = self._safe_int(field, -1)
            match = next((npc for npc in self.npcs.values() if npc.template_id == candidate), None)
            if match is not None:
                return match
        if self.active_npc_object_id in self.npcs:
            return self.npcs[self.active_npc_object_id]
        return min(
            self.npcs.values(),
            key=lambda npc: (npc.x - self.x) ** 2 + (npc.y - self.y) ** 2,
            default=None,
        )

    def _ring_definition_candidates(self) -> tuple[OriginalQuestDefinition, ...]:
        """Return the nearest five authored level bands suitable for rotation."""
        candidates = [
            definition
            for quest_id in range(8003, 8023)
            if (definition := GAME_DATA_CATALOG.get_quest_definition(quest_id))
            is not None
            and self.character.level >= definition.min_level
        ]
        candidates.sort(key=lambda definition: (definition.min_level, definition.quest_id))
        return tuple(candidates[-5:])

    def _choose_ring_definition(
        self,
        *,
        previous_quest_id: int = 0,
    ) -> OriginalQuestDefinition | None:
        """Choose a non-repeating target without colliding with the other ring."""
        candidates = self._ring_definition_candidates()
        if not candidates:
            return None
        occupied = {
            quest_id
            for quest_id, mode in self.store.state.ring_quest_modes.items()
            if mode in {"daily", "weekly"}
        }
        available = [
            definition
            for definition in candidates
            if definition.quest_id not in occupied
            and definition.quest_id != previous_quest_id
        ]
        if not available:
            available = [
                definition
                for definition in candidates
                if definition.quest_id not in occupied
            ]
        return self.random.choice(available) if available else None

    def _active_ring_template_id(self, mode: str | None = None) -> int:
        """Return one active objective template, optionally scoped by ring type."""
        return next(
            (
                quest_id
                for quest_id, progress in self.store.state.original_quests.items()
                if 8003 <= quest_id <= 8022
                and (mode is None or self._ring_mode_for_quest_id(quest_id) == mode)
                and QuestState(progress.state)
                in (QuestState.ACTIVE, QuestState.READY_TO_COMPLETE)
            ),
            0,
        )

    def _spend_ring_currency(self, amount: int) -> bool:
        """Spend one native ring-task fee from bound cash first, then cash."""
        if self.store.state.coupon_money >= amount:
            self.store.state.coupon_money -= amount
            self._send_stats({StatType.CASH_BIND: self.store.state.coupon_money})
            return True
        if self.store.state.cash_money >= amount:
            self.store.state.cash_money -= amount
            self.handle_cash_money("")
            return True
        self._send_native_server_message("点券或元宝不足。", 16)
        return False

    def _consume_ring_adjust_material(self) -> list[tuple[InventoryItem, bool]] | None:
        """Take the single QuestLoop scroll the native EnlargeWindow asks for."""
        if self._inventory_item_quantity(RING_ADJUST_ITEM_ID) < RING_ADJUST_ITEM_COUNT:
            self._send_native_server_message(
                "改变任务需要在背包中有1个乾坤密卷。",
                16,
            )
            return None
        return self._consume_inventory_quantity(
            RING_ADJUST_ITEM_ID,
            RING_ADJUST_ITEM_COUNT,
        )

    def _send_inventory_changes(
        self,
        changes: list[tuple[InventoryItem, bool]],
    ) -> None:
        """Broadcast consumed stacks exactly once after the store lock is released."""
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)

    def _send_npc_dialog(
        self,
        message: str,
        npc_template_id: int,
        menu: str = "-",
        selection: str = "-",
        player_text: str = "-",
    ) -> None:
        """Show plain text through NPCTalkProcessor.handleNPCTalkExPacket."""
        safe_message = message.replace(":", "：")
        safe_player_text = player_text.replace(":", "：")
        self.send_text(
            f"{op(ServerOpcode.NPC_TALK_EX)}:{npc_template_id}:"
            f"{safe_message}:{safe_player_text}:{menu}:{selection}:-:-"
        )

    @staticmethod
    def _strip_timestamp(read_str: str) -> str:
        """Remove the timestamp suffix without splitting JSON payloads on inner colons."""
        payload, separator, timestamp = read_str.rpartition(":")
        if separator and timestamp.isdigit() and len(timestamp) >= 10:
            return payload
        return read_str

    _safe_int = staticmethod(safe_int)

    def send_json(self, payload: dict[str, Any]) -> None:
        """Send a JSON-shaped server packet through the Flash XOR and AMF3 wrapper."""
        normalized = {
            key: int(value) if isinstance(value, IntEnum) else value
            for key, value in payload.items()
        }
        if self.wire_mode == "original":
            if self._send_original_json(normalized):
                return
            _trace_packet("send-original-json-unhandled", repr(normalized)[:240])
            return
        self.send_raw(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")))

    def _send_original_json(self, payload: dict[str, Any]) -> bool:
        """Serialize object-shaped responses used by the unpacked client."""
        opcode = self._safe_int(payload.get("jylx"), -1)
        if opcode == op(ServerOpcode.WORLD_BOSS):
            action = self._safe_int(payload.get("action"), 0)
            data = {
                key: value
                for key, value in payload.items()
                if key not in {"jylx", "action"}
            }
            self.send_original_packet(
                ServerOpcode.WORLD_BOSS,
                struct.pack("<B", action & 0xFF)
                + build_original_object_buffer(data),
            )
            return True
        if opcode == op(ServerOpcode.BIGUAN_INFO):
            self.send_original_packet(
                ServerOpcode.BIGUAN_INFO,
                struct.pack(
                    "<iiii",
                    self._safe_int(payload.get("seconds"), 0),
                    self._safe_int(payload.get("expGain"), 0),
                    self._safe_int(payload.get("zqGain"), 0),
                    self._safe_int(payload.get("problem"), 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.WANG_LIST):
            rows: list[dict[str, Any]] = []
            for raw_row in str(payload.get("wanglist", "")).split("||"):
                if not raw_row:
                    continue
                try:
                    row = json.loads(raw_row)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if isinstance(row, dict):
                    rows.append(row)
            body = bytearray(struct.pack("<i", len(rows)))
            for index, row in enumerate(rows):
                body.extend(
                    struct.pack(
                        "<iiiBi",
                        self._safe_int(row.get("index"), index),
                        self._safe_int(row.get("mobId"), 0),
                        self._safe_int(row.get("mapId"), 0),
                        1 if bool(row.get("alive")) else 0,
                        self._safe_int(row.get("nextTime"), 0),
                    )
                )
            self.send_original_packet(ServerOpcode.WANG_LIST, bytes(body))
            return True
        if opcode >= 0:
            data = {key: value for key, value in payload.items() if key != "jylx"}
            try:
                body = build_original_object_buffer(data)
            except (TypeError, ValueError):
                return False
            self.send_original_packet(opcode, body)
            return True
        return False

    def _original_paihang_payload(self, raw_row: str) -> bytes:
        values = raw_row.split("&")
        values.extend(["0"] * (5 - len(values)))
        return b"".join(
            (
                struct.pack(
                    "<ii",
                    self._safe_int(values[0], 0),
                    self._safe_int(values[1], 0),
                ),
                self._original_utf(values[2]),
                struct.pack(
                    "<dd",
                    float(self._safe_int(values[3], 0)),
                    float(self._safe_int(values[4], 0)),
                ),
            )
        )

    def _original_map_flag_payload(self, raw_row: str) -> bytes:
        values = raw_row.split("&")
        values.extend(["0"] * (12 - len(values)))
        return b"".join(
            (
                struct.pack(
                    "<iiiii",
                    self._safe_int(values[0], 0),
                    self._safe_int(values[1], 0),
                    self._safe_int(values[2], 0),
                    self._safe_int(values[3], 0),
                    self._safe_int(values[4], 0),
                ),
                self._original_utf(values[5]),
                struct.pack(
                    "<iiiii",
                    self._safe_int(values[6], 0),
                    self._safe_int(values[7], 0),
                    self._safe_int(values[8], 0),
                    self._safe_int(values[9], 0),
                    self._safe_int(values[10], 0),
                ),
                self._original_utf(values[11]),
            )
        )

    def send_text(self, payload: str) -> None:
        """Send a colon-delimited server packet through the Flash XOR and AMF3 wrapper."""
        normalized = payload.translate(SIMPLIFIED_TRANSLATION)
        if self.wire_mode == "original":
            if self._send_original_text(normalized):
                return
            _trace_packet("send-original-unhandled", normalized[:200])
            return
        self.send_raw(normalized)

    def _send_original_core_text(self, opcode: int, fields: list[str]) -> bool:
        """Encode core combat, pet, quest, and channel responses for native clients."""
        if opcode == op(ServerOpcode.SERVERMESSAGE) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.SERVERMESSAGE,
                struct.pack("<B", self._safe_int(fields[1], 0) & 0xFF)
                + self._original_utf(":".join(fields[2:])),
            )
            return True
        if opcode == op(ServerOpcode.MONEY_SELL) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            if action == 0 and len(fields) >= 8:
                rows = [
                    row.split("&")
                    for row in fields[7].split("@")
                    if row and row != "-"
                ]
                body = bytearray(
                    struct.pack(
                        "<Bi?iiii",
                        action,
                        self._safe_int(fields[2], 0),
                        fields[3].lower() in {"1", "true"},
                        self._safe_int(fields[4], 0),
                        self._safe_int(fields[5], 0),
                        self._safe_int(fields[6], 0),
                        len(rows),
                    )
                )
                for values in rows:
                    values.extend(["0"] * (3 - len(values)))
                    body.extend(
                        struct.pack(
                            "<iii",
                            *(self._safe_int(value, 0) for value in values[:3]),
                        )
                    )
                self.send_original_packet(ServerOpcode.MONEY_SELL, bytes(body))
                return True
            if action == 1 and len(fields) >= 6:
                self.send_original_packet(
                    ServerOpcode.MONEY_SELL,
                    struct.pack(
                        "<B?ii?",
                        action,
                        fields[2].lower() in {"1", "true"},
                        self._safe_int(fields[3], 0),
                        self._safe_int(fields[4], 0),
                        fields[5].lower() in {"1", "true"},
                    ),
                )
                return True
            return False
        if opcode == op(ServerOpcode.LIANZHAN) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            if action == 1 and len(fields) >= 3:
                self.send_original_packet(
                    ServerOpcode.LIANZHAN,
                    struct.pack(
                        "<Bh",
                        action,
                        max(0, min(32767, self._safe_int(fields[2], 0))),
                    ),
                )
                return True
            if action == 2 and len(fields) >= 7:
                self.send_original_packet(
                    ServerOpcode.LIANZHAN,
                    struct.pack(
                        "<Bhhiii",
                        action,
                        max(0, min(8, self._safe_int(fields[2], 0))),
                        max(0, min(32767, self._safe_int(fields[3], 0))),
                        self._safe_int(fields[4], 0),
                        self._safe_int(fields[5], 0),
                        self._safe_int(fields[6], 0),
                    ),
                )
                return True
            return False
        if opcode == op(ServerOpcode.OPEN_PVP_ACTION) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            if action == 7 and len(fields) >= 4:
                item_ids = [
                    self._safe_int(value, 0)
                    for value in fields[3].split("@")
                    if value and value != "-"
                ]
                body = bytearray(
                    struct.pack(
                        "<Bii",
                        action,
                        self._safe_int(fields[2], 0),
                        len(item_ids),
                    )
                )
                for item_id in item_ids:
                    body.extend(struct.pack("<i", item_id))
                self.send_original_packet(ServerOpcode.OPEN_PVP_ACTION, bytes(body))
                return True
        if opcode == op(ServerOpcode.CONFIRM_SHOP_TRANSACTION) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.CONFIRM_SHOP_TRANSACTION,
                struct.pack(
                    "<b",
                    self._safe_int(fields[1], op(ShopConfirmCode.SHOP_ERROR)),
                ),
            )
            return True
        if opcode == op(ServerOpcode.CHANGE_CHANNEL) and len(fields) >= 6:
            try:
                address = socket.inet_aton(fields[1])
            except OSError:
                address = socket.inet_aton(self.lan_ip)
            body = address + struct.pack(
                "<Hiii",
                self._safe_int(fields[2], SERVER_PORT) & 0xFFFF,
                self._safe_int(fields[3], self.line_id),
                self._safe_int(fields[4], int(time.time())),
                self._safe_int(fields[5], 0),
            )
            self.send_original_packet(ServerOpcode.CHANGE_CHANNEL, body)
            return True
        if opcode == op(ServerOpcode.MOB_ATTACK) and len(fields) >= 13:
            rows = [row for row in fields[12].split("@") if row and row != "-"]
            damage_count = max(0, min(self._safe_int(fields[5], 1), 16))
            body = bytearray(
                struct.pack(
                    "<BidiBB?BiBb",
                    self._safe_int(fields[1], 1) & 0xFF,
                    self._safe_int(fields[2], self.character.character_id),
                    float(fields[3]),
                    self._safe_int(fields[4], self.character.level),
                    damage_count,
                    len(rows),
                    fields[7].lower() in {"1", "true"},
                    self._safe_int(fields[8], 1) & 0xFF,
                    self._safe_int(fields[9], 0),
                    self._safe_int(fields[10], 0) & 0xFF,
                    self._safe_int(fields[11], 0),
                )
            )
            for row in rows:
                target, _, remainder = row.partition("&")
                alive, _, raw_hits = remainder.partition("&")
                hits = [value for value in raw_hits.split("*") if value]
                body.extend(
                    struct.pack(
                        "<i?",
                        self._safe_int(target, 0),
                        alive.lower() in {"1", "true"},
                    )
                )
                for index in range(damage_count):
                    body.extend(
                        struct.pack(
                            "<iB",
                            self._safe_int(hits[index * 2], 0)
                            if index * 2 < len(hits)
                            else 0,
                            self._safe_int(hits[index * 2 + 1], 0) & 0xFF
                            if index * 2 + 1 < len(hits)
                            else 0,
                        )
                    )
            self.send_original_packet(ServerOpcode.MOB_ATTACK, bytes(body))
            return True
        if opcode == op(ServerOpcode.DAMAGE_PLAYER) and len(fields) >= 9:
            self.send_original_packet(
                ServerOpcode.DAMAGE_PLAYER,
                struct.pack(
                    "<ii?iiibi",
                    self._safe_int(fields[1], self.character.character_id),
                    self._safe_int(fields[2], 0),
                    fields[3].lower() in {"1", "true"},
                    self._safe_int(fields[4], 0),
                    self._safe_int(fields[5], 0),
                    self._safe_int(fields[6], 0),
                    self._safe_int(fields[7], 0),
                    self._safe_int(fields[8], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.PLAYER_DAMAGE_PLAYER) and len(fields) >= 9:
            self.send_original_packet(
                ServerOpcode.PLAYER_DAMAGE_PLAYER,
                struct.pack(
                    "<6i?b",
                    self._safe_int(fields[8], 0),
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                    self._safe_int(fields[5], 0),
                    fields[6].lower() in {"1", "true"},
                    self._safe_int(fields[7], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.DAMAGE_MONSTER) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.DAMAGE_MONSTER,
                struct.pack("<ii", self._safe_int(fields[1], 0), self._safe_int(fields[2], 0)),
            )
            return True
        if opcode == op(ServerOpcode.APPLY_MONSTER_STATUS) and len(fields) >= 4:
            rows = [
                row.split("&")
                for row in fields[2].split("@")
                if row and row != "-"
            ]
            body = bytearray(
                struct.pack("<iH", self._safe_int(fields[1], 0), len(rows))
            )
            for values in rows:
                values.extend(["0"] * max(0, 5 - len(values)))
                try:
                    buff_value = float(values[1])
                except ValueError:
                    buff_value = 0.0
                body.extend(
                    struct.pack(
                        "<Bdiii",
                        self._safe_int(values[0], 0) & 0xFF,
                        buff_value,
                        self._safe_int(values[2], 0),
                        self._safe_int(values[3], 0),
                        self._safe_int(values[4], 0),
                    )
                )
            body.extend(
                struct.pack(
                    "<h",
                    max(-0x8000, min(0x7FFF, self._safe_int(fields[3], 0))),
                )
            )
            self.send_original_packet(ServerOpcode.APPLY_MONSTER_STATUS, bytes(body))
            return True
        if opcode == op(ServerOpcode.CANCEL_MONSTER_STATUS) and len(fields) >= 3:
            values = [
                self._safe_int(value, 0) & 0xFF
                for value in fields[2].split("@")
                if value and value != "-"
            ]
            self.send_original_packet(
                ServerOpcode.CANCEL_MONSTER_STATUS,
                struct.pack("<iH", self._safe_int(fields[1], 0), len(values))
                + bytes(values),
            )
            return True
        if opcode == op(ServerOpcode.SHOW_MONSTER_HP) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.SHOW_MONSTER_HP,
                struct.pack(
                    "<iB",
                    self._safe_int(fields[1], 0),
                    max(0, min(100, self._safe_int(fields[2], 0))),
                ),
            )
            return True
        if opcode == op(ServerOpcode.PET_ACTION) and len(fields) >= 2:
            return self._send_original_pet_text(fields)
        if opcode == op(ServerOpcode.QUEST_INFO_UPDATE) and len(fields) >= 2:
            return self._send_original_quest_text(fields)
        if opcode == op(ServerOpcode.SPIRIT_ACTION) and len(fields) >= 2:
            return self._send_original_spirit_text(fields)
        if opcode == op(ServerOpcode.LOCAL_PK_ACTION) and len(fields) >= 2:
            return self._send_original_local_pk_text(fields)
        if opcode == op(ServerOpcode.MUYE_BATTLE) and len(fields) >= 2:
            return self._send_original_muye_battle_text(fields)
        if self._send_original_war_3v3_text(opcode, fields):
            return True
        if opcode == op(ServerOpcode.WAR_PANEL_ACTION) and len(fields) >= 2:
            return self._send_original_war_panel_text(fields)
        if opcode == op(ServerOpcode.WAR_WORLDCUP) and len(fields) >= 2:
            return self._send_original_war_worldcup_text(fields)
        if self._send_original_common_text(opcode, fields):
            return True
        if self._send_original_equipment_text(opcode, fields):
            return True
        if self._send_original_feature_text(opcode, fields):
            return True
        return False

    def _send_original_common_text(self, opcode: int, fields: list[str]) -> bool:
        """Encode shared UI and combat feedback used across existing gameplay."""
        if opcode == op(ServerOpcode.CHANGE_NAMES) and len(fields) >= 3:
            result = self._safe_int(fields[1], 1) & 0xFF
            body = bytearray(struct.pack("<B", result))
            body.extend(self._original_utf(fields[2]))
            if result in {10, 12}:
                history = [
                    value
                    for value in (fields[3].split("@") if len(fields) > 3 else [])
                    if value and value != "-"
                ]
                body.extend(struct.pack("<H", len(history)))
                for value in history:
                    body.extend(self._original_utf(value))
            self.send_original_packet(ServerOpcode.CHANGE_NAMES, bytes(body))
            return True
        if opcode == op(ServerOpcode.SERVERLIST) and len(fields) >= 4:
            server_id = self._safe_int(fields[1], 1) & 0xFF
            rows = [] if fields[3] == "-" else fields[3].split("@")
            body = bytearray(struct.pack("<B", server_id))
            body.extend(self._original_utf(fields[2]))
            body.extend(struct.pack("<B", 0))
            body.extend(self._original_utf(""))
            body.extend(struct.pack("<B", len(rows) & 0xFF))
            for row in rows:
                values = row.split("&")
                values.extend(["0", "0", "0"])
                body.extend(self._original_utf(values[0]))
                body.extend(
                    struct.pack(
                        "<iBH",
                        self._safe_int(values[1], 0),
                        server_id,
                        self._safe_int(values[2], 0) & 0xFFFF,
                    )
                )
            self.send_original_packet(ServerOpcode.SERVERLIST, bytes(body))
            self.send_original_packet(ServerOpcode.SERVERLIST, b"\xff")
            return True
        if opcode == op(ServerOpcode.WARP_TO_MAP) and len(fields) >= 9:
            self.send_original_packet(
                ServerOpcode.WARP_TO_MAP,
                struct.pack(
                    "<iiB3HII",
                    self._safe_int(fields[1], 1),
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0) & 0xFF,
                    self._safe_int(fields[4], 0) & 0xFFFF,
                    self._safe_int(fields[5], 0) & 0xFFFF,
                    self._safe_int(fields[6], 0) & 0xFFFF,
                    self._safe_int(fields[8], 0) & 0xFFFFFFFF,
                    self._safe_int(fields[7], 0) & 0xFFFFFFFF,
                ),
            )
            return True
        if opcode == op(ServerOpcode.KILL_MONSTER) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.KILL_MONSTER,
                struct.pack("<iB", self._safe_int(fields[1], 0), self._safe_int(fields[2], 0) & 0xFF),
            )
            return True
        if opcode == op(ServerOpcode.DROP_ITEM_FROM_MAPOBJECT) and len(fields) >= 13:
            self.send_original_packet(
                ServerOpcode.DROP_ITEM_FROM_MAPOBJECT,
                struct.pack(
                    "<i?i?bi4hbi",
                    self._safe_int(fields[1], 0),
                    fields[2].lower() in {"1", "true"},
                    self._safe_int(fields[3], 0),
                    fields[4].lower() in {"1", "true"},
                    self._safe_int(fields[5], 0),
                    self._safe_int(fields[6], 0),
                    *(self._safe_int(value, 0) for value in fields[7:11]),
                    self._safe_int(fields[11], 0),
                    self._safe_int(fields[12], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.REMOVE_DROP_ITEM_OWNER) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.REMOVE_DROP_ITEM_OWNER,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        if opcode == op(ServerOpcode.REMOVE_ITEM_FROM_MAP) and len(fields) >= 4:
            animation = self._safe_int(fields[1], 0)
            pet = len(fields) > 3 and fields[3].lower() in {"1", "true"}
            body = bytearray(
                struct.pack("<Bi?", animation & 0xFF, self._safe_int(fields[2], 0), pet)
            )
            if animation >= 2:
                body.extend(struct.pack("<d", float(self._safe_int(fields[4], 0)) if len(fields) > 4 else 0.0))
                if pet:
                    body.extend(struct.pack("<B", self._safe_int(fields[5], 0) & 0xFF if len(fields) > 5 else 0))
            self.send_original_packet(ServerOpcode.REMOVE_ITEM_FROM_MAP, bytes(body))
            return True
        if opcode == op(ServerOpcode.MOB_SKILL) and len(fields) >= 11:
            mobs = [] if fields[9] == "-" else fields[9].split("@")
            summons = [] if fields[10] == "-" else fields[10].split("@")
            body = bytearray(
                struct.pack(
                    "<i3b4i",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                    *(self._safe_int(value, 0) for value in fields[5:9]),
                )
            )
            for rows in (mobs, summons):
                body.extend(struct.pack("<i", len(rows)))
                for value in rows:
                    body.extend(struct.pack("<i", self._safe_int(value, 0)))
            self.send_original_packet(ServerOpcode.MOB_SKILL, bytes(body))
            return True
        if opcode == op(ServerOpcode.AUTO_CONSUME) and len(fields) >= 4:
            self.send_original_packet(
                ServerOpcode.AUTO_CONSUME,
                struct.pack("<3i", *(self._safe_int(value, 0) for value in fields[1:4])),
            )
            return True
        if opcode == op(ServerOpcode.ATTRIBUTE_ITEM_EFFECT) and len(fields) >= 4:
            self.send_original_packet(
                ServerOpcode.ATTRIBUTE_ITEM_EFFECT,
                struct.pack("<3i", *(self._safe_int(value, 0) for value in fields[1:4])),
            )
            return True
        if opcode == op(ServerOpcode.DOUBLE_REWARD) and len(fields) >= 6:
            self.send_original_packet(
                ServerOpcode.DOUBLE_REWARD,
                struct.pack(
                    "<bbi2i",
                    max(-128, min(127, self._safe_int(fields[1], 0))),
                    max(-128, min(127, self._safe_int(fields[2], 0))),
                    *(self._safe_int(value, 0) for value in fields[3:6]),
                ),
            )
            return True
        if opcode in {
            op(ServerOpcode.CHANGE_CHANNEL_FRAME),
            op(ServerOpcode.EXIT_BATTLE),
        }:
            # Nya 2.0.8 has no packet handlers for these legacy UI opcodes.
            # The native warp/character packets already drive the battle lifecycle.
            return True
        if opcode == op(ServerOpcode.COUPLE_ATTACK) and len(fields) >= 12:
            body = struct.pack(
                "<ii3b6i",
                self._safe_int(fields[1], 0),
                self._safe_int(fields[2], 0),
                self._safe_int(fields[3], 0),
                self._safe_int(fields[4], 0),
                self._safe_int(fields[5], 0),
                *(self._safe_int(value, 0) for value in fields[6:12]),
            )
            self.send_original_packet(ServerOpcode.COUPLE_ATTACK, body)
            return True
        if opcode == op(ServerOpcode.COOLDOWN) and len(fields) >= 3:
            cooldown = max(-32768, min(32767, self._safe_int(fields[2], 0)))
            self.send_original_packet(
                ServerOpcode.COOLDOWN,
                struct.pack("<ih", self._safe_int(fields[1], 0), cooldown),
            )
            return True
        if opcode == op(ServerOpcode.GIVE_BUFF) and len(fields) >= 2:
            rows = [
                row.split("&")
                for row in fields[1].split("@")
                if row and row != "-"
            ]
            body = bytearray(struct.pack("<H", len(rows)))
            for values in rows:
                values.extend(["0"] * max(0, 5 - len(values)))
                try:
                    buff_value = float(values[1])
                except ValueError:
                    buff_value = 0.0
                body.extend(
                    struct.pack(
                        "<Bdiii",
                        self._safe_int(values[0], 0) & 0xFF,
                        buff_value,
                        self._safe_int(values[2], 0),
                        self._safe_int(values[3], 0),
                        self._safe_int(values[4], 0),
                    )
                )
            self.send_original_packet(ServerOpcode.GIVE_BUFF, bytes(body))
            return True
        if opcode == op(ServerOpcode.SYSTEM_BUF_ACTION) and len(fields) >= 3:
            action = self._safe_int(fields[1], -1)
            buff_type = self._safe_int(fields[2], 0) & 0xFF
            if action == 0 and len(fields) >= 6:
                try:
                    buff_value = float(fields[3])
                except (TypeError, ValueError):
                    buff_value = 0.0
                self.send_original_packet(
                    ServerOpcode.SYSTEM_BUF_ACTION,
                    struct.pack(
                        "<BBdii",
                        action,
                        buff_type,
                        buff_value,
                        max(0, self._safe_int(fields[4], 0)),
                        max(0, self._safe_int(fields[5], 0)),
                    ),
                )
                return True
            if action == 1:
                self.send_original_packet(
                    ServerOpcode.SYSTEM_BUF_ACTION,
                    struct.pack("<BB", action, buff_type),
                )
                return True
        if opcode == op(ServerOpcode.CANCEL_BUFF) and len(fields) >= 2:
            values = [
                self._safe_int(value, 0) & 0xFF
                for value in fields[1].split("@")
                if value and value != "-"
            ]
            self.send_original_packet(
                ServerOpcode.CANCEL_BUFF,
                struct.pack("<H", len(values)) + bytes(values),
            )
            return True
        if opcode == op(ServerOpcode.GIVE_FOREIGN_BUFF) and len(fields) >= 3:
            rows = [
                row.split("&")
                for row in fields[2].split("@")
                if row and row != "-"
            ]
            body = bytearray(
                struct.pack(
                    "<iH",
                    self._safe_int(fields[1], 0),
                    len(rows),
                )
            )
            for values in rows:
                values.extend(["0"] * max(0, 5 - len(values)))
                try:
                    buff_value = float(values[1])
                except ValueError:
                    buff_value = 0.0
                body.extend(
                    struct.pack(
                        "<Bdiii",
                        self._safe_int(values[0], 0) & 0xFF,
                        buff_value,
                        self._safe_int(values[2], 0),
                        self._safe_int(values[3], 0),
                        self._safe_int(values[4], 0),
                    )
                )
            delay = self._safe_int(fields[3], 0) if len(fields) > 3 else 0
            body.extend(struct.pack("<h", max(-32_768, min(32_767, delay))))
            self.send_original_packet(ServerOpcode.GIVE_FOREIGN_BUFF, bytes(body))
            return True
        if opcode == op(ServerOpcode.CANCEL_FOREIGN_BUFF) and len(fields) >= 3:
            values = [
                self._safe_int(value, 0) & 0xFF
                for value in fields[2].split("@")
                if value and value != "-"
            ]
            self.send_original_packet(
                ServerOpcode.CANCEL_FOREIGN_BUFF,
                struct.pack(
                    "<iH",
                    self._safe_int(fields[1], 0),
                    len(values),
                )
                + bytes(values),
            )
            return True
        if opcode == op(ServerOpcode.PLAYER_DEAD_BOX) and len(fields) >= 3:
            action = self._safe_int(fields[1], 0)
            body = bytearray(struct.pack("<b", action))
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            if action == 1:
                body.extend(
                    struct.pack(
                        "<i",
                        self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
                    )
                )
            elif action != 2:
                return False
            self.send_original_packet(ServerOpcode.PLAYER_DEAD_BOX, bytes(body))
            return True
        if opcode == op(ServerOpcode.SHOW_NPC_PANEL) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.SHOW_NPC_PANEL,
                struct.pack(
                    "<ii",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.UPDATE_SKILLS) and len(fields) >= 2:
            values = fields[1].split("&")
            values.extend(["0", "0", "0"])
            self.send_original_packet(
                ServerOpcode.UPDATE_SKILLS,
                struct.pack(
                    "<iii",
                    *(self._safe_int(value, 0) for value in values[:3]),
                ),
            )
            return True
        if opcode == op(ServerOpcode.EQUIP_PICKUP) and len(fields) >= 3:
            try:
                unique_id = float(fields[2])
            except ValueError:
                unique_id = 0.0
            self.send_original_packet(
                ServerOpcode.EQUIP_PICKUP,
                struct.pack(
                    "<Bid",
                    0,
                    self._safe_int(fields[1], 0),
                    unique_id,
                ),
            )
            return True
        if opcode == op(ServerOpcode.CHANGE_WEATHER) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.CHANGE_WEATHER,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        if opcode == op(ServerOpcode.BEGIN_UI_EFFECT) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.BEGIN_UI_EFFECT,
                struct.pack("<b", self._safe_int(fields[1], 0)),
            )
            return True
        if (
            opcode == op(ServerOpcode.SHOW_STATUS_INFO)
            and len(fields) >= 5
            and self._safe_int(fields[1], -1) == 1
        ):
            self.send_original_packet(
                ServerOpcode.SHOW_STATUS_INFO,
                struct.pack(
                    "<BiBb",
                    1,
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0) & 0xFF,
                    self._safe_int(fields[4], 0),
                ),
            )
            return True
        return False

    @staticmethod
    def _original_scalar_action_body(fields: list[str], action_width: int = 1) -> bytes:
        """Encode an action followed by the int/bool/UTF scalars used by simple processors."""
        action = int(fields[1]) if len(fields) > 1 else 0
        if action_width == 2:
            body = bytearray(struct.pack("<H", action & 0xFFFF))
        elif action_width == 4:
            body = bytearray(struct.pack("<i", action))
        else:
            body = bytearray(struct.pack("<B", action & 0xFF))
        for value in fields[2:]:
            lowered = value.lower()
            if lowered in {"true", "false"}:
                body.extend(struct.pack("<?", lowered == "true"))
                continue
            try:
                body.extend(struct.pack("<i", int(value)))
            except ValueError:
                encoded = value.encode("utf-8")
                body.extend(struct.pack("<H", len(encoded)))
                body.extend(encoded)
        return bytes(body)

    def _send_original_feature_text(self, opcode: int, fields: list[str]) -> bool:
        """Encode shared progression and activity handlers for the native client."""
        if (
            opcode == op(ServerOpcode.AN_QI)
            and len(fields) >= 10
            and self._safe_int(fields[1], -1) == op(CultivationResponseAction.RESULT)
        ):
            players = [
                row.split("&")
                for row in fields[8].split("@")
                if row and row != "-"
            ]
            mobs = [
                row.split("&")
                for row in fields[9].split("@")
                if row and row != "-"
            ]
            body = bytearray(
                struct.pack(
                    "<BiiiBBB",
                    op(CultivationResponseAction.RESULT),
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                    self._safe_int(fields[5], 0) & 0xFF,
                    self._safe_int(fields[6], 0) & 0xFF,
                    self._safe_int(fields[7], 0) & 0xFF,
                )
            )
            body.extend(struct.pack("<i", len(players)))
            for values in players:
                values.extend(["0", "0"])
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(values[0], 0),
                        self._safe_int(values[1], 0),
                    )
                )
            body.extend(struct.pack("<i", len(mobs)))
            for values in mobs:
                values.extend(["0", "0"])
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(values[0], 0),
                        self._safe_int(values[1], 0),
                    )
                )
            self.send_original_packet(ServerOpcode.AN_QI, bytes(body))
            return True
        cultivation = {
            op(ServerOpcode.AN_QI),
            op(ServerOpcode.XIELUNYAN_ACTION),
            op(ServerOpcode.ROU_QUAN),
            op(ServerOpcode.LUN_HUI_YAN),
            op(ServerOpcode.JIE_YIN),
        }
        if opcode in cultivation and len(fields) >= 2:
            self.send_original_packet(opcode, self._original_scalar_action_body(fields))
            return True
        if opcode == op(ServerOpcode.CAN_JUAN_ACTION) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.CAN_JUAN_ACTION,
                struct.pack(
                    "<B?",
                    self._safe_int(fields[1], 0) & 0xFF,
                    fields[2].lower() in {"1", "true"},
                ),
            )
            return True
        if opcode == op(ServerOpcode.OPEN_PVP_ACTION) and len(fields) >= 2:
            self.send_original_packet(opcode, self._original_scalar_action_body(fields))
            return True
        if opcode == op(ServerOpcode.HUO_YUE) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 0 and len(fields) >= 5:
                expected = max(0, self._safe_int(fields[2], 0))
                if len(fields) < 5 + expected:
                    return False
                counts = [
                    self._safe_int(value, 0)
                    for value in fields[3 : 3 + expected]
                ]
                body.extend(struct.pack("<i", expected))
                for value in counts:
                    body.extend(struct.pack("<i", value))
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(fields[3 + expected], 0),
                        self._safe_int(fields[4 + expected], 0),
                    )
                )
            elif action == 1 and len(fields) >= 3:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            elif action == 2 and len(fields) >= 5:
                body.extend(struct.pack("<iii", *(self._safe_int(value, 0) for value in fields[2:5])))
            else:
                return False
            self.send_original_packet(ServerOpcode.HUO_YUE, bytes(body))
            return True
        if opcode == op(ServerOpcode.HUO_DONG_PANEL) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            if action != 0:
                return False
            rows = [row.split("&") for row in (fields[2].split("@") if len(fields) > 2 else []) if row and row != "-"]
            body = bytearray(struct.pack("<Bi", action, len(rows)))
            for values in rows:
                values.extend(["0"] * (6 - len(values)))
                body.extend(
                    struct.pack(
                        "<iii??",
                        self._safe_int(values[0], 0),
                        self._safe_int(values[1], 0),
                        self._safe_int(values[2], 0),
                        values[3].lower() in {"1", "true"},
                        values[4].lower() in {"1", "true"},
                    )
                )
            self.send_original_packet(ServerOpcode.HUO_DONG_PANEL, bytes(body))
            return True
        if opcode == op(ServerOpcode.CARD_ACTION) and len(fields) >= 3:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 0:
                rows = [row.split("&") for row in fields[3].split("@") if row and row != "-"] if len(fields) > 3 else []
                body.extend(struct.pack("<ii", self._safe_int(fields[2], 0), len(rows)))
                for values in rows:
                    values.extend(["0", "0"])
                    body.extend(struct.pack("<i?", self._safe_int(values[0], 0), self._safe_int(values[1], 0) != 0))
            elif action == 1 and len(fields) >= 7:
                rows = [row.split("&") for row in fields[6].split("@") if row and row != "-"]
                body.extend(
                    struct.pack(
                        "<ii??i",
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], 0),
                        self._safe_int(fields[4], 0) != 0,
                        self._safe_int(fields[5], 0) != 0,
                        len(rows),
                    )
                )
                for values in rows:
                    values.extend(["0", "0"])
                    body.extend(struct.pack("<ii", self._safe_int(values[0], 0), self._safe_int(values[1], 0)))
            else:
                return False
            self.send_original_packet(ServerOpcode.CARD_ACTION, bytes(body))
            return True
        if opcode == op(ServerOpcode.CHENG_JIU) and len(fields) >= 2:
            return self._send_original_achievement_text(fields)
        if opcode == op(ServerOpcode.FUDAI) and len(fields) >= 2:
            return self._send_original_fudai_text(fields)
        if opcode == op(ServerOpcode.MAI) and len(fields) >= 2:
            return self._send_original_mai_text(fields)
        if opcode == op(ServerOpcode.LING) and len(fields) >= 3:
            action = self._safe_int(fields[1], -1)
            success = self._safe_int(fields[2], 0)
            if action == op(LingQiAction.FACE_LIST):
                # 文本帧 → 原版二进制：`<B action><i faceCount>`
                # 每脸 `<iiB faceId,requiredStage,unlocked>` + UTF 名；
                # 再 `<i colorCount>`，每色 `<i id>` + UTF 名 + `<4f4i>`。
                face_rows = [
                    row.split("&")
                    for row in (fields[3].split("@") if len(fields) > 3 else [])
                    if row and row != "-"
                ]
                color_rows = [
                    row.split("&")
                    for row in (fields[5].split("@") if len(fields) > 5 else [])
                    if row and row != "-"
                ]
                body = bytearray(
                    struct.pack("<Bi", action & 0xFF, len(face_rows))
                )
                for values in face_rows:
                    values.extend(["0", "0", ""])
                    body.extend(
                        struct.pack(
                            "<iiB",
                            self._safe_int(values[0], 0),
                            self._safe_int(values[1], 0),
                            self._safe_int(values[2], 0),
                        )
                    )
                    body.extend(self._original_utf(values[3]))
                body.extend(struct.pack("<i", len(color_rows)))
                for values in color_rows:
                    values.extend(["0"] * 10)
                    body.extend(
                        struct.pack("<i", self._safe_int(values[0], 0))
                    )
                    body.extend(self._original_utf(values[1]))
                    body.extend(
                        struct.pack(
                            "<4f4i",
                            *[float(values[index]) for index in range(2, 6)],
                            *[
                                self._safe_int(values[index], 0)
                                for index in range(6, 10)
                            ],
                        )
                    )
                self.send_original_packet(ServerOpcode.LING, bytes(body))
                return True
            if action in {
                op(LingQiAction.CHANGE_FACE),
                op(LingQiAction.CHANGE_COLOR),
            }:
                value = self._safe_int(fields[3], 0) if len(fields) > 3 else 0
                body = bytearray(
                    struct.pack("<Bii", action & 0xFF, success, value)
                )
                self.send_original_packet(ServerOpcode.LING, bytes(body))
                return True
            body = bytearray(struct.pack("<Bi", action & 0xFF, success))
            if action == op(LingQiAction.LING_HUA):
                rows = [
                    row.split("&")
                    for row in (fields[3].split("@") if len(fields) > 3 else [])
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
            elif action == op(LingQiAction.WASH):
                rows = [
                    row.split("&")
                    for row in (fields[3].split("@") if len(fields) > 3 else [])
                    if row and row != "-"
                ]
                body.extend(struct.pack("<ii", 0, len(rows)))
                for values in rows:
                    values.extend(["0", "0"])
                    body.extend(
                        struct.pack(
                            "<ii",
                            self._safe_int(values[0], 0),
                            self._safe_int(values[1], 0),
                        )
                    )
            elif action not in {op(LingQiAction.KAI_GUANG), op(LingQiAction.COMBINE)}:
                return False
            self.send_original_packet(ServerOpcode.LING, bytes(body))
            return True
        if opcode == op(ServerOpcode.BUFF_HECHENG) and len(fields) >= 3:
            action = self._safe_int(fields[1], 0)
            result = self._safe_int(fields[2], 0)
            data = {"buffItemId": result} if action == 2 else {}
            self.send_original_packet(
                ServerOpcode.BUFF_HECHENG,
                struct.pack("<i", action)
                + build_original_object_buffer(data),
            )
            return True
        if opcode == op(ServerOpcode.BANGHUI) and len(fields) >= 2:
            action = self._safe_int(fields[1], 0)
            data: dict[str, Any]
            if len(fields) == 3 and fields[2].startswith("{"):
                try:
                    parsed = json.loads(fields[2])
                    data = parsed if isinstance(parsed, dict) else {"value": parsed}
                except (ValueError, json.JSONDecodeError):
                    data = {"value": fields[2]}
            else:
                data = {"fields": fields[2:]}
            self.send_original_packet(
                ServerOpcode.BANGHUI,
                struct.pack("<H", action & 0xFFFF) + build_original_object_buffer(data),
            )
            return True
        return False

    def _send_original_fudai_text(self, fields: list[str]) -> bool:
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action in {1, 17} and len(fields) >= 6:
            candidates = [row for row in fields[4].split("@") if row and row != "-"]
            body.extend(struct.pack("<B", self._safe_int(fields[2], 0) & 0xFF))
            body.extend(self._original_item_node(fields[3]))
            body.extend(struct.pack("<H", len(candidates)))
            for row in candidates:
                body.extend(self._original_item_node(row))
            body.extend(struct.pack("<B", self._safe_int(fields[5], 0) & 0xFF))
        elif action in {2, 18} and len(fields) >= 4:
            body.extend(struct.pack("<Bi", self._safe_int(fields[2], 0) & 0xFF, self._safe_int(fields[3], 0)))
        elif action in {33, 34}:
            pass
        else:
            return False
        self.send_original_packet(ServerOpcode.FUDAI, bytes(body))
        return True

    def _send_original_local_pk_text(self, fields: list[str]) -> bool:
        """Encode every LocalPkProcessor action emitted by the shared match loop."""
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<b", action))
        if action == 0 and len(fields) >= 12:
            body.extend(
                struct.pack(
                    "<5i",
                    *(self._safe_int(value, 0) for value in fields[2:7]),
                )
            )
            prizes = [
                self._safe_int(value, 0)
                for value in fields[7].split("@")
                if value and value != "-"
            ]
            body.extend(struct.pack("<i", len(prizes)))
            for prize in prizes:
                body.extend(struct.pack("<i", prize))
            body.extend(
                struct.pack(
                    "<4i",
                    *(self._safe_int(value, 0) for value in fields[8:12]),
                )
            )
        elif action == 1 and len(fields) >= 3:
            body.extend(
                struct.pack("<?", fields[2].lower() in {"1", "true"})
            )
        elif action == 2 and len(fields) >= 5:
            body.extend(
                struct.pack(
                    "<?ii",
                    fields[2].lower() in {"1", "true"},
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                )
            )
        elif action == 3 and len(fields) >= 5:
            body.extend(
                struct.pack(
                    "<3i",
                    *(self._safe_int(value, 0) for value in fields[2:5]),
                )
            )
        elif action in {4, 5, 6} and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        else:
            return False
        self.send_original_packet(ServerOpcode.LOCAL_PK_ACTION, bytes(body))
        return True

    def _original_pk_candidate_payload(self, raw_row: str) -> bytes:
        values = raw_row.split("&")
        values.extend(["0"] * (12 - len(values)))
        return b"".join(
            (
                struct.pack(
                    "<4i",
                    self._safe_int(values[0], 0),
                    self._safe_int(values[1], 0),
                    self._safe_int(values[2], 0),
                    self._safe_int(values[3], 1),
                ),
                self._original_utf(values[4]),
                struct.pack(
                    "<B6i",
                    1 if self._safe_int(values[5], 0) else 0,
                    *(self._safe_int(value, 0) for value in values[6:12]),
                ),
            )
        )

    def _original_pk_report_payload(self, values: list[str]) -> bytes:
        values = list(values)
        values.extend(["0"] * (8 - len(values)))
        return b"".join(
            (
                struct.pack("<2i", self._safe_int(values[0], 0), self._safe_int(values[1], 0)),
                self._original_utf(values[2]),
                struct.pack("<i", self._safe_int(values[3], 0)),
                self._original_utf(values[4]),
                struct.pack("<3i", *(self._safe_int(value, 0) for value in values[5:8])),
            )
        )

    def _send_original_pk_text(self, fields: list[str]) -> bool:
        """Encode every response action registered by Nya's PkProcessor."""
        if len(fields) < 2:
            return False
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))
        if action == 0 and len(fields) >= 10:
            candidates = [] if fields[8] == "-" else fields[8].split("@")
            reports = [] if fields[9] == "-" else fields[9].split("@")
            body.extend(struct.pack("<i", self._safe_int(fields[7], 0)))
            body.extend(struct.pack("<i", len(candidates)))
            for row in candidates:
                body.extend(self._original_pk_candidate_payload(row))
            body.extend(struct.pack("<i", len(reports)))
            for row in reports:
                body.extend(self._original_pk_report_payload(row.split("&")))
            body.extend(struct.pack("<5i", *(self._safe_int(value, 0) for value in fields[2:7])))
        elif action == 1 and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif action == 2 and len(fields) >= 3:
            rows = [] if fields[2] == "-" else fields[2].split("@")
            body.extend(struct.pack("<i", len(rows)))
            for row in rows:
                body.extend(self._original_pk_candidate_payload(row))
        elif action == 3 and len(fields) >= 3:
            rows = [] if fields[2] == "-" else fields[2].split("@")
            body.extend(struct.pack("<i", len(rows)))
            for row in rows:
                body.extend(self._original_pk_report_payload(row.split("&")))
        elif action == 4 and len(fields) >= 7:
            body.extend(struct.pack("<5i", *(self._safe_int(value, 0) for value in fields[2:7])))
        elif action in {5, 6} and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif action == 7 and len(fields) >= 4:
            body.extend(struct.pack("<?i", bool(self._safe_int(fields[2], 0)), self._safe_int(fields[3], 0)))
        elif action == 8 and len(fields) >= 4:
            body.extend(struct.pack("<2i", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0)))
        elif action == 9 and len(fields) >= 3:
            rows = [] if fields[2] == "-" else fields[2].split("@")
            body.extend(struct.pack("<i", len(rows)))
            for row in rows:
                values = row.split("&")
                values.extend(["0"] * (5 - len(values)))
                body.extend(struct.pack("<3i", *(self._safe_int(value, 0) for value in values[:3])))
                body.extend(self._original_utf(values[3]))
                body.extend(struct.pack("<B", self._safe_int(values[4], 0) & 0xFF))
        elif action == 10 and len(fields) >= 10:
            body.extend(self._original_pk_report_payload(fields[2:10]))
        elif action == 11 and len(fields) >= 4:
            body.extend(struct.pack("<iB", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0) & 0xFF))
        else:
            return False
        self.send_original_packet(ServerOpcode.PK_ACTION, bytes(body))
        return True

    def _send_original_text(self, payload: str) -> bool:
        """Serialize the first shared gameplay responses for the desktop client."""
        fields = payload.split(":")
        if not fields:
            return False
        opcode = self._safe_int(fields[0], -1)
        if (
            opcode == op(ServerOpcode.PLAYER_ATTACK)
            and self._send_original_player_attack_text(fields)
        ):
            return True
        if opcode == op(ServerOpcode.BANGHUI) and self._send_original_banghui_text(fields):
            return True
        if opcode == op(ServerOpcode.NINJA_3V3_ACTION) and self._send_original_ninja_3v3_text(fields):
            return True
        if self._send_original_core_text(opcode, fields):
            return True
        if opcode == op(ServerOpcode.TUTOR) and self._send_original_tutor_text(fields):
            return True
        if opcode == op(ServerOpcode.PK_ACTION) and self._send_original_pk_text(fields):
            return True
        if opcode == op(ServerOpcode.COPY_ACTION) and self._send_original_copy_text(fields):
            return True
        if opcode == op(ServerOpcode.BANGHUI_BOSS) and self._send_original_banghui_boss_text(fields):
            return True
        if opcode == op(ServerOpcode.PET_ATTACK) and self._send_original_pet_attack_text(fields):
            return True
        if opcode == op(ServerOpcode.CASH_MONEY) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.CASH_MONEY,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        if opcode in {
            op(ServerOpcode.CASH_CATEGORY),
            op(ServerOpcode.CASH_SEARCH),
        } and len(fields) >= 3:
            total = self._safe_int(fields[1], 0)
            good_count = self._safe_int(fields[2], 0)
            rows = fields[3].split("@") if len(fields) > 3 and fields[3] != "-" else []
            rows = rows[:good_count]
            body = bytearray(struct.pack("<ii", total, len(rows)))
            for row in rows:
                body.extend(self._original_cash_item_payload(row.split("&")))
            self.send_original_packet(opcode, bytes(body))
            return True
        if opcode == op(ServerOpcode.CASH_ITEM_INFO) and len(fields) >= 17:
            self.send_original_packet(
                ServerOpcode.CASH_ITEM_INFO,
                self._original_cash_item_payload(fields[1:17]),
            )
            return True
        if opcode in {
            op(ServerOpcode.CASH_CATEGORY_CAPACITY),
            op(ServerOpcode.CASH_STORAGE_CAPACITY),
        } and len(fields) >= 2:
            self.send_original_packet(
                opcode,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        if opcode == op(ServerOpcode.GIFT_INFO) and len(fields) >= 2:
            info_type = self._safe_int(fields[1], 0)
            body = bytearray(struct.pack("<B", info_type & 0xFF))
            if info_type == 1:
                values = [self._safe_int(value, 0) for value in fields[2:5]]
                values.extend([0] * (3 - len(values)))
                body.extend(struct.pack("<iii", *values[:3]))
            elif info_type == 2:
                count = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
                body.extend(struct.pack("<B", count & 0xFF))
                raw_pairs = fields[3].split("@") if len(fields) > 3 else []
                for raw_pair in raw_pairs[:count]:
                    pair = raw_pair.split("&")
                    pair.extend(["0", "0"])
                    body.extend(
                        struct.pack(
                            "<BB",
                            self._safe_int(pair[0], 0) & 0xFF,
                            self._safe_int(pair[1], 0) & 0xFF,
                        )
                    )
                days = 0
                if count == 0 and len(fields) > 3:
                    days = self._safe_int(fields[3].split("&")[-1], 0)
                elif len(fields) > 4:
                    days = self._safe_int(fields[4], 0)
                body.extend(struct.pack("<B", days & 0xFF))
            elif info_type == 3:
                body.extend(struct.pack("<h", self._safe_int(fields[2], 0) if len(fields) > 2 else 0))
            elif info_type == 4:
                values = [self._safe_int(value, 0) for value in fields[2:5]]
                values.extend([0] * (3 - len(values)))
                body.extend(struct.pack("<iii", *values[:3]))
                body.extend(struct.pack("<B", 1 if len(fields) > 5 and fields[5].lower() in {"1", "true"} else 0))
            elif info_type == 5:
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                        self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
                    )
                )
            elif info_type == 6:
                raw_value: Any = {}
                if len(fields) > 2 and fields[2] not in {"", "-"}:
                    try:
                        raw_value = json.loads(fields[2])
                    except (TypeError, ValueError, json.JSONDecodeError):
                        raw_value = {}
                body.extend(build_original_object_buffer(raw_value))
            elif info_type == 62:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0) if len(fields) > 2 else 0))
            self.send_original_packet(ServerOpcode.GIFT_INFO, bytes(body))
            return True
        if opcode == op(ServerOpcode.PAI_HANG) and len(fields) >= 2:
            action = self._safe_int(fields[1], 0)
            if action == 0 and len(fields) >= 5:
                titles = fields[4].split("@") if fields[4] != "-" else []
                body = bytearray(
                    struct.pack(
                        "<Bii",
                        action,
                        self._safe_int(fields[2], 0),
                        len(titles),
                    )
                )
                for title in titles:
                    body.extend(struct.pack("<i", self._safe_int(title, 0)))
                self.send_original_packet(ServerOpcode.PAI_HANG, bytes(body))
                return True
            if action == 1 and len(fields) >= 6:
                rows = fields[5].split("@") if fields[5] != "-" else []
                body = bytearray(
                    struct.pack(
                        "<BiBi",
                        action & 0xFF,
                        self._safe_int(fields[2], 0),
                        1 if fields[3].lower() in {"1", "true"} else 0,
                        self._safe_int(fields[4], 0),
                    )
                )
                body.extend(struct.pack("<i", len(rows)))
                for row in rows:
                    body.extend(self._original_paihang_payload(row))
                self.send_original_packet(ServerOpcode.PAI_HANG, bytes(body))
                return True
            if action == 2 and len(fields) >= 5:
                rows = fields[4].split("@") if fields[4] != "-" else []
                body = bytearray(
                    struct.pack(
                        "<Biii",
                        action & 0xFF,
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], 0),
                        len(rows),
                    )
                )
                for row in rows:
                    body.extend(self._original_paihang_payload(row))
                self.send_original_packet(ServerOpcode.PAI_HANG, bytes(body))
                return True
        if opcode == op(ServerOpcode.PVE_ACTION) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 0:
                body.extend(
                    struct.pack(
                        "<id",
                        self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                        float(self._safe_int(fields[3], 0)) if len(fields) > 3 else 0.0,
                    )
                )
            elif action == 1:
                rows = fields[2].split("@") if len(fields) > 2 and fields[2] != "-" else []
                body.extend(struct.pack("<i", len(rows)))
                for row in rows:
                    body.extend(self._original_paihang_payload(row))
            elif action == 2:
                rows = fields[2].split("@") if len(fields) > 2 and fields[2] != "-" else []
                body.extend(struct.pack("<i", len(rows)))
                for row in rows:
                    values = row.split("&")
                    values.extend(["0", "1"])
                    body.extend(
                        struct.pack(
                            "<iB",
                            self._safe_int(values[0], 0),
                            1 if self._safe_int(values[1], 1) == 0 else 0,
                        )
                    )
            else:
                return False
            self.send_original_packet(ServerOpcode.PVE_ACTION, bytes(body))
            return True
        if opcode == op(ServerOpcode.MAP_FLAG_ACTION) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 0:
                rows = fields[2].split("@") if len(fields) > 2 and fields[2] != "-" else []
                body.extend(struct.pack("<i", len(rows)))
                for row in rows:
                    body.extend(self._original_map_flag_payload(row))
            elif action == 1 and len(fields) >= 4:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
                body.extend(self._original_map_flag_payload(fields[3]))
            else:
                return False
            self.send_original_packet(ServerOpcode.MAP_FLAG_ACTION, bytes(body))
            return True
        if opcode == op(ServerOpcode.OPEN_NPC_SHOP) and len(fields) >= 3:
            raw_tabs = fields[2].split("@") if fields[2] else []
            tabs: list[tuple[str, list[list[str]]]] = []
            for raw_tab in raw_tabs:
                tab_name, separator, raw_items = raw_tab.partition("&")
                if not separator:
                    continue
                items = [raw_item.split("#") for raw_item in raw_items.split("!") if raw_item]
                tabs.append((tab_name, items))
            body = bytearray(
                struct.pack(
                    "<IH",
                    self._safe_int(fields[1], 0) & 0xFFFFFFFF,
                    len(tabs),
                )
            )
            for tab_name, items in tabs:
                body.extend(self._original_utf(tab_name))
                body.extend(struct.pack("<H", len(items)))
                for values in items:
                    values.extend(["0"] * (7 - len(values)))
                    body.extend(
                        struct.pack(
                            "<IIhfHBB",
                            self._safe_int(values[0], 0) & 0xFFFFFFFF,
                            self._safe_int(values[1], 0) & 0xFFFFFFFF,
                            self._safe_int(values[2], 0),
                            float(self._safe_int(values[3], 0)),
                            self._safe_int(values[4], 0) & 0xFFFF,
                            self._safe_int(values[5], 0) & 0xFF,
                            1 if values[6].lower() in {"1", "true"} else 0,
                        )
                    )
            self.send_original_packet(ServerOpcode.OPEN_NPC_SHOP, bytes(body))
            return True
        if opcode == op(ServerOpcode.OPEN_STORAGE) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 1 and len(fields) >= 6:
                body.extend(
                    struct.pack(
                        "<iid",
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], self.store.state.storage_capacity),
                        float(self._safe_int(fields[4], 0)),
                    )
                )
                for item in sorted(self.store.state.storage.values(), key=lambda value: value.slot):
                    body.extend(self._original_item_payload(item))
                body.extend(b"\x00")
            elif action == 3 and len(fields) >= 4:
                body.extend(
                    struct.pack(
                        "<id",
                        self._safe_int(fields[2], self.store.state.storage_capacity),
                        float(self._safe_int(fields[3], 0)),
                    )
                )
            elif action == 4 and len(fields) >= 3:
                raw_item = fields[2].split("&")
                slot = self._safe_int(raw_item[2], 0) if len(raw_item) > 2 else 0
                item = self.store.state.storage.get(slot) or self.store.state.inventory.get(slot)
                if item is None:
                    return True
                body.extend(self._original_item_payload(item))
            elif action == 5 and len(fields) >= 3:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            elif action == 6 and len(fields) >= 5:
                body.extend(
                    struct.pack(
                        "<id",
                        self._safe_int(fields[2], self.store.state.storage_capacity),
                        float(self._safe_int(fields[3], 0)),
                    )
                )
                rows = fields[4].split("@") if fields[4] != "-" else []
                for row in rows:
                    values = row.split("&")
                    values.extend(["0"] * (4 - len(values)))
                    body.extend(
                        struct.pack(
                            "<BiiHd",
                            op(ItemCodecType.ITEM),
                            self._safe_int(values[0], 0),
                            self._safe_int(values[1], 0),
                            self._safe_int(values[2], 0) & 0xFFFF,
                            float(self._safe_int(values[3], 0)),
                        )
                    )
                body.extend(b"\x00")
            else:
                return False
            self.send_original_packet(ServerOpcode.OPEN_STORAGE, bytes(body))
            return True
        if opcode == op(ServerOpcode.CHATTEXT):
            message = fields[3] if len(fields) > 3 else fields[1] if len(fields) > 1 else ""
            self.send_original_packet(
                ServerOpcode.CHATTEXT,
                self._original_utf(message) + struct.pack("<hh", 0, 0),
            )
            return True
        if opcode == op(ServerOpcode.CHAT_MESSAGE) and len(fields) >= 4:
            message_type = self._safe_int(fields[1], 1)
            positions = self._safe_int(fields[2], 0)
            message = fields[3].replace("[[CHARM~", "[[CHARM:")
            name = fields[4] if len(fields) > 4 and fields[4] else "系统"
            character_id = self._safe_int(
                fields[5] if len(fields) > 5 else self.character.character_id,
                self.character.character_id,
            )
            character_level = self._safe_int(
                fields[6] if len(fields) > 6 else self.character.level,
                self.character.level,
            )
            tag: Any = None
            if len(fields) > 7 and fields[7] not in {"", "-", "null"}:
                try:
                    tag = json.loads(fields[7])
                except (TypeError, ValueError, json.JSONDecodeError):
                    tag = None
            target_name = fields[8] if len(fields) > 8 else ""
            target_id = self._safe_int(fields[9], 0) if len(fields) > 9 else 0
            char_type = self._safe_int(fields[10], 0) if len(fields) > 10 else 0
            target_char_type = self._safe_int(fields[11], 0) if len(fields) > 11 else 0
            body = b"".join(
                (
                    struct.pack("<BI", message_type & 0xFF, positions & 0xFFFFFFFF),
                    self._original_utf(message),
                    self._original_utf(name),
                    struct.pack("<ii", character_id, character_level),
                    build_original_object_buffer(tag),
                    self._original_utf(target_name),
                    struct.pack("<iii", target_id, char_type, target_char_type),
                )
            )
            self.send_original_packet(ServerOpcode.CHAT_MESSAGE, body)
            return True
        if opcode == op(ServerOpcode.HEAL_STATE) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 1:
                body.extend(
                    struct.pack(
                        "<Bii",
                        self._safe_int(fields[2], 0) & 0xFF if len(fields) > 2 else 0,
                        self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
                        self._safe_int(fields[4], 0) if len(fields) > 4 else 0,
                    )
                )
            elif action in {2, 3, 4}:
                body.extend(
                    struct.pack(
                        "<i",
                        self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    )
                )
            else:
                return False
            self.send_original_packet(ServerOpcode.HEAL_STATE, bytes(body))
            return True
        if opcode == op(ServerOpcode.CHAR_INFO) and len(fields) >= 3:
            action = self._safe_int(fields[1], -1)
            target_id = self._safe_int(fields[2], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            target = self._character_info_session(target_id) if target_id >= 0 else None
            if target is None:
                body.extend(struct.pack("<i", -1))
            elif action == 0:
                body.extend(target._original_character_full_info_payload())
            elif action == 1:
                body.extend(target._original_character_simple_info_payload())
            elif action == 2:
                body.extend(
                    target._original_flower_character_info_payload(
                        self.account_id,
                        reward_level=self.character.level,
                    )
                )
            else:
                return False
            self.send_original_packet(ServerOpcode.CHAR_INFO, bytes(body))
            return True
        if opcode == op(ServerOpcode.CHAR_SEARCH) and len(fields) >= 2:
            search_id = self._safe_int(fields[1], 0)
            rows = [
                row
                for row in (fields[2].split("@") if len(fields) > 2 else [])
                if row and row != "-"
            ]
            body = bytearray(struct.pack("<iH", search_id, len(rows)))
            for raw_row in rows:
                values = raw_row.split("&")
                values.extend(["-"] * (8 - len(values)))
                body.extend(
                    struct.pack(
                        "<4i",
                        self._safe_int(values[0], -1),
                        self._safe_int(values[1], 0),
                        self._safe_int(values[2], 1),
                        self._safe_int(values[3], 0),
                    )
                )
                body.extend(self._original_utf(values[4]))
                body.extend(struct.pack("<i", self._safe_int(values[5], 0)))
                body.extend(self._original_utf(values[6]))
                body.extend(self._original_utf(values[7]))
                body.extend(build_original_object_buffer(None))
            self.send_original_packet(ServerOpcode.CHAR_SEARCH, bytes(body))
            return True
        if opcode == op(ServerOpcode.TARGET_INFO) and len(fields) >= 8:
            self.send_original_packet(
                ServerOpcode.TARGET_INFO,
                struct.pack(
                    "<B6i",
                    self._safe_int(fields[2], 0) & 0xFF,
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                    self._safe_int(fields[5], 0),
                    self._safe_int(fields[6], 0),
                    self._safe_int(fields[7], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.FRIENDLIST) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            if action == 16:
                target_id = self._safe_int(fields[2], -1) if len(fields) > 2 else -1
                target = self._character_info_session(target_id)
                body = bytearray(struct.pack("<B", action))
                if target is None:
                    body.extend(struct.pack("<i", -1))
                else:
                    body.extend(target._original_character_full_info_payload())
                    body.extend(
                        struct.pack(
                            "<5i",
                            target.character.ap_atk,
                            target.character.ap_def,
                            target.character.ap_dex,
                            target.character.ap_phy,
                            target.character.remaining_ap,
                        )
                    )
                self.send_original_packet(ServerOpcode.FRIENDLIST, bytes(body))
                return True
            if action == 36:
                valid = self._safe_int(fields[9], 0) != 0 if len(fields) > 9 else False
                body = bytearray(struct.pack("<BB", action, int(valid)))
                if valid:
                    list_id = self._safe_int(fields[2], 0)
                    exploded_rows = [
                        row.split("&", 1)
                        for row in (fields[3].split("@") if len(fields) > 3 else [])
                        if row and row != "-" and "&" in row
                    ]
                    body.extend(
                        struct.pack(
                            "<3hd",
                            list_id,
                            self._safe_int(fields[6], 0),
                            self._safe_int(fields[5], 0),
                            float(self._safe_int(fields[7], 0)),
                        )
                    )
                    body.extend(struct.pack("<H", 0))  # empty SubAttribute
                    body.extend(struct.pack("<H", len(exploded_rows)))
                    for mai_id, opened in exploded_rows:
                        body.extend(
                            struct.pack(
                                "<2h",
                                self._safe_int(mai_id, 0),
                                self._safe_int(opened, 0),
                            )
                        )
                    body.extend(
                        struct.pack(
                            "<h",
                            self._safe_int(fields[8], 0),
                        )
                    )
                self.send_original_packet(ServerOpcode.FRIENDLIST, bytes(body))
                return True
            if action == 37:
                valid = self._safe_int(fields[2], 0) != 0 if len(fields) > 2 else False
                body = bytearray(struct.pack("<BB", action, int(valid)))
                if valid:
                    skills = [
                        row.split("&")
                        for row in (fields[4].split("@") if len(fields) > 4 else [])
                        if row and row != "-"
                    ]
                    body.extend(struct.pack("<iH", self._safe_int(fields[3], 0), len(skills)))
                    for values in skills:
                        values.extend(["0"] * (3 - len(values)))
                        body.extend(
                            struct.pack(
                                "<3i",
                                self._safe_int(values[0], 0),
                                self._safe_int(values[1], 0),
                                self._safe_int(values[2], 0),
                            )
                        )
                self.send_original_packet(ServerOpcode.FRIENDLIST, bytes(body))
                return True
            data: dict[str, Any]
            if action == 2:
                entrylist: dict[str, list[dict[str, Any]]] = {
                    "FRIEND": [],
                    "RECENT": [],
                    "ENEMY": [],
                    "BANNED": [],
                }
                infolist: dict[str, dict[str, Any]] = {}
                groups = {
                    "FRIEND": fields[2] if len(fields) > 2 else "-",
                    "BANNED": fields[5] if len(fields) > 5 else "-",
                }
                for friend_type, raw_group in groups.items():
                    for raw_row in raw_group.split("@") if raw_group != "-" else ():
                        entry, info = self._original_friend_row_objects(
                            raw_row,
                            friend_type,
                        )
                        entrylist[friend_type].append(entry)
                        infolist[str(info["charId"])] = info
                data = {"entrylist": entrylist, "infolist": infolist}
            elif action == 3 and len(fields) >= 13:
                raw_row = "&".join(
                    (
                        fields[3], fields[2], fields[4], fields[5], fields[6],
                        fields[7], fields[8], fields[9], fields[10],
                        fields[13] if len(fields) > 13 else "0", fields[11],
                    )
                )
                friend_type = fields[12] or "FRIEND"
                data, info = self._original_friend_row_objects(raw_row, friend_type)
                self.send_original_packet(
                    ServerOpcode.FRIENDLIST,
                    struct.pack("<B", 1) + build_original_object_buffer(info),
                )
            elif action == 4:
                data = {
                    "charId": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    "friendType": fields[3] if len(fields) > 3 else "FRIEND",
                }
            elif action == 5:
                data = {
                    "charId": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    "name": fields[3] if len(fields) > 3 else "-",
                }
            elif action == 7:
                friend_id = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
                friend_name = fields[4] if len(fields) > 4 else "-"
                data = {
                    "friendId": friend_id,
                    "text": fields[3] if len(fields) > 3 else "",
                    "friendInfo": {"charId": friend_id, "name": friend_name},
                    "tag": None,
                }
            elif action == 13:
                data = {
                    "charId": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    "name": fields[3] if len(fields) > 3 else "-",
                    "job": self._safe_int(fields[4], 0) if len(fields) > 4 else 0,
                    "item": self._safe_int(fields[5], 0) if len(fields) > 5 else 0,
                }
            elif action in {14, 17}:
                data = {
                    "name": fields[2] if len(fields) > 2 else "-",
                    "level": self._safe_int(fields[3], 1) if len(fields) > 3 else 1,
                    "job": self._safe_int(fields[4], 0) if len(fields) > 4 else 0,
                    "family": fields[5] if len(fields) > 5 else "-",
                    "face": self._safe_int(fields[6], 0) if len(fields) > 6 else 0,
                    "charId": self._safe_int(fields[7], 0) if len(fields) > 7 else 0,
                    "item": self._safe_int(fields[8], 0) if len(fields) > 8 else 0,
                }
            elif action in {18, 23}:
                data = {"name": fields[2] if len(fields) > 2 else "-"}
            elif action in {19, 20}:
                data = {
                    "charId": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    "item": self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
                    "name": fields[4] if len(fields) > 4 else "-",
                    "face": self._safe_int(fields[5], 0) if len(fields) > 5 else 0,
                    "job": self._safe_int(fields[6], 0) if len(fields) > 6 else 0,
                }
            elif action == 32:
                data = {
                    "item": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                }
            elif action == 44:
                data = {
                    "senderId": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    "receiverId": self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
                    "senderName": fields[4] if len(fields) > 4 else "-",
                    "count": self._safe_int(fields[5], 0) if len(fields) > 5 else 0,
                    "flowerid": self._safe_int(fields[6], ROSE_ITEM_ID) if len(fields) > 6 else ROSE_ITEM_ID,
                }
            else:
                data = {"values": fields[2:]}
            self.send_original_packet(
                ServerOpcode.FRIENDLIST,
                struct.pack("<B", action & 0xFF) + build_original_object_buffer(data),
            )
            return True
        if opcode == op(ServerOpcode.UPDATE_PARTYMEMBER_STATS) and len(fields) >= 6:
            self.send_original_packet(
                ServerOpcode.UPDATE_PARTYMEMBER_STATS,
                struct.pack(
                    "<5i",
                    *(self._safe_int(value, 0) for value in fields[1:6]),
                ),
            )
            return True
        if opcode == op(ServerOpcode.PARTY_OPERATION) and len(fields) >= 2:
            mode = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", mode & 0xFF))
            if mode in {8, 16, 17, 18}:
                pass
            elif mode == 4:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
                body.extend(self._original_utf(fields[3] if len(fields) > 3 else "-"))
            elif mode == 12:
                body.extend(struct.pack("<ii", 0, 0))
            elif mode in {15, 7, 27} and len(fields) >= 6:
                if mode == 15:
                    body.extend(self._original_utf(fields[6] if len(fields) > 6 else ""))
                body.extend(
                    self._original_party_status_payload_from_fields(
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], 0),
                        fields[4],
                        fields[5],
                    )
                )
            elif mode == 14 and len(fields) >= 7:
                target_id = self._safe_int(fields[6], 0)
                target = self._character_info_session(target_id)
                body.extend(struct.pack("<i", target_id))
                body.extend(
                    self._original_utf(
                        target.character.name if target is not None else "-"
                    )
                )
                body.extend(
                    self._original_party_status_payload_from_fields(
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], 0),
                        fields[4],
                        fields[5],
                    )
                )
            elif mode == 13 and len(fields) >= 8:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
                body.extend(self._original_utf(fields[3]))
                body.extend(
                    self._original_party_status_payload_from_fields(
                        self._safe_int(fields[4], 0),
                        self._safe_int(fields[5], 0),
                        fields[6],
                        fields[7],
                    )
                )
            elif mode == 19:
                party = (
                    self.hub.party_for(self.character.character_id)
                    if self.hub is not None
                    else None
                )
                body.extend(struct.pack("<i", party.party_id if party is not None else 0))
                body.extend(self._original_utf(fields[2] if len(fields) > 2 else "-"))
            elif mode == 26 and len(fields) >= 7:
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[6], 0),
                    )
                )
            elif mode == 36:
                rows = [
                    row
                    for row in (fields[2].split("@") if len(fields) > 2 else [])
                    if row and row != "-"
                ]
                body.extend(struct.pack("<H", len(rows)))
                for raw_row in rows:
                    values = raw_row.split("&", 3)
                    values.extend(["-"] * (4 - len(values)))
                    body.extend(
                        self._original_party_status_payload_from_fields(
                            self._safe_int(values[0], 0),
                            self._safe_int(values[1], 0),
                            values[2],
                            values[3].replace("!", "@").replace("+", "&"),
                        )
                    )
            elif mode == 39:
                body.extend(
                    struct.pack(
                        "<i",
                        self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    )
                )
            else:
                return False
            self.send_original_packet(ServerOpcode.PARTY_OPERATION, bytes(body))
            return True
        if opcode == op(ServerOpcode.PLAYER_INTERACTION) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<B", action & 0xFF))
            if action == 3:
                body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
                body.extend(self._original_utf(fields[3] if len(fields) > 3 else "-"))
            elif action == 4:
                body.extend(
                    struct.pack(
                        "<Bi",
                        self._safe_int(fields[2], 0) & 0xFF,
                        self._safe_int(fields[3], 0),
                    )
                )
            elif action in {5, 21} and len(fields) >= 4:
                values = fields[3].split("&")
                values.extend(["0"] * (10 - len(values)))
                owner = (
                    self.hub.session_for_name(values[7])
                    if self.hub is not None and values[7]
                    else None
                )
                unique_id = self._safe_int(values[9], 0)
                source_item = next(
                    (
                        item
                        for item in (
                            owner.store.state.inventory.values()
                            if owner is not None
                            else ()
                        )
                        if item.unique_id == unique_id
                    ),
                    None,
                )
                item = (
                    replace(source_item, slot=self._safe_int(values[2], 0))
                    if source_item is not None
                    else InventoryItem(
                        item_id=self._safe_int(values[1], 0),
                        slot=self._safe_int(values[2], 0),
                        quantity=max(1, self._safe_int(values[3], 1)),
                        unique_id=unique_id,
                    )
                )
                body.extend(struct.pack("<B", self._safe_int(fields[2], 0) & 0xFF))
                body.extend(
                    owner._original_item_payload(item)
                    if owner is not None
                    else self._original_item_payload(item)
                )
            elif action == 6:
                body.extend(
                    struct.pack(
                        "<Bi",
                        self._safe_int(fields[2], 0) & 0xFF,
                        self._safe_int(fields[3], 0),
                    )
                )
            elif action in {10, 11} and len(fields) >= 4:
                values = fields[3].split("&")
                values.extend(["0"] * (10 - len(values)))
                owner = (
                    self.hub.session_for_name(values[6])
                    if self.hub is not None and values[6]
                    else None
                )
                pet_uid = self._safe_int(values[8], 0)
                pet = owner.store.state.pets.get(pet_uid) if owner is not None else None
                if owner is None or pet is None:
                    return False
                body.extend(struct.pack("<B", self._safe_int(fields[2], 0) & 0xFF))
                body.extend(owner._original_pet_payload(pet))
            elif action == 7:
                pass
            elif action in {8, 9}:
                body.extend(
                    struct.pack(
                        "<B",
                        self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                    )
                )
            elif action == 22 and len(fields) >= 8:
                for offset in (2, 5):
                    body.extend(
                        struct.pack(
                            "<Bi",
                            self._safe_int(fields[offset], 0) & 0xFF,
                            self._safe_int(fields[offset + 1], 0),
                        )
                    )
                    body.extend(self._original_utf(fields[offset + 2]))
            else:
                return False
            self.send_original_packet(ServerOpcode.PLAYER_INTERACTION, bytes(body))
            return True
        if opcode == op(ServerOpcode.STALL_ACTION) and len(fields) >= 2:
            action = self._safe_int(fields[1], -1)
            body = bytearray(struct.pack("<i", action))
            if action == 0:
                rows = [
                    row.split("&")
                    for row in (fields[3].split("@") if len(fields) > 3 else [])
                    if row and row != "-"
                ]
                body.extend(struct.pack("<ii", self._safe_int(fields[2], len(rows)), len(rows)))
                for values in rows:
                    values.extend(["0"] * (7 - len(values)))
                    body.extend(self._original_utf(values[0]))
                    body.extend(struct.pack("<i", self._safe_int(values[1], 0)))
                    body.extend(self._original_utf(values[2]))
                    body.extend(
                        struct.pack(
                            "<4i",
                            self._safe_int(values[3], 1),
                            self._safe_int(values[4], 0),
                            self._safe_int(values[5], 0),
                            self._safe_int(values[6], 0),
                        )
                    )
            elif action == 1 and len(fields) >= 7:
                owner_id = self._safe_int(fields[2], 0)
                rows = [
                    row.split("&", 5)
                    for row in fields[5].split("@")
                    if row and row != "-"
                ]
                logs = [row for row in fields[6].split("@") if row and row != "-"]
                body.extend(struct.pack("<i", owner_id))
                body.extend(self._original_utf(fields[3]))
                body.extend(self._original_utf(fields[4]))
                body.extend(struct.pack("<i", len(rows)))
                for values in rows:
                    values.extend(["0"] * (6 - len(values)))
                    encoded = self._original_stall_item_payload(
                        owner_id,
                        self._safe_int(values[0], 0),
                    )
                    if encoded is not None:
                        body.extend(encoded)
                body.extend(struct.pack("<i", len(logs)))
                for log in logs:
                    body.extend(self._original_utf(log))
            elif action == 2 and len(fields) >= 4:
                encoded = self._original_stall_item_payload(
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[2], 0),
                )
                if encoded is None:
                    return False
                body.extend(encoded)
            elif action == 3 and len(fields) >= 4:
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], 0),
                    )
                )
            elif action == 4 and len(fields) >= 6:
                body.extend(self._original_utf(fields[2]))
                body.extend(self._original_utf(fields[3]))
                body.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(fields[4], 0),
                        self._safe_int(fields[5], 0),
                    )
                )
            else:
                return False
            self.send_original_packet(ServerOpcode.STALL_ACTION, bytes(body))
            return True
        if opcode == op(ServerOpcode.SPAWN_PLAYER) and len(fields) >= 2:
            target_id = self._safe_int(fields[1], -1)
            target = self._character_info_session(target_id)
            if target is not None:
                body = target._original_spawn_player_payload()
            else:
                resolved_clone = (
                    self.hub.visible_shadow_clone(self, target_id)
                    if self.hub is not None
                    else None
                )
                if resolved_clone is None:
                    return False
                owner, clone = resolved_clone
                body = owner._original_shadow_clone_spawn_payload(clone)
            self.send_original_packet(ServerOpcode.SPAWN_PLAYER, body)
            return True
        if opcode == op(ServerOpcode.REMOVE_PLAYER_FROM_MAP) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.REMOVE_PLAYER_FROM_MAP,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        handled, body = encode_server_packet(opcode, fields)
        if handled:
            if body is None:
                return False
            self.send_original_packet(opcode, body)
            return True
        if opcode == op(ServerOpcode.PLAYER_HP) and len(fields) >= 4:
            self.send_original_packet(
                ServerOpcode.PLAYER_HP,
                struct.pack(
                    "<iii",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.UPDATE_FOREIGN_STATS) and len(fields) >= 3:
            rows: list[tuple[int, str]] = []
            for entry in fields[2].split("@"):
                pair = entry.split("&", 1)
                if len(pair) == 2:
                    rows.append((self._safe_int(pair[0], 0), pair[1]))
            body = bytearray(
                struct.pack("<iH", self._safe_int(fields[1], 0), len(rows))
            )
            for stat_type, raw_value in rows:
                body.extend(struct.pack("<B", stat_type & 0xFF))
                if stat_type in {
                    op(StatType.EXP),
                    op(StatType.MONEY),
                    op(StatType.MONEY_BIND),
                    op(StatType.CASH_BIND),
                }:
                    body.extend(struct.pack("<d", float(raw_value)))
                else:
                    body.extend(struct.pack("<i", self._safe_int(raw_value, 0)))
            self.send_original_packet(ServerOpcode.UPDATE_FOREIGN_STATS, bytes(body))
            return True
        if opcode == op(ServerOpcode.UPDATE_CHAR_LOOK) and len(fields) >= 12:
            body = bytearray(
                struct.pack(
                    "<iBBiBi",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[4], 0) & 0xFF,
                    self._safe_int(fields[5], 0) & 0xFF,
                    self._safe_int(fields[6], 0),
                    self._safe_int(fields[7], 0) & 0xFF,
                    self._safe_int(fields[8], 0),
                )
            )
            for raw_items in (fields[9], fields[10]):
                rows = [
                    row.split("&", 1)
                    for row in raw_items.split("@")
                    if row and row != "-" and "&" in row
                ]
                body.extend(struct.pack("<H", len(rows)))
                for position, item_id in rows:
                    body.extend(
                        struct.pack(
                            "<ii",
                            self._safe_int(position, 0),
                            self._safe_int(item_id, 0),
                        )
                    )
            body.extend(struct.pack("<i", self._safe_int(fields[11], 0)))
            body.extend(struct.pack("<iH", 0, 0))  # item effect and empty ring list
            self.send_original_packet(ServerOpcode.UPDATE_CHAR_LOOK, bytes(body))
            return True
        if opcode == op(ServerOpcode.UPDATE_STATS):
            rows: list[tuple[int, str]] = []
            for entry in fields[1].split("@") if len(fields) > 1 else ():
                pair = entry.split("&", 1)
                if len(pair) == 2:
                    rows.append((self._safe_int(pair[0], 0), pair[1]))
            encoded = bytearray(struct.pack("<H", len(rows)))
            for stat_type, raw_value in rows:
                encoded.extend(struct.pack("<B", stat_type & 0xFF))
                if stat_type == op(StatType.EXP):
                    encoded.extend(struct.pack("<d", float(raw_value)))
                else:
                    encoded.extend(struct.pack("<i", self._safe_int(raw_value, 0)))
            self.send_original_packet(ServerOpcode.UPDATE_STATS, bytes(encoded))
            return True
        if opcode == op(ServerOpcode.SKILL_BACK) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.SKILL_BACK,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        if opcode == op(ServerOpcode.MODIFY_INVENTORY_ITEM) and len(fields) >= 2:
            flag = self._safe_int(fields[1], -1)
            if flag == op(InventoryUpdateFlag.ADD) and len(fields) >= 6:
                slot = self._safe_int(fields[5], 0)
                item = self.store.state.inventory.get(slot)
                if item is None:
                    return True
                body = b"".join(
                    (
                        struct.pack(
                            "<BBBi",
                            flag,
                            self._safe_int(fields[3], 0),
                            self._safe_int(fields[4], 0),
                            slot,
                        ),
                        self._original_item_payload(item),
                    )
                )
            elif flag == op(InventoryUpdateFlag.UPDATE) and len(fields) >= 8:
                body = struct.pack(
                    "<BBBii hB",
                    flag,
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[6], 1),
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                    self._safe_int(fields[5], 0),
                    self._safe_int(fields[7], 1),
                )
            elif flag == op(InventoryUpdateFlag.MOVE) and len(fields) >= 5:
                body = struct.pack(
                    "<BiiB",
                    flag,
                    self._safe_int(fields[2], 0),
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                )
            elif flag == op(InventoryUpdateFlag.CLEAR) and len(fields) >= 5:
                body = struct.pack(
                    "<BBBi",
                    flag,
                    1 if fields[2].lower() in {"1", "true"} else 0,
                    self._safe_int(fields[3], 0),
                    self._safe_int(fields[4], 0),
                )
            elif flag in {
                op(InventoryUpdateFlag.MOVE_LING_QI),
                op(InventoryUpdateFlag.MOVE_REN_JU),
            } and len(fields) >= 6:
                destination = self._safe_int(fields[5], 0)
                item = self.store.state.inventory.get(destination)
                if item is None:
                    return True
                body = b"".join(
                    (
                        struct.pack(
                            "<BBii",
                            flag,
                            self._safe_int(fields[4], 0),
                            self._safe_int(fields[3], 0),
                            destination,
                        ),
                        self._original_item_payload(item),
                    )
                )
            else:
                return False
            self.send_original_packet(ServerOpcode.MODIFY_INVENTORY_ITEM, body)
            return True
        if opcode == op(ServerOpcode.NPC_TALK_EX) and len(fields) >= 3:
            data: dict[str, Any] = {}
            player_text = fields[3] if len(fields) > 3 else "-"
            menu = fields[4] if len(fields) > 4 else "-"
            selection = fields[5] if len(fields) > 5 else "-"
            if player_text != "-":
                data["text"] = player_text
            else:
                menu_rows: list[dict[str, Any]] = []
                for row in menu.split("@") if menu != "-" else ():
                    label, separator, raw_value = row.rpartition("&")
                    if separator:
                        menu_rows.append(
                            {"text": label, "value": self._safe_int(raw_value, -1)}
                        )
                if menu_rows:
                    data["menu"] = menu_rows
                selection_rows: list[dict[str, Any]] = []
                for row in selection.split("@") if selection != "-" else ():
                    values = row.split("&")
                    if len(values) < 3:
                        continue
                    quest_id = self._safe_int(values[1], 0)
                    selection_rows.append(
                        {
                            "text": values[0],
                            "value": self._safe_int(values[5], quest_id)
                            if len(values) > 5
                            else quest_id,
                            "tag": {
                                "quest": quest_id,
                                "status": self._safe_int(values[2], 0),
                                "loopId": self._safe_int(values[3], 0)
                                if len(values) > 3
                                else 0,
                                "loopCount": self._safe_int(values[4], 0)
                                if len(values) > 4
                                else 0,
                            },
                        }
                    )
                if selection_rows:
                    data["selection"] = selection_rows
            body = b"".join(
                (
                    struct.pack("<i", self._safe_int(fields[1], 0)),
                    self._original_utf(fields[2]),
                    build_original_object_buffer(data),
                )
            )
            self.send_original_packet(ServerOpcode.NPC_TALK_EX, body)
            return True
        if opcode == op(ServerOpcode.UPDATE_NPC_QUEST_STATUS) and len(fields) >= 3:
            self.send_original_packet(
                ServerOpcode.UPDATE_NPC_QUEST_STATUS,
                struct.pack(
                    "<ii",
                    self._safe_int(fields[1], 0),
                    self._safe_int(fields[2], 0),
                ),
            )
            return True
        if opcode == op(ServerOpcode.SHOW_QUEST_COMPLETION) and len(fields) >= 2:
            self.send_original_packet(
                ServerOpcode.SHOW_QUEST_COMPLETION,
                struct.pack("<i", self._safe_int(fields[1], 0)),
            )
            return True
        if opcode == op(ServerOpcode.SPAWN_NPC) and len(fields) >= 9:
            body = struct.pack(
                "<iihhBHhh",
                self._safe_int(fields[1], 0),
                self._safe_int(fields[2], 0),
                self._safe_int(fields[3], 0),
                self._safe_int(fields[4], 0),
                self._safe_int(fields[7], 0) & 0xFF,
                self._safe_int(fields[8], 0) & 0xFFFF,
                self._safe_int(fields[5], 0),
                self._safe_int(fields[6], 0),
            )
            self.send_original_packet(ServerOpcode.SPAWN_NPC, body)
            return True
        if opcode in {
            op(ServerOpcode.SPAWN_MONSTER),
            op(ServerOpcode.SPAWN_MONSTER_CONTROL),
        }:
            control = opcode == op(ServerOpcode.SPAWN_MONSTER_CONTROL)
            start = 2 if control else 2
            if control and len(fields) >= 3 and self._safe_int(fields[1], 0) == 0:
                self.send_original_packet(
                    ServerOpcode.SPAWN_MONSTER_CONTROL,
                    struct.pack("<Bi", 0, self._safe_int(fields[2], 0)),
                )
                return True
            if (
                not control
                and len(fields) >= 26
                and fields[1] == "arena-player"
            ):
                def arena_pairs(raw: str) -> list[tuple[int, int]]:
                    rows: list[tuple[int, int]] = []
                    for row in raw.split("@") if raw != "-" else ():
                        values = row.split("&")
                        if len(values) >= 2:
                            rows.append(
                                (
                                    self._safe_int(values[0], 0),
                                    self._safe_int(values[1], 0),
                                )
                            )
                    return rows

                arena_skills = arena_pairs(fields[21])
                arena_equipment = arena_pairs(fields[22])
                arena_shenqi = [
                    self._safe_int(value, 0)
                    for value in fields[25].split("@")
                    if fields[25] != "-" and value
                ]
                player_monster = bytearray(
                    struct.pack(
                        "<iBii hhBHHH?i hh",
                        self._safe_int(fields[2], 0),
                        self._safe_int(fields[3], 1) & 0xFF,
                        self._safe_int(fields[4], 0),
                        self._safe_int(fields[5], 0),
                        self._safe_int(fields[6], 0),
                        self._safe_int(fields[7], 0),
                        self._safe_int(fields[8], 0) & 0xFF,
                        self._safe_int(fields[9], 0) & 0xFFFF,
                        self._safe_int(fields[10], 0) & 0xFFFF,
                        self._safe_int(fields[11], 0) & 0xFFFF,
                        fields[12].lower() in {"1", "true", "yes"},
                        self._safe_int(fields[13], 1),
                        self._safe_int(fields[14], 0),
                        self._safe_int(fields[15], 0),
                    )
                )
                player_monster.extend(
                    struct.pack(
                        "<ii",
                        self._safe_int(fields[16], 0),
                        self._safe_int(fields[17], 1),
                    )
                )
                player_monster.extend(self._original_utf(fields[18]))
                player_monster.extend(
                    struct.pack(
                        "<iii",
                        self._safe_int(fields[19], 160),
                        self._safe_int(fields[20], 100),
                        len(arena_skills),
                    )
                )
                for skill_id, skill_level in arena_skills:
                    player_monster.extend(struct.pack("<ii", skill_id, skill_level))
                player_monster.extend(
                    struct.pack(
                        "<iiiH",
                        self.ARENA_PLAYER_MONSTER_EXTENSION_MAGIC,
                        self._safe_int(fields[23], 0),
                        self._safe_int(fields[24], 0),
                        len(arena_equipment),
                    )
                )
                for position, item_id in arena_equipment:
                    player_monster.extend(struct.pack("<ii", position, item_id))
                player_monster.extend(struct.pack("<H", len(arena_shenqi)))
                for item_id in arena_shenqi:
                    player_monster.extend(struct.pack("<i", item_id))
                self.send_original_packet(
                    ServerOpcode.SPAWN_MONSTER,
                    b"\x01" + bytes(player_monster),
                )
                return True
            if len(fields) < 27:
                return False

            def parse_pairs(raw: str, width: int) -> list[list[int]]:
                rows: list[list[int]] = []
                for raw_row in raw.split("@") if raw != "-" else ():
                    values = [self._safe_int(value, 0) for value in raw_row.split("&")]
                    if len(values) >= width:
                        rows.append(values[:width])
                return rows

            def parse_bool(raw: str) -> bool:
                return raw.lower() in {"1", "true", "yes"}

            forced_skills = parse_pairs(fields[start + 16], 3)
            elites = parse_pairs(fields[start + 17], 2)
            paths = [
                self._safe_int(value, 0)
                for value in fields[start + 18].split("@")
                if fields[start + 18] != "-" and value
            ]
            monster = bytearray(
                struct.pack(
                    "<iBii hhBHHH?i hhiiH",
                    self._safe_int(fields[start], 0),
                    self._safe_int(fields[start + 1], 0) & 0xFF,
                    self._safe_int(fields[start + 2], 0),
                    self._safe_int(fields[start + 3], 0),
                    self._safe_int(fields[start + 4], 0),
                    self._safe_int(fields[start + 5], 0),
                    self._safe_int(fields[start + 6], 0) & 0xFF,
                    self._safe_int(fields[start + 7], 0) & 0xFFFF,
                    self._safe_int(fields[start + 8], 0) & 0xFFFF,
                    self._safe_int(fields[start + 9], 0) & 0xFFFF,
                    parse_bool(fields[start + 10]),
                    self._safe_int(fields[start + 11], 0),
                    self._safe_int(fields[start + 12], 0),
                    self._safe_int(fields[start + 13], 0),
                    self._safe_int(fields[start + 14], 0),
                    self._safe_int(fields[start + 15], 0),
                    len(forced_skills),
                )
            )
            for skill_id, skill_level, skill_rate in forced_skills:
                monster.extend(struct.pack("<iii", skill_id, skill_level, skill_rate))
            monster.extend(struct.pack("<H", len(elites)))
            for attribute_type, value in elites:
                monster.extend(struct.pack("<ii", attribute_type, value))
            monster.extend(struct.pack("<H", len(paths)))
            for path_id in paths:
                monster.extend(struct.pack("<i", path_id))
            monster.extend(
                struct.pack(
                    "<b???hh",
                    self._safe_int(fields[start + 19], 0),
                    parse_bool(fields[start + 20]),
                    parse_bool(fields[start + 21]),
                    parse_bool(fields[start + 22]),
                    self._safe_int(fields[start + 23], 0),
                    self._safe_int(fields[start + 24], 0),
                )
            )
            if control:
                body = bytes(
                    [self._safe_int(fields[1], 1) & 0xFF, 0]
                ) + bytes(monster)
                self.send_original_packet(ServerOpcode.SPAWN_MONSTER_CONTROL, body)
            else:
                self.send_original_packet(ServerOpcode.SPAWN_MONSTER, b"\x00" + bytes(monster))
            return True
        return False

    def send_raw(self, payload: str) -> None:
        """Write one encoded packet atomically even if future timers also send."""
        if self._transport_closed:
            return
        payload = payload.replace("\u5355\u673a", "多人").replace(
            "\u55ae\u6a5f",
            "多人",
        )
        packet = build_amf3_string_packet(payload)
        with self.send_lock:
            if not self._enqueue_outbound_locked(packet):
                return
        _trace_packet("send", payload)


    def _定值部位逐条(self, definition: EquipmentDefinition) -> list[dict[str, Any]]:
        """`plus.stage<N>.<部位>` 里**全是定值**条目（`valueFrom == valueTo`）的部位 —— **逐条给**：
        不掷、不从池子里抽、也**不看 `count`**（这一阶有几条就是几条）。

        今天只有玉链 `EquipS1`（`1200010~1200060`）是这种（全表扫过：其余 16 个部位名都是区间）。
        原版这张表**按阶增长**（1/2/3/4/5/5/5 条）、每条都是定值 ⇒ 它就是**定义表**不是池子：
        "这一阶的玉链带这一阶这几条"。所以判据是**数据自己**（值定不定），不按部位名写死。

        ⚠️ 参考那个 `JADE_CHAIN_BASE_ATTRIBUTES` 常量**不取**：它的前五阶 `atk` 是抄这张表的、
        其余是作者外推，且**阶6 `atk` 写 60 而原表是 100**，对不上。用户 2026-10-09 拍板照原表。

        现状对照（改前）：玉链走的是"部位池可重复抽"，阶1 池里只有 1 条 ⇒ 会抽出 **6 行一模一样的
        `atk 10`**；GM 直接发的则是 **0 条**。两条都是错的。
        """
        条 = [v for _, v in sorted(self._plus_stage_config(definition).items())
              if isinstance(v, dict)]
        if not 条 or not all(v.get("valueFrom") == v.get("valueTo") for v in 条):
            return []
        return 条

    def _整阶兜底(self, definition: EquipmentDefinition, count: int) -> list[dict[str, Any]]:
        """**整 stage 去重类型池** —— 该部位在 `plus.stage<N>` 里**没有**候选时的兜底。

        参考（Nya V2.6）原话：`A slot only authors 3-4 candidate types, so top the list up
        from the whole stage's deduplicated type pool when more attributes are needed.`
        昆虫 `KunChong`(131) 这类没有部位候选的装备就走这条（§3.95）：

          按 stage 里**部位名字典序**、每个部位内**按序号升序**扫一遍 → 取每个**属性 id 的
          第一条**配置 → 按序补到 `count` 条（**不重复**，类型与区间都取那一条自己的）。

        与参考存档逐条吻合：紫昆虫 `1310001` = `[[4,4],[6,2],[2,10],[5,7],[7,11],[1,22]]`
        —— 类型序 `atk,bsk,maxmp,def,avd,maxhp` 正是上面那个扫描序，6 个值全落在 stage1 区间内。

        ⚠️ 这个方法**定义在类尾**不是随手放的：本文件有 118 处 `fake_flash_server.py:NNNN`
        行号引用，插在 `_generate_plus_attributes` 旁边会让它们集体漂移。§3.94 立的规矩是
        **同行级手术、行号 0 漂移**，所以新方法只能往文件尾部放（尾部之后没有行号引用）。
        """
        stage_root = GAME_DATA_CATALOG.get_equipment_system_config("plus").get(
            f"stage{definition.stage}")
        if count <= 0 or not isinstance(stage_root, dict):
            return []
        出: list[dict[str, Any]] = []
        见过: set[str] = set()
        for _, 部位 in sorted(stage_root.items()):
            if not isinstance(部位, dict):
                continue
            for _, 条 in sorted(部位.items()):
                if not isinstance(条, dict):
                    continue
                名 = str(条.get("type") or "").lower()
                if not 名 or 名 in 见过 or 名 not in EQUIPMENT_ATTRIBUTE_BY_NAME:
                    continue
                见过.add(名)
                出.append(条)
                if len(出) >= count:
                    return 出
        return 出

session_items.FakeFlashSession = FakeFlashSession


session_combat.FakeFlashSession = FakeFlashSession


session_equipment.FakeFlashSession = FakeFlashSession


session_battles.FakeFlashSession = FakeFlashSession


session_shop.FakeFlashSession = FakeFlashSession


session_social.FakeFlashSession = FakeFlashSession


session_quests.FakeFlashSession = FakeFlashSession


session_pets.FakeFlashSession = FakeFlashSession


session_monsters.FakeFlashSession = FakeFlashSession


DEFAULT_HUB = MultiplayerHub()


def serve_flash_policy_forever() -> None:
    """Serve the master socket policy required by the native Flash plug-in."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((FLASH_POLICY_HOST, FLASH_POLICY_PORT))
        except OSError as exc:
            if getattr(exc, "winerror", None) == 10048 or exc.errno in {48, 98, 10048}:
                print(
                    f"Flash policy port {FLASH_POLICY_HOST}:{FLASH_POLICY_PORT} is already in use; "
                    "reusing the existing policy service",
                    flush=True,
                )
                return
            raise
        server.listen()
        print(
            f"Native Flash policy server listening on "
            f"{FLASH_POLICY_HOST}:{FLASH_POLICY_PORT}",
            flush=True,
        )
        while True:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(2.0)
                request = bytearray()
                try:
                    while len(request) <= len(POLICY_REQUEST):
                        chunk = conn.recv(len(POLICY_REQUEST) + 1 - len(request))
                        if not chunk:
                            break
                        request.extend(chunk)
                        if b"\0" in chunk:
                            break
                    if bytes(request).rstrip(b"\0") == POLICY_REQUEST:
                        conn.sendall(POLICY_RESPONSE)
                except (OSError, TimeoutError):
                    continue


def _serve_connections(port: int, lan_ip: str, label: str) -> None:
    """Accept one logical endpoint while sharing the same world and account state."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((SERVER_HOST, port))
        server.listen()
        print(f"{label} listening on {SERVER_HOST}:{port}", flush=True)
        while True:
            conn, address = server.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            session = FakeFlashSession(
                conn,
                address,
                lan_ip,
                DEFAULT_STORE,
                DEFAULT_HUB,
            )
            threading.Thread(target=session.run, daemon=True).start()


def equipment_plus_stage_rows(definition: Any) -> list[dict[str, Any]]:
    """`plus.stage<阶>.<部位>` 的候选条目（按序号）。没有部位表时返回空表。"""
    plus_root = GAME_DATA_CATALOG.get_equipment_system_config("plus")
    stage_root = plus_root.get(f"stage{int(definition.stage)}")
    type_root = (
        stage_root.get(definition.type_name) if isinstance(stage_root, dict) else None
    )
    if not isinstance(type_root, dict):
        return []
    return [value for _, value in sorted(type_root.items()) if isinstance(value, dict)]


def _equipment_plus_stage_fallback(
    definition: Any, count: int
) -> list[dict[str, Any]]:
    """部位表缺候选时，按整阶去重类型池补到 `count` 条（与会话 `_整阶兜底` 同口径）。"""
    plus_root = GAME_DATA_CATALOG.get_equipment_system_config("plus")
    stage_root = plus_root.get(f"stage{int(definition.stage)}")
    if count <= 0 or not isinstance(stage_root, dict):
        return []
    picked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _, type_root in sorted(stage_root.items()):
        if not isinstance(type_root, dict):
            continue
        for _, row in sorted(type_root.items()):
            if not isinstance(row, dict):
                continue
            name = str(row.get("type") or "").lower()
            if not name or name in seen or name not in EQUIPMENT_ATTRIBUTE_BY_NAME:
                continue
            seen.add(name)
            picked.append(row)
            if len(picked) >= count:
                return picked
    return picked


def roll_equipment_plus_attributes(
    definition: Any, count: int, rng: Any
) -> list[list[int]]:
    """按原表为一件装备掷 `count` 条附加属性。

    口径与会话内 `_generate_plus_attributes` 一致：定值部位（玉链）逐条给；
    其余部位池内**可重复**抽（紫装 6 条而池里只有 3~4 条类型）；没有部位表走整阶兜底。
    GM 发放走这条（`gm_admin._apply_purple_equipment_profile`），避免"只抄表里那 3~4 条"。
    """
    if count <= 0:
        return []
    rows = equipment_plus_stage_rows(definition)
    if rows and all(row.get("valueFrom") == row.get("valueTo") for row in rows):
        chosen = rows
    elif rows:
        chosen = [rng.choice(rows) for _ in range(count)]
    else:
        chosen = _equipment_plus_stage_fallback(definition, count)
    attributes: list[list[int]] = []
    for row in chosen:
        attribute = EQUIPMENT_ATTRIBUTE_BY_NAME.get(str(row.get("type") or "").lower())
        if attribute is None:
            continue
        low = int(row.get("valueFrom") or 1)
        high = max(low, int(row.get("valueTo") or low))
        attributes.append([int(attribute), int(rng.randint(low, high))])
    return attributes


def serve_forever() -> None:
    """Start login/channel listeners and create one thread per connection."""
    if os.environ.get("NARUTO_ENABLE_SIMULATED_PLAYERS") == "1":
        from simulated_player_ai import start_simulated_players

        start_simulated_players(sys.modules[__name__], DEFAULT_HUB)
    lan_ip = detect_lan_ip()
    auxiliary_ports = {
        port: label
        for port, label in (
            (NATIVE_LOGIN_PORT, "Native Flash login server"),
            (CHANNEL_PORT, "Native Flash channel server"),
        )
        if port != SERVER_PORT
    }
    for port, label in auxiliary_ports.items():
        threading.Thread(
            target=_serve_connections,
            args=(port, lan_ip, label),
            name=f"native-flash-server-{port}",
            daemon=True,
        ).start()
    print(f"Returning game-server IP {lan_ip}:{CHANNEL_PORT}", flush=True)
    _serve_connections(SERVER_PORT, lan_ip, "Multiplayer Flash login server")


if __name__ == "__main__":
    serve_forever()
