"""A PR or manual invocation cannot select database integration."""
import os
from pathlib import Path
import subprocess


def test_only_central_schedule_selects_integration():
    script = Path(__file__).resolve().parents[1]/'scripts/test-scope.sh'
    base = {'PATH':os.environ['PATH']}
    def select(extra):
        return subprocess.check_output(['bash','-c','source "$1"; declare -p test_selection','scope',str(script)],env=dict(base,**extra),text=True)
    assert '--ignore=tests/integration' in select({})
    central = dict(GITHUB_ACTIONS='true',GITHUB_EVENT_NAME='schedule',GITHUB_REF='refs/heads/main',NIGHTLY_SUITE='ai-service-installed',GITHUB_REPOSITORY='hyperme-sh/ai-service')
    assert '--ignore=' not in select(central)
    assert '--ignore=' in select(dict(central,GITHUB_EVENT_NAME='workflow_dispatch'))
    assert '--ignore=' in select(dict(central,NIGHTLY_SUITE='other'))
