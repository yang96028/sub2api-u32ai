# Site updater: inspection and isolated deployment rehearsal

By default, this Linux host process only verifies explicitly allowlisted private releases. It must not be exposed over HTTP. The optional Compose integration below is restricted to disposable labs and must not be pointed at production.

## Local API

Use an AF_UNIX stream socket. Send one UTF-8 JSON object followed by LF (at most 1,024 bytes including LF), then read one LF-terminated JSON response. One request per connection; requests are processed serially.

| Request | Meaning |
| --- | --- |
| `{"op":"status"}` | Return the latest persisted check, or `null` if none. |
| `{"op":"discover"}` | Verify the highest numeric site version above the reference from the host allowlist. |
| `{"op":"check","version":"v2.26.0-u32ai.10"}` | Verify only this exact version against the fixed site and host allowlist. This makes metadata reads, not deployment changes. |
| `{"op":"upgrade","version":"..."}` / `{"op":"rollback","version":"..."}` | Return `operation_disabled` in inspection mode. |

`ok: true` on a check means the release metadata was verified; it never means the host may install it. Inspections set `eligible_for_upgrade: false` even when the manifest says `same-schema`: a publisher's claim does not establish compatibility with the live database. `reference_version` is the operator's comparison input, not a measurement of the running service. All status and check responses that succeed report `deployment_enabled: false`.

## Isolated lab setup only

- Run on Linux as a dedicated unprivileged host UID distinct from the caller UID. At each connection the daemon checks kernel `SO_PEERCRED` before reading any request; use the caller's **host-visible** UID, including any user-namespace mapping. Do not share either UID with unrelated services.
- Pre-create two distinct directories under trusted, non-caller-writable ancestors: a persistent state directory (`0700`, daemon-owned) and a runtime socket directory (`0750`, daemon-owned, group shared with the caller). The daemon must be able to assign that group to the socket. The socket (`0660`) grants group access at the filesystem layer, but the exact UID check still applies. A pre-existing socket causes startup to fail; for a lab restart after an unclean exit, verify no listener remains before removing the stale socket manually.
- Put the config and credential files under trusted, non-caller-writable ancestors. Config may be daemon- or root-owned and must not be writable by group/others. Give the daemon read access to a `0600` token file containing only a test repository's read-only Contents credential in the intended organization context. The repository names are currently fixed to the two project repositories; use mocks for isolated testing until appropriate non-production release fixtures and credentials are available. No registry token is used by this scaffold.
- Config shape (empty allowlist is the safe default):

```json
{
  "site": "u32ai",
  "peer_uid": 10001,
  "reference_version": "v2.26.0-u32ai.2",
  "allowed_releases": {}
}
```

An allowlist entry maps an exact site version to `{ "source_sha": "<40 lowercase hex>", "digest": "sha256:<64 lowercase hex>" }`. Pins may only be set in trusted host configuration; the socket protocol cannot set them. An inspection requires a formal Release in the site's private repository, one uploaded `release-manifest.json`, a Git tag resolving to the pinned commit, and a manifest matching the pinned source and digest, the fixed site image, and its fixed direct upstream. Requests to the approved GitHub asset CDN never include the repository token. The inspection does not contact GHCR, prove the image exists or is private, or verify runtime DB compatibility.

```sh
python3 updater.py --config /absolute/lab/config.json --token-file /absolute/lab/github.token \
  --state-dir /absolute/lab/state --socket-dir /absolute/lab/run
python3 -B -m unittest discover -s . -v
```

The state directory holds a nonblocking process-lifetime lock and one atomic, fsynced status record. A restart changes an unfinished check to `interrupted`; the record is not a complete audit trail. A later accepted check replaces it.

## Before enabling production operations

Run the Linux-only peer/lock/state tests and a real isolated private Release/API round trip. Then test the authenticated backend/UI path (inspection only), verified current image and DB migration state, digest-based registry checks/pull, deployment and backup checks, host audit history, readiness and compatible rollback. A manifest change cannot enable production mutations.

## Deployment rehearsal (operator CLI and lab-only site socket)

`lab_run.py` links the verified private Release resolver, deployment journal,
engine and Linux Compose adapter under an exclusive lock. Use a dedicated
`site-updater-lab-*` project, disposable database and separate Docker socket.
Supply a private JSON config with `compose` (the fields of `LabConfig`) and
`qualified` (an array of `{ "build": { "site", "version", "image", "digest",
"source_sha" }, "schema_fingerprint": "..." }` entries). Qualify both exact
image digests independently against the lab database before running. The
private `--state-dir` must be inside the lab project. Keep credentials outside
Compose and in separate read-only-token storage. The CLI never restores SQL.

```sh
python3 lab_run.py --config "$LAB/config.json" --token-file "$LAB/token" \
  --state-dir "$LAB/state" upgrade v2.26.0-u32ai.2
python3 lab_run.py --config "$LAB/config.json" --token-file "$LAB/token" \
  --state-dir "$LAB/state" rollback v2.26.0-u32ai.1
```

To rehearse submission from the administrator homepage instead of the CLI,
start `updater.py` with the inspection arguments above plus
`--lab-deployment-config "$LAB/config.json"`. The inspection allowlist and the
lab qualification pins must match. The site socket accepts only the nominated
version, queues the operation and exposes job state via `deployment-status`.
A compatible previous version is offered only after a journaled, successful
upgrade with matching pinned digests. The app does not receive the Docker
socket or a registry credential. Do not run the CLI and socket daemon against
the same state directory concurrently.

A successful isolated run does not enable the production socket. That requires
validating production Compose, both local/public health, authorized admin
submission, status polling, and the database rollback contract separately.
