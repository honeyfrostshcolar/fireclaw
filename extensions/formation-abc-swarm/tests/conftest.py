import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
source = ROOT / 'ros_ws/src/abc_formation_runtime/src'
sys.path.insert(0, str(source))
spec = importlib.util.spec_from_file_location('formation_test_plugin', ROOT / 'plugin/entrypoint.py',
                                             submodule_search_locations=[str(ROOT / 'plugin')])
PLUGIN = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = PLUGIN
spec.loader.exec_module(PLUGIN)
