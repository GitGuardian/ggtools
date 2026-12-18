# Import offline machine scans

`gg_machine_scan_import.py` uploads the machine-scan exports of servers that cannot
reach GitGuardian. Each server runs ggshield and writes its inventory to a file; you
copy the files to a host that reaches your instance, and the script sends them through
the public machine-scan upload API, the one ggshield uses on a connected machine.

One file, Python standard library only, Python 3.9 or later. It never changes the
files and keeps no local state: running it again is safe.

## Prerequisites

- On each server, ggshield with the machine scan, run as:

    ```sh
    ggshield machine scan --no-analyze
    ggshield machine submit --no-upload -o "$(hostname)-$(date -u +%Y%m%dT%H%M%SZ).json"
    ```

    Keep one file per run: a name that repeats overwrites the previous export.

- On the import host, HTTPS access to the API of the instance: `<dashboard URL>/exposed`
  for a self-hosted instance, `https://api.gitguardian.com` (or the regional host) for
  SaaS. Endpoint Protection must be enabled on the instance.
- A **service account token with the `endpoints:send` scope** only. A personal access
  token works too. A machine access token (`gg_mat_...`) can only report for its own
  machine: the script refuses it.

## Usage

```sh
export GITGUARDIAN_API_KEY=...   # or --token-file FILE

# Check the files: no request, no token needed
python3 gg_machine_scan_import.py --dry-run /srv/gg-inbox/

# Import, and keep a JSON report
python3 gg_machine_scan_import.py --instance https://gitguardian.corp.example \
    --report import-report.json /srv/gg-inbox/

# SaaS (mapped to https://api.eu1.gitguardian.com), private CA, archives
python3 gg_machine_scan_import.py --instance https://dashboard.eu1.gitguardian.com \
    --ca-bundle corp-ca.pem exports-week-50.zip srv-db-01.json.gz
```

- Inputs: `.json` and `.json.gz` files, `.zip` archives (their `.json` and `.json.gz`
  members), directories (their files of these types; `--recursive` walks
  subdirectories), and globs such as `exports\*.json`, which the script expands itself
  because Windows shells do not.
- `--instance` takes the dashboard URL (also read from `GITGUARDIAN_INSTANCE`);
  `--api-url` takes the API base URL instead, before `/v1`. HTTPS is required, except on
  `localhost`. Redirects are refused, so that the token is never sent elsewhere.
- `--publish-timeout S` (default 60): after its last batch, the platform publishes a
  scan asynchronously. The script waits up to `S` seconds for it, so that the scans of a
  machine are published oldest first. `0` does not wait.

## What the script does

1. Reads and checks every file: `schema_version` is `machine-scan-inventory-v1`, and
   `client_scan_id`, `collected_on`, `source.machine_id`, `source.hostname`, `entries`
   and `partitions` are present. The output of `ggshield machine scan -f json` (a list
   of findings, not an inventory) is refused with a hint to export the inventory with
   `ggshield machine submit --no-upload -o FILE`. A `collected_on` more than 24 hours
   ahead of the clock of the import host is refused: the platform would ignore the later
   scans of the machine until that date. Correct the clock of the server and scan again.
   An invalid file is reported, and the others go on.
2. Refuses every file of a machine id that appears under several hostnames: a cloned
   image whose clones would overwrite each other's results. Regenerate the machine id
   on the clones and scan again. Only the files of one run are compared.
3. Checks the token once (`GET /v1/api_tokens/self`).
4. Uploads the scans of each machine oldest first (`collected_on`): opens the upload,
   sends its batches in order, reads its status and sends again the batches the platform
   reports missing. Requests answered 408, 429 (honouring `Retry-After`), 5xx or lost on the
   network are retried with a short backoff. When a scan is `failed`, the newer scans
   of its machine are not attempted, so that an older scan never lands after a newer
   one.

Running it again resumes an interrupted upload: every batch is sent again in order, and
the platform checks the ones it already holds against what it received. A file modified
during an interrupted upload is a `conflict`, never a mix of two inventories. A scan
that is already published is reported `already_imported` from its scan id and summary
only: edits to its findings after the import are not detected, and not sent.

Every version of the script encodes a scan into the same request bodies, byte for
byte: the platform deduplicates an upload on its scan id and the SHA-256 of each body,
so a scan that the script imported before is reported `already_imported`. ggshield
encodes its requests differently: a scan that ggshield uploaded itself is a `conflict`
here.

## Output, report and exit codes

One line per document: status, file, hostname, `collected_on`, number of entries,
upload id and a message; then a summary. `--report FILE` writes the same in JSON
(`summary`, and `documents` with `status`, `message`, `client_scan_id`, `machine_id`,
`hostname`, `collected_on`, `entries`, `batches`, `upload_id`, `upload_status`).

- `imported`: the platform accepted the scan. With `(publication pending)` it was not
  yet published when `--publish-timeout` ran out: run the import again later to
  confirm it.
- `already_imported`: the platform already had this scan.
- `validated`: `--dry-run` only, the file would be sent.
- `invalid`: the file was refused, by the script or by the platform (400, 413, 422).
  The message names the fields that the platform refused, never their values.
- `conflict`: the platform holds this scan id with another content (409): the file
  was modified after a first import, or the scan was uploaded by ggshield.
- `failed`: the upload did not complete. After a network or server error, run the
  import again later. When the platform failed to publish a scan that has findings,
  running again does not help: contact your GitGuardian administrator.
- `not_attempted`: an older scan of the machine failed, or the run stopped.

Exit code `0` when every document is `imported`, `already_imported` or `validated`;
`1` when any document is `invalid`, `conflict`, `failed` or `not_attempted`; `2` on a
usage error or when the token or the instance refuses the run (bad URL, 401, 403,
redirect, untrusted certificate, machine token, missing scope).

## Limits

- The exports hold secret hashes, never secret values: the platform cannot check
  whether a secret is valid, so the results of an offline scan show validity
  `not_checked`.
- The exports and the report describe your assets: hostnames, user names, file paths
  of the findings. Protect them like an inventory.
- An empty scan is valid: it tells the platform that the machine has no finding left.
