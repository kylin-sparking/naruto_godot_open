"""The map module: a ladder joins two floors and the path finder names the first step; the module needs neither the server nor the game data."""
import os
import subprocess
import sys
import unittest
from pathlib import Path


def loads_without_the_server(module_name: str) -> bool:
    """Import the module in a fresh interpreter and say whether the server module stayed out of it."""
    code = (
        "import sys; sys.path.insert(0, '.'); "
        f"import {module_name}; "
        "sys.exit(1 if 'fake_flash_server' in sys.modules else 0)"
    )
    return subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).resolve().parent), timeout=120, env={k: v for k, v in os.environ.items() if not k.startswith(("NARUTO", "PICTO"))}).returncode == 0


def build_map(world_map):
    footholds = {
        1: world_map.FootholdState(1, 0, 500, 400, 500),     # the lower floor
        2: world_map.FootholdState(2, 0, 300, 400, 300),     # the upper floor
        3: world_map.FootholdState(3, 600, 300, 900, 300),   # a floor with no way to it
    }
    ladder = world_map.LadderRopeState(1, 200, 300, 500, True)
    return world_map.MapDefinition(
        map_id=1, name="test", return_map_id=1, required_level=1, portals={},
        footholds=footholds, ladder_ropes=(ladder,), npcs=(), monsters=(), items=(),
    )


class WorldMapTests(unittest.TestCase):
    def test_the_module_loads_without_the_server(self):
        self.assertTrue(loads_without_the_server("world_map"))

    def test_the_first_step_from_the_lower_to_the_upper_floor_is_the_ladder(self):
        import world_map
        self.assertEqual(build_map(world_map).monster_path_next_edge(1, 2), (2, "ladder", 200))

    def test_a_floor_nothing_leads_to_has_no_path(self):
        import world_map
        self.assertIsNone(build_map(world_map).monster_path_next_edge(1, 3))

    def test_a_spawn_is_put_on_the_floor_below_it(self):
        import world_map
        self.assertEqual(build_map(world_map).ground_position(100, 290), (100, 300, 2))

    def test_the_catalog_hands_out_the_same_map_class(self):
        import game_data_catalog
        import world_map
        self.assertIs(game_data_catalog.MapDefinition, world_map.MapDefinition)


if __name__ == "__main__":
    unittest.main()
