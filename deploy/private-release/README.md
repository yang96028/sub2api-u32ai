# Private site release bootstrap

This directory wires private CI, an upstream sync PR, and same-run image and Release publication. It does not deploy to production. The current host updater is inspection-only and requires a local allowlist entry; it cannot upgrade or roll back a site.

## Bootstrap gates (before pushing or publishing)

1. Verify the current production archive, migration history, deployed binary and runtime image, separately per site. Preserve the existing private branches and tags. Reconcile the Japanese dashboard index applied out of band. Never declare an unrelated build directory to be a production baseline.
2. Scan the new files and every commit/new blob that will become reachable on the private remote. Do not upload credentials, real user data, runtime configs, build/deploy logs or backups. Remove inherited active workflows from the new `main` tree, while preserving their history. Keep old default branch protected while staging.
3. Confirm private repository visibility and set `main` as default only after review; require the `private-ci` check and a human approval. Allow merge commits so upstream SHA ancestry is preserved. Do not grant the sync identity branch-protection bypass. Verify that the existing account plan supports the intended protection before allowing release publication.
4. Set `PRIVATE_SYNC_WRITE_TOKEN` to a separately scoped current-repository automation credential authorized to create a sync branch and PR and trigger ordinary PR CI. Only X32AI needs `PRIVATE_UPSTREAM_READ_TOKEN` for U32AI Contents read. `PRIVATE_PACKAGE_AUDIT_TOKEN` must be independently read-only for the site's GHCR package API. On the first approved manual dispatch only, `bootstrap_package` permits creating a missing package after the owner credential confirms no public or private package uses its name. The workflow must verify the resulting package is private before publishing the Release. GitHub Actions gets no production credentials.
5. A reviewed baseline request lives in `deploy/private-release/requests/<site>.json`. It records `version`, `upstream`, `upstream_tag`, `upstream_sha`, `minimum_version`, `database_rollback`. Use only the reviewed production baseline; baseline releases have `minimum_version: null` and `database_rollback: "unknown"`. A later release cannot claim `same-schema` without reviewing migrations and rehearsing rollback on an isolated clone. The publisher does not turn this claim into deployment permission.
6. Verify the hosted private CI build and smoke tests. Dispatch the initial release from protected `main`, if needed. Check that the repo and package are private, Release assets are complete, and a host-specific read credential can pull the exact digest. Failed attempts can leave a package tag or draft; review and resolve those artifacts explicitly, never overwrite an existing formal version. Then run the isolated rehearsal before enabling scheduled synchronization.

## U32AI public source catalog, private registry

Treat source visibility and image visibility as separate decisions. Never change
an existing repository's visibility merely because a deployment branch is clean:
review all reachable refs and any hosting-side records, or publish a clean
snapshot based on the verified public upstream tag. Do not copy private refs,
workflow history, artifacts, issues or deployment configuration into the catalog.

For `yang96028/sub2api-u32ai`, publication additionally requires an active
ruleset on `main` with at least one independent review, dismissal of stale
approvals and the up-to-date `private-ci` check. Configure the ruleset without a
publisher or sync-account bypass, restrict publishing to trusted `main`, and
verify that an unreviewed change cannot land. `u32ai-main-ruleset.json` is the
reviewed bootstrap payload for the repository ruleset creation API. Apply it
only to the intended catalog after initial branch creation, then query the
effective rules for `main`. Do not use a production host as a
self-hosted Actions runner.

Provision the U32AI GHCR package separately as private before enabling the
public publisher, and grant only the catalog's Actions identity the required
package write permission. Do not inherit package access from the public
repository. `bootstrap_package` cannot provision a new package from the public
catalog. The Release manifest is public; the package is not. An independent
read-only credential still must resolve the exact digest before the workflow
publishes a formal Release. Give the production host its own read credential.
Select `--public-u32-catalog` in the U32AI host updater only after verifying its
catalog; this changes metadata lookup, not which image or digest is accepted.
X32AI's private source configuration is not changed by this selection.

## Notes

- X32AI follows only a formal U32AI tag and verifies its source SHA against the U32AI manifest.
- Both release build and PR CI build a full image and bootstrap an isolated PostgreSQL and Redis. Smoke testing here is not a substitute for migrations against snapshots or for billing and streaming regression tests.
- A `u32ai` image is necessary but not sufficient to enable the legacy archive. Enable `SITE_U32_LEGACY_ARCHIVE=1` only for the verified U32AI database. Set `SITE_U32_ARCHIVE_OWNER_EMAIL` in trusted host configuration; the existing database must already bind that exact identity to legacy ID 29. Do not commit the value. The routing pilot is separately gated with `SITE_U32_ROUTING_PILOT=1`. Do not pass either flag to another deployment.
- The private admin update UI connects only to `/run/sub2api-updater/updater.sock`; it does not use the inherited binary updater. Bind mount only the restricted socket directory, never the Docker socket. An absent updater is a disabled state, not permission to fall back.
