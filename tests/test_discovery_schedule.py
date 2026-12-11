from pathlib import Path

def test_discovery_runs_four_times_daily():
    workflow = Path('.github/workflows/daily-scan.yml').read_text(encoding='utf-8')
    assert 'cron: "0 */6 * * *"' in workflow
    assert 'cancel-in-progress: false' in workflow
