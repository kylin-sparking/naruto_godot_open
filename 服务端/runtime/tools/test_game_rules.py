"""The rules as plain functions: the same question always gets the same answer, with no session in sight. Golden values are the original game's."""
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

import game_rules

GODOT_EXP_TABLE = Path(__file__).resolve().parents[3] / "脚本" / "单例" / "等级经验表.gd"


class ExperienceTests(unittest.TestCase):
    def test_the_first_levels_follow_the_original_table(self):
        self.assertEqual([game_rules.experience_required_for_level(level) for level in (1, 2, 3, 10, 120)], [20, 84, 190, 2595, 65_502_047_576])

    def test_level_zero_and_levels_off_the_table_need_nothing(self):
        self.assertEqual((game_rules.experience_required_for_level(0), game_rules.experience_required_for_level(len(game_rules.EXP_BY_LEVEL)), game_rules.experience_required_for_level(-3)), (0, 0, 0))

    @unittest.skipUnless(hasattr(game_rules, "EXTENDED_LEVEL_CAP"), "this server stops at the original level cap")
    def test_the_curve_past_the_original_cap_grows_four_percent_a_level(self):
        self.assertEqual(game_rules.EXP_BY_LEVEL[121], int(game_rules.EXP_BY_LEVEL[120] * 1.04))
        self.assertEqual(game_rules.MAX_CHARACTER_LEVEL, game_rules.EXTENDED_LEVEL_CAP)

    @unittest.skipUnless(GODOT_EXP_TABLE.is_file(), "only inside the Godot repository")
    def test_the_first_121_entries_are_the_ones_the_godot_client_uses(self):
        numbers = [int(n) for n in re.findall(r"\d+", GODOT_EXP_TABLE.read_text(encoding="utf-8").split("const 需要经验 := [", 1)[1].split("]", 1)[0])]
        self.assertEqual(tuple(numbers), game_rules.EXP_BY_LEVEL[:len(numbers)])


@unittest.skipUnless(hasattr(game_rules, "ratio_damage"), "this server has no ratio damage curve")
class CombatCurveTests(unittest.TestCase):
    def test_a_critical_or_evasion_stat_counts_per_mille_up_to_half_and_never_reaches_certainty(self):
        self.assertEqual([game_rules.combat_rate(v) for v in (0, 250, 500, 1000, 2500)], [0.0, 0.25, 0.5, 0.75, 0.9])
        self.assertLess(game_rules.combat_rate(10**9), 1.0)

    def test_a_negative_stat_is_no_stat(self):
        self.assertEqual(game_rules.combat_rate(-50), 0.0)

    def test_a_defence_equal_to_the_attack_halves_the_blow(self):
        self.assertEqual((game_rules.ratio_damage(100, 100), game_rules.ratio_damage(100, 0), game_rules.ratio_damage(0, 50)), (50, 100, 0))

    def test_more_defence_never_lets_more_through(self):
        blows = [game_rules.ratio_damage(500, defence) for defence in range(0, 3000, 100)]
        self.assertEqual(blows, sorted(blows, reverse=True))


@unittest.skipUnless(hasattr(game_rules, "element_damage_factor"), "this server has no element advantage rule")
class ElementTests(unittest.TestCase):
    def test_the_stronger_element_hits_harder_and_the_weaker_softer(self):
        self.assertEqual(game_rules.element_damage_factor("fire", 10, "wind"), 1.3)
        self.assertEqual(game_rules.element_damage_factor("wind", 10, "fire"), 0.7)

    def test_above_level_50_being_countered_is_turned_around(self):
        self.assertEqual(game_rules.element_damage_factor("wind", 51, "fire"), 1.3)

    def test_no_element_on_either_side_is_neutral(self):
        self.assertEqual((game_rules.element_damage_factor(None, 10, "fire"), game_rules.element_damage_factor("fire", 10, None)), (1.0, 1.0))


@unittest.skipUnless(hasattr(game_rules, "pet_attack_curve"), "this server has no pet growth curve")
class PetAndRewardTests(unittest.TestCase):
    def test_pet_growth_rises_with_potential_and_with_level(self):
        self.assertLess(game_rules.pet_attack_curve(500, 10), game_rules.pet_attack_curve(900, 10))
        self.assertLess(game_rules.pet_attack_curve(500, 10), game_rules.pet_attack_curve(500, 100))

    def test_only_rare_rewards_are_announced(self):
        self.assertEqual([game_rules.should_announce_reward_probability(p) for p in (0, 1, 50_000, 50_001)], [False, True, True, False])


class StandsAloneTests(unittest.TestCase):
    def test_the_module_loads_without_the_server(self):
        code = "import sys; sys.path.insert(0, '.'); import game_rules; sys.exit(1 if 'fake_flash_server' in sys.modules else 0)"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NARUTO", "PICTO"))}
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parent), env=env, timeout=120).returncode, 0)

    def test_the_server_still_answers_through_its_old_names(self):
        import fake_flash_server
        self.assertEqual(fake_flash_server.FakeFlashSession._experience_required_for_level(10), game_rules.experience_required_for_level(10))
        self.assertIs(fake_flash_server.experience_required_for_level, game_rules.experience_required_for_level)


if __name__ == "__main__":
    unittest.main()
