from pathlib import Path
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_retention_workflow_is_default_branch_only():
    path = ROOT / ".github/workflows/actions-retention.yml"
    assert path.is_file()
    document = yaml.safe_load(path.read_text())
    assert set(document["on"]) == {"schedule", "workflow_dispatch"}
    assert document["concurrency"]["cancel-in-progress"] is False
    assert document["permissions"] == {
        "contents": "read",
        "actions": "read",
        "pull-requests": "read",
    }
    assert set(document["jobs"]) == {"preview", "apply"}
    for name, job in document["jobs"].items():
        assert job["runs-on"] == "ubuntu-latest"
        assert "github.ref == 'refs/heads/main'" in job["if"]
        assert "github.repository_id == '823782884'" in job["if"]
        checkout, cleanup = job["steps"]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"] == {
            "persist-credentials": False,
            "ref": "${{ github.sha }}",
        }
        command = "python3 -IB .github/scripts/retention.py"
        if name == "apply":
            assert job["permissions"] == {**document["permissions"], "actions": "write"}
            assert "github.event_name == 'schedule'" in job["if"]
            assert "vars.ACTIONS_RETENTION_ENABLED == 'true'" in job["if"]
            assert cleanup["run"] == command + " --apply"
        else:
            assert "permissions" not in job
            assert cleanup["run"] == command


def test_offline_retention_policy():
    subprocess.run(
        [sys.executable, "-IB", "-m", "unittest", "discover", "-s", ".github/scripts"],
        cwd=ROOT,
        check=True,
    )
