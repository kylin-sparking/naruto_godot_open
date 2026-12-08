"""The numbers module stands on its own: it loads without the server and the server hands out the same objects."""
import sys
import unittest


class GameDataCatalogModuleTests(unittest.TestCase):
    def test_the_catalog_loads_without_importing_the_server(self):
        sys.modules.pop("fake_flash_server", None)
        import game_data_catalog
        self.assertIsNotNone(game_data_catalog.GAME_DATA_CATALOG.get_item_definition(1010013))
        self.assertNotIn("fake_flash_server", sys.modules)

    def test_the_server_exposes_the_same_catalog_and_definitions(self):
        import fake_flash_server
        import game_data_catalog
        self.assertIs(fake_flash_server.GAME_DATA_CATALOG, game_data_catalog.GAME_DATA_CATALOG)
        self.assertIs(fake_flash_server.MonsterDefinition, game_data_catalog.MonsterDefinition)


if __name__ == "__main__":
    unittest.main()
