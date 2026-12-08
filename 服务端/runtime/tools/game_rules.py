"""The game's rules as functions: experience per level, damage and resistance curves, element advantage, pet growth, skill mastery,
strengthening values, drop and reward probabilities.

Each one takes what it needs as arguments and returns a number (or a yes/no); none reads or changes a player's session, so the server, the robots, the
tests and a client-side preview can all ask the same question and get the same answer. Where a rule needs a fixed table it reads it from the catalog."""
from __future__ import annotations

import math
from typing import Any
from game_data_catalog import EquipmentAttribute, EquipmentDefinition, EquipmentPosition, GAME_DATA_CATALOG, MonsterState, PROJECT_SPECIAL_SKILL_BALANCE, PetEquipmentPosition, SkillDefinition, project_special_skill_cost_scale_bp
from game_entities import (
    InventoryItem,
    PetPosition,
    PetState,
    PetTemplateId,
    SkillState,
)


def project_special_skill_mp_cost(skill_id: int, level: int, max_mp: int) -> int:
    balance = PROJECT_SPECIAL_SKILL_BALANCE[skill_id]
    base_cost = max(1, round(max(0, max_mp) * balance["max_mp_percent"] / 100.0))
    return max(1, base_cost * project_special_skill_cost_scale_bp(skill_id, level) // 10_000)


# A reward is announcement-worthy because its actual single-roll probability is
# rare, not because its item price, aptitude, or category happens to look costly.
RARE_REWARD_ANNOUNCEMENT_MAX_PPM = 50_000


EXP_BY_LEVEL = (
    0, 20, 84, 190, 355, 591, 914, 1196, 1602, 2163, 2595, 3114,
    3736, 4483, 5379, 6454, 7744, 9292, 11150, 13380, 16056, 19267, 23120, 27744,
    33292, 39950, 47940, 57528, 69033, 82839, 99406, 119287, 143144, 171772,
    206126, 247351, 296821, 356185, 427422, 512906, 615487, 738584, 886300, 1063560,
    1276272, 1531526, 1837831, 2205397, 2646476, 3175771, 4128502, 5367052,
    6977167, 9070317, 11791412, 15328835, 19927485, 25905730, 33677449, 43780683,
    56914887, 73989353, 96186158, 125042005, 161579278, 207539985, 264974623,
    336273907, 424197829, 531900131, 662945974, 821320310, 1011424272, 1238056786,
    1506378619, 1821856243, 2190183243, 2617177530, 3108653368, 3670268179,
    4307345242, 5024674709, 5826296799, 6715272518, 7693448725, 8761225729,
    9917336755, 11158649477, 12480000272, 13874071828, 15331324175, 16839988062,
    18386127873, 19953778989, 21525161736, 23080970902, 24600736430, 26063247428,
    27447028312, 28730852863, 29894279463, 31090050642, 32333652667, 33626998774,
    34972078725, 36370961874, 37825800349, 39338832363, 40912385657, 42548881084,
    44250836327, 46020869780, 47861704571, 49776172754, 51767219664, 53837908451,
    55991424789, 58231081780, 60560325051, 62982738054, 65502047576,
)


ROSE_ITEM_ID = 16_000_143


BLUE_ROSE_ITEM_ID = 16_000_149


FLOWER_GIFT_OPTIONS = {
    1: {"item_id": ROSE_ITEM_ID, "exp_rate": 0.3, "cost": 1_000, "friendly": 1},
    20: {"item_id": ROSE_ITEM_ID, "exp_rate": 9.0, "cost": 20, "friendly": 20},
    99: {"item_id": BLUE_ROSE_ITEM_ID, "exp_rate": 0.0, "cost": 1, "friendly": 500},
}







SPECIAL_MOUSE_HITS_TO_KILL = 5


def safe_int(value: Any, default: int) -> int:
    """Convert integer-like protocol numbers without disconnecting on bad UI input."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def flower_experience(count: int, level: int) -> int:
    """Resolve GameData's flower expbase against the sender's level."""
    option = FLOWER_GIFT_OPTIONS.get(int(count))
    if option is None:
        return 0
    required = experience_required_for_level(int(level))
    return max(0, round(required * float(option["exp_rate"])))


def spirit_level_for_experience(item_id: int, experience: int) -> int:
    level = 1
    for candidate in range(2, 21):
        threshold = GAME_DATA_CATALOG.spirit_level_threshold(
            item_id, candidate
        )
        if threshold > 0 and experience >= threshold:
            level = candidate
    return level


def defence_skill_probability(skill_id: int, skill_level: int) -> float:
    """Return the original resistance percentage for one learned defence skill."""
    definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
    if definition is None or skill_level <= 0:
        return 0.0
    if skill_id == 2_010 and skill_level > 60:
        return min(100.0, 90.0 + (skill_level - 60) * 0.25)
    return min(
        100.0,
        definition.defence_probability_base
        + definition.defence_probability_per_level * skill_level,
    )


def pet_evolution_success_chance(pet: PetState,
    config: dict[str, Any],
) -> int:
    """Apply the client-described blessing thresholds to the authored base chance."""
    base = min(
        100,
        max(
            0,
            safe_int(config.get("probability"), 0),
        ),
    )
    blessing_config = (
        config.get("zhufu") if isinstance(config.get("zhufu"), dict) else {}
    )
    guaranteed_at = max(0, safe_int(blessing_config.get("reqZhuFu2"), 0))
    starts_at = max(0, safe_int(blessing_config.get("reqZhuFu1"), 0))
    if guaranteed_at <= 0 or pet.blessing < starts_at:
        return base
    if pet.blessing >= guaranteed_at:
        return 100
    span = max(1, guaranteed_at - starts_at)
    bonus = (100 - base) * (pet.blessing - starts_at) / span
    return min(100, max(base, round(base + bonus)))


def should_announce_reward_probability(probability_ppm: int) -> bool:
    """Return whether one independently rolled reward is rare enough to announce."""
    return 0 < int(probability_ppm) <= RARE_REWARD_ANNOUNCEMENT_MAX_PPM


def increase_skill_mastery(
    skill_state: SkillState,
    definition: SkillDefinition,
    amount: int = 1,
) -> bool:
    """Increase mastery without exceeding the next upgrade's authored total."""
    _, mastery_cap = definition.upgrade_requirements(skill_state.level + 1)
    normalized = max(0, min(skill_state.master_level, mastery_cap))
    if mastery_cap <= 0:
        normalized = max(0, skill_state.master_level)
    new_value = min(mastery_cap, normalized + max(0, amount))
    if mastery_cap <= 0:
        new_value = normalized
    changed = new_value != skill_state.master_level
    skill_state.master_level = new_value
    return changed


def monster_damage_amount(monster: MonsterState, requested_damage: int) -> int:
    """Make wealth and essence mice take exactly one fifth of max HP per hit."""
    if requested_damage <= 0 or monster.hp <= 0:
        return 0
    damage = (
        max(1, monster.max_hp // SPECIAL_MOUSE_HITS_TO_KILL)
        if is_five_hit_mouse_template(monster.template_id)
        else max(1, requested_damage)
    )
    return min(monster.hp, damage)


def semantic_monster_drop_probability_ppm(monster_level: int,
    boss: bool,
    item_id: int,
) -> int:
    """Return the per-roll probability of one semantic drop, independent of value."""
    if not boss:
        return 1_000_000
    pools = GAME_DATA_CATALOG.drop_candidates_by_kind(monster_level, boss)
    category_rates = {
        "consumable": 35,
        "equipment": 55,
        "skill": 10,
    }
    probability_ppm = 0
    for kind, category_percent in category_rates.items():
        candidates = tuple(pools.get(kind, ()))
        if not candidates:
            continue
        occurrences = candidates.count(item_id)
        if occurrences <= 0:
            continue
        probability_ppm += round(
            category_percent * 10_000 * occurrences / len(candidates)
        )
    return min(1_000_000, probability_ppm)


def experience_required_for_level(level: int) -> int:
    """Return the original Flash current-level experience threshold."""
    if 0 < level < len(EXP_BY_LEVEL):
        return EXP_BY_LEVEL[level]
    return 0


def supports_standard_equipment_forge(
    definition: EquipmentDefinition,
) -> bool:
    """Match the equipment types accepted by the client's normal forge panels."""
    if isinstance(definition.position, PetEquipmentPosition):
        return (definition.item_id // 10_000) % 100 != 5
    return definition.position in {
        EquipmentPosition.WEAPON,
        EquipmentPosition.GLOVES,
        EquipmentPosition.CLOTHES,
        EquipmentPosition.HEADBAND,
        EquipmentPosition.BELT,
        EquipmentPosition.SHOES,
        EquipmentPosition.HAT,
        EquipmentPosition.RING,
        EquipmentPosition.BRACELET,
        EquipmentPosition.BAG,
        EquipmentPosition.CLOAK,
        EquipmentPosition.NECKLACE,
    } and (definition.item_id // 10_000) % 100 != 21


def apply_independent_percentage_bonuses(
    base_value: int,
    *rates: float,
    flat_bonus: int = 0,
) -> int:
    """Apply every percentage to one flat subtotal so bonuses never compound."""
    base = max(0, base_value)
    total_rate = sum(rates)
    return max(1, base + round(base * total_rate / 100.0) + flat_bonus)


def pet_passive_attribute_rate(pet: PetState, attribute_name: str) -> int:
    """Return the original per-level percentage from passive pet skills 201-208."""
    total = 0
    pet_skills = GAME_DATA_CATALOG._get_skill_section("PetSkill")
    for skill in pet.skills.values():
        raw_skill = pet_skills.get(str(skill.skill_id))
        skill_info = raw_skill.get("info") if isinstance(raw_skill, dict) else None
        type_attribute = (
            skill_info.get("type_attr") if isinstance(skill_info, dict) else None
        )
        if not isinstance(type_attribute, dict):
            continue
        if str(type_attribute.get("type") or "").lower() != attribute_name.lower():
            continue
        total += safe_int(type_attribute.get("valueLevel"), 0) * max(
            0, skill.level
        )
    return total


def pet_attack_bonus(potential: int, level: int) -> int:
    """Calculate the original PetAddValue attack/evasion curve."""
    if potential > 1400:
        potential = potential * 0.82 + 213
    return max(0, int((2 * potential / 300 + 0.003) * level + 0.0000388 * potential**2 + 0.018 * potential - 0.231))


def pet_defence_bonus(potential: int, level: int) -> int:
    """Calculate the original PetAddValue defence curve."""
    if potential > 1400:
        potential = potential * 0.772 + 346
    return max(0, int((0.006 * potential - 0.005) * level + 0.000032 * potential**2 + 0.008 * potential + 0.905))


def pet_critical_bonus(potential: int, level: int) -> int:
    """Calculate the original PetAddValue critical curve."""
    if potential > 1000:
        potential = potential * 0.5 + 500
    return max(0, int((0.0005 * potential - 0.004) * level + 0.0000121 * potential**2 - 0.007 * potential + 5.634))


def pet_hp_bonus(potential: int, level: int) -> int:
    """Calculate the original PetAddValue maximum-HP curve."""
    if potential > 1400:
        potential = potential * 0.715 + 417
    return max(0, int((0.02 * potential - 0.002) * level + 0.00012 * potential**2 + 0.057 * potential - 2.803))


def pet_mp_bonus(potential: int, level: int) -> int:
    """Calculate the original PetAddValue maximum-MP curve."""
    if potential > 1400:
        potential = potential * 0.649 + 508
    return max(0, int((0.004 * potential - 0.003) * level + 0.0000384 * potential**2 + 0.0191 * potential - 1.232))


def gift_reward_probability_ppm(
    reward: dict[str, int],
    rewards: list[dict[str, int]],
) -> int:
    """Return one random-package row's actual weight share on a ppm scale."""
    if not rewards:
        return 0
    total_weight = sum(max(0, int(row.get("weight", 0))) for row in rewards)
    if total_weight <= 0:
        return round(1_000_000 / len(rewards))
    weight = max(0, int(reward.get("weight", 0)))
    return min(1_000_000, round(weight * 1_000_000 / total_weight))


def is_high_level_skill(definition: SkillDefinition) -> bool:
    """Match advanced skills whose acquisition is worthy of a world notice."""
    return (
        definition.required_level >= 50
        or definition.required_mai > 0
        or definition.required_xielunyan > 0
        or definition.required_family_contribution > 0
    )


def level_attribute_baseline() -> tuple[int, int, int, int]:
    """Levels grant distributable points and no automatic base attributes."""
    return (0, 0, 0, 0)


def monster_hp_percent(monster: MonsterState) -> int:
    """Positive HP must never display as 0%: the client treats 0% as dead and stops attacking."""
    if monster.max_hp <= 0 or monster.hp <= 0:
        return 0
    return max(1, int(math.ceil(monster.hp * 100.0 / monster.max_hp)))


def is_five_hit_mouse_template(template_id: int) -> bool:
    """Match every wealth mouse and the Fate's Choice essence mouse."""
    return is_wealth_mouse_family(template_id) or template_id == 4_300_000


def is_wealth_mouse_family(template_id: int) -> bool:
    """Match every GameData row that shares the original wealth-mouse body."""
    return 4_100_000 <= template_id <= 4_100_019
