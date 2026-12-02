"""Run unittest classes and legacy function tests, protecting real config/ledger."""
import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import test_webui_behavior


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


if __name__ == '__main__':
    protected = [ROOT / 'webui_config.json', ROOT / 'auto_magic_seeds.data.txt']
    before = {path: fingerprint(path) for path in protected}
    # Fail explicitly on missing dependencies; legacy tests must not silently skip.
    test_webui_behavior.load_auto_magic_seeds()
    suite = unittest.defaultTestLoader.discover(str(ROOT), pattern='test_*.py')
    legacy = [value for name, value in vars(test_webui_behavior).items()
              if name.startswith('test_') and callable(value)]
    suite.addTests(unittest.FunctionTestCase(test) for test in legacy)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    unchanged = all(fingerprint(path) == value for path, value in before.items())
    print(f'Legacy functions: {len(legacy)}; real configuration and ledger unchanged: {unchanged}')
    sys.exit(0 if result.wasSuccessful() and unchanged else 1)
