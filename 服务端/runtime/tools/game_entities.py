"""The plain records the rules work on: an inventory item, a learned skill, a pet and the pet enums. Data only; no behaviour that needs a session."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from game_data_catalog import EquipmentAttribute


class PetTemplateId(IntEnum):
    """Pet templates used by the local starter and original soul-fusion tab."""

    STARTER_DOG = 101
    THREE_TAILS = 401
    FOUR_TAILS = 402
    EIGHT_TAILS = 403
    NINE_TAILS = 404


class PetPosition(IntEnum):
    """Original CocoPet inventory positions that determine its visible status."""

    ATTACHED = 0
    BAG = 1
    ATTACKING = 125


@dataclass
class InventoryItem:
    """One persisted bag or equipment slot."""

    item_id: int
    slot: int
    quantity: int = 1
    unique_id: int = 0
    can_trade: bool = True
    aptitude: int = 2
    max_endure: int = 100
    endure: int = 100
    base_attr_type: int = int(EquipmentAttribute.ATTACK)
    base_attr_value: int = 40
    born_attr_value: int = 0
    strength_value: int = 0
    plus_attributes: list[list[int]] = field(default_factory=list)
    tale_attr_type: int = -1
    tale_attr_value: int = 0
    special_attributes: list[list[int]] = field(default_factory=list)
    special_level: int = 0
    special_effect_type: int = 0
    afterimage_flag: int = 0
    forge_additive_ratio: int = 0
    inlays: list[list[int]] = field(default_factory=list)
    strength_level: int = 0
    strength_info: list[bool] = field(default_factory=list)
    crash_time: int = 0
    carve_id: int = 0
    carve_type: int = 0
    carve_value: int = 0
    stageup120_percent: int = 0
    reforge_time: int = 0
    zb_ling_hua: int = 0
    myth_forge_type: int = 0
    myth_forge_count: int = 0
    myth_wuxing: int = 0
    myth_skill_id: int = 0
    myth_skill_level: int = 0
    myth_wuxing_level: int = 0
    myth_attributes: list[list[int]] = field(default_factory=list)


@dataclass
class SkillState:
    """One learned skill and its persisted original-client levels."""

    skill_id: int
    level: int = 1
    master_level: int = 0


@dataclass
class PetState:
    """Persisted starter-pet state used by the original pet list and map actor."""

    unique_id: int = 90_001
    item_id: int = int(PetTemplateId.STARTER_DOG)
    name: str = "忍犬"
    level: int = 1
    experience: int = 0
    position: int = int(PetPosition.ATTACHED)
    fullness: int = 100
    aptitude: int = 4
    savvy: int = 1
    blessing: int = 0
    dream: int = 0
    can_trade: bool = False
    potential_real_atk: int = 20
    potential_real_def: int = 15
    potential_real_dex: int = 10
    potential_real_str: int = 15
    potential_total_atk: int = 80
    potential_total_def: int = 80
    potential_total_dex: int = 80
    potential_total_str: int = 80
    skills: dict[int, SkillState] = field(
        default_factory=lambda: {101: SkillState(skill_id=101)}
    )
    equipment: dict[int, InventoryItem] = field(default_factory=dict)
