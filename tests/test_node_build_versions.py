import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class NodeBuildVersions(unittest.TestCase):
    def test_all_ci_node_setups_use_the_patched_24_line(self):
        configs = {}
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            text = path.read_text()
            if setups := text.count("actions/setup-node@"):
                configs[path.name] = (setups, text)
        self.assertEqual(
            set(configs),
            {"docker-build.yml", "release.yml", "security-scan.yml", "test.yml"},
        )
        for name, (setups, text) in configs.items():
            with self.subTest(workflow=name):
                self.assertEqual(
                    re.findall(r"^\s*node-version:\s*['\"]?([^\s'\"]+)", text, re.M),
                    ["^24.24.0"] * setups,
                )

    def test_docker_install_layer_requires_a_patched_installed_node(self):
        dockerfile = (ROOT / "docker/Dockerfile").read_text()
        base = dockerfile.split("FROM base AS python-deps")[0]
        # Execute the real apk RUN body; fake only package installation and the
        # node binary it leaves behind. No system package changes on the host.
        instructions = re.sub(r"^\s*#.*$", "", base, flags=re.M)
        instructions = re.sub(r"\\\n\s*", " ", instructions)
        install = next(
            line[4:]
            for line in instructions.splitlines()
            if line.startswith("RUN apk ")
        )
        shell = """
VERSION=$1
PYTHON=$2
apk() { if [ "$1" = add ]; then installed=yes; fi; }
node() {
    [ "$installed" = yes ] && [ "$1" = --version ] && printf '%s\\n' "$VERSION"
}
python() { "$PYTHON" "$@"; }
rm() { :; }
"""
        for version, accepted in (
            ("v24.23.9", False),
            ("v24.24.0", True),
            ("v24.24.1", True),
            ("v26.15.0", False),
            ("v26.15.1", True),
            ("v26.16.0", True),
            ("v26.15.1-rc.1", False),
            ("v25.99.0", False),
            ("v27.0.0", False),
            ("", False),
        ):
            with self.subTest(version=version):
                result = subprocess.run(
                    ["sh", "-ec", shell + install, "test", version, sys.executable],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    result.returncode == 0, accepted, result.stdout + result.stderr
                )
                if version and not accepted:
                    self.assertIn(version, result.stderr)


if __name__ == "__main__":
    unittest.main()
