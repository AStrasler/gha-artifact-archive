# gha-artifact-archive

Scheduled job that copies **GitHub Actions artifacts** to a private Cloudflare R2 bucket, checks the copy, and only then can delete the Actions artifact. It exists to get Actions storage back under the 2 GB quota. A recent inventory was about 9.5 GB, almost all of it `AStrasler/WHOOP-Lens` `android-build.yml` APK and evidence zips of about 40 MB each.

The bucket should stay private. This repository is public so the workflow runs on GitHub-hosted `ubuntu-latest` runners without using paid minutes. The workflow does not upload anything back to GitHub Actions.

## What this job never touches

Authenticated calls go only to `https://api.github.com`, and only to the Actions artifacts API. The zip download follows GitHub's redirect without the token, and that redirect is not allowed to land on `github.com` or `api.github.com`. It does **not** list, download, modify, or delete:

- GitHub **Releases** or **release assets**
- **tags**
- GitHub **Packages**
- Actions **caches**

WHOOP-Lens publishes signed APKs and `.sha256` files as GitHub Releases. Obtainium installs those. They are not Actions artifacts, and this job leaves them where they are.

The HTTP client allows only these GitHub routes, and refuses every other path before it opens a connection:

| Method | Path | Why |
| --- | --- | --- |
| `GET` | `/repos/{owner}/{repo}/actions/artifacts` | List Actions artifacts |
| `GET` | `/repos/{owner}/{repo}/actions/artifacts/{id}/zip` | Download one artifact zip |
| `DELETE` | `/repos/{owner}/{repo}/actions/artifacts/{id}` | Delete one artifact after R2 verification |
| `GET` | `/repos/{owner}/{repo}/actions/runs/{run_id}` | Read-only workflow file path and run number |

The artifact list only includes the workflow run id, branch, and commit. One read-only `GET /repos/{owner}/{repo}/actions/runs/{run_id}` (a numeric run id, on `api.github.com` only) supplies the workflow file path and run number used in the object key and in retention grouping. That result is cached per repository and run. If the lookup fails, the artifact is recorded as `workflow_unknown`, not copied, and left on GitHub. It is not filed under a shared `unknown-workflow` group. The job does not call releases, tags, packages, or caches. A tokenless GET is allowed only as the redirect target of an artifact zip, and not on a GitHub host.

Give the token **Actions: Read and write** only. Leave **Contents** (releases, tags, and files), **Packages**, and **Administration** at no access. The token then cannot change a release even if a later code change asked it to. The client would still refuse that URL.

## Object layout

```text
index.json
AStrasler/WHOOP-Lens/index.json
AStrasler/WHOOP-Lens/android-build.yml/<run_id>/<artifact_id>-<artifact_name>.zip
AStrasler/Raven/index.json
AStrasler/HomeHub-tvOS/index.json
```

`index.json` at the bucket root is the full manifest. `<owner>/<repo>/index.json` is that repository's slice, which is what a project reads.

Each entry has:

| Field | Meaning |
| --- | --- |
| `repo` | `owner/name` |
| `workflow` | Workflow file name, such as `android-build.yml` |
| `run_id` | Actions run id |
| `run_number` | Actions run number |
| `artifact_id` | Actions artifact id |
| `name` | Artifact name |
| `size` | Zip size in bytes |
| `github_digest` | Digest reported by GitHub (`sha256:…`), or `null` when GitHub sent none |
| `r2_key` | Object key |
| `verified` | `true` only after the R2 round trip matches |
| `copied_at` | When the verified copy was written, UTC |
| `deleted_from_github` | `true` after the Actions artifact was deleted |
| `pruned_from_r2` | `true` after retention removed the object |
| `reason` | Latest decision, see below |
| `sha256` | Hex digest of the zip this job hashed |
| `artifact_created_at` | When GitHub created the artifact |

