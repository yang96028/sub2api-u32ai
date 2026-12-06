# Private candidate smoke fixtures

Both the PR and release workflows call `build-smoke.sh`; each tests its own
site profile before a candidate can be published. To exercise both suites on
an isolated Linux Docker host, from the repository root run **serially**:

```bash
sha=$(git rev-parse HEAD)
bash deploy/private-release/build-smoke.sh ci sub2api-u32ai-private "$sha"
bash deploy/private-release/build-smoke.sh ci sub2api-x32ai-private "$sha"
```

To test an already built candidate by its local `sha256:...` image ID:

```bash
bash deploy/private-release/smoke/run.sh x32ai "$(docker image inspect -f '{{.Id}}' private-site-candidate)"
```

Use a disposable CI runner or staging Docker daemon, not a production host.
The build and image pulls require network access, but runtime uses a new
internal network with no published ports or host data mounts. The suite does
not log in to any registry or use GitHub secrets. Postgres 18, Redis 7, and all
user/group/API key/usage rows are disposable. No model request is sent. The
wrapper keeps the candidate image tag for the existing publisher; the suite
removes its own containers, anonymous volumes, and network.

Assertions:

- Fresh install applies common migrations and only the permitted site subset.
  X32AI deliberately receives copied U32AI archive/routing flags and must
  still not apply any U32AI migration. Fresh U32AI exercises the default,
  archive-disabled profile.
- Users 29 and 30 and group 29 have synthetic records. Authenticate each user,
  check isolated usage list/detail and cumulative dashboard totals, recreate
  the container on the same DB, then delete the ID-29 usage record and confirm
  that it is no longer visible and that the control user's totals are unchanged.
- Existing migration filenames, timestamps, and checksums must survive the
  recreation unchanged. U32AI archive opt-in must reject the mismatching
  synthetic email on ID 29. Each site must refuse to boot after one actually
  applied migration checksum is intentionally corrupted in the fixture DB.

This is not a historical snapshot upgrade or positive archive-preservation
exercise: it never seeds the production archive identity. It also does not
exercise streaming/routing selection, billing, GHCR, the host updater, or
rollback. An existing-DB check here is the **same candidate** reopening its
own synthetic DB, not compatibility with older production image digests.

Assertion-client unit tests (no Docker):

```bash
python3 -B -m unittest discover -s deploy/private-release/smoke
```
