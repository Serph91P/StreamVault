# Develop prereleases

A push to `develop` in `Serph91P/StreamVault` runs the release tests and
PostgreSQL migration checks, builds the `linux/amd64` image locally on the
runner, and requires the blocking Trivy scan before registry login or push.
Pull requests only validate; they never publish. The `main` and manual `v*`
release paths still use their existing version and publishing rules.

| Purpose | GHCR | Docker Hub |
| --- | --- | --- |
| Rolling | `ghcr.io/serph91p/streamvault:dev` (also `:develop`) | `frequency2098/streamvault:dev` (also `:develop`) |
| A particular build | `ghcr.io/serph91p/streamvault:2.28.<run>-auto-dev` | `frequency2098/streamvault:2.28.<run>-auto-dev` |
| Commit lookup | `ghcr.io/serph91p/streamvault:sha-<full-commit>` | `frequency2098/streamvault:sha-<full-commit>` |

Use the versioned tag or, for exact content, its registry digest when pinning a
test stack. The GitHub prerelease is `v2.28.<run>-auto-dev` at the push commit;
it is never marked latest. `2.28` is the restored develop train after
`v2.27.10-dev`; `<run>` is the release workflow's run number, unchanged on
retry. The `-auto-dev` namespace is reserved for the workflow and is ignored
by the stable version and changelog calculations. Do not push tags manually in
that namespace.

Publishing jobs are serialized. Before each registry write and before release
creation they verify the live `develop` tip. Versioned images are pushed to
both registries before either rolling alias moves; the GitHub prerelease is
created last. Cross-registry writes are not atomic. After a partial push, rerun
the failed jobs if that commit is still the tip; an existing matching published
prerelease is a no-op, and an occupied or unverifiable Git tag stops the run.
A newer push is the recovery path for a superseded run. The workflow token's
release creation does not trigger a second tag-push run.

To stop automatic develop publication, revert the publication changes on
`develop`. If any `-auto-dev` tags have already been published, retain the
changelog tag filter so those tags still cannot affect regular release notes.
Previously published releases and tags are not deleted by the revert. Pin the
test stack to a previously verified version or digest before switching off
rolling updates; do not use `stable` or `latest` as a development rollback.