`reason` is one of `copied`, `copied_and_deleted`, `delete_failed`, `github_digest_mismatch`, `github_size_mismatch`, `unrecognized_digest`, `r2_size_mismatch`, `r2_hash_mismatch`, `skipped_over_cap`, `skipped_cap`, `skipped_budget`, `skipped_excluded_workflow`, `unsafe_name`, `key_collision`, `manifest_write_failed`, `workflow_unknown`, `pruned_retention_120d`, or `pruned_size_guard`.

`verified: false` means the zip is not a keeper in R2. `skipped_over_cap`, `skipped_cap`, `skipped_budget`, and `skipped_excluded_workflow` rows were left on GitHub on purpose.

## What one run does

1. Refuse to start when `GH_ARTIFACTS_PAT`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, or `R2_BUCKET` is missing. Nothing is copied or deleted. The log names the missing secrets and does not print their values.
2. Refuse to start when the bucket is missing or the R2 credentials are rejected. Again, nothing is deleted.
3. Skip expired artifacts, and skip artifacts whose manifest row is already `verified` and still in the bucket.
4. Skip an artifact when copying it would push the bucket **over 9.5 GB** (`skipped_cap`), including a latest build with a unique name. The GitHub artifact is **not** deleted, and a latest build is never pruned to make room. This ceiling can be lowered with `SIZE_HARD_CAP_BYTES` and is never raised above 9.5 GB. Bucket bytes start from a `ListObjectsV2` sum, which includes objects that are not in the manifest. Those orphans are logged and left in place.
5. Skip an **older** artifact when a newer one of the same repo, workflow, and name exists and copying it would push R2 **over 8.5 GB**. The skip is recorded as `skipped_over_cap`. The GitHub artifact is **not** deleted.
6. While the bucket is **above the 8.0 GB prune target**, copy only the newest build of each repo, workflow, and artifact name (`skipped_budget`). Newest is the greatest run id. The same run id uses the artifact's `created_at` as a UTC instant, then the artifact id. A missing or unparseable timestamp is older than any real one. This stops a night from refilling older builds that the size prune would delete back down to 8.0 GB. A newest build skips only this budget rule. The 9.5 GB hard cap still applies, so a newest build is skipped as `skipped_cap` when that copy would pass 9.5 GB.
7. A row with `pruned_from_r2: true` is not copied again, even if GitHub still has the artifact. A verified row whose object is missing from the bucket is not treated as already archived.
8. Skip workflows on the exclude list. `android-release.yml` is always on that list. `EXCLUDE_WORKFLOWS` adds workflow file names and cannot remove it. Those artifacts are small and GitHub keeps them for about two days. The sign-and-publish job downloads `android-unsigned-<sha>` from that same run after an environment approval, so the GitHub copy has to stay. They are not copied to R2, and a row that was archived earlier is never deleted from GitHub.
9. Otherwise download the zip, hash it, and compare it with the GitHub digest. If GitHub sent no digest, the local SHA-256 is the fallback. A blank or non-SHA-256 digest is a mismatch. Upload to R2 with the artifact id in object metadata, check `HeadObject` size, download the object again, and hash it again. Re-copying an existing key changes the accounted size by the difference only.
10. On any mismatch, delete the bad R2 upload if one was written, keep the GitHub artifact, and record the reason. A manifest write failure is recorded and the run continues with the next artifact; the GitHub artifact is kept.
11. Optionally delete the GitHub artifact. On a later run that still has to delete, the artifact must be in this run's listing for a configured repository, with the same id and digest, and a fresh download from R2 must match the recorded SHA-256. The live workflow run is read again at delete time. Deletion uses the run's `status`, not its `conclusion`, and `status` must be exactly `completed`. A finished run stays `completed` when the conclusion is `failure` or `cancelled`, so those artifacts may be deleted. Any other status (`in_progress`, `queued`, `waiting`, `pending`, `requested`, `action_required`, `failure`, `cancelled`, a blank value, or an unknown string) is kept. A missing status is unknown and is kept. If that lookup fails, the artifact is kept. Excluded and unfinished artifacts are skipped before the R2 object is downloaded again. Expired artifacts are not counted as deleted. A one-repository run does not delete artifacts that belong to other repositories. Excluded workflows are not deleted.

