import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from env_loader import load_env_file


class EnvLoaderTests(unittest.TestCase):
    def test_loads_values_without_overwriting_existing_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ".env"
            path.write_text(
                "# comment\nA=one\nB=\"two words\"\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"A": "existing"}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["A"], "existing")
                self.assertEqual(os.environ["B"], "two words")


if __name__ == "__main__":
    unittest.main()
