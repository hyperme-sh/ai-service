"""Exercise the installed fixture command without packages, network or services."""
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def test_installed_environment_receives_runtime_and_dev_fixtures(tmp_path):
    script=(ROOT/'scripts/check-package.sh').read_text()
    start=script.index('# The installed test environment')
    end=script.index('uv pip install --no-config --python "$scratch/venv/bin/python" --no-deps "$scratch"/dist/*.whl',start)
    command=script[start:end]
    # Stub only the package manager. The actual shell branch handles both
    # fixture and ordinary lock-based qualification without installing anything.
    binary=tmp_path/'uv'
    binary.write_text('#!/usr/bin/env python3\nimport json,os,sys\nopen(os.environ["CALLS"],"w").write(json.dumps(sys.argv[1:]))\n')
    binary.chmod(0o755)
    calls=tmp_path/'calls.json'
    env=dict(os.environ,PATH=str(tmp_path)+os.pathsep+os.environ['PATH'],CALLS=str(calls))
    wheels=['/verified/runtime.whl','/verified/spanopticon_tests-0.2.0-py3-none-any.whl']
    subprocess.run(['bash','-c','set -euo pipefail; scratch="$1"; shift; fixture_wheels=("$@");\n'+command,
                    'fixture-test',str(tmp_path),*wheels],env=env,check=True)
    assert json.loads(calls.read_text()) == ['pip','install','--no-config','--python',
        str(tmp_path/'venv/bin/python'),'--no-deps','--only-binary',':all:','--reinstall',*wheels]
    calls.unlink()
    subprocess.run(['bash','-c','set -euo pipefail; scratch="$1"; fixture_wheels=();\n'+command,
                    'fixture-test',str(tmp_path)],env=env,check=True)
    assert not calls.exists()
