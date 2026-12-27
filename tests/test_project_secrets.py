import unittest
from unittest.mock import mock_open, patch

from utils.kma_weather import load_kma_api_key
from utils.live_operations import load_neon_database_url
from utils.promotion_map import get_kakao_map_js_key
from utils.relocation_route_ui import get_kakao_api_key


class ProjectSecretsTests(unittest.TestCase):
    def test_uses_project_toml_with_requested_names(self):
        config = b'\n'.join([
            b'weather_api_key = "fixture-weather"',
            b'Neon_key = "fixture-neon"',
            b'KAKAO_MAP_JAVASCRIPT_KEY = "fixture-map"',
            b'KAKAO_MOBILITY_REST_API_KEY = "fixture-route"',
        ])
        with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.open", mock_open(read_data=config)):
            self.assertEqual(load_kma_api_key(), "fixture-weather")
            self.assertEqual(load_neon_database_url(), "fixture-neon")
            self.assertEqual(get_kakao_map_js_key(), "fixture-map")
            self.assertEqual(get_kakao_api_key(), "fixture-route")

    def test_preserves_environment_variable_precedence(self):
        config = b'weather_api_key = "local"\nNeon_key = "local"\n'
        with (patch.dict("os.environ", {"KMA_API_KEY": "env-weather", "DATABASE_URL": "env-neon"}, clear=True),
              patch("pathlib.Path.open", mock_open(read_data=config))):
            self.assertEqual(load_kma_api_key(), "env-weather")
            self.assertEqual(load_neon_database_url(), "env-neon")

    def test_canonical_neon_value_supersedes_aliases_in_all_surfaces(self):
        config = b'NEON_DATABASE_URL = "operating-db"\nNeon_key = "legacy-db"\n'
        with (patch.dict("os.environ", {"DATABASE_URL": "other-db"}, clear=True),
              patch("pathlib.Path.open", mock_open(read_data=config))):
            self.assertEqual(load_neon_database_url(), "operating-db")
