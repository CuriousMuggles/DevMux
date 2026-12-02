import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_core(scenario):
    with tempfile.TemporaryDirectory(prefix='terminal-core-') as directory:
        driver = Path(directory) / 'driver.mjs'
        core = Path(directory) / 'terminal-menu-core.mjs'
        core.write_bytes((ROOT / 'renderer/terminal-menu-core.js').read_bytes())
        driver.write_text("import * as core from './terminal-menu-core.mjs';\n" + scenario, encoding='utf-8')
        result = subprocess.run(['node', str(driver)], capture_output=True, encoding='utf-8', timeout=15)
        if result.returncode:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)