Deletes are off by default (`copied`, `deleted_from_github: false`). Review `index.json`, then turn deletes on. The next run does not download the zip from GitHub again. It re-reads the R2 object and checks the recorded SHA-256 before deleting. It does not delete a GitHub artifact whose R2 object was just pruned. A failed R2 delete leaves those bytes in the size total.

A dispatch **dry run** reads GitHub and R2, logs each planned copy, skip, prune, and delete, then prints a count summary. It does not upload, prune, delete, or rewrite the manifest.

## R2 retention

Sizes are decimal gigabytes, matching Cloudflare R2 billing (`1 GB = 1,000,000,000` bytes). The free tier is 10 GB.

1. **Age.** Delete an object older than 120 days (measured from `copied_at`) only when a newer object exists in the same repo + workflow + artifact-name group. The latest object in a group is never deleted, however old it is. Latest means the greatest run id; the same run id uses the artifact's `created_at` as a UTC instant, then the artifact id. An object copied exactly 120 days ago is kept.
2. **Size.** If the bucket is **over 8.5 GB**, delete the oldest objects that are not the latest in their group until usage is **at or under 8.0 GB**. If only latest builds are left and usage is still high, stop and say so. A latest build is never deleted to satisfy the cap. The 9.5 GB hard cap stops a new upload before the copy; it does not replace this prune.

Both rules update the manifest (`pruned_from_r2` and `reason`) before the object is removed. The latest build of each name is still archived even when that copy is what crosses 8.5 GB. Older builds that would cross it are skipped and stay on GitHub.

On the inventory used while building this, the newest build of each artifact name was about 0.2 GB. The rest is older copies of those same names, which is what the cap and the 120-day rule are for.

## Setup

### 1. Create the bucket

In the Cloudflare dashboard, create an R2 bucket. Leave it private. Note the **account ID** from the dashboard (R2 overview or the account URL). The bucket does not need a public `r2.dev` domain.

Create an R2 API token with **Object Read & Write** on that bucket only. You get an access key id and a secret access key. This job talks to the S3 endpoint:

```text
https://<ACCOUNT_ID>.r2.cloudflarestorage.com
```

The client sets `region_name` to `auto` and sends checksums only when the operation requires them, which is what current boto3 needs in order to talk to R2.

### 2. Create the GitHub token

Create a fine-grained personal access token owned by the account that can read the source repositories.

- Repository access: `AStrasler/WHOOP-Lens`, `AStrasler/Raven`, `AStrasler/HomeHub-tvOS` only
- **Actions: Read and write** (list, download, and delete artifacts)
- Contents: no access
- Packages: no access

Store it as the Actions secret `GH_ARTIFACTS_PAT` in **this** repository (`AStrasler/gha-artifact-archive`), not in the source repositories.

### 3. Repository secrets

In this repository, Settings → Secrets and variables → Actions → Secrets:

| Secret | Value |
| --- | --- |
| `GH_ARTIFACTS_PAT` | Fine-grained token from step 2 |
| `R2_ACCOUNT_ID` | Cloudflare account id |
| `R2_ACCESS_KEY_ID` | R2 token access key id |
| `R2_SECRET_ACCESS_KEY` | R2 token secret |
| `R2_BUCKET` | Bucket name |

The workflow fails on purpose until these exist. Logs never print the values.

### 4. Source repositories

`config/repos.txt` is the default list:

```text
AStrasler/WHOOP-Lens
AStrasler/Raven
AStrasler/HomeHub-tvOS
```

Add a line to include another repository, and grant the token Actions access there. A dispatch run can pass a comma-separated `repos` input instead.

### 5. Enable deletes after a review

The daily schedule and a manual run both default to copy-and-verify. To delete verified artifacts from GitHub:

