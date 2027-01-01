"""Exercise the develop publisher against real Git refs without remote writes."""

import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/develop-release.sh"


@pytest.fixture
def release(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q", "-b", "develop")
    git("init", "-q", "--bare", str(tmp_path / "remote.git"))
    git("remote", "add", "origin", str(tmp_path / "remote.git"))
    git("config", "user.name", "CI Fixture")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("commit", "-qm", "base", "--allow-empty")
    base = git("rev-parse", "HEAD")
    git("commit", "-qm", "candidate", "--allow-empty")
    sha = git("rev-parse", "HEAD")
    git("push", "-q", "origin", "develop")
    (repo / "release_notes.md").write_text("Fixture notes\n")
    tag = "v2.28.539-auto-dev"
    output = tmp_path / "output"
    writes = tmp_path / "writes"

    def stub(name, script):
        path = tmp_path / name
        path.write_text("#!/bin/bash\nset -eu\n" + script)
        path.chmod(0o755)

    stub(
        "docker",
        'printf "docker %s\\n" "$*" >> "$WRITES"\n'
        'if [[ "${ADVANCE_ON:-}" && "$2" == "$ADVANCE_ON" ]]; then\n'
        '  git push -q --force origin "$BASE:refs/heads/develop"\n'
        "fi\n"
        '[[ "$2" != "${FAIL_ON:-}" ]]\n',
    )
    stub(
        "gh",
        'if [[ "$2" == view ]]; then printf "%s\\n" "${EXISTING:-false}"; '
        'else printf "gh %s\\n" "$*" >> "$WRITES"; fi\n',
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/develop",
        "GITHUB_REPOSITORY": "Serph91P/StreamVault",
        "GITHUB_SHA": sha,
        "GITHUB_RUN_NUMBER": "539",
        "GITHUB_OUTPUT": str(output),
        "WRITES": str(writes),
        "BASE": base,
    }

    def run(operation, **overrides):
        return subprocess.run(
            ["bash", SCRIPT, operation],
            cwd=repo,
            env={**env, **overrides},
            capture_output=True,
            text=True,
        )

    return git, run, base, sha, tag, output, writes


def test_versions_are_unique_between_runs_and_stable_across_attempts(release):
    _, run, _, _, tag, output, _ = release
    for attempt in ("1", "2"):
        result = run("version", GITHUB_RUN_ATTEMPT=attempt)
        assert result.returncode == 0, result.stderr
        assert output.read_text().splitlines()[-3:] == [
            f"version={tag[1:]}",
            "is_prerelease=true",
            f"release_tag={tag}",
        ]
    assert run("version", GITHUB_RUN_NUMBER="540").returncode == 0
    assert output.read_text().splitlines()[-1] == "release_tag=v2.28.540-auto-dev"


def test_publish_orders_versioned_images_before_rolling_tags(release):
    _, run, _, sha, tag, _, writes = release
    result = run("push")
    assert result.returncode == 0, result.stderr
    registries = ("ghcr.io/serph91p/streamvault", "frequency2098/streamvault")
    assert writes.read_text().splitlines() == [
        f"docker push {image}:{suffix}"
        for suffix in (tag[1:], f"sha-{sha}", "dev", "develop")
        for image in registries
    ]
    result = run("release")
    assert result.returncode == 0, result.stderr
    command = writes.read_text().splitlines()[-1]
    assert f"release create {tag} --target {sha} --prerelease --latest=false" in command


@pytest.mark.parametrize(
    "overrides",
    [{"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_REPOSITORY": "fork/StreamVault"}],
)
def test_untrusted_event_cannot_publish(release, overrides):
    _, run, _, _, _, _, writes = release
    for operation in ("push", "release"):
        result = run(operation, **overrides)
        assert result.returncode != 0
        assert "trusted develop push" in result.stderr
    assert not writes.exists()


@pytest.mark.parametrize("state", ["stale", "tag-collision", "incomplete-release"])
def test_stale_or_conflicting_publication_fails_closed(release, state):
    git, run, base, sha, tag, _, writes = release
    if state == "stale":
        git("push", "-q", "--force", "origin", f"{base}:refs/heads/develop")
    else:
        git("tag", tag, base if state == "tag-collision" else sha)
        git("push", "-q", "origin", tag)
    for operation in ("push", "release"):
        result = run(operation)
        assert result.returncode != 0
        assert "::error::" in result.stderr
    assert not writes.exists()


def test_existing_prerelease_at_same_commit_is_not_rewritten(release):
    git, run, _, sha, tag, output, writes = release
    git("tag", tag, sha)
    git("push", "-q", "origin", tag)
    for operation in ("guard", "push", "release"):
        result = run(operation, EXISTING="true")
        assert result.returncode == 0, result.stderr
    assert output.read_text() == "publish=false\n"
    assert not writes.exists()


@pytest.mark.parametrize("reason", ["failed-push", "superseded-during-push"])
def test_rolling_tags_are_not_written_after_failed_or_superseded_build(release, reason):
    _, run, _, _, tag, _, writes = release
    image = f"frequency2098/streamvault:{tag[1:]}"
    result = run(
        "push", **{("FAIL_ON" if reason == "failed-push" else "ADVANCE_ON"): image}
    )
    assert result.returncode != 0
    assert all(
        not line.endswith((":dev", ":develop"))
        for line in writes.read_text().splitlines()
    )
