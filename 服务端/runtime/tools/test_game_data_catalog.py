"""The numbers module stands on its own: it loads without the server and the server hands out the same objects."""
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


class GameDataCatalogModuleTests(unittest.TestCase):
    def test_the_catalog_loads_without_importing_the_server(self):
        self.assertTrue(loads_without_the_server("game_data_catalog"))

    def test_the_server_exposes_the_same_catalog_and_definitions(self):
        import fake_flash_server
        import game_data_catalog
        self.assertIs(fake_flash_server.GAME_DATA_CATALOG, game_data_catalog.GAME_DATA_CATALOG)
        self.assertIs(fake_flash_server.MonsterDefinition, game_data_catalog.MonsterDefinition)


if __name__ == "__main__":
    unittest.main()