- Repository **variable** `DELETE_FROM_GITHUB` = `true` (Settings → Secrets and variables → Actions → Variables). The schedule reads this. Unset or `false` keeps the GitHub copies. A scheduled run does not look at the dispatch input.
- Or run the workflow with **Run workflow**. That form uses only **Delete the GitHub artifact after R2 verification succeeds**. Choosing false forces deletes off for that run even when the repository variable is `true`. Choosing true forces deletes on for that run even when the variable is unset or `false`. The schedule ignores this input.

Use **Plan only** on a dispatch run to see what would be copied, pruned, and deleted without writing to R2 or GitHub.

`android-release.yml` is always excluded from copy and from GitHub deletion. Set the repository variable `EXCLUDE_WORKFLOWS` to a comma-separated list of extra workflow file names to exclude those as well. The variable adds names. It does not replace `android-release.yml`.

Optional dispatch input `max_artifacts` caps how many new copies that run downloads (`0` means no limit). The job also stops starting new downloads after five hours so the runner can exit cleanly; the next day continues. Already verified artifacts are not downloaded again.

## Schedule

`17 7 * * *` (07:17 UTC) plus `workflow_dispatch`. One run at a time; a second run waits rather than cancelling the first. The job timeout is 330 minutes.

## How a project reads its builds

Use the same kind of R2 token (Object Read is enough for a consumer). From `AStrasler/WHOOP-Lens/index.json`, keep rows with `verified` true and `pruned_from_r2` false. The latest build of a name is the row with the greatest `run_id`. When two rows share a run id, the later `artifact_created_at` is newer, then the greater `artifact_id`.

```python
import json
from datetime import datetime, timezone

import boto3
from botocore.config import Config


def created_instant(value: str | None) -> datetime:
    if not value or not value.strip():
        return datetime.min.replace(tzinfo=timezone.utc)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
    aws_access_key_id=access_key,
    aws_secret_access_key=secret_key,
    region_name="auto",
    config=Config(
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        signature_version="s3v4",
        s3={"addressing_style": "path"},
    ),
)

raw = s3.get_object(Bucket=bucket, Key="AStrasler/WHOOP-Lens/index.json")["Body"].read()
index = json.loads(raw)
available = [
    entry
    for entry in index["entries"]
    if entry["verified"] and not entry["pruned_from_r2"]
]
latest: dict[tuple[str, str], dict] = {}
for entry in available:
    group = (entry["workflow"], entry["name"])
    current = latest.get(group)
    rank = (entry["run_id"], created_instant(entry.get("artifact_created_at")), entry["artifact_id"])
    if current is None or rank > (
        current["run_id"],
        created_instant(current.get("artifact_created_at")),
        current["artifact_id"],
    ):
        latest[group] = entry

for entry in latest.values():
    destination = f"{entry['name']}-{entry['run_id']}.zip"
    s3.download_file(bucket, entry["r2_key"], destination)
```

The zip key is `AStrasler/WHOOP-Lens/<workflow>/<run_id>/<artifact_id>-<sanitized_name>.zip`. Characters outside letters, digits, `.`, `_`, and `-` are replaced, so a name with a space or slash will not match the key. Use the manifest field `r2_key` rather than rebuilding it. `run_id` is the Actions run id. `run_number` is only in the manifest. The latest row for a workflow and name is the one with the greatest `run_id`, then the later `artifact_created_at` compared as a UTC instant, then the greatest `artifact_id`. Compare the file's SHA-256 with the entry's `sha256` (or with `github_digest` when GitHub provided one).

A hard cap below the 8.5 GB prune trigger stops new uploads before the bucket can cross that trigger. Objects already stored are still pruned when the listing is over 8.5 GB. Lower `SIZE_TRIGGER_BYTES` together with the hard cap when both should move.

Root `index.json` has the same entry shape for every configured repository, plus `last_run` counts from the most recent write.

## Checks

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest
```

The tests drive the copy, verify, delete, skip, and both prune rules through in-memory GitHub and R2 stand-ins. They also refuse release, tag, package, and cache URLs, including a download redirect that points at a release asset. `actionlint` checks the workflows (see `.github/workflows/ci.yml`).
